package com.raoprime.downloadivo.network

import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.Settings
import android.util.Log
import android.widget.Toast
import androidx.core.content.FileProvider
import com.raoprime.downloadivo.BuildConfig
import com.raoprime.downloadivo.model.AppUpdateInfo
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.util.concurrent.TimeUnit

sealed class UpdateState {
    object Idle : UpdateState()
    object Checking : UpdateState()
    data class Available(val updateInfo: AppUpdateInfo) : UpdateState()
    object UpToDate : UpdateState()
    data class Downloading(val progress: Float, val currentBytes: Long, val totalBytes: Long) : UpdateState()
    data class ReadyToInstall(val apkFile: File, val updateInfo: AppUpdateInfo) : UpdateState()
    data class Error(val message: String) : UpdateState()
}

object UpdateManager {

    private val _updateState = MutableStateFlow<UpdateState>(UpdateState.Idle)
    val updateState: StateFlow<UpdateState> = _updateState.asStateFlow()
    private val updateScope = CoroutineScope(Dispatchers.Main + SupervisorJob())
    private var activeDownloadJob: Job? = null

    fun startBackgroundDownload(
        context: Context,
        updateInfo: AppUpdateInfo,
        onComplete: (File?) -> Unit = {}
    ) {
        if (activeDownloadJob?.isActive == true) return
        try {
            val prefs = context.applicationContext.getSharedPreferences("downloadivo_prefs", Context.MODE_PRIVATE)
            if (updateInfo.changelog.isNotBlank()) {
                prefs.edit()
                    .putString("pending_update_changelog_${updateInfo.versionCode}", updateInfo.changelog)
                    .apply()
            }
        } catch (_: Exception) {}
        activeDownloadJob = updateScope.launch {
            val file = downloadUpdate(context.applicationContext, updateInfo)
            onComplete(file)
        }
    }

    private val downloadClient = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    fun resetState() {
        _updateState.value = UpdateState.Idle
    }

    suspend fun checkForUpdates(currentVersionCode: Int = BuildConfig.VERSION_CODE): AppUpdateInfo? = withContext(Dispatchers.IO) {
        _updateState.value = UpdateState.Checking
        try {
            val updateInfo = DownloadEngine.checkAppUpdate()
            if (updateInfo != null && updateInfo.versionCode > currentVersionCode) {
                _updateState.value = UpdateState.Available(updateInfo)
                updateInfo
            } else {
                _updateState.value = UpdateState.UpToDate
                null
            }
        } catch (e: Exception) {
            _updateState.value = UpdateState.Error(e.message ?: "Failed to check for updates")
            null
        }
    }

    suspend fun downloadUpdate(
        context: Context,
        updateInfo: AppUpdateInfo
    ): File? = withContext(Dispatchers.IO) {
        val ver = updateInfo.versionName.trim()
        val candidateUrls = listOfNotNull(
            updateInfo.apkUrl.trim().takeIf { it.startsWith("http") },
            DownloadEngine.activeBaseUrl.trim().trimEnd('/').takeIf { it.startsWith("http") }?.let { "$it/Downloadivo_v$ver.apk" },
            "${DownloadEngine.DEFAULT_CLOUD_URL}/Downloadivo_v$ver.apk",
            "${DownloadEngine.DEFAULT_CLOUD_URL}/downloadivo.apk"
        ).distinct()

        var lastErr = "Failed to reach update servers"
        for (downloadUrl in candidateUrls) {
            try {
                val request = Request.Builder()
                    .url(downloadUrl)
                    .header("User-Agent", "Downloadivo-Updater/${BuildConfig.VERSION_NAME}")
                    .get()
                    .build()

                val response = downloadClient.newCall(request).execute()
                if (!response.isSuccessful) {
                    lastErr = "HTTP error: ${response.code}"
                    response.close()
                    continue
                }

                val body = response.body
                if (body == null) {
                    lastErr = "Empty download response from server"
                    response.close()
                    continue
                }

                val totalBytes = body.contentLength().coerceAtLeast(1L)
                val updateDir = File(context.cacheDir, "updates")
                if (!updateDir.exists()) updateDir.mkdirs()

                val apkFile = File(updateDir, "downloadivo_v${updateInfo.versionName}.apk")
                if (apkFile.exists()) apkFile.delete()

                var downloadedBytes = 0L
                response.use { resp ->
                    val respBody = resp.body ?: throw Exception("Empty response body")
                    respBody.byteStream().use { inputStream ->
                        FileOutputStream(apkFile).use { outputStream ->
                            val buffer = ByteArray(64 * 1024)
                            var read: Int
                            while (inputStream.read(buffer).also { read = it } != -1) {
                                outputStream.write(buffer, 0, read)
                                downloadedBytes += read
                                val progress = (downloadedBytes.toFloat() / totalBytes.toFloat()).coerceIn(0f, 1f)
                                _updateState.value = UpdateState.Downloading(progress, downloadedBytes, totalBytes)
                            }
                            outputStream.flush()
                        }
                    }
                }

                if (apkFile.length() < 1_000_000L) {
                    lastErr = "Incomplete APK received"
                    apkFile.delete()
                    continue
                }

                // Also mirror a copy in public Downloads directory so user always has the APK
                try {
                    val publicDownloads = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
                    if (publicDownloads != null && (publicDownloads.exists() || publicDownloads.mkdirs())) {
                        val publicApk = File(publicDownloads, "Downloadivo-v${updateInfo.versionName}.apk")
                        apkFile.copyTo(publicApk, overwrite = true)
                        Log.i("UpdateManager", "Mirrored APK to ${publicApk.absolutePath}")
                    }
                } catch (e: Exception) {
                    Log.w("UpdateManager", "Could not mirror APK to Downloads: ${e.message}")
                }

                _updateState.value = UpdateState.ReadyToInstall(apkFile, updateInfo)
                return@withContext apkFile
            } catch (e: Exception) {
                lastErr = e.message ?: "Download failed"
            }
        }
        _updateState.value = UpdateState.Error("Download failed: $lastErr")
        null
    }

    fun promptInstall(context: Context, apkFile: File): Boolean {
        return try {
            if (!apkFile.exists()) {
                _updateState.value = UpdateState.Error("Installer file not found")
                return false
            }

            // On Android 8.0 (Oreo) and above, check if unknown app sources are allowed
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                if (!context.packageManager.canRequestPackageInstalls()) {
                    Toast.makeText(
                        context,
                        "Please allow 'Install unknown apps' permission to update Downloadivo",
                        Toast.LENGTH_LONG
                    ).show()
                    val settingsIntent = Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES).apply {
                        data = Uri.parse("package:${context.packageName}")
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    }
                    context.startActivity(settingsIntent)
                    return false
                }
            }

            val apkUri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                apkFile
            )

            val installIntent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(apkUri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP)
            }

            // Explicitly grant URI permission to installer package handlers
            val resInfoList = context.packageManager.queryIntentActivities(installIntent, PackageManager.MATCH_DEFAULT_ONLY)
            for (resolveInfo in resInfoList) {
                val packageName = resolveInfo.activityInfo.packageName
                context.grantUriPermission(packageName, apkUri, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }

            context.startActivity(installIntent)
            true
        } catch (e: Exception) {
            _updateState.value = UpdateState.Error("Cannot start package installer: ${e.message}")
            false
        }
    }
}
