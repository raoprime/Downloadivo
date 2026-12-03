@file:kotlin.OptIn(
    androidx.media3.common.util.UnstableApi::class,
    androidx.compose.material3.ExperimentalMaterial3Api::class
)

package com.raoprime.downloadivo.ui.player

import android.app.Activity
import android.content.pm.ActivityInfo
import android.net.Uri
import android.view.ViewGroup
import android.widget.FrameLayout
import androidx.activity.compose.BackHandler
import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.media3.common.MediaItem
import androidx.media3.common.MimeTypes
import androidx.media3.common.PlaybackParameters
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.ui.AspectRatioFrameLayout
import androidx.media3.ui.PlayerView
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.raoprime.downloadivo.MainActivity
import com.raoprime.downloadivo.network.DownloadEngine
import com.raoprime.downloadivo.ui.theme.*
import coil.compose.AsyncImage
import androidx.compose.ui.layout.ContentScale
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

@kotlin.OptIn(UnstableApi::class, ExperimentalMaterial3Api::class)
@Composable
fun BuiltInPlayerSheet(
    exoPlayer: ExoPlayer,
    mediaUri: String,
    title: String,
    author: String = "",
    thumbnail: String = "",
    isAudio: Boolean,
    duration: String = "",
    availableQualities: List<String> = emptyList(),
    currentQuality: String = "",
    availableAudioTracks: List<String> = emptyList(),
    currentAudioTrack: String = "",
    inPipMode: Boolean = false,
    isFullscreen: Boolean = false,
    onFullscreenChange: ((Boolean) -> Unit)? = null,
    onQualitySelected: ((String) -> Unit)? = null,
    onAudioTrackSelected: ((String) -> Unit)? = null,
    onEnterPip: (() -> Unit)? = null,
    onPlayNext: (() -> Unit)? = null,
    onPlayPrevious: (() -> Unit)? = null,
    onMinimize: () -> Unit,
    onDismiss: () -> Unit
) {
    val context = LocalContext.current
    val activity = context as? Activity
    val mainActivity = activity as? MainActivity

    var isPlaying by remember { mutableStateOf(exoPlayer.isPlaying) }
    var isBuffering by remember { mutableStateOf(exoPlayer.playbackState == Player.STATE_BUFFERING) }
    var isFirstFrameRendered by remember(mediaUri) { mutableStateOf(false) }
    var playerError by remember { mutableStateOf<String?>(null) }
    var showFullscreenControls by remember { mutableStateOf(true) }
    var currentSpeed by remember { mutableFloatStateOf(try { exoPlayer.playbackParameters.speed } catch (_: Exception) { 1.0f }) }
    var isZoomToFill by remember { mutableStateOf(false) }
    var autoRetryCount by remember(mediaUri) { mutableIntStateOf(0) }
    var videoAspectRatio by remember { mutableFloatStateOf(16f / 9f) }
    val retryScope = rememberCoroutineScope()
    var retryJob by remember(mediaUri) { mutableStateOf<kotlinx.coroutines.Job?>(null) }

    val mediaNotificationManager = remember(context, exoPlayer) {
        com.raoprime.downloadivo.service.DownloadivoMediaNotificationManager(context, exoPlayer)
    }

    DisposableEffect(mediaNotificationManager) {
        mediaNotificationManager.register()
        onDispose {
            mediaNotificationManager.unregister()
        }
    }

    LaunchedEffect(title, author, thumbnail, isPlaying) {
        mediaNotificationManager.updateNotification(title, author, thumbnail, isPlaying)
    }

    // Double tap feedback
    var showDoubleTapRewind by remember { mutableStateOf(false) }
    var showDoubleTapForward by remember { mutableStateOf(false) }

    // Sub-dialogs & Menus
    var showAudioTrackSheet by remember { mutableStateOf(false) }
    var showQualitySheet by remember { mutableStateOf(false) }
    var showSpeedSheet by remember { mutableStateOf(false) }
    var showOverflowMenu by remember { mutableStateOf(false) }

    // Intercept Back press to dismiss subdialogs or menus first
    BackHandler(enabled = showSpeedSheet || showQualitySheet || showAudioTrackSheet || showOverflowMenu) {
        showOverflowMenu = false
        showSpeedSheet = false
        showQualitySheet = false
        showAudioTrackSheet = false
    }

    // Playback Progress, Buffer & Duration
    var currentPositionMs by remember(mediaUri) { mutableLongStateOf(exoPlayer.currentPosition.coerceAtLeast(0L)) }
    var bufferedPositionMs by remember(mediaUri) { mutableLongStateOf(exoPlayer.bufferedPosition.coerceAtLeast(0L)) }
    var durationMs by remember(mediaUri, duration) { mutableLongStateOf(DownloadEngine.parseDurationToMillis(duration)) }
    var isScrubbing by remember { mutableStateOf(false) }
    var scrubPositionMs by remember { mutableLongStateOf(0L) }
    var lastSeekTimestamp by remember { mutableLongStateOf(0L) }

    // Pure Video PiP Mode: Full bleed zero-overlay video surface
    if (inPipMode && !isAudio) {
        Box(
            modifier = Modifier
                .fillMaxSize()
                .background(Color.Black),
            contentAlignment = Alignment.Center
        ) {
            AndroidView(
                factory = { ctx ->
                    PlayerView(ctx).apply {
                        try {
                            player = exoPlayer
                            useController = false
                            keepScreenOn = true
                            layoutParams = FrameLayout.LayoutParams(
                                ViewGroup.LayoutParams.MATCH_PARENT,
                                ViewGroup.LayoutParams.MATCH_PARENT
                            )
                        } catch (_: Exception) {}
                    }
                },
                update = { pv ->
                    try {
                        if (pv.player != exoPlayer) {
                            pv.player = exoPlayer
                        }
                    } catch (_: Exception) {}
                },
                onReset = { pv ->
                    try {
                        pv.player = null
                    } catch (_: Exception) {}
                },
                onRelease = { pv ->
                    try {
                        pv.player = null
                    } catch (_: Exception) {}
                },
                modifier = Modifier.fillMaxSize()
            )
        }
        return
    }

    // Lock orientation & Hide Status Bar (time, battery) / Navigation Bar when entering Fullscreen
    DisposableEffect(isFullscreen) {
        val window = activity?.window
        val insetsController = if (window != null) {
            WindowCompat.getInsetsController(window, window.decorView)
        } else null

        try {
            if (isFullscreen) {
                if (!isAudio) {
                    activity?.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
                }
                // Hide Status Bar (time, battery) and Navigation Bar for clean edge-to-edge view
                insetsController?.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
                insetsController?.hide(WindowInsetsCompat.Type.systemBars())
            } else {
                activity?.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
                insetsController?.show(WindowInsetsCompat.Type.systemBars())
            }
        } catch (_: Throwable) {}

        onDispose {
            try {
                activity?.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
                insetsController?.show(WindowInsetsCompat.Type.systemBars())
            } catch (_: Throwable) {}
        }
    }

    // Auto PiP capability
    DisposableEffect(isAudio) {
        try {
            mainActivity?.pipEnabled = !isAudio
        } catch (_: Throwable) {}
        onDispose {
            try {
                mainActivity?.pipEnabled = false
            } catch (_: Throwable) {}
        }
    }

    // Sync sheet overlay state whenever active playback stream changes (prepared by DownloadivoScreen)
    LaunchedEffect(mediaUri) {
        if (mediaUri.isBlank()) return@LaunchedEffect
        isFirstFrameRendered = false
        playerError = null
        autoRetryCount = 0
        isBuffering = exoPlayer.playbackState == Player.STATE_BUFFERING || exoPlayer.playbackState == Player.STATE_IDLE
    }

    // Dynamic duration update if parsed from stream
    LaunchedEffect(duration) {
        val parsed = DownloadEngine.parseDurationToMillis(duration)
        if (parsed > 0) {
            durationMs = parsed
        }
    }

    // Ticker for currentPosition & bufferedPosition (only ticks actively while playing or buffering)
    LaunchedEffect(exoPlayer, isPlaying, isBuffering) {
        while (isPlaying || isBuffering) {
            val now = System.currentTimeMillis()
            if (!isScrubbing && (now - lastSeekTimestamp > 350L)) {
                try {
                    val pos = exoPlayer.currentPosition
                    if (pos != currentPositionMs && pos >= 0L) {
                        currentPositionMs = pos
                    }
                    val buf = exoPlayer.bufferedPosition
                    if (buf >= 0L && buf != bufferedPositionMs) {
                        bufferedPositionMs = buf
                    }
                    val d = exoPlayer.duration
                    if (d > 0 && d != androidx.media3.common.C.TIME_UNSET && d != durationMs) {
                        durationMs = d
                    }
                } catch (_: Exception) {}
            }
            delay(250)
        }
    }

    // Auto-hide fullscreen controls after 3.5 seconds
    LaunchedEffect(showFullscreenControls, isPlaying, isFullscreen) {
        if (isFullscreen && showFullscreenControls && isPlaying) {
            delay(3500)
            showFullscreenControls = false
        }
    }

    DisposableEffect(exoPlayer) {
        val listener = object : Player.Listener {
            override fun onRenderedFirstFrame() {
                isFirstFrameRendered = true
                isBuffering = false
            }
            override fun onTimelineChanged(timeline: androidx.media3.common.Timeline, reason: Int) {
                if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) {
                    durationMs = exoPlayer.duration
                }
            }
            override fun onPlaybackStateChanged(state: Int) {
                isBuffering = (state == Player.STATE_BUFFERING)
                if (state == Player.STATE_READY) {
                    playerError = null
                    autoRetryCount = 0
                    if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) {
                        durationMs = exoPlayer.duration
                    }
                }
            }
            override fun onIsPlayingChanged(playing: Boolean) {
                isPlaying = playing
            }
            override fun onVideoSizeChanged(videoSize: androidx.media3.common.VideoSize) {
                if (videoSize.width > 0 && videoSize.height > 0) {
                    val aspect = videoSize.width.toFloat() / videoSize.height.toFloat()
                    videoAspectRatio = aspect
                }
            }
            override fun onPlayerError(error: PlaybackException) {
                isBuffering = false
                if (autoRetryCount < 3) {
                    val attemptNum = ++autoRetryCount
                    isBuffering = true
                    retryJob?.cancel()
                    retryJob = retryScope.launch {
                        delay(1200L * attemptNum)
                        try {
                            exoPlayer.prepare()
                            exoPlayer.play()
                        } catch (_: Exception) {}
                    }
                } else {
                    playerError = error.localizedMessage ?: "Stream connection error (${error.errorCodeName})"
                }
            }
        }
        exoPlayer.addListener(listener)
        onDispose {
            exoPlayer.removeListener(listener)
        }
    }

    // Disc rotation for Audio Mode (only animates while actively playing)
    val rotation = if (isAudio && isPlaying) {
        val infiniteTransition = rememberInfiniteTransition(label = "audio_spin")
        val animVal by infiniteTransition.animateFloat(
            initialValue = 0f,
            targetValue = 360f,
            animationSpec = infiniteRepeatable(
                animation = tween(durationMillis = 6000, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "rotation"
        )
        animVal
    } else 0f

    Surface(
        modifier = Modifier
            .fillMaxWidth()
            .then(if (isFullscreen) Modifier.fillMaxSize() else Modifier.wrapContentHeight()),
        shape = if (isFullscreen) RoundedCornerShape(0.dp) else RoundedCornerShape(22.dp),
        color = SurfaceDark,
        border = if (isFullscreen) null else androidx.compose.foundation.BorderStroke(1.dp, CardBorderDark),
        shadowElevation = 24.dp
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(if (isFullscreen) 0.dp else 14.dp)
        ) {
            // ═════════════════════════════════════════════════════════════════
            // PROMINENT TOP HEADER (LIFTED & VISIBLE OUTSIDE VIDEO STAGE)
            // ═════════════════════════════════════════════════════════════════
            if (!isFullscreen) {
                // Top drag handle indicator
                Box(
                    modifier = Modifier
                        .align(Alignment.CenterHorizontally)
                        .padding(top = 2.dp, bottom = 10.dp)
                        .width(42.dp)
                        .height(4.dp)
                        .clip(CircleShape)
                        .background(BorderSubtle)
                )

                // Subtitle metadata computation: accurate file info
                val formatLabel = if (isAudio) "MP3 Audio" else "MP4 Video"
                val cleanDuration = when {
                    duration.isNotBlank() -> duration
                    durationMs > 0L -> formatMsToTime(durationMs)
                    else -> ""
                }
                val subtitleParts = buildList {
                    if (author.isNotBlank() && author != "Unknown" && !author.equals("Downloadivo", ignoreCase = true)) {
                        add(author)
                    }
                    add(formatLabel)
                    if (cleanDuration.isNotBlank()) {
                        add(cleanDuration)
                    }
                }
                val subtitleText = subtitleParts.joinToString(" · ")

                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(bottom = 12.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    // Left: Media icon + Title & Subtitle with flexible room (up to 2 lines)
                    Row(
                        modifier = Modifier.weight(1f),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Box(
                            modifier = Modifier
                                .size(36.dp)
                                .clip(RoundedCornerShape(10.dp))
                                .background(SurfaceElevated),
                            contentAlignment = Alignment.Center
                        ) {
                            Icon(
                                imageVector = if (isAudio) Icons.Default.MusicNote else Icons.Default.SmartDisplay,
                                contentDescription = null,
                                tint = TextCrisp,
                                modifier = Modifier.size(20.dp)
                            )
                        }
                        Spacer(modifier = Modifier.width(10.dp))
                        Column(
                            modifier = Modifier.weight(1f),
                            verticalArrangement = Arrangement.spacedBy(2.dp)
                        ) {
                            Text(
                                text = title.ifBlank { "Now Playing" },
                                fontWeight = FontWeight.Bold,
                                fontSize = 14.sp,
                                lineHeight = 18.sp,
                                color = TextCrisp,
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis
                            )
                            if (subtitleText.isNotBlank()) {
                                Text(
                                    text = subtitleText,
                                    fontSize = 11.5.sp,
                                    color = TextSecondary,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                            }
                        }
                    }

                    Spacer(modifier = Modifier.width(8.dp))

                    // Right action buttons: Collapse, More Options (Overflow), Close
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        // Collapse / Minimize Button (dock to bottom floating miniplayer)
                        IconButton(
                            onClick = onMinimize,
                            modifier = Modifier.size(34.dp)
                        ) {
                            Icon(
                                imageVector = Icons.Default.KeyboardArrowDown,
                                contentDescription = "Minimize",
                                tint = TextCrisp,
                                modifier = Modifier.size(24.dp)
                            )
                        }

                        // Labeled Overflow Menu for Secondary Actions
                        Box {
                            IconButton(
                                onClick = { showOverflowMenu = true },
                                modifier = Modifier.size(34.dp)
                            ) {
                                Icon(
                                    imageVector = Icons.Default.MoreVert,
                                    contentDescription = "More Options",
                                    tint = TextCrisp,
                                    modifier = Modifier.size(20.dp)
                                )
                            }

                            DropdownMenu(
                                expanded = showOverflowMenu,
                                onDismissRequest = { showOverflowMenu = false },
                                modifier = Modifier.background(SurfaceElevated)
                            ) {
                                if (!isAudio && onEnterPip != null) {
                                    DropdownMenuItem(
                                        text = { Text("Picture in Picture", color = TextCrisp, fontSize = 13.5.sp) },
                                        leadingIcon = {
                                            Icon(Icons.Default.PictureInPicture, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                        },
                                        onClick = {
                                            showOverflowMenu = false
                                            onEnterPip.invoke()
                                        }
                                    )
                                }
                                if (!isAudio) {
                                    DropdownMenuItem(
                                        text = { Text(if (isZoomToFill) "Fit to Screen" else "Zoom to Fill", color = TextCrisp, fontSize = 13.5.sp) },
                                        leadingIcon = {
                                            Icon(
                                                imageVector = if (isZoomToFill) Icons.Default.FitScreen else Icons.Default.CropFree,
                                                contentDescription = null,
                                                tint = TextCrisp,
                                                modifier = Modifier.size(18.dp)
                                            )
                                        },
                                        onClick = {
                                            showOverflowMenu = false
                                            isZoomToFill = !isZoomToFill
                                        }
                                    )
                                }
                                DropdownMenuItem(
                                    text = { Text("Playback Speed (${currentSpeed}x)", color = TextCrisp, fontSize = 13.5.sp) },
                                    leadingIcon = {
                                        Icon(Icons.Default.Speed, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                    },
                                    onClick = {
                                        showOverflowMenu = false
                                        showSpeedSheet = true
                                    }
                                )
                                if (!isAudio && availableQualities.size > 1 && onQualitySelected != null) {
                                    DropdownMenuItem(
                                        text = { Text("Video Quality", color = TextCrisp, fontSize = 13.5.sp) },
                                        leadingIcon = {
                                            Icon(Icons.Default.Settings, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                        },
                                        onClick = {
                                            showOverflowMenu = false
                                            showQualitySheet = true
                                        }
                                    )
                                }
                                if (availableAudioTracks.size > 1 && onAudioTrackSelected != null) {
                                    DropdownMenuItem(
                                        text = { Text("Audio Track", color = TextCrisp, fontSize = 13.5.sp) },
                                        leadingIcon = {
                                            Icon(Icons.Default.Audiotrack, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                        },
                                        onClick = {
                                            showOverflowMenu = false
                                            showAudioTrackSheet = true
                                        }
                                    )
                                }
                            }
                        }

                        // Close Button
                        IconButton(
                            onClick = {
                                try {
                                    if (isFullscreen) {
                                        onFullscreenChange?.invoke(false)
                                    }
                                    onDismiss()
                                } catch (_: Throwable) {}
                            },
                            modifier = Modifier.size(34.dp)
                        ) {
                            Icon(
                                imageVector = Icons.Default.Close,
                                contentDescription = "Close",
                                tint = TextTertiary,
                                modifier = Modifier.size(20.dp)
                            )
                        }
                    }
                }
            }

            // ═════════════════════════════════════════════════════════════════
            // VIDEO / AUDIO STAGE CONTAINER
            // ═════════════════════════════════════════════════════════════════
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .then(
                        if (isFullscreen) {
                            Modifier.fillMaxSize()
                        } else if (isAudio) {
                            Modifier.height(240.dp)
                        } else {
                            // Dynamic aspect ratio sync (syncs to vertical 9:16 reels/shorts, 1:1, or 16:9)
                            Modifier
                                .heightIn(min = 180.dp, max = 380.dp)
                                .aspectRatio(videoAspectRatio.coerceIn(0.55f, 2.4f))
                        }
                    )
                    .clip(if (isFullscreen) RoundedCornerShape(0.dp) else RoundedCornerShape(14.dp))
                    .background(Color.Black)
            ) {
                if (isAudio) {
                    // Audio Mode Stage: Real Album Artwork / Thumbnail with Animated Spinning Music Badge
                    Box(
                        modifier = Modifier.fillMaxSize(),
                        contentAlignment = Alignment.Center
                    ) {
                        // Circular Vinyl / Artwork Container
                        Box(
                            modifier = Modifier
                                .size(170.dp)
                                .clip(CircleShape)
                                .background(Color(0xFF141418))
                                .border(2.5.dp, BorderSubtle, CircleShape),
                            contentAlignment = Alignment.Center
                        ) {
                            if (thumbnail.isNotBlank()) {
                                AsyncImage(
                                    model = thumbnail,
                                    contentDescription = title,
                                    contentScale = ContentScale.Crop,
                                    modifier = Modifier
                                        .fillMaxSize()
                                        .clip(CircleShape)
                                )
                                // Subtle vinyl sheen overlay
                                Box(
                                    modifier = Modifier
                                        .fillMaxSize()
                                        .background(Color.Black.copy(alpha = 0.2f))
                                )
                            } else {
                                // Sleek vinyl groove gradient when no thumbnail is available
                                Box(
                                    modifier = Modifier
                                        .fillMaxSize()
                                        .background(
                                            Brush.radialGradient(
                                                colors = listOf(Color(0xFF282832), Color(0xFF16161B), Color(0xFF0D0D10))
                                            )
                                        )
                                )
                            }

                            // Spinning Music Icon Badge over the Thumbnail (rotates smoothly during playback!)
                            Box(
                                modifier = Modifier
                                    .size(52.dp)
                                    .rotate(if (isPlaying) rotation else 0f)
                                    .clip(CircleShape)
                                    .background(Color(0xFF16161B).copy(alpha = 0.94f))
                                    .border(2.dp, TextCrisp, CircleShape),
                                contentAlignment = Alignment.Center
                            ) {
                                Icon(
                                    imageVector = Icons.Default.MusicNote,
                                    contentDescription = "Music Playing",
                                    tint = TextCrisp,
                                    modifier = Modifier.size(26.dp)
                                )
                            }
                        }
                    }
                } else {
                    // Video Mode Stage: Native ExoPlayer view with safe lifecycle detachment & instant poster frame
                    Box(modifier = Modifier.fillMaxSize()) {
                        AndroidView(
                            factory = { ctx ->
                                PlayerView(ctx).apply {
                                    try {
                                        player = exoPlayer
                                        useController = false
                                        keepScreenOn = true
                                        resizeMode = if (isZoomToFill) AspectRatioFrameLayout.RESIZE_MODE_ZOOM else AspectRatioFrameLayout.RESIZE_MODE_FIT
                                        layoutParams = FrameLayout.LayoutParams(
                                            ViewGroup.LayoutParams.MATCH_PARENT,
                                            ViewGroup.LayoutParams.MATCH_PARENT
                                        )
                                    } catch (_: Exception) {}
                                }
                            },
                            update = { pv ->
                                try {
                                    pv.keepScreenOn = isPlaying
                                    if (pv.player != exoPlayer) {
                                        pv.player = exoPlayer
                                    }
                                    pv.resizeMode = if (isZoomToFill) AspectRatioFrameLayout.RESIZE_MODE_ZOOM else AspectRatioFrameLayout.RESIZE_MODE_FIT
                                } catch (_: Exception) {}
                            },
                            onReset = { pv ->
                                try {
                                    pv.player = null
                                } catch (_: Exception) {}
                            },
                            onRelease = { pv ->
                                try {
                                    pv.player = null
                                } catch (_: Exception) {}
                            },
                            modifier = Modifier.fillMaxSize()
                        )

                        // Instant Poster Frame: Shows thumbnail until the first frame renders, eliminating any initial black screen
                        if (!isFirstFrameRendered && thumbnail.isNotBlank()) {
                            coil.compose.AsyncImage(
                                model = thumbnail,
                                contentDescription = null,
                                modifier = Modifier.fillMaxSize(),
                                contentScale = if (isZoomToFill) androidx.compose.ui.layout.ContentScale.Crop else androidx.compose.ui.layout.ContentScale.Fit
                            )
                        }
                    }
                }

                // Double Tap Detection Surface (Left = -10s, Right = +10s, Center = toggle play/pause or fullscreen overlay)
                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .pointerInput(Unit) {
                            detectTapGestures(
                                onDoubleTap = { offset ->
                                    val width = size.width
                                    if (offset.x < width / 2f) {
                                        try {
                                            HapticUtil.lightClick(context)
                                            val current = if (isScrubbing) scrubPositionMs else exoPlayer.currentPosition
                                            val target = (current - 10000L).coerceAtLeast(0L)
                                            exoPlayer.seekTo(target)
                                            currentPositionMs = target
                                            lastSeekTimestamp = System.currentTimeMillis()
                                            showDoubleTapRewind = true
                                        } catch (_: Exception) {}
                                    } else {
                                        try {
                                            HapticUtil.lightClick(context)
                                            val current = if (isScrubbing) scrubPositionMs else exoPlayer.currentPosition
                                            val maxDur = if (durationMs > 0) durationMs else if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) exoPlayer.duration else Long.MAX_VALUE
                                            val target = (current + 10000L).coerceAtMost(maxDur)
                                            exoPlayer.seekTo(target)
                                            currentPositionMs = target
                                            lastSeekTimestamp = System.currentTimeMillis()
                                            showDoubleTapForward = true
                                        } catch (_: Exception) {}
                                    }
                                },
                                onTap = {
                                    if (isFullscreen) {
                                        showFullscreenControls = !showFullscreenControls
                                    } else {
                                        if (isPlaying) exoPlayer.pause() else {
                                            if (exoPlayer.playbackState == Player.STATE_ENDED) exoPlayer.seekTo(0L)
                                            exoPlayer.play()
                                        }
                                    }
                                }
                            )
                        }
                )

                // Double Tap -10s Ripple Feedback
                LaunchedEffect(showDoubleTapRewind) {
                    if (showDoubleTapRewind) {
                        delay(650)
                        showDoubleTapRewind = false
                    }
                }
                if (showDoubleTapRewind) {
                    Box(
                        modifier = Modifier
                            .fillMaxHeight()
                            .fillMaxWidth(0.5f)
                            .align(Alignment.CenterStart)
                            .background(Color.White.copy(alpha = 0.2f)),
                        contentAlignment = Alignment.Center
                    ) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            Icon(Icons.Default.Replay10, contentDescription = null, tint = Color.White, modifier = Modifier.size(44.dp))
                            Text("-10s", color = Color.White, fontWeight = FontWeight.Bold, fontSize = 13.sp)
                        }
                    }
                }

                // Double Tap +10s Ripple Feedback
                LaunchedEffect(showDoubleTapForward) {
                    if (showDoubleTapForward) {
                        delay(650)
                        showDoubleTapForward = false
                    }
                }
                if (showDoubleTapForward) {
                    Box(
                        modifier = Modifier
                            .fillMaxHeight()
                            .fillMaxWidth(0.5f)
                            .align(Alignment.CenterEnd)
                            .background(Color.White.copy(alpha = 0.2f)),
                        contentAlignment = Alignment.Center
                    ) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            Icon(Icons.Default.Forward10, contentDescription = null, tint = Color.White, modifier = Modifier.size(44.dp))
                            Text("+10s", color = Color.White, fontWeight = FontWeight.Bold, fontSize = 13.sp)
                        }
                    }
                }

                // Buffering Spinner + 4K Slow-Network Quick Recovery Pill
                var showSlow4kFallback by remember(mediaUri, currentQuality) { mutableStateOf(false) }
                val isUltraHd = currentQuality.lowercase() in listOf("8k", "4320p", "4k", "2160p", "2k", "1440p")
                LaunchedEffect(isBuffering, currentQuality, mediaUri) {
                    showSlow4kFallback = false
                    if (isBuffering && isUltraHd && !isAudio && onQualitySelected != null) {
                        delay(6000)
                        if (isBuffering) showSlow4kFallback = true
                    }
                }
                if (isBuffering && playerError == null) {
                    Box(
                        modifier = Modifier
                            .fillMaxSize()
                            .background(Color.Black.copy(alpha = 0.45f)),
                        contentAlignment = Alignment.Center
                    ) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            CircularProgressIndicator(color = TextCrisp, strokeWidth = 3.dp, modifier = Modifier.size(42.dp))
                            if (showSlow4kFallback) {
                                val fallbackQ = availableQualities.firstOrNull { it.equals("1080p", true) }
                                    ?: availableQualities.firstOrNull { it.equals("720p", true) }
                                if (fallbackQ != null) {
                                    Spacer(modifier = Modifier.height(12.dp))
                                    Surface(
                                        onClick = {
                                            HapticUtil.mediumClick(context)
                                            showSlow4kFallback = false
                                            onQualitySelected?.invoke(fallbackQ)
                                        },
                                        shape = RoundedCornerShape(20.dp),
                                        color = Color(0xE61E1E24),
                                        border = androidx.compose.foundation.BorderStroke(1.dp, Color(0x55FFFFFF))
                                    ) {
                                        Text(
                                            text = "Slow link? Switch to ${fallbackQ.uppercase()}",
                                            color = Color.White,
                                            fontSize = 12.sp,
                                            fontWeight = FontWeight.SemiBold,
                                            modifier = Modifier.padding(horizontal = 14.dp, vertical = 7.dp)
                                        )
                                    }
                                }
                            }
                        }
                    }
                }

                // Player Error State
                if (playerError != null) {
                    Box(
                        modifier = Modifier
                            .fillMaxSize()
                            .background(Color.Black.copy(alpha = 0.90f)),
                        contentAlignment = Alignment.Center
                    ) {
                        Column(
                            horizontalAlignment = Alignment.CenterHorizontally,
                            verticalArrangement = Arrangement.Center,
                            modifier = Modifier.padding(16.dp)
                        ) {
                            Icon(Icons.Default.ErrorOutline, contentDescription = null, tint = StatusError, modifier = Modifier.size(36.dp))
                            Spacer(modifier = Modifier.height(6.dp))
                            Text("Playback Interrupted", color = TextCrisp, fontWeight = FontWeight.Bold, fontSize = 14.sp)
                            Text(playerError ?: "Connecting to stream...", color = TextSecondary, fontSize = 11.5.sp, textAlign = TextAlign.Center, maxLines = 2)
                            Spacer(modifier = Modifier.height(10.dp))
                            Button(
                                onClick = {
                                    playerError = null
                                    autoRetryCount = 0
                                    isBuffering = true
                                    exoPlayer.prepare()
                                    exoPlayer.play()
                                },
                                shape = RoundedCornerShape(8.dp),
                                colors = ButtonDefaults.buttonColors(containerColor = TextCrisp, contentColor = CanvasDark),
                                contentPadding = PaddingValues(horizontal = 14.dp, vertical = 6.dp)
                            ) {
                                Text("Retry", fontWeight = FontWeight.Bold, fontSize = 12.sp)
                            }
                        }
                    }
                }

                // Fullscreen On-Screen Overlay Controls
                if (isFullscreen) {
                    androidx.compose.animation.AnimatedVisibility(
                        visible = showFullscreenControls,
                        enter = fadeIn(tween(180)),
                        exit = fadeOut(tween(180)),
                        modifier = Modifier.fillMaxSize()
                    ) {
                        Box(
                            modifier = Modifier
                                .fillMaxSize()
                                .background(
                                    Brush.verticalGradient(
                                        colors = listOf(
                                            Color.Black.copy(alpha = 0.75f),
                                            Color.Black.copy(alpha = 0.25f),
                                            Color.Black.copy(alpha = 0.85f)
                                        )
                                    )
                                )
                        ) {
                            // Top Bar inside Fullscreen with Back Navigation
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .align(Alignment.TopCenter)
                                    .padding(horizontal = 16.dp, vertical = 12.dp),
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                IconButton(
                                    onClick = { onFullscreenChange?.invoke(false) },
                                    modifier = Modifier.size(36.dp)
                                ) {
                                    Icon(
                                        Icons.AutoMirrored.Filled.ArrowBack,
                                        contentDescription = "Back / Exit Fullscreen",
                                        tint = Color.White,
                                        modifier = Modifier.size(24.dp)
                                    )
                                }
                                Spacer(modifier = Modifier.width(8.dp))
                                Text(
                                    text = title.ifBlank { "Now Playing" },
                                    color = Color.White,
                                    fontWeight = FontWeight.Bold,
                                    fontSize = 14.sp,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                    modifier = Modifier.weight(1f)
                                )
                                IconButton(onClick = { onFullscreenChange?.invoke(false) }, modifier = Modifier.size(36.dp)) {
                                    Icon(Icons.Default.FullscreenExit, contentDescription = "Exit Fullscreen", tint = Color.White, modifier = Modifier.size(24.dp))
                                }
                            }

                            // Center Playback Buttons in Fullscreen (Previous, -10s, Play/Pause, +10s, Next)
                            Row(
                                modifier = Modifier
                                    .align(Alignment.Center)
                                    .fillMaxWidth(0.72f),
                                horizontalArrangement = Arrangement.SpaceEvenly,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                // Previous Video Button
                                IconButton(
                                    onClick = {
                                        onPlayPrevious?.invoke()
                                    },
                                    enabled = onPlayPrevious != null,
                                    modifier = Modifier.size(44.dp)
                                ) {
                                    Icon(
                                        Icons.Default.SkipPrevious,
                                        contentDescription = "Previous Video",
                                        tint = if (onPlayPrevious != null) Color.White else Color.White.copy(alpha = 0.35f),
                                        modifier = Modifier.size(32.dp)
                                    )
                                }

                                IconButton(
                                    onClick = {
                                        try {
                                            val current = if (isScrubbing) scrubPositionMs else exoPlayer.currentPosition
                                            val target = (current - 10000L).coerceAtLeast(0L)
                                            exoPlayer.seekTo(target)
                                            currentPositionMs = target
                                            lastSeekTimestamp = System.currentTimeMillis()
                                        } catch (_: Exception) {}
                                    },
                                    modifier = Modifier.size(46.dp)
                                ) {
                                    Icon(Icons.Default.Replay10, contentDescription = "-10s", tint = Color.White, modifier = Modifier.size(32.dp))
                                }

                                Surface(
                                    shape = CircleShape,
                                    color = Color.Black.copy(alpha = 0.6f),
                                    border = androidx.compose.foundation.BorderStroke(1.5.dp, Color.White),
                                    modifier = Modifier
                                        .size(60.dp)
                                        .clickable {
                                            if (isPlaying) exoPlayer.pause() else exoPlayer.play()
                                            isPlaying = !isPlaying
                                        }
                                ) {
                                    Box(contentAlignment = Alignment.Center) {
                                        Icon(
                                            imageVector = if (isPlaying) Icons.Default.Pause else Icons.Default.PlayArrow,
                                            contentDescription = null,
                                            tint = Color.White,
                                            modifier = Modifier.size(34.dp)
                                        )
                                    }
                                }

                                IconButton(
                                    onClick = {
                                        try {
                                            val current = if (isScrubbing) scrubPositionMs else exoPlayer.currentPosition
                                            val maxDur = if (durationMs > 0) durationMs else if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) exoPlayer.duration else Long.MAX_VALUE
                                            val target = (current + 10000L).coerceAtMost(maxDur)
                                            exoPlayer.seekTo(target)
                                            currentPositionMs = target
                                            lastSeekTimestamp = System.currentTimeMillis()
                                        } catch (_: Exception) {}
                                    },
                                    modifier = Modifier.size(46.dp)
                                ) {
                                    Icon(Icons.Default.Forward10, contentDescription = "+10s", tint = Color.White, modifier = Modifier.size(32.dp))
                                }

                                // Next Video Button
                                IconButton(
                                    onClick = {
                                        onPlayNext?.invoke()
                                    },
                                    enabled = onPlayNext != null,
                                    modifier = Modifier.size(44.dp)
                                ) {
                                    Icon(
                                        Icons.Default.SkipNext,
                                        contentDescription = "Next Video",
                                        tint = if (onPlayNext != null) Color.White else Color.White.copy(alpha = 0.35f),
                                        modifier = Modifier.size(32.dp)
                                    )
                                }
                            }

                            // Bottom Scrubber in Fullscreen
                            Column(
                                modifier = Modifier
                                    .align(Alignment.BottomCenter)
                                    .fillMaxWidth()
                                    .padding(horizontal = 16.dp, vertical = 12.dp)
                            ) {
                                val totalDur = if (durationMs > 0) durationMs else if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) exoPlayer.duration else 1L
                                val pos = if (isScrubbing) scrubPositionMs else currentPositionMs
                                val progressFrac = (pos.toFloat() / totalDur.toFloat()).coerceIn(0f, 1f)
                                Slider(
                                    value = progressFrac,
                                    onValueChange = { frac ->
                                        isScrubbing = true
                                        scrubPositionMs = (frac * totalDur).toLong()
                                    },
                                    onValueChangeFinished = {
                                        try {
                                            exoPlayer.seekTo(scrubPositionMs)
                                            currentPositionMs = scrubPositionMs
                                            lastSeekTimestamp = System.currentTimeMillis()
                                        } catch (_: Exception) {}
                                        isScrubbing = false
                                    },
                                    modifier = Modifier.fillMaxWidth().height(20.dp),
                                    colors = SliderDefaults.colors(thumbColor = Color.White, activeTrackColor = Color.White, inactiveTrackColor = Color.White.copy(alpha = 0.35f))
                                )
                                val curStr = formatMsToTime(if (isScrubbing) scrubPositionMs else currentPositionMs)
                                val durStr = if (duration.isNotBlank()) duration else formatMsToTime(durationMs)
                                Text(text = "$curStr / $durStr", color = Color.White, fontWeight = FontWeight.Bold, fontSize = 12.sp)
                            }
                        }
                    }
                }
            }

            // ═════════════════════════════════════════════════════════════════
            // DEDICATED EXTERNAL SCRUBBER & CONTROLS (ALWAYS VISIBLE & EASY TO REACH)
            // ═════════════════════════════════════════════════════════════════
            if (!isFullscreen) {
                Spacer(modifier = Modifier.height(10.dp))

                // Progress Slider with YouTube-style buffered track ahead of playhead
                val totalDur = if (durationMs > 0) durationMs else if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) exoPlayer.duration else 1L
                val pos = if (isScrubbing) scrubPositionMs else currentPositionMs
                val progressFrac = (pos.toFloat() / totalDur.toFloat()).coerceIn(0f, 1f)
                val bufferedFrac = (bufferedPositionMs.toFloat() / totalDur.toFloat()).coerceIn(progressFrac, 1f)

                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(26.dp),
                    contentAlignment = Alignment.CenterStart
                ) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 7.dp)
                            .height(4.dp)
                            .clip(RoundedCornerShape(2.dp))
                            .background(CardBorderDark)
                    ) {
                        Box(
                            modifier = Modifier
                                .fillMaxHeight()
                                .fillMaxWidth(bufferedFrac)
                                .background(Color.White.copy(alpha = 0.28f))
                        )
                    }

                    Slider(
                        value = progressFrac,
                        onValueChange = { frac ->
                            isScrubbing = true
                            scrubPositionMs = (frac * totalDur).toLong()
                        },
                        onValueChangeFinished = {
                            try {
                                exoPlayer.seekTo(scrubPositionMs)
                                currentPositionMs = scrubPositionMs
                                lastSeekTimestamp = System.currentTimeMillis()
                            } catch (_: Exception) {}
                            isScrubbing = false
                        },
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(26.dp),
                        thumb = {
                            SliderDefaults.Thumb(
                                interactionSource = remember { MutableInteractionSource() },
                                colors = SliderDefaults.colors(
                                    thumbColor = Color.White
                                ),
                                thumbSize = androidx.compose.ui.unit.DpSize(14.dp, 14.dp)
                            )
                        },
                        colors = SliderDefaults.colors(
                            thumbColor = Color.White,
                            activeTrackColor = Color.White,
                            inactiveTrackColor = Color.Transparent
                        )
                    )
                }

                // Timestamps & Fullscreen Toggle Row
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    val curStr = formatMsToTime(if (isScrubbing) scrubPositionMs else currentPositionMs)
                    val durStr = if (duration.isNotBlank()) duration else formatMsToTime(durationMs)
                    Text(
                        text = "$curStr / $durStr",
                        color = TextCrisp,
                        fontWeight = FontWeight.Bold,
                        fontSize = 12.sp
                    )

                    if (!isAudio) {
                        IconButton(
                            onClick = {
                                onFullscreenChange?.invoke(!isFullscreen)
                            },
                            modifier = Modifier.size(28.dp)
                        ) {
                            Icon(Icons.Default.Fullscreen, contentDescription = "Fullscreen", tint = TextCrisp, modifier = Modifier.size(22.dp))
                        }
                    }
                }

                // Dedicated Playback Control Row (Previous, -10s, Play/Pause, +10s, Next)
                Spacer(modifier = Modifier.height(6.dp))
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.Center,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    // Previous Video Button
                    IconButton(
                        onClick = {
                            onPlayPrevious?.invoke()
                        },
                        enabled = onPlayPrevious != null,
                        modifier = Modifier.size(42.dp)
                    ) {
                        Icon(
                            Icons.Default.SkipPrevious,
                            contentDescription = "Previous Video",
                            tint = if (onPlayPrevious != null) TextCrisp else TextQuaternary,
                            modifier = Modifier.size(26.dp)
                        )
                    }

                    Spacer(modifier = Modifier.width(10.dp))

                    IconButton(
                        onClick = {
                            try {
                                val current = if (isScrubbing) scrubPositionMs else exoPlayer.currentPosition
                                val target = (current - 10000L).coerceAtLeast(0L)
                                exoPlayer.seekTo(target)
                                currentPositionMs = target
                                lastSeekTimestamp = System.currentTimeMillis()
                            } catch (_: Exception) {}
                        },
                        modifier = Modifier.size(44.dp)
                    ) {
                        Icon(Icons.Default.Replay10, contentDescription = "Rewind 10s", tint = TextCrisp, modifier = Modifier.size(28.dp))
                    }

                    Spacer(modifier = Modifier.width(14.dp))

                    Surface(
                        shape = CircleShape,
                        color = TextCrisp,
                        shadowElevation = 6.dp,
                        modifier = Modifier
                            .size(54.dp)
                            .clickable {
                                try {
                                    if (isPlaying) {
                                        exoPlayer.pause()
                                    } else {
                                        if (exoPlayer.playbackState == Player.STATE_ENDED) exoPlayer.seekTo(0L)
                                        exoPlayer.play()
                                    }
                                } catch (_: Exception) {}
                            }
                    ) {
                        Box(contentAlignment = Alignment.Center) {
                            Icon(
                                imageVector = if (isPlaying) Icons.Default.Pause else Icons.Default.PlayArrow,
                                contentDescription = if (isPlaying) "Pause" else "Play",
                                tint = CanvasDark,
                                modifier = Modifier.size(32.dp)
                            )
                        }
                    }

                    Spacer(modifier = Modifier.width(14.dp))

                    IconButton(
                        onClick = {
                            try {
                                val current = if (isScrubbing) scrubPositionMs else exoPlayer.currentPosition
                                val maxDur = if (durationMs > 0) durationMs else if (exoPlayer.duration > 0 && exoPlayer.duration != androidx.media3.common.C.TIME_UNSET) exoPlayer.duration else Long.MAX_VALUE
                                val target = (current + 10000L).coerceAtMost(maxDur)
                                exoPlayer.seekTo(target)
                                currentPositionMs = target
                                lastSeekTimestamp = System.currentTimeMillis()
                            } catch (_: Exception) {}
                        },
                        modifier = Modifier.size(44.dp)
                    ) {
                        Icon(Icons.Default.Forward10, contentDescription = "Forward 10s", tint = TextCrisp, modifier = Modifier.size(28.dp))
                    }

                    Spacer(modifier = Modifier.width(10.dp))

                    // Next Video Button
                    IconButton(
                        onClick = {
                            onPlayNext?.invoke()
                        },
                        enabled = onPlayNext != null,
                        modifier = Modifier.size(42.dp)
                    ) {
                        Icon(
                            Icons.Default.SkipNext,
                            contentDescription = "Next Video",
                            tint = if (onPlayNext != null) TextCrisp else TextQuaternary,
                            modifier = Modifier.size(26.dp)
                        )
                    }
                }

                // Quick Controls Row: Speed, Quality, Audio Track (Filtered strictly by availability)
                val showQualitySelector = !isAudio && availableQualities.size > 1 && onQualitySelected != null
                val showAudioSelector = availableAudioTracks.size > 1 && onAudioTrackSelected != null
                val activeSelectorsCount = 1 + (if (showQualitySelector) 1 else 0) + (if (showAudioSelector) 1 else 0)

                Spacer(modifier = Modifier.height(12.dp))
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(bottom = 6.dp),
                    horizontalArrangement = if (activeSelectorsCount == 1) Arrangement.Center else Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    // 1. Speed Selector Button (Always available)
                    Box(
                        modifier = (if (activeSelectorsCount == 1) Modifier.width(136.dp) else Modifier.weight(1f))
                            .height(42.dp)
                            .clip(RoundedCornerShape(10.dp))
                            .background(SurfaceElevated)
                            .border(1.dp, CardBorderDark, RoundedCornerShape(10.dp))
                            .clickable {
                                HapticUtil.lightClick(context)
                                showSpeedSheet = true
                            },
                        contentAlignment = Alignment.Center
                    ) {
                        Row(
                            horizontalArrangement = Arrangement.Center,
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier.fillMaxSize().padding(horizontal = 4.dp)
                        ) {
                            Icon(Icons.Default.Speed, contentDescription = "Speed", tint = TextCrisp, modifier = Modifier.size(15.dp))
                            Spacer(modifier = Modifier.width(4.dp))
                            Text(
                                text = "${currentSpeed}x",
                                fontSize = 11.5.sp,
                                fontWeight = FontWeight.Bold,
                                color = TextCrisp
                            )
                        }
                    }

                    // 2. Video Quality Button (Only when source provides multiple qualities!)
                    if (showQualitySelector) {
                        val activeQualLabel = when {
                            currentQuality.contains("4k", ignoreCase = true) || currentQuality.contains("2160") -> "4K"
                            currentQuality.contains("1440") -> "2K"
                            currentQuality.contains("1080") -> "1080p"
                            currentQuality.contains("720") -> "720p"
                            currentQuality.contains("480") -> "480p"
                            currentQuality.contains("360") -> "360p"
                            else -> if (currentQuality.isNotBlank()) currentQuality else "Auto"
                        }
                        Box(
                            modifier = Modifier
                                .weight(1f)
                                .height(42.dp)
                                .clip(RoundedCornerShape(10.dp))
                                .background(SurfaceElevated)
                                .border(1.dp, CardBorderDark, RoundedCornerShape(10.dp))
                                .clickable {
                                    HapticUtil.lightClick(context)
                                    showQualitySheet = true
                                },
                            contentAlignment = Alignment.Center
                        ) {
                            Row(
                                horizontalArrangement = Arrangement.Center,
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.fillMaxSize().padding(horizontal = 4.dp)
                            ) {
                                Icon(Icons.Default.Settings, contentDescription = "Quality", tint = TextCrisp, modifier = Modifier.size(15.dp))
                                Spacer(modifier = Modifier.width(4.dp))
                                Text(
                                    text = activeQualLabel,
                                    fontSize = 11.5.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = TextCrisp,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                            }
                        }
                    }

                    // 3. Audio Track Button (Only when media has multiple audio tracks!)
                    if (showAudioSelector) {
                        val activeAudioLabel = if (currentAudioTrack.isNotBlank()) {
                            when {
                                currentAudioTrack.contains("Hindi", ignoreCase = true) -> "Hindi"
                                currentAudioTrack.contains("English", ignoreCase = true) -> "English"
                                currentAudioTrack.contains("Original", ignoreCase = true) -> "Original"
                                else -> currentAudioTrack.take(8)
                            }
                        } else "Audio"
                        Box(
                            modifier = Modifier
                                .weight(1f)
                                .height(42.dp)
                                .clip(RoundedCornerShape(10.dp))
                                .background(SurfaceElevated)
                                .border(1.dp, CardBorderDark, RoundedCornerShape(10.dp))
                                .clickable {
                                    HapticUtil.lightClick(context)
                                    showAudioTrackSheet = true
                                },
                            contentAlignment = Alignment.Center
                        ) {
                            Row(
                                horizontalArrangement = Arrangement.Center,
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.fillMaxSize().padding(horizontal = 4.dp)
                            ) {
                                Icon(Icons.Default.Audiotrack, contentDescription = "Audio", tint = TextCrisp, modifier = Modifier.size(15.dp))
                                Spacer(modifier = Modifier.width(4.dp))
                                Text(
                                    text = activeAudioLabel,
                                    fontSize = 11.5.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = TextCrisp,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                            }
                        }
                    }
                }
            }
        }
    }

    // ═════════════════════════════════════════════════════════════════════════
    // AUDIO TRACK SELECTOR MODAL DIALOG (Hindi, English, Original, etc.)
    // ═════════════════════════════════════════════════════════════════════════
    if (showAudioTrackSheet) {
        val tracks = if (availableAudioTracks.isNotEmpty()) availableAudioTracks else listOf("Original Audio", "Hindi (हिन्दी)", "English")
        AlertDialog(
            onDismissRequest = { showAudioTrackSheet = false },
            containerColor = SurfaceDark,
            title = {
                Text("Select Audio Track (भाषा)", color = TextCrisp, fontWeight = FontWeight.Bold, fontSize = 16.sp)
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    tracks.forEach { track ->
                        val isSelected = currentAudioTrack.equals(track, ignoreCase = true) ||
                            (currentAudioTrack.isBlank() && track.contains("Original", ignoreCase = true))
                        Surface(
                            onClick = {
                                onAudioTrackSelected?.invoke(track)
                                showAudioTrackSheet = false
                            },
                            shape = RoundedCornerShape(10.dp),
                            color = if (isSelected) SurfaceHighlight else SurfaceElevated,
                            border = androidx.compose.foundation.BorderStroke(1.dp, if (isSelected) TextCrisp else BorderHairline),
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Row(
                                modifier = Modifier.padding(horizontal = 14.dp, vertical = 12.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(track, color = if (isSelected) TextCrisp else TextSecondary, fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Normal)
                                if (isSelected) {
                                    Icon(Icons.Default.Check, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                }
                            }
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showAudioTrackSheet = false }) {
                    Text("Close", color = TextCrisp)
                }
            }
        )
    }

    // ═════════════════════════════════════════════════════════════════════════
    // QUALITY SELECTOR MODAL DIALOG
    // ═════════════════════════════════════════════════════════════════════════
    if (showQualitySheet && onQualitySelected != null) {
        val defaultQualities = if (availableQualities.isNotEmpty()) availableQualities else listOf("best", "1080p", "720p", "480p", "360p")
        AlertDialog(
            onDismissRequest = { showQualitySheet = false },
            containerColor = SurfaceDark,
            title = {
                Text("Video Quality", color = TextCrisp, fontWeight = FontWeight.Bold, fontSize = 16.sp)
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    defaultQualities.forEach { q ->
                        val isSelected = currentQuality.equals(q, ignoreCase = true) ||
                            (currentQuality.isBlank() && q.contains("1080", ignoreCase = true))
                        val label = when {
                            q.contains("4k") || q.contains("2160") -> "4K Ultra HD"
                            q.contains("1440") -> "2K Quad HD"
                            q.contains("1080") -> "1080p Full HD"
                            q.contains("720") -> "720p HD"
                            q.contains("480") -> "480p Standard"
                            q.contains("360") -> "360p Data Saver"
                            else -> q.uppercase()
                        }
                        Surface(
                            onClick = {
                                onQualitySelected(q)
                                showQualitySheet = false
                            },
                            shape = RoundedCornerShape(10.dp),
                            color = if (isSelected) SurfaceHighlight else SurfaceElevated,
                            border = androidx.compose.foundation.BorderStroke(1.dp, if (isSelected) TextCrisp else BorderHairline),
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Row(
                                modifier = Modifier.padding(horizontal = 14.dp, vertical = 12.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(label, color = if (isSelected) TextCrisp else TextSecondary, fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Normal)
                                if (isSelected) {
                                    Icon(Icons.Default.Check, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                }
                            }
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showQualitySheet = false }) {
                    Text("Close", color = TextCrisp)
                }
            }
        )
    }

    // ═════════════════════════════════════════════════════════════════════════
    // SPEED SELECTOR MODAL DIALOG
    // ═════════════════════════════════════════════════════════════════════════
    if (showSpeedSheet) {
        val speeds = listOf(0.5f, 0.75f, 1.0f, 1.25f, 1.5f, 2.0f)
        AlertDialog(
            onDismissRequest = { showSpeedSheet = false },
            containerColor = SurfaceDark,
            title = {
                Text("Playback Speed", color = TextCrisp, fontWeight = FontWeight.Bold, fontSize = 16.sp)
            },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    speeds.forEach { sp ->
                        val isSelected = currentSpeed == sp
                        Surface(
                            onClick = {
                                currentSpeed = sp
                                exoPlayer.playbackParameters = PlaybackParameters(sp)
                                showSpeedSheet = false
                            },
                            shape = RoundedCornerShape(10.dp),
                            color = if (isSelected) SurfaceHighlight else SurfaceElevated,
                            border = androidx.compose.foundation.BorderStroke(1.dp, if (isSelected) TextCrisp else BorderHairline),
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Row(
                                modifier = Modifier.padding(horizontal = 14.dp, vertical = 12.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(if (sp == 1.0f) "Normal (1.0x)" else "${sp}x", color = if (isSelected) TextCrisp else TextSecondary, fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Normal)
                                if (isSelected) {
                                    Icon(Icons.Default.Check, contentDescription = null, tint = TextCrisp, modifier = Modifier.size(18.dp))
                                }
                            }
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showSpeedSheet = false }) {
                    Text("Close", color = TextCrisp)
                }
            }
        )
    }
}

// ═════════════════════════════════════════════════════════════════════════════
// YOUTUBE-STYLE DOCKED BOTTOM FLOATING MINIPLAYER
// (Plays continuously when player is minimized, letting user browse other tabs!)
// ═════════════════════════════════════════════════════════════════════════════
@Composable
fun YouTubeFloatingMiniplayer(
    title: String,
    author: String = "",
    thumbnail: String = "",
    isAudio: Boolean,
    isPlaying: Boolean = true,
    onTogglePlay: () -> Unit = {},
    onExpand: () -> Unit,
    onClose: () -> Unit,
    modifier: Modifier = Modifier
) {
    val context = androidx.compose.ui.platform.LocalContext.current
    Surface(
        shape = RoundedCornerShape(16.dp),
        color = SurfaceElevated,
        border = androidx.compose.foundation.BorderStroke(1.dp, BorderSubtle),
        shadowElevation = 18.dp,
        modifier = modifier
            .fillMaxWidth()
            .padding(horizontal = 14.dp, vertical = 10.dp)
            .clickable { onExpand() }
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            // Miniature 16:9 Thumbnail
            Box(
                modifier = Modifier
                    .width(54.dp)
                    .height(34.dp)
                    .clip(RoundedCornerShape(6.dp))
                    .background(Color.Black),
                contentAlignment = Alignment.Center
            ) {
                if (thumbnail.isNotBlank()) {
                    coil.compose.AsyncImage(
                        model = thumbnail,
                        contentDescription = null,
                        modifier = Modifier.fillMaxSize(),
                        contentScale = androidx.compose.ui.layout.ContentScale.Crop
                    )
                } else {
                    Icon(
                        imageVector = if (isAudio) Icons.Default.MusicNote else Icons.Default.PlayArrow,
                        contentDescription = null,
                        tint = TextCrisp,
                        modifier = Modifier.size(18.dp)
                    )
                }
            }

            Spacer(modifier = Modifier.width(10.dp))

            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = title.ifBlank { "Now Playing" },
                    style = Typography.titleSmall,
                    color = TextCrisp,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
                Text(
                    text = if (author.isNotBlank()) author else (if (isAudio) "Playing Audio" else "Playing Video"),
                    style = Typography.bodySmall,
                    color = TextSecondary,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }

            IconButton(onClick = onTogglePlay, modifier = Modifier.size(32.dp)) {
                Icon(
                    imageVector = if (isPlaying) Icons.Default.Pause else Icons.Default.PlayArrow,
                    contentDescription = if (isPlaying) "Pause" else "Play",
                    tint = TextCrisp
                )
            }

            IconButton(onClick = onExpand, modifier = Modifier.size(32.dp)) {
                Icon(Icons.Default.Fullscreen, contentDescription = "Expand", tint = TextCrisp)
            }

            IconButton(
                onClick = {
                    try {
                        HapticUtil.lightClick(context)
                        onClose()
                    } catch (_: Throwable) {}
                },
                modifier = Modifier.size(32.dp)
            ) {
                Icon(Icons.Default.Close, contentDescription = "Close", tint = TextTertiary)
            }
        }
    }
}

private fun formatMsToTime(ms: Long): String {
    if (ms <= 0L) return "00:00"
    val sec = ms / 1000L
    val h = sec / 3600L
    val m = (sec % 3600L) / 60L
    val s = sec % 60L
    return if (h > 0) {
        String.format(java.util.Locale.US, "%d:%02d:%02d", h, m, s)
    } else {
        String.format(java.util.Locale.US, "%02d:%02d", m, s)
    }
}
