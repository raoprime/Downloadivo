package com.raoprime.downloadivo.network

import android.content.Context
import android.content.Intent
import android.net.Uri
import com.raoprime.downloadivo.BuildConfig
import com.raoprime.downloadivo.model.AppUpdateInfo
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

sealed class UpdateState {
    object Idle : UpdateState()
    object Checking : UpdateState()
    data class Available(val updateInfo: AppUpdateInfo) : UpdateState()
    object UpToDate : UpdateState()
    data class Error(val message: String) : UpdateState()
}

object UpdateManager {

    private val _updateState = MutableStateFlow<UpdateState>(UpdateState.Idle)
    val updateState: StateFlow<UpdateState> = _updateState.asStateFlow()

    private val probeClient = OkHttpClient.Builder()
        .connectTimeout(12, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .followRedirects(true)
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

    /**
     * Resolves the fastest live release mirror and delegates the update download
     * to the user's trusted system browser without requiring REQUEST_INSTALL_PACKAGES.
     */
    suspend fun openUpdateInBrowser(context: Context, updateInfo: AppUpdateInfo): Boolean {
        try {
            val prefs = context.applicationContext.getSharedPreferences("downloadivo_prefs", Context.MODE_PRIVATE)
            if (updateInfo.changelog.isNotBlank()) {
                prefs.edit()
                    .putString("pending_update_changelog_${updateInfo.versionCode}", updateInfo.changelog)
                    .apply()
            }
        } catch (_: Exception) {}

        val targetUrl = resolveBestDownloadUrl(updateInfo)
        return withContext(Dispatchers.Main) {
            try {
                val browserIntent = Intent(Intent.ACTION_VIEW, Uri.parse(targetUrl)).apply {
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                }
                context.startActivity(browserIntent)
                true
            } catch (e: Exception) {
                _updateState.value = UpdateState.Error("Could not open browser: ${e.message}")
                false
            }
        }
    }

    private suspend fun resolveBestDownloadUrl(updateInfo: AppUpdateInfo): String = withContext(Dispatchers.IO) {
        val ver = updateInfo.versionName.trim()
        val candidates = listOfNotNull(
            updateInfo.apkUrl.trim().takeIf { it.startsWith("https://") },
            DownloadEngine.activeBaseUrl.trim().trimEnd('/').takeIf { it.startsWith("https://") }?.let { "$it/Downloadivo_v$ver.apk" },
            "${DownloadEngine.DEFAULT_CLOUD_URL}/Downloadivo_v$ver.apk",
            "${DownloadEngine.DEFAULT_CLOUD_URL}/downloadivo.apk"
        ).distinct()

        for (url in candidates) {
            try {
                val req = Request.Builder()
                    .url(url)
                    .header("User-Agent", "Downloadivo-Android/${BuildConfig.VERSION_NAME}")
                    .head()
                    .build()
                probeClient.newCall(req).execute().use { resp ->
                    if (resp.isSuccessful) {
                        return@withContext url
                    }
                }
            } catch (_: Exception) {}
        }
        candidates.firstOrNull() ?: "${DownloadEngine.DEFAULT_CLOUD_URL}/Downloadivo_v$ver.apk"
    }
}
