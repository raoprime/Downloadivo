package com.raoprime.downloadivo.service

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.Uri
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.provider.MediaStore
import android.widget.Toast
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.graphics.drawable.toBitmap
import coil.Coil
import coil.request.ImageRequest
import coil.request.SuccessResult
import com.raoprime.downloadivo.DownloadivoApp
import com.raoprime.downloadivo.MainActivity
import com.raoprime.downloadivo.model.DownloadStatus
import com.raoprime.downloadivo.model.DownloadTask
import com.raoprime.downloadivo.network.DownloadEngine
import com.raoprime.downloadivo.ui.theme.HapticUtil
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.UnknownHostException

data class QueuedDownload(
    val id: String,
    val url: String,
    val title: String,
    val format: String,
    val thumbnail: String = "",
    val duration: String = "",
    val expectedBytes: Long = 0L,
    val startTime: String? = null,
    val endTime: String? = null
)

class DownloadService : Service() {

    companion object {
        const val ACTION_START_DOWNLOAD = "com.raoprime.downloadivo.START_DOWNLOAD"
        const val ACTION_CANCEL_DOWNLOAD = "com.raoprime.downloadivo.CANCEL_DOWNLOAD"
        const val ACTION_CANCEL_ALL = "com.raoprime.downloadivo.CANCEL_ALL"
        const val ACTION_REMOVE_QUEUED = "com.raoprime.downloadivo.REMOVE_QUEUED"
        const val ACTION_PAUSE_DOWNLOAD = "com.raoprime.downloadivo.PAUSE_DOWNLOAD"
        const val ACTION_RESUME_DOWNLOAD = "com.raoprime.downloadivo.RESUME_DOWNLOAD"

        const val EXTRA_TASK_ID = "extra_task_id"
        const val EXTRA_URL = "extra_url"
        const val EXTRA_TITLE = "extra_title"
        const val EXTRA_FORMAT = "extra_format"
        const val EXTRA_THUMBNAIL = "extra_thumbnail"
        const val EXTRA_DURATION = "extra_duration"
        const val EXTRA_EXPECTED_BYTES = "extra_expected_bytes"
        const val EXTRA_START_TIME = "extra_start_time"
        const val EXTRA_END_TIME = "extra_end_time"

        private val _currentTask = MutableStateFlow(DownloadTask())
        val currentTask = _currentTask.asStateFlow()

        private val _queuedTasks = MutableStateFlow<List<DownloadTask>>(emptyList())
        val queuedTasks = _queuedTasks.asStateFlow()

        private val _activeTaskCount = MutableStateFlow(0)
        val activeTaskCount = _activeTaskCount.asStateFlow()

        private val _isAnyDownloading = MutableStateFlow(false)
        val isAnyDownloading = _isAnyDownloading.asStateFlow()

        fun sanitizeForFilename(rawTitle: String): String {
            val safe = rawTitle.replace(Regex("""[/\\:*?"<>|\u0000-\u001F\u007F]"""), "_")
                .replace(Regex("""\s+"""), " ")
                .trim()
                .trimEnd('.')
                .take(120)
            return safe.ifBlank { "download" }
        }

        fun startDownload(
            context: Context,
            url: String,
            title: String,
            format: String,
            thumbnail: String = "",
            duration: String = "",
            expectedBytes: Long = 0L,
            startTime: String? = null,
            endTime: String? = null
        ) {
            val intent = Intent(context, DownloadService::class.java).apply {
                action = ACTION_START_DOWNLOAD
                putExtra(EXTRA_URL, url)
                putExtra(EXTRA_TITLE, title)
                putExtra(EXTRA_FORMAT, format)
                putExtra(EXTRA_THUMBNAIL, thumbnail)
                putExtra(EXTRA_DURATION, duration)
                putExtra(EXTRA_EXPECTED_BYTES, expectedBytes)
                putExtra(EXTRA_START_TIME, startTime)
                putExtra(EXTRA_END_TIME, endTime)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        private fun safeDispatchService(context: Context, intent: Intent) {
            try {
                context.startService(intent)
            } catch (_: Exception) {
                try {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                        context.startForegroundService(intent)
                    }
                } catch (_: Exception) {}
            }
        }

        fun pauseDownload(context: Context, taskId: String) {
            val intent = Intent(context, DownloadService::class.java).apply {
                action = ACTION_PAUSE_DOWNLOAD
                putExtra(EXTRA_TASK_ID, taskId)
            }
            safeDispatchService(context, intent)
        }

        fun resumeDownload(context: Context, taskId: String) {
            val intent = Intent(context, DownloadService::class.java).apply {
                action = ACTION_RESUME_DOWNLOAD
                putExtra(EXTRA_TASK_ID, taskId)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun removeQueuedTask(context: Context, taskId: String) {
            val intent = Intent(context, DownloadService::class.java).apply {
                action = ACTION_REMOVE_QUEUED
                putExtra(EXTRA_TASK_ID, taskId)
            }
            safeDispatchService(context, intent)
        }

        fun cancelAll(context: Context) {
            val intent = Intent(context, DownloadService::class.java).apply {
                action = ACTION_CANCEL_ALL
            }
            safeDispatchService(context, intent)
        }
    }

    private val serviceJob = Job()
    private val scope = CoroutineScope(Dispatchers.Main + serviceJob)
    private var downloadJob: Job? = null
    private var wakeLock: PowerManager.WakeLock? = null

    private val pendingQueue = ArrayDeque<QueuedDownload>()
    private var currentQueuedDownload: QueuedDownload? = null
    private var isDownloading = false
    private var currentThumbnailBitmap: Bitmap? = null
    private var connectivityManager: ConnectivityManager? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null
    private var isNetworkAvailable = true

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        val powerManager = getSystemService(Context.POWER_SERVICE) as PowerManager
        wakeLock = powerManager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Downloadivo:WakeLock").apply {
            setReferenceCounted(false)
        }
        connectivityManager = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        registerNetworkCallback()
    }

    override fun onDestroy() {
        super.onDestroy()
        unregisterNetworkCallback()
        serviceJob.cancel()
        if (wakeLock?.isHeld == true) wakeLock?.release()
    }

    private fun registerNetworkCallback() {
        try {
            val cm = connectivityManager ?: return
            val request = NetworkRequest.Builder()
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .build()
            networkCallback = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    isNetworkAvailable = true
                    scope.launch(Dispatchers.Main) {
                        handleConnectivityRestored()
                    }
                }

                override fun onLost(network: Network) {
                    isNetworkAvailable = false
                    scope.launch(Dispatchers.Main) {
                        handleConnectivityLost()
                    }
                }
            }
            cm.registerNetworkCallback(request, networkCallback!!)
        } catch (_: Exception) {}
    }

    private fun unregisterNetworkCallback() {
        try {
            networkCallback?.let { connectivityManager?.unregisterNetworkCallback(it) }
        } catch (_: Exception) {}
        networkCallback = null
    }

    private fun handleConnectivityLost() {
        val currentStatus = _currentTask.value.status
        if (currentStatus == DownloadStatus.DOWNLOADING || currentStatus == DownloadStatus.RESOLVING) {
            downloadJob?.cancel()
            val waiting = _currentTask.value.copy(
                status = DownloadStatus.WAITING_FOR_CONNECTION,
                speed = "",
                eta = ""
            )
            _currentTask.value = waiting
            com.raoprime.downloadivo.data.DownloadRepository.updateTask(waiting)
            updateForegroundNotification(_currentTask.value.title, _currentTask.value.progress, "Waiting for connection", "")
        }
    }

    private fun handleConnectivityRestored() {
        val prefs = applicationContext.getSharedPreferences("downloadivo_prefs", Context.MODE_PRIVATE)
        val wifiOnly = prefs.getBoolean("download_only_on_wifi", false)
        if (wifiOnly) {
            val cm = connectivityManager
            val actNw = cm?.getNetworkCapabilities(cm.activeNetwork)
            val isWifi = actNw?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true
            if (!isWifi) {
                if (_currentTask.value.status == DownloadStatus.WAITING_FOR_CONNECTION) {
                    updateForegroundNotification(_currentTask.value.title, _currentTask.value.progress, "Waiting for Wi-Fi", "")
                }
                return
            }
        }
        if (_currentTask.value.status == DownloadStatus.WAITING_FOR_CONNECTION) {
            currentQueuedDownload?.let { item ->
                beginDownload(item)
            }
        }
    }

    private fun pauseDownload(taskId: String) {
        if (_currentTask.value.id == taskId && (_currentTask.value.status == DownloadStatus.DOWNLOADING || _currentTask.value.status == DownloadStatus.RESOLVING || _currentTask.value.status == DownloadStatus.WAITING_FOR_CONNECTION)) {
            downloadJob?.cancel()
            val paused = _currentTask.value.copy(
                status = DownloadStatus.PAUSED,
                speed = "",
                eta = ""
            )
            _currentTask.value = paused
            com.raoprime.downloadivo.data.DownloadRepository.updateTask(paused)
            updateForegroundNotification(_currentTask.value.title, _currentTask.value.progress, "Paused", "")
        }
    }

    private fun resumeDownload(taskId: String) {
        if (_currentTask.value.id == taskId && (_currentTask.value.status == DownloadStatus.PAUSED || _currentTask.value.status == DownloadStatus.WAITING_FOR_CONNECTION)) {
            currentQueuedDownload?.let { item ->
                beginDownload(item)
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_START_DOWNLOAD -> {
                val url = intent.getStringExtra(EXTRA_URL) ?: ""
                val title = intent.getStringExtra(EXTRA_TITLE) ?: "Media"
                val format = intent.getStringExtra(EXTRA_FORMAT) ?: "best"
                val thumbnail = intent.getStringExtra(EXTRA_THUMBNAIL) ?: ""
                val duration = intent.getStringExtra(EXTRA_DURATION) ?: ""
                val expectedBytes = intent.getLongExtra(EXTRA_EXPECTED_BYTES, 0L)
                val startTime = intent.getStringExtra(EXTRA_START_TIME)
                val endTime = intent.getStringExtra(EXTRA_END_TIME)
                if (url.isNotBlank()) {
                    enqueueDownload(url, title, format, thumbnail, duration, expectedBytes, startTime, endTime)
                }
            }
            ACTION_PAUSE_DOWNLOAD -> {
                val taskId = intent.getStringExtra(EXTRA_TASK_ID) ?: ""
                if (taskId.isNotBlank()) {
                    pauseDownload(taskId)
                }
            }
            ACTION_RESUME_DOWNLOAD -> {
                val taskId = intent.getStringExtra(EXTRA_TASK_ID) ?: ""
                if (taskId.isNotBlank()) {
                    resumeDownload(taskId)
                }
            }
            ACTION_CANCEL_DOWNLOAD -> {
                cancelCurrentDownload()
            }
            ACTION_CANCEL_ALL -> {
                pendingQueue.clear()
                updateQueuedState()
                cancelCurrentDownload()
            }
            ACTION_REMOVE_QUEUED -> {
                val taskId = intent.getStringExtra(EXTRA_TASK_ID) ?: ""
                if (taskId.isNotBlank()) {
                    removeQueued(taskId)
                }
            }
        }
        return START_NOT_STICKY
    }

    private fun enqueueDownload(
        url: String,
        title: String,
        format: String,
        thumbnail: String = "",
        duration: String = "",
        expectedBytes: Long = 0L,
        startTime: String? = null,
        endTime: String? = null
    ) {
        val taskId = System.currentTimeMillis().toString()
        // Retain full human-readable title (preserving currency, punctuation, numeric ranges, Unicode)
        val displayTitle = title.trim()
            .replace(Regex("""[\u0000-\u001F\u007F]"""), "")
            .take(200)
            .ifBlank { "Media Download" }
        val isAudio = format.lowercase() in setOf("mp3", "m4a", "wav", "audio", "320k", "256k", "192k", "128k")

        val item = QueuedDownload(
            id = taskId,
            url = url,
            title = displayTitle,
            format = format,
            thumbnail = thumbnail,
            duration = duration,
            expectedBytes = expectedBytes,
            startTime = startTime,
            endTime = endTime
        )

        if (isDownloading) {
            pendingQueue.addLast(item)
            updateQueuedState()
            val queuedTask = DownloadTask(
                id = taskId,
                title = displayTitle,
                url = url,
                format = format,
                thumbnail = thumbnail,
                duration = duration,
                totalBytes = expectedBytes,
                status = DownloadStatus.QUEUED,
                isAudio = isAudio,
                startTime = startTime,
                endTime = endTime
            )
            com.raoprime.downloadivo.data.DownloadRepository.addTask(queuedTask)
            Toast.makeText(applicationContext, "Added to download queue (#${pendingQueue.size})", Toast.LENGTH_SHORT).show()
            updateForegroundNotification(_currentTask.value.title, _currentTask.value.progress, _currentTask.value.speed, _currentTask.value.eta)
        } else {
            beginDownload(item)
        }
    }

    private fun refreshActiveMetrics() {
        val s = _currentTask.value.status
        val active = if (s == DownloadStatus.DOWNLOADING || s == DownloadStatus.RESOLVING || s == DownloadStatus.SAVING || s == DownloadStatus.PROCESSING) 1 else 0
        val totalActive = active + pendingQueue.size
        _activeTaskCount.value = totalActive
        _isAnyDownloading.value = totalActive > 0
    }

    private fun updateQueuedState() {
        _queuedTasks.value = pendingQueue.map { q ->
            DownloadTask(
                id = q.id,
                title = q.title,
                url = q.url,
                format = q.format,
                thumbnail = q.thumbnail,
                duration = q.duration,
                totalBytes = q.expectedBytes,
                status = DownloadStatus.QUEUED,
                isAudio = q.format.lowercase() in setOf("mp3", "m4a", "wav", "audio", "320k", "256k", "192k", "128k"),
                startTime = q.startTime,
                endTime = q.endTime
            )
        }
        refreshActiveMetrics()
    }

    private fun beginDownload(item: QueuedDownload) {
        currentQueuedDownload = item
        isDownloading = true
        downloadJob?.cancel()

        wakeLock?.acquire(15 * 60 * 1000L /* 15 minutes */)

        val displayTitle = item.title
        val isAudio = item.format.lowercase() in setOf("mp3", "m4a", "wav", "audio", "320k", "256k", "192k", "128k")
        val extension = when (item.format.lowercase()) {
            "m4a" -> "m4a"
            "wav" -> "wav"
            else -> if (isAudio) "mp3" else "mp4"
        }
        val clipSuffix = if (!item.startTime.isNullOrBlank() && !item.endTime.isNullOrBlank()) {
            "_Clip_${item.startTime.replace(':', '.')}_to_${item.endTime.replace(':', '.')}"
        } else {
            ""
        }
        val safeStem = sanitizeForFilename(displayTitle)
        val fileName = "$safeStem$clipSuffix.$extension"

        val partDir = File(applicationContext.filesDir, "downloads")
        if (!partDir.exists()) partDir.mkdirs()
        val partFile = File(partDir, "${item.id}.part")

        val initialTask = _currentTask.value.takeIf { it.id == item.id }?.copy(
            status = DownloadStatus.DOWNLOADING
        ) ?: DownloadTask(
            id = item.id,
            title = if (clipSuffix.isNotBlank()) "$displayTitle ($clipSuffix)" else displayTitle,
            url = item.url,
            format = item.format,
            thumbnail = item.thumbnail,
            duration = item.duration,
            totalBytes = item.expectedBytes,
            status = DownloadStatus.DOWNLOADING,
            isAudio = isAudio,
            startTime = item.startTime,
            endTime = item.endTime
        )
        _currentTask.value = initialTask
        com.raoprime.downloadivo.data.DownloadRepository.addTask(initialTask)
        refreshActiveMetrics()

        startForegroundNotification(displayTitle, initialTask.progress, "Connecting...", "")

        if (item.thumbnail.isNotBlank() && currentThumbnailBitmap == null) {
            scope.launch(Dispatchers.IO) {
                try {
                    val loader = Coil.imageLoader(applicationContext)
                    val req = ImageRequest.Builder(applicationContext)
                        .data(item.thumbnail)
                        .allowHardware(false)
                        .build()
                    val result = loader.execute(req)
                    if (result is SuccessResult) {
                        currentThumbnailBitmap = result.drawable.toBitmap()
                        updateForegroundNotification(displayTitle, _currentTask.value.progress, _currentTask.value.speed, _currentTask.value.eta)
                    }
                } catch (_: Exception) {}
            }
        }

        downloadJob = scope.launch(Dispatchers.IO) {
            var lastNotifUpdate = 0L

            try {
                val result = DownloadEngine.downloadStreamToFile(
                    targetUrl = item.url,
                    format = item.format,
                    destinationFile = partFile,
                    startTime = item.startTime,
                    endTime = item.endTime,
                    expectedTotalBytes = item.expectedBytes,
                    isCancelled = { downloadJob?.isActive != true },
                    onProgress = { percent, speed, eta, current, total ->
                        val updated = _currentTask.value.copy(
                            progress = percent,
                            speed = speed,
                            eta = eta,
                            bytesDownloaded = current,
                            totalBytes = total,
                            status = DownloadStatus.DOWNLOADING
                        )
                        _currentTask.value = updated
                        com.raoprime.downloadivo.data.DownloadRepository.updateTask(updated)
                        val now = System.currentTimeMillis()
                        if (now - lastNotifUpdate >= 1000L || percent == 100) {
                            lastNotifUpdate = now
                            updateForegroundNotification(displayTitle, percent, speed, eta)
                        }
                    }
                )

                if (result.isSuccess && partFile.exists() && partFile.length() > 0L) {
                    val savingTask = _currentTask.value.copy(
                        status = DownloadStatus.SAVING,
                        speed = "",
                        eta = ""
                    )
                    _currentTask.value = savingTask
                    com.raoprime.downloadivo.data.DownloadRepository.updateTask(savingTask)
                    updateForegroundNotification(displayTitle, 100, "Saving to storage...", "")

                    val resolver = applicationContext.contentResolver
                    val contentValues = ContentValues().apply {
                        put(MediaStore.MediaColumns.DISPLAY_NAME, fileName)
                        put(MediaStore.MediaColumns.MIME_TYPE, when (item.format.lowercase()) {
                            "m4a" -> "audio/mp4"
                            "wav" -> "audio/wav"
                            else -> if (isAudio) "audio/mpeg" else "video/mp4"
                        })
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                            put(MediaStore.MediaColumns.IS_PENDING, 1)
                            put(
                                MediaStore.MediaColumns.RELATIVE_PATH,
                                if (isAudio) "Music/Downloadivo" else "Movies/Downloadivo"
                            )
                        }
                    }

                    val collectionUri = if (isAudio) {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                            MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                        } else {
                            MediaStore.Audio.Media.EXTERNAL_CONTENT_URI
                        }
                    } else {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                            MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                        } else {
                            MediaStore.Video.Media.EXTERNAL_CONTENT_URI
                        }
                    }

                    val mediaUri = resolver.insert(collectionUri, contentValues)
                        ?: throw Exception("Could not allocate file in MediaStore")

                    resolver.openOutputStream(mediaUri)?.use { out ->
                        partFile.inputStream().use { input ->
                            input.copyTo(out)
                        }
                        out.flush()
                    } ?: throw Exception("Could not write to MediaStore")

                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        contentValues.clear()
                        contentValues.put(MediaStore.MediaColumns.IS_PENDING, 0)
                        resolver.update(mediaUri, contentValues, null, null)
                    }

                    try {
                        applicationContext.grantUriPermission(
                            applicationContext.packageName,
                            mediaUri,
                            Intent.FLAG_GRANT_READ_URI_PERMISSION
                        )
                    } catch (_: Exception) {}

                    val finalBytes = partFile.length()
                    try { partFile.delete() } catch (_: Exception) {}

                    val completed = _currentTask.value.copy(
                        progress = 100,
                        bytesDownloaded = finalBytes,
                        totalBytes = finalBytes,
                        status = DownloadStatus.SUCCESS,
                        filePath = mediaUri.toString()
                    )
                    _currentTask.value = completed
                    com.raoprime.downloadivo.data.DownloadRepository.updateTask(completed)
                    refreshActiveMetrics()
                    showCompletionNotification(displayTitle, true, mediaUri, isAudio)
                    HapticUtil.success(applicationContext)

                    isDownloading = false
                    processNextInQueue()
                } else {
                    val ex = result.exceptionOrNull()
                    if (ex is CancellationException || _currentTask.value.status == DownloadStatus.PAUSED) {
                        isDownloading = false
                    } else {
                        throw ex ?: Exception("Download aborted or zero bytes received")
                    }
                }
            } catch (e: Exception) {
                if (e is CancellationException || _currentTask.value.status == DownloadStatus.PAUSED || _currentTask.value.status == DownloadStatus.CANCELLED) {
                    isDownloading = false
                    return@launch
                }

                val isNetworkError = e is IOException || e is SocketException || e is SocketTimeoutException || e is UnknownHostException
                if (isNetworkError) {
                    val waiting = _currentTask.value.copy(
                        status = DownloadStatus.WAITING_FOR_CONNECTION,
                        speed = "",
                        eta = ""
                    )
                    _currentTask.value = waiting
                    com.raoprime.downloadivo.data.DownloadRepository.updateTask(waiting)
                    updateForegroundNotification(displayTitle, _currentTask.value.progress, "Waiting for connection", "")
                    isDownloading = false
                } else {
                    val failed = _currentTask.value.copy(
                        status = DownloadStatus.ERROR,
                        error = e.localizedMessage ?: "Download failed"
                    )
                    _currentTask.value = failed
                    com.raoprime.downloadivo.data.DownloadRepository.updateTask(failed)
                    refreshActiveMetrics()
                    showCompletionNotification(displayTitle, false, null, isAudio)
                    isDownloading = false
                    processNextInQueue()
                }
            }
        }
    }

    private fun processNextInQueue() {
        if (pendingQueue.isNotEmpty()) {
            val next = pendingQueue.removeFirst()
            updateQueuedState()
            beginDownload(next)
        } else {
            _queuedTasks.value = emptyList()
            refreshActiveMetrics()
            if (wakeLock?.isHeld == true) wakeLock?.release()
            stopForeground(STOP_FOREGROUND_DETACH)
        }
    }

    private fun cancelCurrentDownload() {
        downloadJob?.cancel()
        currentQueuedDownload?.let { item ->
            try {
                val partFile = File(applicationContext.filesDir, "downloads/${item.id}.part")
                if (partFile.exists()) partFile.delete()
            } catch (_: Exception) {}
        }
        val cancelled = _currentTask.value.copy(
            status = DownloadStatus.CANCELLED,
            progress = 0,
            speed = "",
            eta = ""
        )
        _currentTask.value = cancelled
        com.raoprime.downloadivo.data.DownloadRepository.updateTask(cancelled)
        refreshActiveMetrics()
        isDownloading = false
        processNextInQueue()
    }

    private fun removeQueued(taskId: String) {
        pendingQueue.removeAll { it.id == taskId }
        updateQueuedState()
        com.raoprime.downloadivo.data.DownloadRepository.removeTask(taskId)
    }

    private fun startForegroundNotification(title: String, progress: Int, speed: String, eta: String = "") {
        val notification = buildProgressNotification(title, progress, speed, eta)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceCompat.startForeground(
                this,
                1001,
                notification,
                android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(1001, notification)
        }
    }

    private fun updateForegroundNotification(title: String, progress: Int, speed: String, eta: String = "") {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager
        manager.notify(1001, buildProgressNotification(title, progress, speed, eta))
    }

    private fun buildProgressNotification(title: String, progress: Int, speed: String, eta: String = ""): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            action = Intent.ACTION_VIEW
            putExtra("select_tab", "queue")
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val contentIntent = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val cancelIntent = Intent(this, DownloadService::class.java).apply {
            action = ACTION_CANCEL_DOWNLOAD
        }
        val cancelPendingIntent = PendingIntent.getService(
            this,
            1,
            cancelIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val queueCount = pendingQueue.size
        val queueSubtext = if (queueCount > 0) " +$queueCount in queue" else ""

        val downloadedBytes = _currentTask.value.bytesDownloaded
        val totalBytes = _currentTask.value.totalBytes

        val statusText = buildString {
            if (downloadedBytes > 0) {
                append(formatByteSize(downloadedBytes))
                if (totalBytes > 0) {
                    append(" / ${formatByteSize(totalBytes)}")
                }
                if (progress >= 0) append(" ($progress%)")
            } else {
                if (progress >= 0) append("$progress%") else append("Preparing download")
            }
            if (speed.isNotBlank()) append(" • $speed")
            if (eta.isNotBlank()) append(" • $eta")
            append(queueSubtext)
        }

        val builder = NotificationCompat.Builder(this, DownloadivoApp.CHANNEL_ID)
            .setContentTitle("⚡ Downloading: $title")
            .setContentText(statusText)
            .setSubText(if (speed.isNotBlank()) speed else "Downloadivo Turbo")
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setProgress(100, if (progress >= 0) progress else 0, progress < 0)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(contentIntent)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Cancel", cancelPendingIntent)
            .setPriority(NotificationCompat.PRIORITY_LOW)

        currentThumbnailBitmap?.let {
            builder.setLargeIcon(it)
        }

        return builder.build()
    }

    private fun showCompletionNotification(title: String, isSuccess: Boolean, mediaUri: Uri?, isAudio: Boolean) {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager

        if (!isSuccess || mediaUri == null) {
            val retryIntent = PendingIntent.getActivity(
                this, 0, Intent(this, MainActivity::class.java),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            val failedNotif = NotificationCompat.Builder(this, DownloadivoApp.CHANNEL_COMPLETED_ID)
                .setContentTitle("Download Failed")
                .setContentText(title)
                .setSmallIcon(android.R.drawable.stat_notify_error)
                .setAutoCancel(true)
                .setContentIntent(retryIntent)
                .build()
            manager.notify(System.currentTimeMillis().toInt(), failedNotif)
            return
        }

        val playIntent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(mediaUri, if (isAudio) "audio/*" else "video/*")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        val playPendingIntent = PendingIntent.getActivity(
            this,
            2,
            playIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val shareIntent = Intent(Intent.ACTION_SEND).apply {
            type = if (isAudio) "audio/*" else "video/*"
            putExtra(Intent.EXTRA_STREAM, mediaUri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        val shareChooser = Intent.createChooser(shareIntent, "Share Media")
        val sharePendingIntent = PendingIntent.getActivity(
            this,
            3,
            shareChooser,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val folderName = if (isAudio) "Music/Downloadivo" else "Movies/Downloadivo"

        val builder = NotificationCompat.Builder(this, DownloadivoApp.CHANNEL_COMPLETED_ID)
            .setContentTitle("✓ Download Complete")
            .setContentText(title)
            .setSubText("Saved to $folderName")
            .setSmallIcon(android.R.drawable.stat_sys_download_done)
            .setAutoCancel(true)
            .setContentIntent(playPendingIntent)
            .addAction(android.R.drawable.ic_media_play, "Play", playPendingIntent)
            .addAction(android.R.drawable.ic_menu_share, "Share", sharePendingIntent)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setDefaults(NotificationCompat.DEFAULT_ALL)

        if (currentThumbnailBitmap != null) {
            builder.setLargeIcon(currentThumbnailBitmap)
            builder.setStyle(
                NotificationCompat.BigPictureStyle()
                    .bigPicture(currentThumbnailBitmap)
                    .setSummaryText("$title • Saved to $folderName")
            )
        } else {
            builder.setStyle(NotificationCompat.BigTextStyle().bigText("$title\nSaved to $folderName. Tap to play or share."))
        }

        manager.notify(System.currentTimeMillis().toInt(), builder.build())
    }

    private fun formatByteSize(bytes: Long): String {
        val mb = bytes / (1024.0 * 1024.0)
        return if (mb >= 1024.0) {
            String.format("%.2f GB", mb / 1024.0)
        } else if (mb >= 1.0) {
            String.format("%.1f MB", mb)
        } else {
            val kb = bytes / 1024.0
            String.format("%.0f KB", kb)
        }
    }
}
