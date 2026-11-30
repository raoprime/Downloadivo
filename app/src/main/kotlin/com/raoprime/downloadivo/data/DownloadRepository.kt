package com.raoprime.downloadivo.data

import android.content.Context
import com.raoprime.downloadivo.model.DownloadTask
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File

object DownloadRepository {

    private val _history = MutableStateFlow<List<DownloadTask>>(emptyList())
    val history = _history.asStateFlow()

    private val json = Json { ignoreUnknownKeys = true; prettyPrint = false }
    private var historyFile: File? = null
    private val scope = CoroutineScope(Dispatchers.IO)
    private val mutex = Mutex()
    private var loadJob: Job? = null

    fun init(context: Context) {
        if (historyFile == null) {
            historyFile = File(context.filesDir, "download_history.json")
            loadJob = loadHistory()
        }
    }

    private fun loadHistory(): Job {
        return scope.launch {
            mutex.withLock {
                try {
                    historyFile?.let { file ->
                        if (file.exists()) {
                            val content = file.readText()
                            if (content.isNotBlank()) {
                                val items = json.decodeFromString<List<DownloadTask>>(content)
                                _history.value = items.sortedByDescending { it.timestamp }
                            }
                        }
                    }
                } catch (e: Exception) {
                    _history.value = emptyList()
                }
            }
        }
    }

    fun addTask(task: DownloadTask) {
        scope.launch {
            loadJob?.join()
            mutex.withLock {
                val current = _history.value.toMutableList()
                current.removeAll { it.id == task.id }
                current.add(0, task)
                _history.value = current
                saveHistoryLocked()
            }
        }
    }

    fun updateTask(task: DownloadTask) {
        scope.launch {
            loadJob?.join()
            mutex.withLock {
                val current = _history.value.toMutableList()
                val index = current.indexOfFirst { it.id == task.id }
                if (index != -1) {
                    current[index] = task
                } else {
                    current.add(0, task)
                }
                _history.value = current
                // High-Performance Guard: Only persist to flash when not actively streaming ticks
                if (task.status != com.raoprime.downloadivo.model.DownloadStatus.DOWNLOADING) {
                    saveHistoryLocked()
                }
            }
        }
    }

    fun removeTask(taskId: String) {
        scope.launch {
            loadJob?.join()
            mutex.withLock {
                val current = _history.value.toMutableList()
                current.removeAll { it.id == taskId }
                _history.value = current
                saveHistoryLocked()
            }
        }
    }

    fun clearHistory() {
        scope.launch {
            loadJob?.join()
            mutex.withLock {
                _history.value = emptyList()
                saveHistoryLocked()
            }
        }
    }

    private fun saveHistoryLocked() {
        try {
            historyFile?.let { file ->
                val str = json.encodeToString(_history.value.take(100))
                val tmp = File(file.parentFile, "${file.name}.tmp")
                tmp.writeText(str)
                if (!tmp.renameTo(file)) {
                    file.writeText(str)
                    tmp.delete()
                }
            }
        } catch (_: Exception) {}
    }
}
