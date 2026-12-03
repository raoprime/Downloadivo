"""
FastDownloader Studio Multi-Engine Backend
Engine 1: Instagram Specialist (yt-dlp + curl_cffi + Instaloader fallback)
Engine 2: Spotify Cloud Engine (Spotify metadata -> YouTube Music 320kbps MP3 + Cover Art)
Engine 3: Direct Stream Engine (SSRF-safe HTTP range streaming)
Engine 4: yt-dlp Core Engine (YouTube Videos, Shorts, Playlists, X/Twitter, TikTok, Reddit, FB)
Engine 5: YouTube Community Post & Channel Art Engine
"""

import asyncio
import base64
import concurrent.futures
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import certifi
import instaloader
import uvicorn
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

# Ensure TLS verification always uses an up-to-date CA bundle (fixes Windows SSL store gaps)
try:
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
except Exception:
    pass

# ──────────────────────────────────────────────────────────────
# Storage & Directories
# ──────────────────────────────────────────────────────────────
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", Path.home() / "Downloads" / "Downloadivo"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
ASSETS_DIR = Path(__file__).parent / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

_DENO_PATH = shutil.which("deno") or shutil.which("deno.exe") or ""
_NODE_PATH = shutil.which("node") or shutil.which("node.exe") or ""
_FFMPEG_PATH = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe") or ""
_ARIA2C_PATH = (
    shutil.which("aria2c")
    or shutil.which("aria2c.exe")
    or (str((Path(__file__).parent / "bin" / "aria2c.exe").resolve()) if (Path(__file__).parent / "bin" / "aria2c.exe").exists() else "")
    or (str(Path.home() / "AppData/Local/Microsoft/WinGet/Links/aria2c.exe") if (Path.home() / "AppData/Local/Microsoft/WinGet/Links/aria2c.exe").exists() else "")
)

# Runtime environment flags (avoid falsely treating Linux/macOS desktops as ephemeral cloud)
IS_CLOUD_ENV = bool(
    os.environ.get("RENDER")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or os.environ.get("SPACE_ID")
    or os.environ.get("FLY_APP_NAME")
    or os.environ.get("DYNO")
    or os.environ.get("CLOUD_ENV", "0") == "1"
)
IS_EPHEMERAL = os.environ.get("EPHEMERAL_STORAGE", "0") == "1" or IS_CLOUD_ENV
FILE_RETENTION_SECONDS = int(os.environ.get("FILE_RETENTION_SECONDS", 1800))


def _get_js_runtimes() -> dict:
    runtimes = {}
    if _DENO_PATH:
        runtimes["deno"] = {"path": _DENO_PATH}
    if _NODE_PATH:
        runtimes["node"] = {"path": _NODE_PATH}
    return runtimes


# ──────────────────────────────────────────────────────────────
# Anti-Block, Proxy, Cookies & User-Agent Rotation Pool
# ──────────────────────────────────────────────────────────────
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; SM-S928B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.135 Mobile Safari/537.36",
]
_ua_counter = 0
_ua_lock = threading.Lock()
_cookie_lock = threading.Lock()
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_RUNTIME_COOKIE_FILE = Path(__file__).parent / ".runtime_cookies.txt"


def _get_random_user_agent() -> str:
    global _ua_counter
    with _ua_lock:
        _ua_counter = (_ua_counter + 1) % len(USER_AGENTS)
        return USER_AGENTS[_ua_counter]


def _write_runtime_cookies_if_changed(content: str) -> Optional[str]:
    with _cookie_lock:
        try:
            existing = _RUNTIME_COOKIE_FILE.read_text(encoding="utf-8", errors="ignore") if _RUNTIME_COOKIE_FILE.is_file() else None
            if existing != content:
                tmp = _RUNTIME_COOKIE_FILE.with_suffix(".tmp")
                tmp.write_text(content, encoding="utf-8")
                tmp.replace(_RUNTIME_COOKIE_FILE)
            return str(_RUNTIME_COOKIE_FILE.resolve())
        except Exception:
            return None


def _get_cookie_file() -> Optional[str]:
    """Auto-detects cookies.txt or materializes base64/text cookies from environment safely."""
    env_b64 = (
        os.environ.get("COOKIES_B64")
        or os.environ.get("YOUTUBE_COOKIES_B64")
        or os.environ.get("INSTAGRAM_COOKIES_B64")
    )
    if env_b64:
        try:
            decoded = base64.b64decode(env_b64.strip()).decode("utf-8", errors="ignore")
            if decoded.strip():
                res = _write_runtime_cookies_if_changed(decoded)
                if res:
                    return res
        except Exception:
            pass

    env_text = os.environ.get("COOKIES_TEXT")
    if env_text and env_text.strip():
        res = _write_runtime_cookies_if_changed(env_text)
        if res:
            return res

    env_cookie = os.environ.get("COOKIES_PATH") or os.environ.get("COOKIES_FILE") or os.environ.get("YOUTUBE_COOKIES")
    if env_cookie and Path(env_cookie).is_file() and Path(env_cookie).stat().st_size > 0:
        return str(Path(env_cookie).resolve())

    candidates = [
        Path(__file__).parent / "cookies.txt",
        Path(__file__).parent / "youtube_cookies.txt",
        _RUNTIME_COOKIE_FILE,
        Path.home() / "cookies.txt",
    ]
    for c in candidates:
        if c.is_file() and c.stat().st_size > 0:
            return str(c.resolve())
    return None


def _get_proxy_url() -> Optional[str]:
    """Retrieves residential or datacenter proxy URL if configured via environment."""
    return (
        os.environ.get("PROXY_URL")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("ALL_PROXY")
    )


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text or "")


def _clean_error_message(err_raw: str, url: str = "") -> str:
    """Transforms raw stack traces & ANSI logs into clear, actionable messages."""
    err_str = _strip_ansi(str(err_raw))
    err_lower = err_str.lower()

    if "sign in to confirm you’re not a bot" in err_lower or "sign in to confirm you're not a bot" in err_lower:
        return "YouTube bot verification triggered on this server IP. Supply cookies or retry via residential tunnel."
    if "empty media response" in err_lower or ("instagram" in err_lower and ("login" in err_lower or "401" in err_lower or "not granting access" in err_lower)):
        return "Instagram requires session cookies for this post/reel (login wall or rate limit)."
    if "private video" in err_lower or "this video is private" in err_lower:
        return "This video is private, members-only, or requires creator authentication."
    if "video unavailable" in err_lower or "has been removed" in err_lower:
        return "This video is unavailable or has been removed by the uploader."
    if "age" in err_lower and ("restricted" in err_lower or "confirm your age" in err_lower):
        return "This video is age-restricted and requires account authentication (cookies.txt)."
    if "not available in your country" in err_lower or "geo-restricted" in err_lower or "not available from your location" in err_lower or "blocked in your country" in err_lower:
        return "This media is geo-restricted in the active server region."
    if "rate limit" in err_lower or "429" in err_lower or "too many requests" in err_lower:
        return "Platform rate limit reached (HTTP 429). Please wait a few moments or switch endpoint."
    if "unsupported url" in err_lower:
        return "The provided URL is not supported or not recognized as valid media."

    clean = re.sub(r"ERROR:\s*(\[[^\]]+\]\s*)?", "", err_str).strip()
    if "; please report this issue" in clean:
        clean = clean.split("; please report this issue")[0].strip()
    clean = clean.split("\n")[0].strip()
    return clean[:250] if clean else "Unable to process media stream. Please verify the URL."


def _cleanup_temp_files(stem_prefix: str):
    """Automatically removes intermediate unmerged stream fragments or part files."""
    try:
        clean_stem = re.sub(r"[^\w\s-]", "", (stem_prefix or "")[:20]).strip().lower()
        for item in DOWNLOAD_DIR.iterdir():
            if item.is_file():
                name_lower = item.name.lower()
                is_temp_ext = (
                    re.search(r"\.f\d+\.(mp4|m4a|webm|mkv)$", name_lower)
                    or re.search(r"\.temp\.(mp4|webm|mkv)$", name_lower)
                    or name_lower.endswith(".part")
                    or name_lower.endswith(".ytdl")
                    or name_lower.endswith(".aria2")
                    or ".part." in name_lower
                )
                if is_temp_ext and (not clean_stem or clean_stem in name_lower):
                    try:
                        item.unlink(missing_ok=True)
                    except Exception:
                        pass
    except Exception:
        pass


def _is_safe_file_path(target: Path, base_dir: Path = DOWNLOAD_DIR) -> bool:
    """Security check: guarantees path is strictly inside base directory."""
    try:
        resolved_base = base_dir.resolve()
        resolved_target = target.resolve()
        return resolved_base in resolved_target.parents
    except Exception:
        return False


def _is_ip_restricted(ip_obj) -> bool:
    if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast or ip_obj.is_unspecified:
        return True
    v4_mapped = getattr(ip_obj, "ipv4_mapped", None)
    if v4_mapped and _is_ip_restricted(v4_mapped):
        return True
    return False


def _is_ssrf_safe_url(raw_url: str, is_remote: bool = True) -> bool:
    """Prevents Server-Side Request Forgery (IPv4 & IPv6, fail-closed on local/metadata)."""
    try:
        parsed = urllib.parse.urlparse((raw_url or "").strip())
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = parsed.hostname
        if not host:
            return False
        host_lower = host.lower().rstrip(".")
        if host_lower in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "metadata.google.internal", "169.254.169.254"):
            return False

        # Validate literal IPs immediately
        try:
            ip = ipaddress.ip_address(host_lower)
            if _is_ip_restricted(ip):
                return False
            return True
        except ValueError:
            pass

        # Resolve both IPv4 & IPv6 DNS records (fail-closed when remote)
        try:
            infos = socket.getaddrinfo(host_lower, None, type=socket.SOCK_STREAM)
            if not infos and is_remote:
                return False
            for _, _, _, _, sockaddr in infos:
                ip_str = sockaddr[0].split("%")[0]
                ip = ipaddress.ip_address(ip_str)
                if _is_ip_restricted(ip):
                    return False
        except Exception:
            if is_remote:
                return False
        return True
    except Exception:
        return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, is_remote: bool = True):
        self.is_remote = is_remote

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_ssrf_safe_url(abs_url, self.is_remote):
            raise urllib.error.URLError("Blocked unsafe redirect target")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _safe_urlopen(req_or_url, timeout: int = 15, is_remote: bool = True):
    if isinstance(req_or_url, str):
        target = req_or_url
    else:
        target = req_or_url.full_url
    if not _is_ssrf_safe_url(target, is_remote):
        raise ValueError("Blocked unsafe URL")
    opener = urllib.request.build_opener(_SafeRedirectHandler(is_remote=is_remote))
    return opener.open(req_or_url, timeout=timeout)


def _update_ytdlp() -> Tuple[bool, str]:
    """Execute yt-dlp update and return (success, message)."""
    if IS_CLOUD_ENV:
        return False, "Runtime pip self-update is disabled in immutable cloud containers."
    try:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp", "yt-dlp-ejs"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        out = ((res.stdout or "") + " " + (res.stderr or "")).strip()
        return (res.returncode == 0), out
    except Exception as e:
        return False, str(e)


def _start_ytdlp_auto_updater():
    """Background daemon thread keeping yt-dlp updated on local desktop installs."""
    if IS_CLOUD_ENV:
        return

    def worker():
        time.sleep(20)
        while True:
            try:
                ok, msg = _update_ytdlp()
                if ok and "Successfully installed" in msg:
                    print(f"[YTDLP-UPDATER] Updated yt-dlp: {msg[:180]}")
            except Exception:
                pass
            time.sleep(12 * 3600)

    t = threading.Thread(target=worker, daemon=True, name="YtDlpAutoUpdater")
    t.start()


_start_ytdlp_auto_updater()


# ──────────────────────────────────────────────────────────────
# Windows System Wake-Lock & Power Guard (24/7 Resilience)
# ──────────────────────────────────────────────────────────────
def _enable_system_wakelock():
    """Prevents Windows from suspending CPU/network while service is active."""
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
            print("[INFO] Windows system wake-lock active (24/7 background mode)")
    except Exception as e:
        print(f"[WARN] Wake-lock could not be set: {e}")


_enable_system_wakelock()

# ──────────────────────────────────────────────────────────────
# In-Memory Rate Limiter (Non-Spoofable Client IP)
# ──────────────────────────────────────────────────────────────
_request_counts: Dict[str, List[float]] = {}
_rate_limit_lock = threading.Lock()


def _is_lan_or_local_ip(ip_str: str) -> bool:
    if ip_str in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(ip_str)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def _is_remote_request(request: Optional[Request]) -> bool:
    """Strictly determine whether a request came from a non-local caller without trusting spoofed headers."""
    if IS_CLOUD_ENV:
        return True
    if not request:
        return False
    host_hdr = (request.headers.get("host") or "").lower()
    if any(k in host_hdr for k in ("trycloudflare.com", "onrender.com", "vercel.app", "hf.space")):
        return True
    if request.headers.get("cf-ray") or request.headers.get("cf-connecting-ip"):
        return True
    peer_ip = request.client.host if request.client else "127.0.0.1"
    if peer_ip in ("127.0.0.1", "::1", "localhost") and (request.headers.get("x-forwarded-for") or request.headers.get("x-forwarded-proto") == "https"):
        return True
    return not _is_lan_or_local_ip(peer_ip)


def _get_real_client_ip(request: Optional[Request]) -> str:
    """Extract client IP while preventing loopback/spoofed-header rate-limit bypass."""
    if not request:
        return "127.0.0.1"
    peer_ip = request.client.host if request.client else "127.0.0.1"
    is_remote = _is_remote_request(request)
    if not is_remote:
        return peer_ip
    # Only trust CF-Connecting-IP when Cloudflare edge headers (cf-ray) are actually present
    if request.headers.get("cf-ray"):
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip and not _is_lan_or_local_ip(cf_ip):
            return cf_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff and peer_ip in ("127.0.0.1", "::1", "localhost"):
        parts = [p.strip() for p in xff.split(",") if p.strip() and not _is_lan_or_local_ip(p.strip())]
        if parts:
            return parts[-1]
    return f"remote:{peer_ip}"


def _check_rate_limit(client_ip: str, max_requests: int = 80, window_seconds: int = 60, is_local_exempt: bool = True) -> bool:
    """Sliding-window rate limiter per client IP address with bounded map growth."""
    if is_local_exempt and client_ip in ("127.0.0.1", "localhost", "::1"):
        return True
    now = time.time()
    with _rate_limit_lock:
        timestamps = _request_counts.get(client_ip, [])
        valid_ts = [t for t in timestamps if now - t < window_seconds]
        if len(valid_ts) >= max_requests:
            _request_counts[client_ip] = valid_ts
            return False
        valid_ts.append(now)
        _request_counts[client_ip] = valid_ts
        if len(_request_counts) > 1000:
            for ip in list(_request_counts.keys())[:200]:
                valid = [t for t in _request_counts[ip] if now - t < window_seconds]
                if valid:
                    _request_counts[ip] = valid
                else:
                    del _request_counts[ip]
        return True


_cached_tunnel_url = ""
_tunnel_lock = threading.Lock()
_last_cf_check = 0.0


def _get_public_tunnel_url() -> str:
    global _cached_tunnel_url, _last_cf_check
    if IS_CLOUD_ENV:
        cloud_url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL") or "https://downloadivo.onrender.com"
        return cloud_url.rstrip("/")

    now = time.time()
    with _tunnel_lock:
        if _cached_tunnel_url and (now - _last_cf_check < 15):
            return _cached_tunnel_url
        _last_cf_check = now

    url_file = Path(__file__).parent / "tunnel_url.txt"
    cf_log = Path(__file__).parent / "cloudflared.log"

    active_tunnel = ""
    if cf_log.exists():
        try:
            fsize = cf_log.stat().st_size
            with open(cf_log, "rb") as f:
                if fsize > 65536:
                    f.seek(fsize - 65536)
                content = f.read().decode("utf-8", errors="ignore")
            matches = re.findall(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com", content)
            if matches:
                active_tunnel = matches[-1]
        except Exception:
            pass

    file_tunnel = ""
    if url_file.exists():
        try:
            txt = url_file.read_text("utf-8").strip().rstrip("/")
            if txt.startswith("https://") and "trycloudflare.com" in txt:
                file_tunnel = txt
        except Exception:
            pass

    chosen = active_tunnel or file_tunnel
    if chosen:
        if active_tunnel and active_tunnel != file_tunnel:
            try:
                url_file.write_text(active_tunnel, encoding="utf-8")
            except Exception:
                pass
        with _tunnel_lock:
            _cached_tunnel_url = chosen
        return chosen

    return "https://downloadivo.onrender.com"


def _cleanup_old_files_daemon():
    """Background storage pruner, tunnel sync, and external cloud keep-alive daemon."""
    last_keepalive = 0.0
    is_render_container = bool(os.environ.get("RENDER") or os.environ.get("RENDER_EXTERNAL_URL"))
    while True:
        try:
            time.sleep(15)
            now = time.time()
            _get_public_tunnel_url()

            # Ping Render externally from Windows desktop daemon every 10 minutes
            if (sys.platform == "win32" or os.environ.get("RENDER_KEEPALIVE") == "1") and not is_render_container and (now - last_keepalive > 600):
                last_keepalive = now
                try:
                    req = urllib.request.Request(
                        "https://downloadivo.onrender.com/health",
                        headers={"User-Agent": "Downloadivo-KeepAlive/6.3.0"}
                    )
                    with urllib.request.urlopen(req, timeout=10):
                        pass
                except Exception:
                    pass

            # Prune expired task registry entries (> 6h)
            with _lock:
                stale_tasks = [
                    k for k, v in downloads.items()
                    if (v.get("status") in ("done", "error", "cancelled") and (now - v.get("start_ts", now) > 21600))
                    or (now - v.get("start_ts", now) > 43200)
                ]
                for k in stale_tasks:
                    downloads.pop(k, None)

            # Prune temp fragments (always) & old media (in ephemeral/cloud)
            if DOWNLOAD_DIR.exists():
                for f in list(DOWNLOAD_DIR.iterdir()):
                    try:
                        if f.is_dir():
                            children = list(f.iterdir())
                            newest_mtime = max([f.stat().st_mtime] + [c.stat().st_mtime for c in children])
                            dir_age = now - newest_mtime
                            if IS_EPHEMERAL and dir_age > FILE_RETENTION_SECONDS:
                                shutil.rmtree(f, ignore_errors=True)
                            elif dir_age > 1800 and not children:
                                f.rmdir()
                            continue
                        if not f.is_file() or f.name.endswith(".gitkeep") or f.name.startswith("."):
                            continue
                        age = now - f.stat().st_mtime
                        fname_l = f.name.lower()
                        is_partial = (
                            fname_l.endswith(".part")
                            or fname_l.endswith(".ytdl")
                            or fname_l.endswith(".aria2")
                            or ".temp." in fname_l
                            or bool(re.search(r"\.f\d+\.(mp4|m4a|webm|mkv)$", fname_l))
                        )
                        if is_partial and age > 1800:
                            f.unlink(missing_ok=True)
                        elif IS_EPHEMERAL and age > FILE_RETENTION_SECONDS:
                            f.unlink(missing_ok=True)
                    except Exception:
                        pass
        except Exception:
            pass


_cleaner_thread = threading.Thread(target=_cleanup_old_files_daemon, daemon=True, name="storage_cleaner")
_cleaner_thread.start()

app = FastAPI(title="Downloadivo Multi-Engine", version="6.3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "HEAD", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges", "X-Estimated-Total-Bytes", "X-Expected-Total-Bytes"],
)


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                raw_headers.append((b"x-content-type-options", b"nosniff"))
                raw_headers.append((b"x-frame-options", b"SAMEORIGIN"))
                raw_headers.append((b"x-xss-protection", b"1; mode=block"))
                raw_headers.append((b"referrer-policy", b"strict-origin-when-cross-origin"))
                message = {**message, "headers": raw_headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(SecurityHeadersMiddleware)

app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    clean_detail = _strip_ansi(str(exc.detail))
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "detail": clean_detail, "error": clean_detail, "status_code": exc.status_code},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    clean_msg = _clean_error_message(str(exc))
    return JSONResponse(
        status_code=500,
        content={"ok": False, "detail": clean_msg, "error": "Internal processing error", "status_code": 500},
    )

# Active task state: {task_id: {status, progress, filename, speed, eta, error, ...}}
downloads: Dict[str, dict] = {}
_active_procs: Dict[str, List[subprocess.Popen]] = {}
_lock = threading.Lock()

# Worker thread pool: Controlled concurrency (max 3 concurrent active streams)
# Ensures maximum line speed per download, prevents rate limits & socket exhaustion
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="dl_worker")


def _register_proc(task_id: str, proc: subprocess.Popen):
    with _lock:
        _active_procs.setdefault(task_id, []).append(proc)


def _unregister_proc(task_id: str, proc: subprocess.Popen):
    with _lock:
        lst = _active_procs.get(task_id)
        if lst and proc in lst:
            lst.remove(proc)
        if not lst:
            _active_procs.pop(task_id, None)


def _kill_task_procs(task_id: str):
    with _lock:
        procs = list(_active_procs.pop(task_id, []))
    for p in procs:
        try:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
        except Exception:
            pass


def _update_task(task_id: str, updates: dict):
    with _lock:
        if task_id in downloads:
            downloads[task_id].update(updates)


def _is_task_cancelled(task_id: str) -> bool:
    with _lock:
        return downloads.get(task_id, {}).get("status") == "cancelled"


def _parse_ts_seconds(ts: str) -> float:
    ts = ts.strip()
    if ":" in ts:
        parts = [float(p) for p in ts.split(":")]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return float(ts)


# ──────────────────────────────────────────────────────────────
# Pydantic Schemas
# ──────────────────────────────────────────────────────────────
class DownloadRequest(BaseModel):
    url: str = Field(..., max_length=2048)
    format: str = Field(default="best", max_length=64)  # "best" | "1080p" | "720p" | "480p" | "mp3" | "thumbnail"
    start_time: Optional[str] = Field(default=None, max_length=32)
    end_time: Optional[str] = Field(default=None, max_length=32)

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("URL cannot be empty")
        return v

    @field_validator("format")
    @classmethod
    def validate_format(cls, v: str) -> str:
        return v.strip().lower() or "best"

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_timestamps(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        v = v.strip()
        if not re.match(r"^(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\.\d+)?$|^\d+(?:\.\d+)?$", v):
            raise ValueError(f"Invalid timestamp '{v}'. Use SS, MM:SS, or HH:MM:SS.")
        return v

    @model_validator(mode="after")
    def validate_trim_range(self):
        if bool(self.start_time) != bool(self.end_time):
            raise ValueError("Both start_time and end_time are required for trimming.")
        if self.start_time and self.end_time:
            if _parse_ts_seconds(self.end_time) <= _parse_ts_seconds(self.start_time):
                raise ValueError("end_time must be strictly greater than start_time.")
        return self


class InfoRequest(BaseModel):
    url: str = Field(..., max_length=2048)

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("URL cannot be empty")
        return v


class FileActionRequest(BaseModel):
    filename: Optional[str] = Field(default=None, max_length=255)
    task_id: Optional[str] = Field(default=None, max_length=128)


# ──────────────────────────────────────────────────────────────
# Helper Utilities
# ──────────────────────────────────────────────────────────────
def _clean_filename(text: str) -> str:
    base = os.path.basename((text or "").strip())
    cleaned = "".join(c for c in base if c.isalnum() or c in (" ", "-", "_", ".", "(", ")")).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return f"media_{uuid.uuid4().hex[:6]}"
    return cleaned[:90]


# Standard video resolution bitrates & size benchmarks
_STANDARD_BITRATES = {4320: 35000, 2160: 18000, 1440: 9000, 1080: 4200, 720: 2200, 480: 1000, 360: 500, 240: 300, 144: 150}
_STANDARD_DEFAULT_MB = {4320: 750, 2160: 350, 1440: 180, 1080: 85, 720: 42, 480: 22, 360: 12, 240: 7, 144: 4}

# Video metadata cache with 30-minute TTL (stores pruned format metadata to cap RAM)
_INFO_CACHE: Dict[str, Tuple[float, dict]] = {}
_INFO_CACHE_LOCK = threading.Lock()
_INFO_CACHE_TTL = 1800.0  # 30 minutes
_SHARE_REDIRECT_CACHE: Dict[str, Tuple[float, str]] = {}


def _resolve_instagram_share_redirect(clean: str) -> str:
    """Resolve Instagram /share/reel/<token> or instagr.am redirects into canonical URLs safely."""
    now = time.time()
    with _INFO_CACHE_LOCK:
        cached = _SHARE_REDIRECT_CACHE.get(clean)
        if cached and (now - cached[0] < _INFO_CACHE_TTL):
            return cached[1]
    resolved = clean
    try:
        req = urllib.request.Request(clean, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=8, is_remote=True) as resp:
            final_url = resp.geturl()
            final_path = urllib.parse.urlparse(final_url).path if final_url else ""
            if final_url and "/accounts/login" not in final_path and "/share/" not in final_path and any(seg in final_path for seg in ("/reel/", "/p/", "/tv/")):
                if _is_ssrf_safe_url(final_url, is_remote=True):
                    resolved = final_url.split("?")[0].rstrip("/") + "/"
    except Exception:
        try:
            from curl_cffi import requests as cf_req
            r = cf_req.get(clean, impersonate="chrome124", allow_redirects=False, timeout=8)
            loc = r.headers.get("location") or ""
            if loc:
                abs_loc = urllib.parse.urljoin(clean, loc)
                loc_path = urllib.parse.urlparse(abs_loc).path
                if "/accounts/login" not in loc_path and "/share/" not in loc_path and any(seg in loc_path for seg in ("/reel/", "/p/", "/tv/")) and _is_ssrf_safe_url(abs_loc, is_remote=True):
                    resolved = abs_loc.split("?")[0].rstrip("/") + "/"
        except Exception:
            pass
    if resolved != clean:
        with _INFO_CACHE_LOCK:
            if len(_SHARE_REDIRECT_CACHE) > 200:
                _SHARE_REDIRECT_CACHE.clear()
            _SHARE_REDIRECT_CACHE[clean] = (now, resolved)
    return resolved


def _normalize_media_url(url_str: str) -> str:
    if not url_str:
        return ""
    clean = url_str.strip()
    lower = clean.lower()
    host = (urllib.parse.urlparse(clean).hostname or "").lower()
    if (host.endswith("instagram.com") and "/share/" in lower) or host == "instagr.am" or host.endswith(".instagr.am"):
        clean = _resolve_instagram_share_redirect(clean)
        lower = clean.lower()

    # Match Instagram direct post/reel/tv path segments (without mangling share tokens or usernames)
    m_ig = re.search(
        r"instagram\.com/(?:[a-zA-Z0-9_\.]+/)?(reel|reels|p|tv)/([A-Za-z0-9_-]+)",
        clean,
        re.IGNORECASE,
    )
    if m_ig:
        kind = m_ig.group(1).lower()
        shortcode = m_ig.group(2)
        canonical_type = "reel" if kind in ("reel", "reels") else "p"
        return f"https://www.instagram.com/{canonical_type}/{shortcode}/"
    return clean


def _canonical_key(url_str: str) -> str:
    if not url_str:
        return ""
    low = url_str.lower()
    if "youtube.com" in low or "youtu.be" in low:
        m = re.search(r"(?:v=|\/embed\/|\/shorts\/|youtu\.be\/|\/v\/)([a-zA-Z0-9_-]{11})", url_str)
        if m:
            return f"YT:{m.group(1)}"
    m_ig = re.search(r"instagram\.com/(?:[a-zA-Z0-9_\.]+/)?(?:reel|reels|p|tv|share/reel|share/p|share/r)/([A-Za-z0-9_-]+)", url_str)
    if m_ig:
        return f"IG:{m_ig.group(1)}"
    return url_str.strip()


def _prune_cached_info_dict(info_dict: dict) -> dict:
    """Keep cache entries lightweight by stripping bloated unused extractor arrays."""
    if not isinstance(info_dict, dict) or any(
        k in info_dict for k in ("resolutions", "hd_pic", "yt_query", "avatar_hd", "pic_hd")
    ):
        return info_dict
    pruned = {
        "id": info_dict.get("id"),
        "title": info_dict.get("title"),
        "uploader": info_dict.get("uploader"),
        "channel": info_dict.get("channel"),
        "artist": info_dict.get("artist"),
        "creator": info_dict.get("creator"),
        "duration": info_dict.get("duration"),
        "duration_string": info_dict.get("duration_string"),
        "thumbnail": info_dict.get("thumbnail"),
        "thumbnails": (info_dict.get("thumbnails") or [])[-3:],
        "extractor_key": info_dict.get("extractor_key"),
        "description": (info_dict.get("description") or "")[:300],
    }
    if info_dict.get("formats"):
        pruned["formats"] = [
            {
                k: f.get(k)
                for k in ("format_id", "url", "ext", "protocol", "manifest_url", "vcodec", "acodec", "height", "width", "tbr", "abr", "vbr", "filesize", "filesize_approx", "language", "format_note", "http_headers")
                if f.get(k) is not None
            }
            for f in info_dict["formats"]
            if f.get("url")
        ]
    return pruned


def _get_cached_info(url_str: str, require_formats: bool = False, require_response: bool = False) -> Optional[dict]:
    if not url_str:
        return None
    now = time.time()
    clean_k = url_str.strip()
    is_resp_request = clean_k.startswith("RESP:") or require_response
    if is_resp_request:
        raw_target = clean_k[5:] if clean_k.startswith("RESP:") else clean_k
        canon_target = _canonical_key(raw_target)
        keys = (f"RESP:{canon_target}", f"RESP:{raw_target}", clean_k)
    elif require_formats:
        canon_k = _canonical_key(clean_k)
        keys = (canon_k, clean_k)
    else:
        canon_k = _canonical_key(clean_k)
        keys = (f"RESP:{canon_k}", f"RESP:{clean_k}", canon_k, clean_k)

    with _INFO_CACHE_LOCK:
        for k in keys:
            if k in _INFO_CACHE:
                ts, val = _INFO_CACHE[k]
                if now - ts < _INFO_CACHE_TTL:
                    if require_formats and (not isinstance(val, dict) or not val.get("formats")):
                        continue
                    if is_resp_request and (not isinstance(val, dict) or "resolutions" not in val):
                        continue
                    return val
                del _INFO_CACHE[k]
    return None


def _set_cached_info(url_str: str, info_dict: dict):
    if not url_str or not info_dict:
        return
    now = time.time()
    clean_k = url_str.strip()
    is_resp = clean_k.startswith("RESP:") or "resolutions" in info_dict
    raw_target = clean_k[5:] if clean_k.startswith("RESP:") else clean_k
    canon_target = _canonical_key(raw_target)
    stored = _prune_cached_info_dict(info_dict)
    with _INFO_CACHE_LOCK:
        while len(_INFO_CACHE) > 250:
            oldest_k = min(_INFO_CACHE.keys(), key=lambda k: _INFO_CACHE[k][0])
            del _INFO_CACHE[oldest_k]
        if is_resp:
            resp_k = clean_k if clean_k.startswith("RESP:") else f"RESP:{clean_k}"
            _INFO_CACHE[resp_k] = (now, stored)
            if canon_target:
                _INFO_CACHE[f"RESP:{canon_target}"] = (now, stored)
        else:
            _INFO_CACHE[clean_k] = (now, stored)
            if canon_target:
                _INFO_CACHE[canon_target] = (now, stored)


def _safe_content_disposition(filename: str, ext: str) -> str:
    clean_base = "".join(c for c in (filename or "") if c.isalnum() or c in (" ", "-", "_", ".", "(", ")")).strip(" .")
    ascii_name = "".join(c for c in clean_base if ord(c) < 128 and (c.isalnum() or c in (" ", "-", "_", ".", "(", ")"))).strip(" .")
    if not ascii_name:
        ascii_name = "media_stream"
    if not clean_base:
        clean_base = "media_stream"
    ascii_filename = f"{ascii_name[:60]}.{ext}"
    utf8_filename = urllib.parse.quote(f"{clean_base[:90]}.{ext}".encode("utf-8"))
    return f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{utf8_filename}'


def _format_size(num_bytes: int) -> str:
    if not num_bytes:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:3.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} PB"


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    rem_sec = int(seconds % 60)
    return f"{minutes}m {rem_sec}s"


def _format_speed(b_per_s: float) -> str:
    """Format speed in bytes/sec to human readable format with 1 decimal."""
    if not b_per_s or b_per_s <= 0:
        return ""
    if b_per_s >= 1024 * 1024 * 1024:
        return f"{b_per_s / (1024 * 1024 * 1024):.2f} GB/s"
    if b_per_s >= 1024 * 1024:
        return f"{b_per_s / (1024 * 1024):.1f} MB/s"
    if b_per_s >= 1024:
        return f"{b_per_s / 1024:.0f} KB/s"
    return f"{int(b_per_s)} B/s"


def _format_eta(seconds: float) -> str:
    """Format ETA seconds to a stable MM:SS or HH:MM:SS string."""
    if not seconds or seconds <= 0 or seconds > 86400:
        return ""
    s = int(seconds)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _format_video_duration(val) -> str:
    """Format duration from int/float seconds, ISO 8601, or duration string to MM:SS or H:MM:SS."""
    if not val:
        return ""
    if isinstance(val, (int, float)):
        s = int(val)
        if s <= 0:
            return ""
        h = s // 3600
        m = (s % 3600) // 60
        sec = s % 60
        if h > 0:
            return f"{h}:{m:02d}:{sec:02d}"
        return f"{m:02d}:{sec:02d}"
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return ""
        if re.match(r"^\d+:\d{2}(:\d{2})?$", val):
            return val
        if val.replace(".", "", 1).isdigit():
            try:
                s = int(float(val))
                if s <= 0:
                    return ""
                h = s // 3600
                m = (s % 3600) // 60
                sec = s % 60
                if h > 0:
                    return f"{h}:{m:02d}:{sec:02d}"
                return f"{m:02d}:{sec:02d}"
            except Exception:
                pass
        m_iso = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", val, re.IGNORECASE)
        if m_iso:
            h = int(m_iso.group(1) or 0)
            m = int(m_iso.group(2) or 0)
            sec = int(m_iso.group(3) or 0)
            if h > 0:
                return f"{h}:{m:02d}:{sec:02d}"
            return f"{m:02d}:{sec:02d}"
        return val
    return ""


def _extract_urls(text: str) -> List[str]:
    """Extract and clean all valid http/https URLs from any text or block."""
    raw_urls = re.findall(r"https?://[^\s,;\"'<>]+", text or "")
    cleaned = []
    for u in raw_urls:
        u = u.rstrip(".,;)>]\"'")
        if u and u not in cleaned:
            cleaned.append(u)
    return cleaned


def _create_task(url: str, fmt: str) -> str:
    """Create task record in thread-safe memory registry with LRU cleanup."""
    task_id = str(uuid.uuid4())
    start_ts = time.time()
    fmt_l = (fmt or "best").lower()
    is_audio = fmt_l in ("mp3", "m4a", "wav", "audio", "320k", "256k", "192k", "128k")
    with _lock:
        downloads[task_id] = {
            "task_id": task_id,
            "status": "queued",
            "progress": 0,
            "filename": "",
            "speed": "In Queue",
            "eta": "",
            "error": "",
            "url": url,
            "format": fmt,
            "is_audio": is_audio,
            "start_ts": start_ts,
            "started_at": datetime.now().strftime("%H:%M:%S"),
            "elapsed_sec": 0.0,
            "elapsed_str": "0.0s",
        }
        if len(downloads) > 300:
            completed_keys = [k for k, v in downloads.items() if v.get("status") in ("done", "error", "cancelled")]
            for k in completed_keys[:60]:
                downloads.pop(k, None)
    return task_id


def _run_task_worker(task_id: str, url: str, fmt: str, start_time: Optional[str] = None, end_time: Optional[str] = None):
    """Worker launcher executed inside thread pool."""
    with _lock:
        if task_id in downloads:
            if downloads[task_id].get("status") == "cancelled":
                return
            downloads[task_id]["status"] = "starting"
            downloads[task_id]["speed"] = "Connecting..."
            downloads[task_id]["start_ts"] = time.time()
            if start_time and end_time:
                downloads[task_id]["is_trimmed"] = True
                downloads[task_id]["trim_range"] = f"{start_time} - {end_time}"
    master_download_worker(task_id, url, fmt, start_time, end_time)


def _finish_task(task_id: str, updates: dict):
    with _lock:
        if task_id not in downloads or downloads[task_id].get("status") == "cancelled":
            return
        start_ts = downloads[task_id].get("start_ts", time.time())
        elapsed = max(0.1, time.time() - start_ts)
        updates["status"] = "done"
        updates["progress"] = 100
        updates["elapsed_sec"] = round(elapsed, 1)
        updates["elapsed_str"] = _format_duration(elapsed)
        updates["completed_at"] = datetime.now().strftime("%H:%M:%S")
        downloads[task_id].update(updates)


# ──────────────────────────────────────────────────────────────
# ENGINE 1: INSTAGRAM SPECIALIST (PER-TASK THREAD-SAFE INSTALOADER + YT-DLP)
# ──────────────────────────────────────────────────────────────
def _new_instaloader(target_dir: Path = DOWNLOAD_DIR) -> instaloader.Instaloader:
    loader = instaloader.Instaloader(
        dirname_pattern=str(target_dir),
        filename_pattern="Instagram_{shortcode}_{date_utc}",
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        post_metadata_txt_pattern="",
        user_agent=_get_random_user_agent(),
    )
    proxy_url = _get_proxy_url()
    if proxy_url:
        loader.context._session.proxies = {"http": proxy_url, "https": proxy_url}
    cookie_file = _get_cookie_file()
    if cookie_file:
        try:
            import http.cookiejar
            cj = http.cookiejar.MozillaCookieJar(cookie_file)
            cj.load(ignore_discard=True, ignore_expires=True)
            for cookie in cj:
                if "instagram.com" in cookie.domain:
                    loader.context._session.cookies.set(cookie.name, cookie.value, domain=cookie.domain)
        except Exception:
            pass
    return loader


def _get_instagram_shortcode(url: str) -> Optional[str]:
    match = re.search(r"instagram\.com/(?:[a-zA-Z0-9_\.]+/)?(?:p|reel|reels|tv|share/p|share/reel|share/r)/([A-Za-z0-9_-]+)", url, re.IGNORECASE)
    if match:
        return match.group(1)
    return None


def _download_instagram(task_id: str, url: str, fmt: str):
    clean_url = _normalize_media_url(url)
    shortcode = _get_instagram_shortcode(clean_url) or "post"
    _update_task(task_id, {
        "status": "downloading",
        "progress": 20,
        "speed": "Instagram Engine",
        "eta": "Resolving media",
    })
    task_dir = DOWNLOAD_DIR / f"task_{task_id[:12]}"
    task_dir.mkdir(parents=True, exist_ok=True)

    # Strategy 1: yt-dlp with full _info_ydl_opts() (cookies, proxy, UA, JS runtime)
    try:
        ydl_opts = {**_info_ydl_opts(), "skip_download": True}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)

        post_id = info.get("id") or shortcode
        author = info.get("uploader") or info.get("channel") or "instagram"
        title = info.get("title") or f"Instagram Post by @{author}"
        entries = info.get("entries") or [info]
        total_items = len(entries)

        if fmt == "thumbnail":
            first_entry = entries[0]
            thumbs = first_entry.get("thumbnails", [])
            thumb_url = thumbs[-1]["url"] if thumbs else (info.get("thumbnail") or "")
            if not thumb_url:
                raise Exception("Cover photo not available")
            cover_path = DOWNLOAD_DIR / f"Instagram_{post_id}_Cover.jpg"
            req = urllib.request.Request(thumb_url, headers={"User-Agent": _get_random_user_agent()})
            with _safe_urlopen(req, timeout=15) as resp, open(cover_path, "wb") as f:
                f.write(resp.read())
            _finish_task(task_id, {
                "filename": cover_path.name,
                "file_path": str(cover_path),
                "size_str": _format_size(cover_path.stat().st_size),
                "is_audio": False,
                "title": f"Cover by @{author}",
                "thumbnail": thumb_url,
            })
            return

        if total_items == 1 and entries[0].get("formats"):
            _download_ytdlp(task_id, clean_url, fmt)
            return

        if total_items == 1 and not entries[0].get("formats"):
            thumbs = entries[0].get("thumbnails", [])
            if not thumbs:
                raise Exception("No photo stream available")
            img_url = thumbs[-1]["url"]
            out_file = DOWNLOAD_DIR / f"Instagram_{post_id}.jpg"
            _update_task(task_id, {"progress": 50, "speed": "Downloading HD photo..."})
            req = urllib.request.Request(img_url, headers={"User-Agent": _get_random_user_agent()})
            with _safe_urlopen(req, timeout=15) as resp, open(out_file, "wb") as f:
                f.write(resp.read())
            _finish_task(task_id, {
                "filename": out_file.name,
                "file_path": str(out_file),
                "size_str": _format_size(out_file.stat().st_size),
                "is_audio": False,
                "title": f"Photo by @{author}",
                "thumbnail": img_url,
            })
            return

        # Multi-item Carousel
        saved_files = []
        for i, entry in enumerate(entries, 1):
            if _is_task_cancelled(task_id):
                raise Exception("Download cancelled by user")
            pct = 25 + int((i / total_items) * 60)
            _update_task(task_id, {"progress": pct, "speed": f"Saving item {i} of {total_items}..."})
            fmts = entry.get("formats", [])
            thumbs = entry.get("thumbnails", [])
            if fmts:
                media_url = fmts[-1]["url"]
                ext = fmts[-1].get("ext", "mp4")
            elif thumbs:
                media_url = thumbs[-1]["url"]
                ext = "jpg"
            else:
                continue
            item_path = task_dir / f"Instagram_{post_id}_{i}.{ext}"
            req = urllib.request.Request(media_url, headers={"User-Agent": _get_random_user_agent()})
            with _safe_urlopen(req, timeout=20) as resp, open(item_path, "wb") as f:
                f.write(resp.read())
            saved_files.append(item_path)

        if not saved_files:
            raise Exception("No carousel media items could be saved")

        zip_path = DOWNLOAD_DIR / f"Instagram_{post_id}_Carousel.zip"
        _update_task(task_id, {"progress": 92, "speed": "Packaging carousel ZIP..."})
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for sf in saved_files:
                zf.write(sf, arcname=sf.name)
        shutil.rmtree(task_dir, ignore_errors=True)

        _finish_task(task_id, {
            "filename": zip_path.name,
            "file_path": str(zip_path),
            "size_str": _format_size(zip_path.stat().st_size),
            "is_audio": False,
            "title": f"Post by @{author} ({len(saved_files)} items)",
            "thumbnail": entries[0].get("thumbnails", [{}])[-1].get("url", ""),
        })
        return

    except Exception as e_ie:
        # Strategy 2: Per-task isolated Instaloader Pro fallback
        try:
            if not shortcode or _is_task_cancelled(task_id):
                raise e_ie
            loader = _new_instaloader(task_dir)
            post = instaloader.Post.from_shortcode(loader.context, shortcode)
            owner = post.owner_username or "user"
            loader.download_post(post, target=task_dir.name)
            new_files = [f for f in task_dir.iterdir() if f.is_file() and not f.name.endswith(".json.xz") and not f.name.endswith(".txt")]
            if new_files:
                if len(new_files) > 1:
                    zip_path = DOWNLOAD_DIR / f"Instagram_{shortcode}_Carousel.zip"
                    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                        for nf in new_files:
                            zf.write(nf, arcname=nf.name)
                    shutil.rmtree(task_dir, ignore_errors=True)
                    chosen = zip_path
                else:
                    dest = DOWNLOAD_DIR / new_files[0].name
                    shutil.move(str(new_files[0]), str(dest))
                    shutil.rmtree(task_dir, ignore_errors=True)
                    chosen = dest
                _finish_task(task_id, {
                    "filename": chosen.name,
                    "file_path": str(chosen),
                    "size_str": _format_size(chosen.stat().st_size),
                    "is_audio": False,
                    "title": f"Instagram @{owner}",
                    "thumbnail": post.url,
                })
                return
        except Exception:
            shutil.rmtree(task_dir, ignore_errors=True)

        raise Exception(_clean_error_message(str(e_ie), clean_url))


# ──────────────────────────────────────────────────────────────
# ENGINE 2: SPOTIFY ENGINE (SPOTIFY METADATA + YOUTUBE AUDIO)
# ──────────────────────────────────────────────────────────────
def _fetch_spotify_metadata(url: str) -> dict:
    clean_url = re.sub(r"\?.*$", "", url.strip())
    cached = _get_cached_info(f"SP:{clean_url}")
    if cached and cached.get("title") and cached.get("yt_query"):
        return cached

    track_title = "Spotify Song"
    artist_name = ""
    thumb = ""
    try:
        encoded_url = urllib.parse.quote(clean_url, safe=":/")
        req = urllib.request.Request(f"https://open.spotify.com/oembed?url={encoded_url}", headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=6) as resp:
            sdata = json.loads(resp.read().decode())
            track_title = sdata.get("title") or track_title
            thumb = sdata.get("thumbnail_url") or ""
            artist_name = sdata.get("author_name") or ""
    except Exception:
        pass

    # Extract artist from Spotify og:description ("Artist · Song · Year" / "Listen to X by Y") if oEmbed omits author
    if not artist_name or track_title == "Spotify Song":
        try:
            import html as html_lib
            req2 = urllib.request.Request(clean_url, headers={"User-Agent": _get_random_user_agent()})
            with _safe_urlopen(req2, timeout=6) as r2:
                html = r2.read().decode(errors="ignore")
                m_t = re.search(r'<meta property="og:title" content="([^"]+)"', html)
                if m_t and track_title == "Spotify Song":
                    track_title = html_lib.unescape(m_t.group(1))
                m_d = re.search(r'<meta property="og:description" content="([^"]+)"', html)
                if m_d and not artist_name:
                    desc = html_lib.unescape(m_d.group(1))
                    if "·" in desc:
                        artist_name = desc.split("·")[0].strip()
                m_img = re.search(r'<meta property="og:image" content="([^"]+)"', html)
                if m_img and not thumb:
                    thumb = html_lib.unescape(m_img.group(1))
        except Exception:
            pass

    query_str = f"{track_title} {artist_name}".strip()
    best_yt_url = f"ytsearch1:{query_str} official audio"
    real_duration = 0
    try:
        with yt_dlp.YoutubeDL({"extract_flat": True, "quiet": True, "no_warnings": True, "socket_timeout": 8}) as s_ydl:
            s_res = s_ydl.extract_info(f"ytsearch5:{query_str} audio", download=False)
            candidates = [e for e in (s_res.get("entries") or []) if isinstance(e, dict) and e.get("id")]
            if candidates:
                def _score_spotify_match(e: dict) -> int:
                    t_low = (e.get("title") or "").lower()
                    ch_low = (e.get("channel") or e.get("uploader") or "").lower()
                    score = 0
                    if "topic" in ch_low:
                        score += 40
                    if "official audio" in t_low or "provided to youtube" in t_low:
                        score += 30
                    if "lyrics" in t_low:
                        score += 10
                    if artist_name and artist_name.lower() in (t_low + " " + ch_low):
                        score += 20
                    for bad in ("slowed", "reverb", "remix", "karaoke", "instrumental", "cover", "live", "8d audio", "reaction"):
                        if bad in t_low and bad not in query_str.lower():
                            score -= 50
                    return score
                candidates.sort(key=_score_spotify_match, reverse=True)
                best_c = candidates[0]
                best_yt_url = f"https://www.youtube.com/watch?v={best_c['id']}"
                real_duration = int(best_c.get("duration") or 0)
    except Exception:
        pass

    meta = {
        "title": track_title,
        "artist": artist_name or "Spotify",
        "thumbnail": thumb,
        "yt_query": best_yt_url,
        "duration": real_duration,
    }
    _set_cached_info(f"SP:{clean_url}", meta)
    return meta


def _download_spotify(task_id: str, url: str, fmt: str):
    _update_task(task_id, {"status": "downloading", "progress": 15, "speed": "Spotify Engine", "eta": ""})
    meta = _fetch_spotify_metadata(url)
    track_title = meta["title"]
    thumb = meta["thumbnail"]

    if fmt == "thumbnail" and thumb:
        safe_name = _clean_filename(track_title)
        img_path = DOWNLOAD_DIR / f"{safe_name}_Cover.jpg"
        req_img = urllib.request.Request(thumb, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req_img, timeout=10) as r_img, open(img_path, "wb") as f_img:
            f_img.write(r_img.read())
        _finish_task(task_id, {
            "filename": img_path.name,
            "file_path": str(img_path),
            "size_str": _format_size(img_path.stat().st_size),
            "is_audio": False,
            "title": track_title,
            "thumbnail": thumb,
        })
        return

    fmt_clean = fmt if fmt in ("mp3", "m4a", "wav", "320k", "256k", "192k", "128k") else "mp3"
    _download_ytdlp(task_id, meta["yt_query"], fmt_clean, display_title_override=f"{track_title} - {meta['artist']}", embed_thumb=True)


# ──────────────────────────────────────────────────────────────
# ENGINE 3: DIRECT STREAM & PINTEREST FALLBACK ENGINE
# ──────────────────────────────────────────────────────────────
def _fetch_pinterest_media(url: str) -> Optional[dict]:
    """Extract direct HD video or original image from Pinterest pins when yt-dlp has no video formats."""
    try:
        from curl_cffi import requests as cf_req
        r = cf_req.get(url, impersonate="chrome124", allow_redirects=True, timeout=10)
        html = r.text
    except Exception:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _get_random_user_agent()})
            with _safe_urlopen(req, timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
        except Exception:
            return None

    m_title = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    title = (m_title.group(1) if m_title else "Pinterest Media").strip()
    vids = re.findall(r'https://v[0-9]*\.pinimg\.com/[^"\'\s<>]+\.mp4', html)
    imgs = [u for u in re.findall(r'https://i\.pinimg\.com/originals/[^"\'\s<>)]+\.(?:jpg|jpeg|png|webp|gif)', html, re.IGNORECASE)]
    if not imgs:
        imgs = [u for u in re.findall(r'<meta property="og:image" content="([^"]+)"', html)]

    if vids:
        return {"type": "video", "url": vids[0], "title": title, "thumbnail": imgs[0] if imgs else "", "ext": "mp4"}
    if imgs:
        ext = imgs[0].split("?")[0].split(".")[-1].lower()
        if ext not in ("jpg", "jpeg", "png", "webp", "gif"):
            ext = "jpg"
        return {"type": "image", "url": imgs[0], "title": title, "thumbnail": imgs[0], "ext": ext}
    return None


def _download_direct_stream(task_id: str, url: str, fmt: str):
    _update_task(task_id, {"status": "downloading", "progress": 5, "speed": "Direct Stream", "eta": ""})
    req = urllib.request.Request(url, headers={"User-Agent": _get_random_user_agent()})

    with _safe_urlopen(req, timeout=20, is_remote=True) as resp:
        total_size = int(resp.headers.get("Content-Length") or 0)
        url_path = urllib.parse.urlparse(url).path
        base_name = os.path.basename(url_path) or f"download_{uuid.uuid4().hex[:6]}.mp4"
        out_path = DOWNLOAD_DIR / _clean_filename(base_name)

        downloaded = 0
        chunk_size = 64 * 1024
        with open(out_path, "wb") as f:
            while True:
                if _is_task_cancelled(task_id):
                    raise Exception("Download cancelled by user")
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                pct = int(downloaded / total_size * 100) if total_size > 0 else 50
                _update_task(task_id, {
                    "progress": min(99, pct),
                    "downloaded_bytes": downloaded,
                    "total_bytes": total_size,
                    "downloaded_str": _format_size(downloaded),
                    "total_str": _format_size(total_size) if total_size else "Unknown",
                    "speed": "Direct",
                })

    _finish_task(task_id, {
        "filename": out_path.name,
        "file_path": str(out_path),
        "size_str": _format_size(out_path.stat().st_size),
        "is_audio": out_path.suffix.lower() in (".mp3", ".wav", ".m4a", ".aac"),
        "title": out_path.name,
        "thumbnail": "",
    })


# ──────────────────────────────────────────────────────────────
# ENGINE 5: YOUTUBE COMMUNITY POST ENGINE
# ──────────────────────────────────────────────────────────────
def _extract_youtube_post_id(url: str) -> Optional[str]:
    m = re.search(r"youtube\.com/post/(Ug[a-zA-Z0-9_\-]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"[?&]lb=(Ug[a-zA-Z0-9_\-]+)", url)
    if m:
        return m.group(1)
    return None


def _fetch_youtube_post(post_id: str) -> Optional[dict]:
    try:
        url = f"https://www.youtube.com/post/{post_id}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with _safe_urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        m = re.search(r"var ytInitialData\s*=\s*({.+?});</script>", html)
        if not m:
            return None
        data = json.loads(m.group(1))

        def find_posts(obj):
            res = []
            if isinstance(obj, dict):
                if "backstagePostRenderer" in obj:
                    res.append(obj["backstagePostRenderer"])
                for v in obj.values():
                    res.extend(find_posts(v))
            elif isinstance(obj, list):
                for item in obj:
                    res.extend(find_posts(item))
            return res

        posts = find_posts(data)
        if not posts:
            return None

        post = posts[0]
        author = post.get("authorText", {}).get("runs", [{}])[0].get("text", "YouTube Creator")
        text_runs = post.get("contentText", {}).get("runs", [])
        text_content = "".join(r.get("text", "") for r in text_runs).strip()
        title = text_content[:80].strip() if text_content else f"Community Post by {author}"

        image_urls = []
        att = post.get("backstageAttachment", {})
        if "backstageImageRenderer" in att:
            thumbs = att["backstageImageRenderer"].get("image", {}).get("thumbnails", [])
            if thumbs:
                raw_url = thumbs[-1].get("url", "")
                image_urls.append(re.sub(r"=s\d+.*", "=s0", raw_url))
        elif "postMultiImageRenderer" in att:
            for img in att["postMultiImageRenderer"].get("images", []):
                thumbs = img.get("backstageImageRenderer", {}).get("image", {}).get("thumbnails", [])
                if thumbs:
                    raw_url = thumbs[-1].get("url", "")
                    image_urls.append(re.sub(r"=s\d+.*", "=s0", raw_url))

        author_thumbs = post.get("authorThumbnail", {}).get("thumbnails") or []
        author_thumb = author_thumbs[-1].get("url", "") if author_thumbs else ""
        return {
            "post_id": post_id,
            "author": author,
            "title": title,
            "text": text_content,
            "images": image_urls,
            "image_count": len(image_urls),
            "thumbnail": image_urls[0] if image_urls else author_thumb,
        }
    except Exception:
        return None


def _download_youtube_post(task_id: str, post_id: str, fmt: str):
    _update_task(task_id, {"status": "downloading", "progress": 25, "speed": "YouTube Post", "eta": "Fetching HD Media"})
    data = _fetch_youtube_post(post_id)
    if not data:
        raise Exception("Could not find YouTube community post or media")

    author = _clean_filename(data["author"]) or "YouTube"
    images = data["images"]
    title = data["title"]

    if not images:
        txt_path = DOWNLOAD_DIR / f"YouTube_{author}_{post_id}_Post.txt"
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(f"YouTube Community Post by {data['author']}\n")
            f.write(f"Post ID: {post_id}\n\n")
            f.write(data["text"])
        _finish_task(task_id, {
            "filename": txt_path.name,
            "file_path": str(txt_path),
            "size_str": _format_size(txt_path.stat().st_size),
            "is_audio": False,
            "title": title,
            "thumbnail": data.get("thumbnail", ""),
        })
        return

    if len(images) == 1:
        img_url = images[0]
        ext = "jpg"
        out_path = DOWNLOAD_DIR / f"YouTube_{author}_{post_id}_Post.{ext}"
        req = urllib.request.Request(img_url, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=15) as resp:
            content_type = resp.headers.get("Content-Type", "")
            if "png" in content_type:
                out_path = out_path.with_suffix(".png")
            elif "gif" in content_type:
                out_path = out_path.with_suffix(".gif")
            elif "webp" in content_type:
                out_path = out_path.with_suffix(".webp")
            with open(out_path, "wb") as f:
                f.write(resp.read())

        _finish_task(task_id, {
            "filename": out_path.name,
            "file_path": str(out_path),
            "size_str": _format_size(out_path.stat().st_size),
            "is_audio": False,
            "title": title,
            "thumbnail": img_url,
        })
        return

    _update_task(task_id, {"status": "downloading", "progress": 40, "speed": "Packaging ZIP"})
    zip_path = DOWNLOAD_DIR / f"YouTube_{author}_{post_id}_Post.zip"
    saved_items = []

    for idx, img_url in enumerate(images, 1):
        try:
            req = urllib.request.Request(img_url, headers={"User-Agent": _get_random_user_agent()})
            with _safe_urlopen(req, timeout=15) as resp:
                content_type = resp.headers.get("Content-Type", "")
                ext = "png" if "png" in content_type else ("gif" if "gif" in content_type else "jpg")
                saved_items.append((f"Post_Image_{idx:02d}.{ext}", resp.read()))
        except Exception:
            pass

    if not saved_items:
        raise Exception("Failed to download community post images")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        if data["text"]:
            z.writestr("Post_Caption.txt", f"YouTube Community Post by {data['author']}\n\n{data['text']}")
        for fname, fbytes in saved_items:
            z.writestr(fname, fbytes)

    _finish_task(task_id, {
        "filename": zip_path.name,
        "file_path": str(zip_path),
        "size_str": _format_size(zip_path.stat().st_size),
        "is_audio": False,
        "title": f"Community Post by {author} ({len(saved_items)} Photos)",
        "thumbnail": images[0],
    })


# ──────────────────────────────────────────────────────────────
# ENGINE 6: YOUTUBE CHANNEL BRANDING (AVATAR & BANNER)
# ──────────────────────────────────────────────────────────────
def _extract_youtube_channel_handle(url: str) -> Optional[str]:
    lower = url.lower()
    if any(k in lower for k in ["/watch", "/shorts", "/post/", "lb=", "/playlist", "/videos", "/streams", "/community", "/featured", "/about"]):
        return None
    m = re.search(r"youtube\.com/(@[a-zA-Z0-9_\-\.]+)$", url.split("?")[0].rstrip("/"))
    if m:
        return m.group(1)
    m = re.search(r"youtube\.com/channel/(UC[a-zA-Z0-9_\-]+)$", url.split("?")[0].rstrip("/"))
    if m:
        return m.group(1)
    return None


def _fetch_youtube_channel(handle: str) -> Optional[dict]:
    try:
        url = f"https://www.youtube.com/{handle}" if handle.startswith("@") else f"https://www.youtube.com/channel/{handle}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with _safe_urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        title_m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
        title = title_m.group(1) if title_m else handle

        avatar_m = re.search(r'<meta property="og:image" content="([^"]+)"', html)
        avatar_raw = avatar_m.group(1) if avatar_m else ""
        avatar_hd = re.sub(r"=s\d+.*", "=s0", avatar_raw) if avatar_raw else ""

        banner_raw = ""
        banner_m = re.search(r'https://yt3\.googleusercontent\.com/[^\s"\'\\]+=w\d+-[^"\'\\]+', html)
        if banner_m:
            banner_raw = banner_m.group(0)
        else:
            banner_m2 = re.search(r'"banner":\s*\{"imageBannerViewModel":\s*\{"image":\s*\{"sources":\s*\[\{"url":\s*"([^"]+)"', html)
            if banner_m2:
                banner_raw = banner_m2.group(1)

        banner_hd = re.sub(r"=w\d+.*", "=s0", banner_raw) if banner_raw else ""

        return {
            "handle": handle,
            "title": title,
            "avatar_hd": avatar_hd,
            "banner_hd": banner_hd,
            "thumbnail": avatar_hd or banner_hd,
        }
    except Exception:
        return None


def _download_youtube_channel(task_id: str, handle: str, fmt: str):
    _update_task(task_id, {"status": "downloading", "progress": 25, "speed": "Channel Art", "eta": "Fetching Ultra HD"})
    data = _fetch_youtube_channel(handle)
    if not data:
        raise Exception(f"Could not load channel branding for {handle}")

    safe_title = _clean_filename(data["title"]) or "YouTube_Channel"
    avatar_url = data["avatar_hd"]
    banner_url = data["banner_hd"]

    if fmt == "banner" and banner_url:
        out_path = DOWNLOAD_DIR / f"YouTube_{safe_title}_Banner_HD.jpg"
        req = urllib.request.Request(banner_url, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=15) as resp, open(out_path, "wb") as f:
            f.write(resp.read())
        _finish_task(task_id, {
            "filename": out_path.name,
            "file_path": str(out_path),
            "size_str": _format_size(out_path.stat().st_size),
            "is_audio": False,
            "title": f"{data['title']} Banner (2560x1440 HD)",
            "thumbnail": banner_url,
        })
        return

    if fmt in ("avatar", "thumbnail", "channel avatar (dp hd)") and avatar_url:
        out_path = DOWNLOAD_DIR / f"YouTube_{safe_title}_Avatar_HD.jpg"
        req = urllib.request.Request(avatar_url, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=15) as resp, open(out_path, "wb") as f:
            f.write(resp.read())
        _finish_task(task_id, {
            "filename": out_path.name,
            "file_path": str(out_path),
            "size_str": _format_size(out_path.stat().st_size),
            "is_audio": False,
            "title": f"{data['title']} Avatar (DP HD)",
            "thumbnail": avatar_url,
        })
        return

    if avatar_url and banner_url:
        zip_path = DOWNLOAD_DIR / f"YouTube_{safe_title}_Branding_HD.zip"
        req_av = urllib.request.Request(avatar_url, headers={"User-Agent": _get_random_user_agent()})
        req_bn = urllib.request.Request(banner_url, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req_av, timeout=15) as r1, _safe_urlopen(req_bn, timeout=15) as r2:
            av_bytes = r1.read()
            bn_bytes = r2.read()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(f"{safe_title}_Avatar_HD.jpg", av_bytes)
            z.writestr(f"{safe_title}_Banner_2560x1440_HD.jpg", bn_bytes)
        _finish_task(task_id, {
            "filename": zip_path.name,
            "file_path": str(zip_path),
            "size_str": _format_size(zip_path.stat().st_size),
            "is_audio": False,
            "title": f"{data['title']} Channel Art (Avatar + Banner)",
            "thumbnail": avatar_url,
        })
    elif avatar_url:
        out_path = DOWNLOAD_DIR / f"YouTube_{safe_title}_Avatar_HD.jpg"
        req = urllib.request.Request(avatar_url, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=15) as resp, open(out_path, "wb") as f:
            f.write(resp.read())
        _finish_task(task_id, {
            "filename": out_path.name,
            "file_path": str(out_path),
            "size_str": _format_size(out_path.stat().st_size),
            "is_audio": False,
            "title": f"{data['title']} Avatar (DP HD)",
            "thumbnail": avatar_url,
        })
    else:
        raise Exception("No channel avatar or banner available")


# ──────────────────────────────────────────────────────────────
# ENGINE 7: INSTAGRAM PROFILE DP ENGINE
# ──────────────────────────────────────────────────────────────
def _extract_instagram_username(url: str) -> Optional[str]:
    url = url.strip()
    if url.startswith("@"):
        return url.lstrip("@").strip()
    m = re.search(r"(?:https?://)?(?:www\.)?instagram\.com/([a-zA-Z0-9_\.]+)/?", url)
    if m:
        cand = m.group(1).lower()
        if cand not in ["p", "reel", "reels", "stories", "tv", "explore", "direct", "accounts", "share", "s", "highlights", "login"]:
            return cand
    return None


def _fetch_instagram_profile(username: str) -> Optional[dict]:
    cached = _get_cached_info(f"IG_USER:{username.lower()}")
    if cached and cached.get("hd_pic"):
        return cached
    try:
        loader = _new_instaloader()
        profile = instaloader.Profile.from_username(loader.context, username)
        hd_pic = profile._node.get("profile_pic_url_hd") or profile.profile_pic_url
        followers_cnt = profile.followers
        f_str = f"{followers_cnt / 1_000_000:.1f}M" if followers_cnt >= 1_000_000 else (f"{followers_cnt / 1_000:.1f}K" if followers_cnt >= 1_000 else str(followers_cnt))
        verified_str = "Verified Profile" if profile.is_verified else "Instagram Profile"
        res = {
            "username": profile.username,
            "full_name": profile.full_name or profile.username,
            "hd_pic": hd_pic,
            "followers_str": f_str,
            "verified_str": verified_str,
            "bio": profile.biography or "",
        }
        _set_cached_info(f"IG_USER:{username.lower()}", res)
        return res
    except Exception:
        return None


def _download_instagram_dp(task_id: str, username: str, fmt: str):
    _update_task(task_id, {"status": "downloading", "progress": 25, "speed": "Instagram DP", "eta": "Fetching HD Avatar"})
    data = _fetch_instagram_profile(username)
    if not data or not data.get("hd_pic"):
        raise Exception(f"Could not load Instagram profile picture for @{username}")

    hd_url = data["hd_pic"]
    out_path = DOWNLOAD_DIR / f"Instagram_{_clean_filename(username)}_DP.jpg"
    try:
        from curl_cffi import requests as cf_req
        r = cf_req.get(hd_url, impersonate="chrome124", headers={"Referer": "https://www.instagram.com/"}, timeout=15)
        r.raise_for_status()
        out_path.write_bytes(r.content)
    except Exception:
        req = urllib.request.Request(hd_url, headers={"User-Agent": _get_random_user_agent(), "Referer": "https://www.instagram.com/"})
        with _safe_urlopen(req, timeout=15) as resp, open(out_path, "wb") as f:
            f.write(resp.read())

    _finish_task(task_id, {
        "filename": out_path.name,
        "file_path": str(out_path),
        "size_str": _format_size(out_path.stat().st_size),
        "is_audio": False,
        "title": f"{data['full_name']} HD DP (@{username})",
        "thumbnail": hd_url,
    })


# ──────────────────────────────────────────────────────────────
# ENGINE 8: TWITTER / X PROFILE DP ENGINE
# ──────────────────────────────────────────────────────────────
def _extract_twitter_username(url: str) -> Optional[str]:
    url = url.strip()
    m = re.search(r"(?:https?://)?(?:www\.|mobile\.)?(?:twitter|x)\.com/([a-zA-Z0-9_]+)/?", url)
    if m:
        cand = m.group(1).lower()
        if cand not in ["home", "explore", "notifications", "messages", "search", "i", "settings", "intent", "hashtag", "compose", "login", "share"]:
            return cand
    return None


def _fetch_twitter_profile(username: str) -> Optional[dict]:
    cached = _get_cached_info(f"TW_USER:{username.lower()}")
    if cached and cached.get("pic_hd"):
        return cached
    try:
        url = f"https://x.com/{username}"
        html = ""
        try:
            from curl_cffi import requests as cf_req
            r = cf_req.get(url, impersonate="chrome124", timeout=8)
            html = r.text
        except Exception:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": _get_random_user_agent(),
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with _safe_urlopen(req, timeout=8) as resp:
                html = resp.read().decode("utf-8", errors="ignore")

        m = re.findall(r'https://pbs\.twimg\.com/profile_images/[^\s"\'\\]+', html)
        if not m:
            return None
        pic_hd = re.sub(r"_(?:normal|200x200|mini|reasonably_small)\.", ".", m[0])
        res = {"username": username, "name": username, "pic_hd": pic_hd}
        _set_cached_info(f"TW_USER:{username.lower()}", res)
        return res
    except Exception:
        return None


def _download_twitter_dp(task_id: str, username: str, fmt: str):
    _update_task(task_id, {"status": "downloading", "progress": 25, "speed": "Twitter DP", "eta": "Fetching HD Avatar"})
    data = _fetch_twitter_profile(username)
    if not data or not data.get("pic_hd"):
        raise Exception(f"Could not load Twitter / X profile picture for @{username}")

    pic_url = data["pic_hd"]
    ext = "png" if ".png" in pic_url else "jpg"
    out_path = DOWNLOAD_DIR / f"Twitter_{_clean_filename(username)}_DP.{ext}"
    req = urllib.request.Request(pic_url, headers={"User-Agent": _get_random_user_agent()})
    with _safe_urlopen(req, timeout=15) as resp, open(out_path, "wb") as f:
        f.write(resp.read())

    _finish_task(task_id, {
        "filename": out_path.name,
        "file_path": str(out_path),
        "size_str": _format_size(out_path.stat().st_size),
        "is_audio": False,
        "title": f"@{username} Profile Picture (HD DP)",
        "thumbnail": pic_url,
    })


# ──────────────────────────────────────────────────────────────
# ENGINE 4: YT-DLP CORE ENGINE (YOUTUBE, SHORTS, TWITTER, TIKTOK)
# ──────────────────────────────────────────────────────────────
def _build_yt_extractor_args() -> dict:
    yt_args = {}
    po_token = os.environ.get("YOUTUBE_PO_TOKEN") or os.environ.get("PO_TOKEN")
    visitor_data = os.environ.get("VISITOR_DATA")
    if po_token:
        yt_args["po_token"] = [f"web+{po_token}"] if not visitor_data else [f"web+{po_token}+{visitor_data}"]
    return yt_args


def _base_ydl_opts(outtmpl: str, hooks: list, allow_aria2c: bool = True) -> dict:
    js_runtimes = _get_js_runtimes()
    cookie_file = _get_cookie_file()
    proxy_url = _get_proxy_url()
    ua = _get_random_user_agent()
    yt_extractor_args = _build_yt_extractor_args()

    opts = {
        "outtmpl": outtmpl,
        "progress_hooks": hooks,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "color": "no_color",
        "ignoreerrors": False,
        "merge_output_format": "mp4",
        "keepvideo": False,
        "js_runtimes": js_runtimes,
        "remote_components": {"ejs:github"},
        "http_headers": {
            "User-Agent": ua,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Mode": "navigate",
        },
        "concurrent_fragment_downloads": 8,
        "http_chunk_size": 10485760,
        "buffersize": 1024 * 1024,
        "throttled_rate": 100 * 1024,
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 20,
    }

    if yt_extractor_args:
        opts["extractor_args"] = {"youtube": yt_extractor_args}
    if _FFMPEG_PATH:
        opts["ffmpeg_location"] = _FFMPEG_PATH
    if cookie_file:
        opts["cookiefile"] = cookie_file
    if proxy_url:
        opts["proxy"] = proxy_url

    if allow_aria2c and _ARIA2C_PATH:
        aria_args = [
            "-x", "16",
            "-s", "16",
            "-k", "256K",
            "--min-split-size=256K",
            "--file-allocation=none",
            "--retry-wait=2",
            "--max-tries=5",
            "--console-log-level=warn",
            "--summary-interval=0",
        ]
        if proxy_url:
            aria_args.append(f"--all-proxy={proxy_url}")
        opts["external_downloader"] = {"http": _ARIA2C_PATH, "https": _ARIA2C_PATH}
        opts["external_downloader_args"] = {"aria2c": aria_args}

    return opts


def _info_ydl_opts() -> dict:
    js_runtimes = _get_js_runtimes()
    cookie_file = _get_cookie_file()
    proxy_url = _get_proxy_url()
    ua = _get_random_user_agent()
    yt_extractor_args = _build_yt_extractor_args()

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "color": "no_color",
        "skip_download": True,
        "youtube_include_dash_manifest": True,
        "youtube_include_hls_manifest": True,
        "js_runtimes": js_runtimes,
        "remote_components": {"ejs:github"},
        "http_headers": {
            "User-Agent": ua,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
        },
        "socket_timeout": 15,
        "retries": 3,
    }

    if yt_extractor_args:
        opts["extractor_args"] = {"youtube": yt_extractor_args}
    if _FFMPEG_PATH:
        opts["ffmpeg_location"] = _FFMPEG_PATH
    if cookie_file:
        opts["cookiefile"] = cookie_file
    if proxy_url:
        opts["proxy"] = proxy_url

    return opts


def _make_format_opts(fmt: str, embed_thumb: bool = False) -> dict:
    fmt_l = (fmt or "best").lower()
    if fmt_l in ("mp3", "audio", "320k", "256k", "192k", "128k"):
        q = fmt_l[:-1] if fmt_l.endswith("k") else "320"
        pps = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": q,
        }]
        if embed_thumb:
            pps.append({"key": "EmbedThumbnail"})
            pps.append({"key": "FFmpegMetadata"})
        return {"format": "bestaudio/best", "postprocessors": pps, "writethumbnail": embed_thumb}
    if fmt_l == "m4a":
        return {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "256"}],
        }
    if fmt_l == "wav":
        return {
            "format": "bestaudio/best",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "wav"}],
        }

    height_map = {
        "8k": 4320, "4320p": 4320, "4320": 4320,
        "4k": 2160, "2160p": 2160, "2160": 2160,
        "2k": 1440, "1440p": 1440, "1440": 1440,
        "1080p": 1080, "1080": 1080,
        "720p": 720, "720": 720,
        "480p": 480, "480": 480,
        "360p": 360, "360": 360,
    }
    if fmt_l in height_map:
        h = height_map[fmt_l]
        return {
            "format": f"bestvideo[height<={h}]+bestaudio[ext=m4a]/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best",
            "postprocessor_args": {"ffmpeg": ["-movflags", "+faststart"]},
        }
    return {
        "format": "bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        "postprocessor_args": {"ffmpeg": ["-movflags", "+faststart"]},
    }


def _move_isolated_output(task_dir: Path, preferred_path: Path) -> Path:
    """Select final downloaded file inside isolated task_dir and move it cleanly to DOWNLOAD_DIR."""
    src_file = preferred_path if preferred_path.exists() else None
    if not src_file:
        pref_ext = preferred_path.suffix.lower()
        candidates = [
            f for f in task_dir.iterdir()
            if f.is_file() and not f.name.endswith((".part", ".ytdl", ".aria2"))
        ]
        if pref_ext in (".mp3", ".m4a", ".wav", ".mp4", ".mkv", ".webm"):
            media_cands = [f for f in candidates if f.suffix.lower() in (".mp3", ".m4a", ".wav", ".mp4", ".mkv", ".webm", ".opus", ".aac")]
            if media_cands:
                candidates = media_cands
        if candidates:
            candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
            src_file = candidates[0]
    if not src_file or not src_file.exists():
        raise Exception("Downloaded output file was not created")

    dest = DOWNLOAD_DIR / _clean_filename(src_file.name)
    if dest.exists() and dest != src_file:
        dest = DOWNLOAD_DIR / f"{dest.stem}_{uuid.uuid4().hex[:5]}{dest.suffix}"
    shutil.move(str(src_file), str(dest))
    return dest


def _download_ytdlp(task_id: str, url: str, fmt: str, display_title_override: Optional[str] = None, embed_thumb: bool = False):
    fmt_l = (fmt or "best").lower()
    if fmt_l == "thumbnail":
        with yt_dlp.YoutubeDL(_info_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
            if "entries" in info:
                entries = [e for e in (info["entries"] or []) if e]
                if not entries:
                    raise Exception("No matching media found")
                info = entries[0]
            thumb_url = info.get("thumbnail") or ""
            title = info.get("title") or "cover"

        if not thumb_url:
            raise Exception("No high resolution cover found")

        safe_name = _clean_filename(title)
        img_path = DOWNLOAD_DIR / f"{safe_name}_Cover.jpg"
        req = urllib.request.Request(thumb_url, headers={"User-Agent": _get_random_user_agent()})
        with _safe_urlopen(req, timeout=10) as resp, open(img_path, "wb") as f:
            f.write(resp.read())

        _finish_task(task_id, {
            "filename": img_path.name,
            "file_path": str(img_path),
            "size_str": _format_size(img_path.stat().st_size),
            "is_audio": False,
            "title": title,
            "thumbnail": thumb_url,
        })
        return

    task_dir = DOWNLOAD_DIR / f"task_{task_id[:12]}"
    task_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(task_dir / "%(title).90s.%(ext)s")

    def progress_hook(d):
        if _is_task_cancelled(task_id):
            raise Exception("Download cancelled by user")
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            track_pct = int(downloaded / total * 100) if total else 0

            raw_speed = d.get("speed")
            with _lock:
                task_data = downloads.get(task_id, {})
                if task_data.get("status") == "cancelled":
                    raise Exception("Download cancelled by user")
                track_stage = task_data.get("_track_stage", 0)
                if not is_audio_fmt:
                    # Stage 0 (Video): 0..78%, Stage 1 (Audio): 78..95% — strictly monotonic!
                    pct = int(track_pct * 0.78) if track_stage == 0 else (78 + int(track_pct * 0.17))
                else:
                    pct = track_pct
                prev_high = task_data.get("_high_pct", 0)
                pct = max(prev_high, min(95 if not is_audio_fmt else 99, pct))

                prev_speed = task_data.get("_smoothed_speed")
                if raw_speed and raw_speed > 0:
                    smoothed_speed = float(raw_speed) if (prev_speed is None or prev_speed <= 0) else (0.24 * float(raw_speed) + 0.76 * prev_speed)
                else:
                    smoothed_speed = prev_speed or 0.0

                speed_str = _format_speed(smoothed_speed) if smoothed_speed > 0 else (d.get("_speed_str", "").strip() or "Turbo Engine")
                remaining = max(0, total - downloaded) if total else 0
                eta_str = _format_eta(remaining / smoothed_speed) if (smoothed_speed > 0 and remaining > 0) else d.get("_eta_str", "").strip()
                prev_total = task_data.get("total_bytes", 0) or 0
                prev_dl = task_data.get("downloaded_bytes", 0) or 0
                stable_total = max(prev_total, total)
                stable_dl = max(prev_dl, downloaded) if track_stage == 0 else prev_dl + downloaded

                downloads[task_id].update({
                    "status": "downloading",
                    "progress": pct,
                    "_high_pct": pct,
                    "downloaded_bytes": stable_dl,
                    "total_bytes": max(stable_total, stable_dl),
                    "downloaded_str": _format_size(stable_dl),
                    "total_str": _format_size(max(stable_total, stable_dl)) if max(stable_total, stable_dl) else "Unknown",
                    "_smoothed_speed": smoothed_speed,
                    "speed": speed_str,
                    "eta": eta_str,
                })
        elif d["status"] == "finished":
            with _lock:
                if task_id in downloads:
                    stage = downloads[task_id].get("_track_stage", 0) + 1
                    downloads[task_id]["_track_stage"] = stage
                    high_p = max(downloads[task_id].get("_high_pct", 0), 78 if (stage == 1 and not is_audio_fmt) else 96)
                    downloads[task_id]["_high_pct"] = high_p
                    downloads[task_id]["progress"] = high_p
                    downloads[task_id]["status"] = "processing" if (is_audio_fmt or stage >= 2) else "downloading"
                    downloads[task_id]["filename"] = Path(d["filename"]).name

    u_low = url.lower()
    use_aria2c = any(k in u_low for k in ("youtube.com", "youtu.be", "ytsearch"))
    is_audio_fmt = fmt_l in ("mp3", "m4a", "wav", "audio", "320k", "256k", "192k", "128k")
    opts = {
        **_base_ydl_opts(outtmpl, [progress_hook], allow_aria2c=use_aria2c),
        **_make_format_opts(fmt_l, embed_thumb=embed_thumb),
    }

    def _run_extract_and_finalize(run_opts: dict):
        with yt_dlp.YoutubeDL(run_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if "entries" in info:
                entries = [e for e in (info["entries"] or []) if e]
                if not entries:
                    raise Exception("No matching media entries found")
                info = entries[0]
            filename = ydl.prepare_filename(info)
            if fmt_l in ("mp3", "audio", "320k", "256k", "192k", "128k"):
                filename = str(Path(filename).with_suffix(".mp3"))
            elif fmt_l in ("m4a", "wav"):
                filename = str(Path(filename).with_suffix(f".{fmt_l}"))
            else:
                cand_mp4 = Path(filename).with_suffix(".mp4")
                if cand_mp4.exists():
                    filename = str(cand_mp4)
            final_path = _move_isolated_output(task_dir, Path(filename))
            actual_size = final_path.stat().st_size if final_path.exists() else 0
            _finish_task(task_id, {
                "filename": final_path.name,
                "file_path": str(final_path.resolve()),
                "size_str": _format_size(actual_size),
                "is_audio": is_audio_fmt,
                "title": display_title_override or info.get("title", final_path.name),
                "thumbnail": info.get("thumbnail", ""),
            })

    try:
        _run_extract_and_finalize(opts)
    except Exception as e:
        if "No video formats found" in str(e) and "instagram.com" in u_low:
            shutil.rmtree(task_dir, ignore_errors=True)
            _download_instagram(task_id, url, fmt_l)
            return

        if "No video formats found" in str(e) and ("pinterest." in u_low or "pin.it" in u_low):
            pin_media = _fetch_pinterest_media(url)
            if pin_media and pin_media.get("url"):
                shutil.rmtree(task_dir, ignore_errors=True)
                _download_direct_stream(task_id, pin_media["url"], fmt_l)
                return

        if not _is_task_cancelled(task_id) and "external_downloader" in opts:
            try:
                fallback_opts = dict(opts)
                fallback_opts.pop("external_downloader", None)
                fallback_opts.pop("external_downloader_args", None)
                _run_extract_and_finalize(fallback_opts)
                return
            except Exception as e_fb:
                e = e_fb

        clean_err = _clean_error_message(str(e), url)
        with _lock:
            if task_id in downloads and downloads[task_id].get("status") != "cancelled":
                downloads[task_id].update({
                    "status": "error",
                    "error": clean_err,
                    "progress": 0,
                    "speed": "",
                    "eta": "",
                })
        raise e
    finally:
        shutil.rmtree(task_dir, ignore_errors=True)


def _format_ffmpeg_headers(headers: Optional[dict]) -> str:
    hdrs = dict(headers or {})
    if "User-Agent" not in hdrs:
        hdrs["User-Agent"] = _get_random_user_agent()
    lines = []
    for k, v in hdrs.items():
        ks = str(k).replace("\r", "").replace("\n", "").strip()
        vs = str(v).replace("\r", "").replace("\n", "").strip()
        if ks and vs:
            lines.append(f"{ks}: {vs}\r\n")
    return "".join(lines)


def _download_trimmed_media(task_id: str, url: str, fmt: str, start_time: str, end_time: str):
    """Precision trimmer supporting both progressive and HD DASH video+audio streams."""
    if not _FFMPEG_PATH:
        raise Exception("FFmpeg binary is not installed on server for trimming")

    _update_task(task_id, {
        "status": "downloading",
        "progress": 20,
        "speed": "Virtual Byte-Range Seek",
        "eta": f"Clipping {start_time} - {end_time}",
    })

    # Support Spotify URLs in trim mode via YouTube search target
    resolve_url = _fetch_spotify_metadata(url)["yt_query"] if "spotify.com" in url.lower() else url
    with yt_dlp.YoutubeDL(_info_ydl_opts()) as ydl:
        info = ydl.extract_info(resolve_url, download=False)
        if "entries" in info:
            entries = [e for e in (info["entries"] or []) if e]
            if not entries:
                raise Exception("No matching media entries found for trim")
            info = entries[0]
        title = info.get("title") or "clip"
        formats = info.get("formats") or []

    fmt_l = (fmt or "best").lower()
    is_audio_trim = fmt_l in ("mp3", "m4a", "wav", "audio", "320k", "256k", "192k", "128k")
    audio_kbps = 256 if fmt_l == "256k" else (192 if fmt_l == "192k" else (128 if fmt_l == "128k" else 320))
    target_h = None
    for k, h in (("8k", 4320), ("4320p", 4320), ("4k", 2160), ("2160p", 2160), ("2k", 1440), ("1440p", 1440), ("1080p", 1080), ("720p", 720), ("480p", 480), ("360p", 360)):
        if fmt_l == k or fmt_l == k.rstrip("p"):
            target_h = h
            break

    video_url = None
    video_hdrs = {}
    audio_url = None
    audio_hdrs = {}

    pure_audio = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")]
    audio_formats = pure_audio or [f for f in formats if f.get("acodec") != "none" and f.get("url")]
    audio_formats.sort(key=lambda x: (x.get("abr") or x.get("tbr") or 0), reverse=True)
    if audio_formats:
        audio_url = audio_formats[0]["url"]
        audio_hdrs = audio_formats[0].get("http_headers") or {}

    if not is_audio_trim:
        prog = [f for f in formats if f.get("vcodec") != "none" and f.get("acodec") != "none" and f.get("url")]
        if target_h:
            prog_match = [f for f in prog if (f.get("height") or 0) <= target_h]
        else:
            prog_match = prog
        prog_match.sort(key=lambda x: (x.get("height") or 0, x.get("tbr") or 0), reverse=True)

        v_only = [f for f in formats if f.get("vcodec") != "none" and f.get("url")]
        if target_h:
            v_cand = [f for f in v_only if (f.get("height") or 0) <= target_h]
        else:
            v_cand = v_only
        v_cand.sort(key=lambda x: (x.get("height") or 0, 1 if "avc" in (x.get("vcodec") or "").lower() else 0, x.get("tbr") or 0), reverse=True)

        best_prog_h = prog_match[0].get("height") or 0 if prog_match else 0
        best_v_h = v_cand[0].get("height") or 0 if v_cand else 0
        if v_cand and audio_url and (not prog_match or best_v_h > best_prog_h):
            video_url = v_cand[0]["url"]
            video_hdrs = v_cand[0].get("http_headers") or {}
        elif prog_match:
            video_url = prog_match[0]["url"]
            video_hdrs = prog_match[0].get("http_headers") or {}
            audio_url = None  # Progressive already contains audio

    if not video_url and not audio_url:
        raise Exception("No streamable tracks found to trim")

    safe_title = _clean_filename(title)
    s_clean = start_time.replace(":", ".")
    e_clean = end_time.replace(":", ".")
    ext = "m4a" if fmt_l == "m4a" else ("wav" if fmt_l == "wav" else ("mp3" if is_audio_trim else "mp4"))
    out_file = DOWNLOAD_DIR / f"{safe_title}_Clip_{s_clean}_to_{e_clean}_{task_id[:6]}.{ext}"

    _update_task(task_id, {"status": "processing", "progress": 60, "speed": "FFmpeg Range Cut", "eta": "Finalizing"})

    if ext in ("mp3", "m4a", "wav"):
        src_u = audio_url or video_url
        cmd = [
            _FFMPEG_PATH, "-y", "-rw_timeout", "15000000",
            "-headers", _format_ffmpeg_headers(audio_hdrs or video_hdrs),
            "-ss", start_time, "-to", end_time, "-i", src_u, "-vn",
        ]
        if ext == "wav":
            cmd += ["-c:a", "pcm_s16le", str(out_file.resolve())]
        elif ext == "m4a":
            cmd += ["-c:a", "aac", "-b:a", "256k", str(out_file.resolve())]
        else:
            cmd += ["-c:a", "libmp3lame", "-b:a", f"{audio_kbps}k", str(out_file.resolve())]
    elif audio_url and video_url:
        cmd = [
            _FFMPEG_PATH, "-y", "-rw_timeout", "15000000",
            "-headers", _format_ffmpeg_headers(video_hdrs),
            "-ss", start_time, "-to", end_time, "-i", video_url,
            "-rw_timeout", "15000000",
            "-headers", _format_ffmpeg_headers(audio_hdrs),
            "-ss", start_time, "-to", end_time, "-i", audio_url,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(out_file.resolve()),
        ]
    else:
        cmd = [
            _FFMPEG_PATH, "-y", "-rw_timeout", "15000000",
            "-headers", _format_ffmpeg_headers(video_hdrs),
            "-ss", start_time, "-to", end_time, "-i", video_url,
            "-c", "copy", "-movflags", "+faststart",
            str(out_file.resolve()),
        ]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    _register_proc(task_id, proc)
    try:
        proc.communicate(timeout=300)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)
    finally:
        _unregister_proc(task_id, proc)

    if _is_task_cancelled(task_id):
        out_file.unlink(missing_ok=True)
        raise Exception("Download cancelled by user")

    if (proc.returncode != 0 or not out_file.exists() or out_file.stat().st_size == 0) and ext == "mp4":
        out_file.unlink(missing_ok=True)
        cmd_re = [
            _FFMPEG_PATH, "-y", "-rw_timeout", "15000000",
            "-headers", _format_ffmpeg_headers(video_hdrs),
            "-ss", start_time, "-to", end_time, "-i", video_url,
        ]
        if audio_url:
            cmd_re += [
                "-rw_timeout", "15000000",
                "-headers", _format_ffmpeg_headers(audio_hdrs),
                "-ss", start_time, "-to", end_time, "-i", audio_url,
                "-map", "0:v:0", "-map", "1:a:0",
            ]
        cmd_re += ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_file.resolve())]
        proc2 = subprocess.Popen(cmd_re, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _register_proc(task_id, proc2)
        try:
            proc2.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc2.kill()
            proc2.wait(timeout=3)
        finally:
            _unregister_proc(task_id, proc2)
        if _is_task_cancelled(task_id):
            out_file.unlink(missing_ok=True)
            raise Exception("Download cancelled by user")
        if proc2.returncode != 0:
            out_file.unlink(missing_ok=True)

    if not out_file.exists() or out_file.stat().st_size == 0 or (ext != "mp4" and proc.returncode != 0):
        out_file.unlink(missing_ok=True)
        raise Exception("FFmpeg trimmer was unable to render the selected clip range")

    _finish_task(task_id, {
        "filename": out_file.name,
        "file_path": str(out_file.resolve()),
        "size_str": _format_size(out_file.stat().st_size),
        "is_audio": ext in ("mp3", "m4a", "wav"),
        "title": f"{title} (Clip {start_time}-{end_time})",
        "thumbnail": info.get("thumbnail") or "",
    })


# ──────────────────────────────────────────────────────────────
# MASTER ROUTER DISPATCHER
# ──────────────────────────────────────────────────────────────
def master_download_worker(task_id: str, url: str, fmt: str, start_time: Optional[str] = None, end_time: Optional[str] = None):
    if _is_task_cancelled(task_id):
        return
    try:
        clean_target = _normalize_media_url(url)
        if start_time and end_time:
            _download_trimmed_media(task_id, clean_target, fmt, start_time, end_time)
            return

        url_lower = clean_target.lower()

        yt_post_id = _extract_youtube_post_id(clean_target)
        if yt_post_id:
            _download_youtube_post(task_id, yt_post_id, fmt)
            return

        yt_channel_handle = _extract_youtube_channel_handle(clean_target)
        if yt_channel_handle:
            _download_youtube_channel(task_id, yt_channel_handle, fmt)
            return

        ig_user = _extract_instagram_username(clean_target)
        if ig_user and not _get_instagram_shortcode(clean_target):
            _download_instagram_dp(task_id, ig_user, fmt)
            return

        tw_user = _extract_twitter_username(clean_target)
        if tw_user and "/status/" not in url_lower:
            _download_twitter_dp(task_id, tw_user, fmt)
            return

        if any(d in url_lower for d in ["instagram.com", "instagr.am", "ig.me"]):
            _download_instagram(task_id, clean_target, fmt)
        elif "spotify.com" in url_lower:
            _download_spotify(task_id, clean_target, fmt)
        elif re.search(r"\.(mp4|mkv|webm|mp3|wav|jpg|jpeg|png|zip|pdf)($|\?)", urllib.parse.urlparse(url_lower).path) and not any(k in url_lower for k in ["youtube", "youtu.be", "twitter", "x.com"]):
            try:
                _download_direct_stream(task_id, clean_target, fmt)
            except Exception:
                _download_ytdlp(task_id, clean_target, fmt)
        else:
            _download_ytdlp(task_id, clean_target, fmt)
    except Exception as e:
        if _is_task_cancelled(task_id):
            return
        err = _clean_error_message(str(e), url)
        _update_task(task_id, {"status": "error", "error": err[:350]})


# ──────────────────────────────────────────────────────────────
# REST Endpoints
# ──────────────────────────────────────────────────────────────
_DISPOSABLE_DATA = b"".join([f"DOWNLOADIVO_TEST_CHUNK_{i:06d}_\n".encode("utf-8") * 64 for i in range(3000)])
_DISPOSABLE_SHA256 = hashlib.sha256(_DISPOSABLE_DATA).hexdigest()
_DISPOSABLE_ETAG = '"test-disposable-etag-v1"'

@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    return {
        "status": "healthy",
        "service": "Downloadivo",
        "version": "6.3.0",
        "timestamp": datetime.now().isoformat(),
    }

@app.api_route("/test/disposable-info", methods=["GET", "HEAD"])
def test_disposable_info():
    return {
        "size": len(_DISPOSABLE_DATA),
        "sha256": _DISPOSABLE_SHA256,
        "etag": _DISPOSABLE_ETAG
    }

@app.api_route("/test/disposable-file", methods=["GET", "HEAD"])
def test_disposable_file(request: Request):
    total_len = len(_DISPOSABLE_DATA)
    range_header = request.headers.get("range")
    if range_header and range_header.lower().startswith("bytes="):
        parsed = _parse_byte_range(range_header, total_len)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_len}", "Accept-Ranges": "bytes"},
            )
        start, end = parsed
        chunk = _DISPOSABLE_DATA[start:end+1]
        return Response(
            content=chunk,
            status_code=206,
            media_type="application/octet-stream",
            headers={
                "Content-Range": f"bytes {start}-{end}/{total_len}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(len(chunk)),
                "ETag": _DISPOSABLE_ETAG,
                "Cache-Control": "no-cache",
                "X-Expected-Total-Bytes": str(total_len),
            }
        )
    return Response(
        content=_DISPOSABLE_DATA,
        status_code=200,
        media_type="application/octet-stream",
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(total_len),
            "ETag": _DISPOSABLE_ETAG,
            "Cache-Control": "no-cache",
            "X-Expected-Total-Bytes": str(total_len),
        }
    )

@app.api_route("/test/no-resume-file", methods=["GET", "HEAD"])
def test_no_resume_file(request: Request):
    """Source that deliberately does NOT support Range requests and always returns 200 OK with full file."""
    total_len = len(_DISPOSABLE_DATA)
    return Response(
        content=_DISPOSABLE_DATA,
        status_code=200,
        media_type="application/octet-stream",
        headers={
            "Content-Length": str(total_len),
            "ETag": _DISPOSABLE_ETAG,
            "Cache-Control": "no-cache",
            "X-Expected-Total-Bytes": str(total_len),
        }
    )


@app.api_route("/version", methods=["GET", "HEAD"])
@app.api_route("/api/version", methods=["GET", "HEAD"])
def get_app_version():
    tunnel_url = _get_public_tunnel_url()
    apk_url = f"{tunnel_url}/Downloadivo_v6.3.0.apk" if tunnel_url else "https://downloadivo.onrender.com/Downloadivo_v6.3.0.apk"
    return {
        "version_code": 630,
        "version_name": "6.3.0",
        "min_version_code": 10,
        "apk_url": apk_url,
        "changelog": (
            "- Official YouTube CMAF HLS Adaptive Streaming Engine (0.3s instant start)\n"
            "- Live background prefetch cache + direct-CDN bypass on same WiFi\n"
            "- Instant 0ms Auto / 4K / 2K / 1080p / 720p switching via TrackSelector"
        ),
        "force_update": False,
        "release_date": "2026-12-04",
    }


def _parse_byte_range(range_header: str, total_len: int) -> Optional[Tuple[int, int]]:
    """Parse an HTTP `Range: bytes=start-end` header; returns None if unsatisfiable/invalid."""
    if not range_header or not range_header.lower().startswith("bytes=") or total_len <= 0:
        return None
    spec = range_header[6:].strip().split(",")[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    try:
        if not start_s:
            suffix_len = int(end_s)
            if suffix_len <= 0:
                return None
            start = max(0, total_len - suffix_len)
            end = total_len - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total_len - 1
    except ValueError:
        return None
    if start < 0 or start >= total_len or end < start:
        return None
    return start, min(end, total_len - 1)


def _serve_file_with_range(
    target_path: Path,
    dl_name: str,
    media_type: str,
    request: Optional[Request],
    extra_headers: Optional[Dict[str, str]] = None,
) -> Response:
    """Serve a local file with full HTTP 206 Range + HEAD support."""
    file_size = target_path.stat().st_size
    ext = dl_name.rsplit(".", 1)[-1] if "." in dl_name else target_path.suffix.lstrip(".") or "bin"
    base_stem = dl_name[: -(len(ext) + 1)] if dl_name.lower().endswith(f".{ext.lower()}") else dl_name
    headers = {
        "Content-Disposition": _safe_content_disposition(base_stem, ext),
        "Accept-Ranges": "bytes",
        "X-Expected-Total-Bytes": str(file_size),
    }
    if extra_headers:
        headers.update(extra_headers)

    is_head = bool(request and request.method == "HEAD")
    range_header = request.headers.get("range") if request else None
    if range_header and range_header.lower().startswith("bytes="):
        parsed = _parse_byte_range(range_header, file_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
            )
        start, end = parsed
        length = end - start + 1
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        headers["Content-Length"] = str(length)
        status_code = 206
    else:
        start = 0
        length = file_size
        headers["Content-Length"] = str(file_size)
        status_code = 200

    if is_head:
        return Response(status_code=status_code, media_type=media_type, headers=headers)

    resolved_str = str(target_path.resolve())

    def iter_file_slice():
        remaining = length
        with open(resolved_str, "rb") as f:
            if start > 0:
                f.seek(start)
            while remaining > 0:
                chunk = f.read(min(262144, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(iter_file_slice(), status_code=status_code, media_type=media_type, headers=headers)


@app.api_route("/Downloadivo_v6.3.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.3.0.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.2.1.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.2.1.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.2.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.2.0.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.1.1.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.1.1.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.1.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.1.0.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.9.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.9.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.8.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.8.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.7.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.7.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.6.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.6.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.5.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.5.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.4.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.4.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.3.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.3.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.2.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.2.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.0.1.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.1.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo_v6.apk", methods=["GET", "HEAD"])
@app.api_route("/Downloadivo-v6.0.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo.apk", methods=["GET", "HEAD"])
@app.api_route("/api/downloadivo.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v6.0.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v5.2.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v5.1.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v5.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v4.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v3.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v2.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v1.0.apk", methods=["GET", "HEAD"])
@app.api_route("/downloadivo-v5.0.0.apk", methods=["GET", "HEAD"])
def download_app_apk(request: Request):
    apk_paths = [
        Path(__file__).parent / "Downloadivo_v6.3.0.apk",
        ASSETS_DIR / "Downloadivo_v6.3.0.apk",
        Path(__file__).parent / "Downloadivo_v6.2.1.apk",
        ASSETS_DIR / "Downloadivo_v6.2.1.apk",
        Path(__file__).parent / "Downloadivo_v6.2.0.apk",
        ASSETS_DIR / "Downloadivo_v6.2.0.apk",
        Path(__file__).parent / "Downloadivo_v6.1.1.apk",
        ASSETS_DIR / "Downloadivo_v6.1.1.apk",
        Path(__file__).parent / "Downloadivo_v6.1.0.apk",
        ASSETS_DIR / "Downloadivo_v6.1.0.apk",
        Path(__file__).parent / "Downloadivo_v6.0.9.apk",
        ASSETS_DIR / "Downloadivo_v6.0.9.apk",
        Path(__file__).parent / "Downloadivo_v6.0.8.apk",
        ASSETS_DIR / "Downloadivo_v6.0.8.apk",
        Path(__file__).parent / "Downloadivo_v6.0.7.apk",
        ASSETS_DIR / "Downloadivo_v6.0.7.apk",
        Path(__file__).parent / "Downloadivo_v6.0.6.apk",
        ASSETS_DIR / "Downloadivo_v6.0.6.apk",
        Path(__file__).parent / "Downloadivo_v6.0.5.apk",
        ASSETS_DIR / "Downloadivo_v6.0.5.apk",
        Path(__file__).parent / "Downloadivo_v6.0.4.apk",
        ASSETS_DIR / "Downloadivo_v6.0.4.apk",
        Path(__file__).parent / "Downloadivo_v6.0.3.apk",
        Path(__file__).parent / "downloadivo.apk",
        ASSETS_DIR / "downloadivo.apk",
    ]
    for p in apk_paths:
        if p.exists() and p.stat().st_size > 1_000_000:
            return _serve_file_with_range(
                p,
                "Downloadivo_v6.3.0.apk",
                "application/vnd.android.package-archive",
                request,
                extra_headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )
    raise HTTPException(status_code=404, detail="APK build in progress")


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index():
    html_file = Path(__file__).parent / "index.html"
    if not html_file.exists():
        raise HTTPException(status_code=404, detail="Web UI not found")
    with open(html_file, encoding="utf-8") as f:
        return f.read()


@app.get("/onboarding", response_class=HTMLResponse)
def get_onboarding():
    html_file = Path(__file__).parent / "onboarding.html"
    if not html_file.exists():
        raise HTTPException(status_code=404, detail="Onboarding page not packaged")
    with open(html_file, encoding="utf-8") as f:
        return f.read()


@app.get("/system-info")
def system_info(request: Request):
    is_remote = _is_remote_request(request)
    is_localhost = not is_remote
    client_ip = _get_real_client_ip(request)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    total, used, free = shutil.disk_usage(DOWNLOAD_DIR)
    files = [f for f in DOWNLOAD_DIR.glob("*") if f.is_file() and not f.name.endswith(".gitkeep") and not f.name.startswith(".")]
    consumed = sum(f.stat().st_size for f in files)
    public_url = _get_public_tunnel_url()

    has_bgutil = False
    try:
        import importlib.util
        has_bgutil = importlib.util.find_spec("yt_dlp_plugins.extractor.getpot_bgutil") is not None
    except Exception:
        pass

    return {
        "download_dir": str(DOWNLOAD_DIR),
        "disk_free": _format_size(free),
        "disk_total": _format_size(total),
        "downloads_count": len(files),
        "downloads_size": _format_size(consumed),
        "deno_available": bool(_DENO_PATH),
        "node_available": bool(_NODE_PATH),
        "js_runtime_available": bool(_DENO_PATH or _NODE_PATH),
        "ffmpeg_available": bool(_FFMPEG_PATH),
        "aria2c_available": bool(_ARIA2C_PATH),
        "cookies_configured": bool(_get_cookie_file()),
        "proxy_configured": bool(_get_proxy_url()),
        "bgutil_pot_available": has_bgutil,
        "ytdlp_version": yt_dlp.version.__version__,
        "is_localhost": is_localhost,
        "is_remote": is_remote,
        "is_cloud": IS_CLOUD_ENV,
        "client_ip": client_ip,
        "public_url": public_url,
    }


@app.post("/system/update-ytdlp")
def manual_update_ytdlp(request: Request):
    if _is_remote_request(request):
        raise HTTPException(status_code=403, detail="Admin updates are restricted to localhost.")
    ok, msg = _update_ytdlp()
    return {
        "success": ok,
        "message": msg[:400],
        "current_version": yt_dlp.version.__version__,
    }


@app.api_route("/tunnel", methods=["GET", "POST"])
@app.api_route("/api/endpoint", methods=["GET", "POST"])
def get_tunnel_endpoint():
    tunnel = _get_public_tunnel_url()
    return {
        "tunnel_url": tunnel,
        "direct_stream_url": tunnel,
        "active": bool(tunnel),
        "public_url": tunnel,
    }


@app.api_route("/info", methods=["GET", "POST"])
async def get_info(request: Request, url: Optional[str] = None):
    client_ip = _get_real_client_ip(request)
    if not _check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="Too many preview requests. Please wait a moment.")

    target_url = url
    if not target_url and request.method == "POST":
        try:
            raw_body = await request.body()
            if raw_body:
                parsed_b = json.loads(raw_body.decode("utf-8", errors="ignore"))
                if isinstance(parsed_b, dict):
                    target_url = parsed_b.get("url")
        except Exception:
            pass
    if not target_url:
        target_url = request.query_params.get("url")

    if not target_url:
        raise HTTPException(status_code=400, detail="URL is required")

    is_remote = _is_remote_request(request)
    include_related = request.query_params.get("include_related") == "1"
    return await asyncio.to_thread(_resolve_media_info, target_url, is_remote, include_related)


def _resolve_media_info(target_url: str, is_remote: bool, include_related: bool = False):
    extracted_in = _extract_urls(target_url)
    clean_input = extracted_in[0] if extracted_in else target_url.strip()
    if not _is_ssrf_safe_url(clean_input, is_remote):
        raise HTTPException(status_code=400, detail="Restricted target URL: Private network access not allowed.")

    target_url = _normalize_media_url(clean_input)
    url = target_url
    if not _is_ssrf_safe_url(url, is_remote):
        raise HTTPException(status_code=400, detail="Restricted target URL: Private network access not allowed.")
    url_lower = url.lower()

    cache_prefix = "RESP:REL:" if include_related else "RESP:"
    cached_resp = _get_cached_info(f"{cache_prefix}{url}") or _get_cached_info(f"{cache_prefix}{clean_input}")
    if cached_resp:
        return cached_resp

    # 0. YouTube Community Post
    yt_post_id = _extract_youtube_post_id(url)
    if yt_post_id:
        post_data = _fetch_youtube_post(yt_post_id)
        if post_data:
            img_cnt = post_data.get("image_count", 0)
            author = post_data.get("author", "YouTube Creator")
            duration_str = f"{img_cnt} Photos (Post)" if img_cnt > 1 else ("1 Photo (Post)" if img_cnt == 1 else "Text Post")
            res_list = [f"Original HD ({img_cnt} Photos + ZIP)"] if img_cnt > 1 else ["Original HD (Post Image)"]
            return {
                "title": post_data.get("title") or f"Community Post by {author}",
                "thumbnail": post_data.get("thumbnail") or "",
                "duration": duration_str,
                "uploader": f"{author} (YouTube Post)",
                "extractor": "YouTube Community Post",
                "is_youtube": True,
                "is_8k": False,
                "is_4k": False,
                "is_post": True,
                "resolutions": res_list,
                "tunnel_url": _get_public_tunnel_url(),
                "direct_stream_url": _get_public_tunnel_url(),
            }

    # 0.1 YouTube Channel Branding (Avatar & Banner)
    yt_channel_handle = _extract_youtube_channel_handle(url)
    if yt_channel_handle:
        ch_data = _fetch_youtube_channel(yt_channel_handle)
        if ch_data:
            return {
                "title": f"{ch_data['title']} (YouTube Channel)",
                "thumbnail": ch_data["avatar_hd"] or ch_data["banner_hd"],
                "duration": "Channel Branding",
                "uploader": ch_data["handle"],
                "extractor": "YouTube Channel Art",
                "is_youtube": True,
                "is_8k": False,
                "is_4k": False,
                "is_channel": True,
                "resolutions": ["Channel Avatar (DP HD)", "Channel Banner (2560x1440 HD)", "Both (Avatar + Banner ZIP)"],
                "tunnel_url": _get_public_tunnel_url(),
                "direct_stream_url": _get_public_tunnel_url(),
            }

    # 0.2 Instagram Profile DP
    ig_user = _extract_instagram_username(url)
    if ig_user and not _get_instagram_shortcode(url):
        dp_data = _fetch_instagram_profile(ig_user)
        if dp_data:
            return {
                "title": f"{dp_data['full_name']} (@{dp_data['username']})",
                "thumbnail": dp_data["hd_pic"],
                "duration": f"{dp_data['followers_str']} Followers",
                "uploader": f"@{dp_data['username']} ({dp_data['verified_str']})",
                "extractor": "Instagram Profile DP",
                "is_youtube": False,
                "is_8k": False,
                "is_4k": False,
                "is_profile": True,
                "resolutions": ["Original HD (Profile Picture DP)"],
                "tunnel_url": _get_public_tunnel_url(),
                "direct_stream_url": _get_public_tunnel_url(),
            }

    # 0.3 Twitter / X Profile DP
    tw_user = _extract_twitter_username(url)
    if tw_user and "/status/" not in url_lower:
        tw_data = _fetch_twitter_profile(tw_user)
        if tw_data:
            return {
                "title": f"@{tw_data['username']} (Twitter / X Profile)",
                "thumbnail": tw_data["pic_hd"],
                "duration": "Twitter / X Profile",
                "uploader": f"@{tw_data['username']}",
                "extractor": "Twitter / X DP",
                "is_youtube": False,
                "is_8k": False,
                "is_4k": False,
                "is_profile": True,
                "resolutions": ["Original HD (Profile Picture DP)"],
                "tunnel_url": _get_public_tunnel_url(),
                "direct_stream_url": _get_public_tunnel_url(),
            }

    # 1. Instagram fast inspector
    if "instagram.com" in url_lower:
        try:
            with yt_dlp.YoutubeDL(_info_ydl_opts()) as ydl:
                info = ydl.extract_info(url, download=False)
            _set_cached_info(url, info)
            if clean_input != url:
                _set_cached_info(clean_input, info)

            entries = info.get("entries") or [info]
            count = len(entries)
            is_carousel = count > 1
            has_video = any(len(e.get("formats", [])) > 0 for e in entries)
            author = info.get("uploader") or info.get("channel") or ""
            uploader_str = f"@{author}" if author else "Instagram"

            title = info.get("title") or ""
            if not title or title.startswith("Video by") or title.startswith("Post by"):
                title = (info.get("description") or "")[:80].strip() or f"Post by {uploader_str}"
            if is_carousel:
                title = f"{title} ({count} items)"

            first_entry = entries[0]
            thumbs = first_entry.get("thumbnails", [])
            thumb = thumbs[-1]["url"] if thumbs else (info.get("thumbnail") or "")
            duration_str = f"{count} items" if is_carousel else ("Reel" if has_video else "Photo")
            resolutions = ["1080p Full HD"] if has_video else [f"Original HD ({count} Photos)"]

            resp_data = {
                "title": title,
                "thumbnail": thumb,
                "duration": duration_str,
                "uploader": uploader_str,
                "extractor": "Instagram",
                "media_kind": "carousel" if is_carousel else ("video" if has_video else "image"),
                "is_youtube": False,
                "is_8k": False,
                "is_4k": False,
                "is_carousel": is_carousel,
                "item_count": count,
                "has_video": has_video,
                "resolutions": resolutions,
                "format_sizes": {"1080p": "1080p Full HD", "best": "Best Quality"},
                "tunnel_url": _get_public_tunnel_url(),
                "direct_stream_url": _get_public_tunnel_url(),
            }
            _set_cached_info(f"{cache_prefix}{url}", resp_data)
            if clean_input != url:
                _set_cached_info(f"{cache_prefix}{clean_input}", resp_data)
            return resp_data
        except Exception:
            shortcode = _get_instagram_shortcode(url)
            if shortcode:
                try:
                    loader = _new_instaloader()
                    post = instaloader.Post.from_shortcode(loader.context, shortcode)
                    owner = post.owner_username or "user"
                    title = post.caption[:80] if post.caption else f"Instagram Post by @{owner}"
                    return {
                        "title": title,
                        "thumbnail": post.url,
                        "duration": "Reel" if post.is_video else f"Photo ({post.mediacount} items)",
                        "uploader": f"@{owner}",
                        "extractor": "Instagram",
                        "is_youtube": False,
                        "is_8k": False,
                        "is_4k": False,
                        "is_carousel": post.mediacount > 1,
                        "item_count": post.mediacount,
                        "has_video": post.is_video,
                        "resolutions": ["1080p HD"],
                        "tunnel_url": _get_public_tunnel_url(),
                        "direct_stream_url": _get_public_tunnel_url(),
                    }
                except Exception:
                    pass

    # 2. Spotify fast inspector
    if "spotify.com" in url_lower:
        sp_meta = _fetch_spotify_metadata(url)
        sp_dur_sec = sp_meta.get("duration") or 0
        sp_dur_str = _format_video_duration(sp_dur_sec) or "Track"
        sp_sizes = {}
        sp_bytes = {}
        for kbps_lbl, fmt_k in ((320, "mp3"), (320, "320k"), (256, "256k"), (192, "192k"), (128, "128k")):
            if sp_dur_sec:
                b = int(kbps_lbl * 1000 * sp_dur_sec / 8)
                sp_bytes[fmt_k] = b
                sp_sizes[fmt_k] = _format_size(b)
            else:
                sp_sizes[fmt_k] = f"{kbps_lbl}kbps MP3"
        sp_sizes["m4a"] = _format_size(int(160000 * sp_dur_sec / 8)) if sp_dur_sec else "Lossless M4A"
        sp_sizes["wav"] = _format_size(int(1411000 * sp_dur_sec / 8)) if sp_dur_sec else "Studio WAV"
        resp_sp = {
            "title": sp_meta["title"],
            "thumbnail": sp_meta["thumbnail"],
            "duration": sp_dur_str,
            "uploader": sp_meta["artist"],
            "extractor": "Spotify",
            "media_kind": "audio",
            "is_audio": True,
            "resolutions": ["320kbps MP3", "192kbps MP3", "128kbps M4A"],
            "format_sizes": sp_sizes,
            "format_sizes_bytes": sp_bytes,
            "tunnel_url": _get_public_tunnel_url(),
            "direct_stream_url": _get_public_tunnel_url(),
        }
        _set_cached_info(f"{cache_prefix}{url}", resp_sp)
        return resp_sp

    # 3. Standard yt-dlp inspector (+ Pinterest image pin fallback)
    try:
        with yt_dlp.YoutubeDL(_info_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
            if "entries" in info:
                entries = [e for e in (info["entries"] or []) if e]
                if not entries:
                    raise Exception("No matching media found")
                info = entries[0]

            _set_cached_info(url, info)
            if clean_input != url:
                _set_cached_info(clean_input, info)

            formats = info.get("formats") or []
            duration = info.get("duration") or 0

            audio_fmts = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none"]
            best_a_size = 0
            if audio_fmts:
                audio_fmts.sort(key=lambda x: x.get("abr") or 0, reverse=True)
                best_a_size = audio_fmts[0].get("filesize") or audio_fmts[0].get("filesize_approx") or (128000 * duration / 8)

            heights = set()
            format_sizes = {}
            for f in formats:
                h = f.get("height")
                if h and isinstance(h, int) and h >= 144:
                    heights.add(h)
                    sz = f.get("filesize") or f.get("filesize_approx") or 0
                    if not sz or sz <= 0:
                        tbr = f.get("tbr") or ((f.get("vbr") or 0) + (f.get("abr") or 128))
                        if tbr and duration and duration > 0:
                            sz = int(tbr * 1000 * duration / 8)
                        elif duration and duration > 0:
                            sz = int(_STANDARD_BITRATES.get(h, 2500) * 1000 * duration / 8)
                        else:
                            sz = _STANDARD_DEFAULT_MB.get(h, 45) * 1024 * 1024
                    if f.get("acodec") == "none":
                        sz += best_a_size
                    if str(h) not in format_sizes or sz > format_sizes[str(h)]["bytes"]:
                        lbl = f"{sz / (1024 * 1024 * 1024):.2f} GB" if sz >= 1024**3 else (f"{sz / (1024 * 1024):.1f} MB" if sz >= 1024**2 else f"{sz / 1024:.0f} KB")
                        format_sizes[str(h)] = {"bytes": sz, "label": lbl}

            max_avail_h = max(heights) if heights else 720
            for std_h, std_kbps in _STANDARD_BITRATES.items():
                if std_h <= max_avail_h and str(std_h) not in format_sizes:
                    calc_sz = int(std_kbps * 1000 * duration / 8) if (duration and duration > 0) else _STANDARD_DEFAULT_MB.get(std_h, 45) * 1024 * 1024
                    calc_lbl = f"{calc_sz / (1024 * 1024 * 1024):.2f} GB" if calc_sz >= 1024**3 else (f"{calc_sz / (1024 * 1024):.1f} MB" if calc_sz >= 1024**2 else f"{calc_sz / 1024:.0f} KB")
                    format_sizes[str(std_h)] = {"bytes": calc_sz, "label": calc_lbl}

            sorted_resolutions = sorted(list(heights), reverse=True)
            extractor = (info.get("extractor_key") or "Web").capitalize()
            is_youtube = "youtube" in url_lower or "youtu.be" in url_lower
            is_8k = 4320 in heights or any((f.get("height") or 0) >= 4320 for f in formats)
            is_4k = 2160 in heights or any((f.get("height") or 0) >= 2160 for f in formats)

            for kbps_val, fk in ((320, "mp3"), (320, "320k"), (256, "256k"), (192, "192k"), (128, "128k")):
                k_bytes = int(kbps_val * 1000 * duration / 8) if duration else (best_a_size or int(kbps_val * 25 * 1024))
                k_lbl = f"{k_bytes / (1024**3):.2f} GB" if k_bytes >= 1024**3 else f"{k_bytes / (1024**2):.1f} MB"
                format_sizes[fk] = {"bytes": k_bytes, "label": k_lbl}

            m4a_bytes = best_a_size if best_a_size else (160000 * duration / 8 if duration else 5 * 1024 * 1024)
            m4a_lbl = f"{m4a_bytes / (1024**3):.2f} GB" if m4a_bytes >= 1024**3 else f"{m4a_bytes / (1024**2):.1f} MB"
            format_sizes["m4a"] = {"bytes": m4a_bytes, "label": m4a_lbl}

            wav_bytes = (1411000 * duration / 8) if duration else 35 * 1024 * 1024
            wav_lbl = f"{wav_bytes / (1024**3):.2f} GB" if wav_bytes >= 1024**3 else f"{wav_bytes / (1024**2):.1f} MB"
            format_sizes["wav"] = {"bytes": wav_bytes, "label": wav_lbl}

            for k_src, aliases in (("4320", ("8k", "4320p")), ("2160", ("4k", "2160p")), ("1440", ("1440p", "2k")), ("1080", ("1080p",)), ("720", ("720p",)), ("480", ("480p",)), ("360", ("360p",))):
                if k_src in format_sizes:
                    for al in aliases:
                        format_sizes[al] = format_sizes[k_src]

            best_fmt = format_sizes.get("8k") or format_sizes.get("2160p") or format_sizes.get("1440p") or format_sizes.get("1080p") or format_sizes.get("720p") or format_sizes.get("360p")
            if best_fmt:
                format_sizes["best"] = best_fmt

            clean_sizes = {k: v["label"] for k, v in format_sizes.items()}
            format_bytes_map = {k: int(v["bytes"]) for k, v in format_sizes.items() if "bytes" in v and v["bytes"]}

            related_feed = []
            if include_related:
                uploader_name = info.get("uploader") or info.get("channel") or ""
                video_title = info.get("title") or ""
                search_query = f"{uploader_name} {video_title}".strip()
                if search_query:
                    try:
                        with yt_dlp.YoutubeDL({"extract_flat": True, "quiet": True}) as rel_ydl:
                            rel_res = rel_ydl.extract_info(f"ytsearch6:{search_query[:40]}", download=False)
                            for re_entry in rel_res.get("entries", []):
                                re_id = re_entry.get("id")
                                if re_id and re_id != info.get("id"):
                                    thumb = re_entry.get("thumbnails", [{}])[-1].get("url", "") if re_entry.get("thumbnails") else ""
                                    related_feed.append({
                                        "title": re_entry.get("title", ""),
                                        "url": f"https://www.youtube.com/watch?v={re_id}",
                                        "thumbnail": thumb,
                                        "uploader": re_entry.get("uploader") or uploader_name or "Creator",
                                        "duration": _format_video_duration(re_entry.get("duration")) or _format_video_duration(re_entry.get("duration_string")),
                                    })
                    except Exception:
                        pass

            audio_tracks = []
            seen_audio_langs = set()
            for f in formats:
                if f.get("acodec") != "none" and f.get("vcodec") == "none":
                    a_lang = f.get("language") or ""
                    a_id = f.get("format_id") or ""
                    a_label = f.get("format_note") or a_lang or "Original Audio"
                    if a_label and a_label not in seen_audio_langs:
                        seen_audio_langs.add(a_label)
                        audio_tracks.append({"id": a_id, "language": a_lang, "label": a_label})
            if not audio_tracks:
                audio_tracks = [{"id": "default", "language": "default", "label": "Default Audio"}]

            res_dict = {
                "title": info.get("title", "Untitled Media"),
                "thumbnail": info.get("thumbnail", ""),
                "duration": _format_video_duration(info.get("duration")) or _format_video_duration(info.get("duration_string")),
                "uploader": info.get("uploader") or info.get("channel") or "Unknown Author",
                "extractor": extractor,
                "media_kind": "video",
                "is_youtube": is_youtube,
                "is_8k": is_8k,
                "is_4k": is_4k,
                "resolutions": sorted_resolutions,
                "format_sizes": clean_sizes,
                "format_sizes_bytes": format_bytes_map,
                "audio_tracks": audio_tracks,
                "related_feed": related_feed,
                "tunnel_url": _get_public_tunnel_url(),
                "direct_stream_url": _get_public_tunnel_url(),
            }
            _set_cached_info(f"{cache_prefix}{url}", res_dict)
            if clean_input != url:
                _set_cached_info(f"{cache_prefix}{clean_input}", res_dict)
            return res_dict
    except Exception as e:
        if "No video formats found" in str(e) and ("pinterest." in url_lower or "pin.it" in url_lower):
            pin = _fetch_pinterest_media(url)
            if pin:
                resp_pin = {
                    "title": pin["title"],
                    "thumbnail": pin["thumbnail"],
                    "duration": "Pin Media" if pin["type"] == "video" else "HD Photo",
                    "uploader": "Pinterest",
                    "extractor": "Pinterest",
                    "is_youtube": False,
                    "is_8k": False,
                    "is_4k": False,
                    "resolutions": ["Original HD"] if pin["type"] == "image" else ["1080p Full HD"],
                    "format_sizes": {"best": "Original HD"},
                    "tunnel_url": _get_public_tunnel_url(),
                    "direct_stream_url": _get_public_tunnel_url(),
                }
                _set_cached_info(f"RESP:{url}", resp_pin)
                return resp_pin

        err = _clean_error_message(str(e), url)
        raise HTTPException(status_code=400, detail=err)


@app.post("/download")
def start_download(req: DownloadRequest, request: Request):
    client_ip = _get_real_client_ip(request)
    if not _check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="Too many download requests. Please wait a moment.")

    extracted = _extract_urls(req.url)
    raw_url = extracted[0] if extracted else req.url.strip()
    is_remote = _is_remote_request(request)
    if not raw_url or not _is_ssrf_safe_url(raw_url, is_remote):
        raise HTTPException(status_code=400, detail="Please provide a valid, safe public media URL")
    target_url = _normalize_media_url(raw_url)
    if not _is_ssrf_safe_url(target_url, is_remote):
        raise HTTPException(status_code=400, detail="Please provide a valid, safe public media URL")
    task_id = _create_task(target_url, req.format)
    _executor.submit(_run_task_worker, task_id, target_url, req.format, req.start_time, req.end_time)
    return {"task_id": task_id}


def _stream_image_or_bytes(data_bytes: bytes, filename: str, ext: str, media_type: str, is_head: bool, request: Optional[Request] = None) -> Response:
    total_len = len(data_bytes)
    headers = {
        "Content-Disposition": _safe_content_disposition(filename, ext),
        "Accept-Ranges": "bytes",
        "X-Expected-Total-Bytes": str(total_len),
    }
    range_header = request.headers.get("range") if request else None
    if range_header and range_header.lower().startswith("bytes="):
        parsed = _parse_byte_range(range_header, total_len)
        if parsed is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total_len}", "Accept-Ranges": "bytes"})
        start, end = parsed
        slice_bytes = data_bytes[start:end + 1]
        headers["Content-Range"] = f"bytes {start}-{end}/{total_len}"
        headers["Content-Length"] = str(len(slice_bytes))
        if is_head:
            return Response(status_code=206, media_type=media_type, headers=headers)
        return Response(content=slice_bytes, status_code=206, media_type=media_type, headers=headers)

    headers["Content-Length"] = str(total_len)
    if is_head:
        return Response(status_code=200, media_type=media_type, headers=headers)
    return Response(content=data_bytes, status_code=200, media_type=media_type, headers=headers)


# Pooled upstream session & short-lived track tokens for zero-ffmpeg ExoPlayer MergingMediaSource streaming
import requests as _req_lib
from requests.adapters import HTTPAdapter as _HTTPAdapter

_UPSTREAM_SESSION = _req_lib.Session()
_UPSTREAM_ADAPTER = _HTTPAdapter(pool_connections=32, pool_maxsize=64)
_UPSTREAM_SESSION.mount("https://", _UPSTREAM_ADAPTER)
_UPSTREAM_SESSION.mount("http://", _UPSTREAM_ADAPTER)

_STREAM_TOKENS: "OrderedDict[str, dict]" = OrderedDict()
_STREAM_TOKEN_LOCK = threading.Lock()
_STREAM_TOKEN_TTL = 21600.0  # 6 hours

# Official YouTube CMAF HLS playlist & segment prefetch cache (0.3s startup + 0ms prefetched segment hits)
_HLS_TOKENS: "OrderedDict[str, dict]" = OrderedDict()
_HLS_TEXT_CACHE: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()
_HLS_SEG_TOKENS: "OrderedDict[str, dict]" = OrderedDict()
_HLS_SEG_CACHE: "OrderedDict[str, Tuple[float, bytes]]" = OrderedDict()
_HLS_INFLIGHT: Dict[str, concurrent.futures.Future] = {}
_HLS_LOCK = threading.Lock()
_HLS_PREFETCH_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=6)


def _register_hls_playlist_token(url_str: str, headers: dict, kind: str = "variant") -> str:
    tok = secrets.token_urlsafe(20)
    now = time.time()
    with _HLS_LOCK:
        while len(_HLS_TOKENS) >= 1200:
            _HLS_TOKENS.popitem(last=False)
        _HLS_TOKENS[tok] = {"url": url_str, "headers": dict(headers), "kind": kind, "created_at": now}
    return tok


def _register_hls_seg_token(url_str: str, headers: dict) -> str:
    tok = secrets.token_urlsafe(20)
    now = time.time()
    with _HLS_LOCK:
        while len(_HLS_SEG_TOKENS) >= 24000:
            _HLS_SEG_TOKENS.popitem(last=False)
        _HLS_SEG_TOKENS[tok] = {"url": url_str, "headers": dict(headers), "next": None, "created_at": now}
    return tok


def _fetch_hls_seg_bytes(seg_tok: str) -> bytes:
    with _HLS_LOCK:
        cached = _HLS_SEG_CACHE.get(seg_tok)
        if cached and (time.time() - cached[0] < 600.0):
            _HLS_SEG_CACHE.move_to_end(seg_tok)
            return cached[1]
        meta = _HLS_SEG_TOKENS.get(seg_tok)
    if not meta:
        raise KeyError("HLS segment token missing")

    with _UPSTREAM_SESSION.get(meta["url"], timeout=(10, 20), headers=meta["headers"]) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"Segment HTTP {r.status_code}")
        data = r.content

    with _HLS_LOCK:
        _HLS_SEG_CACHE[seg_tok] = (time.time(), data)
        _HLS_SEG_CACHE.move_to_end(seg_tok)
        while len(_HLS_SEG_CACHE) > 48:
            _HLS_SEG_CACHE.popitem(last=False)
    return data


def _trigger_hls_prefetch(seg_tok: Optional[str], depth: int = 2) -> None:
    cur = seg_tok
    for _ in range(depth):
        if not cur:
            break
        with _HLS_LOCK:
            already = cur in _HLS_SEG_CACHE or cur in _HLS_INFLIGHT
            nxt = (_HLS_SEG_TOKENS.get(cur) or {}).get("next")
            if not already and cur in _HLS_SEG_TOKENS:
                fut = _HLS_PREFETCH_POOL.submit(_fetch_hls_seg_bytes, cur)
                _HLS_INFLIGHT[cur] = fut
                fut.add_done_callback(lambda _, t=cur: _HLS_INFLIGHT.pop(t, None))
        cur = nxt


def _fetch_and_rewrite_hls_playlist(tok: str) -> str:
    with _HLS_LOCK:
        cached = _HLS_TEXT_CACHE.get(tok)
        if cached and (time.time() - cached[0] < 900.0):
            return cached[1]
        meta = _HLS_TOKENS.get(tok)
    if not meta:
        raise HTTPException(status_code=404, detail="HLS playlist expired")

    with _UPSTREAM_SESSION.get(meta["url"], timeout=12, headers=meta["headers"]) as r:
        if r.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"HLS upstream HTTP {r.status_code}")
        raw_txt = r.text

    kind = meta["kind"]
    hdrs = meta["headers"]
    out_lines: List[str] = []
    seg_order: List[str] = []

    if kind == "master":
        def _repl_sub(m):
            sub_u = m.group(1)
            if sub_u.startswith("http"):
                st = _register_hls_playlist_token(sub_u, hdrs, kind="variant")
                return f'URI="/hls/variant/{st}.m3u8"'
            return m.group(0)

        for line in raw_txt.splitlines():
            s = line.strip()
            if s.startswith("#EXT-X-MEDIA") and 'URI="' in s:
                out_lines.append(re.sub(r'URI="([^"]+)"', _repl_sub, line))
            elif s.startswith("http://") or s.startswith("https://"):
                st = _register_hls_playlist_token(s, hdrs, kind="variant")
                out_lines.append(f"/hls/variant/{st}.m3u8")
            else:
                out_lines.append(line)
    else:
        def _repl_map(m):
            seg_u = m.group(1)
            if seg_u.startswith("http"):
                st = _register_hls_seg_token(seg_u, hdrs)
                seg_order.append(st)
                return f'URI="/hls/seg/{st}"'
            return m.group(0)

        for line in raw_txt.splitlines():
            s = line.strip()
            if s.startswith("#EXT-X-MAP") and 'URI="' in s:
                out_lines.append(re.sub(r'URI="([^"]+)"', _repl_map, line))
            elif s.startswith("http://") or s.startswith("https://"):
                st = _register_hls_seg_token(s, hdrs)
                seg_order.append(st)
                out_lines.append(f"/hls/seg/{st}")
            else:
                out_lines.append(line)

        with _HLS_LOCK:
            for idx in range(len(seg_order) - 1):
                if seg_order[idx] in _HLS_SEG_TOKENS:
                    _HLS_SEG_TOKENS[seg_order[idx]]["next"] = seg_order[idx + 1]

        if seg_order:
            _trigger_hls_prefetch(seg_order[0], depth=min(3, len(seg_order)))

    rewritten = "\n".join(out_lines) + "\n"
    with _HLS_LOCK:
        _HLS_TEXT_CACHE[tok] = (time.time(), rewritten)
        while len(_HLS_TEXT_CACHE) > 400:
            _HLS_TEXT_CACHE.popitem(last=False)
    return rewritten


@app.api_route("/hls/master/{token}.m3u8", methods=["GET", "HEAD"])
def get_hls_master(token: str):
    txt = _fetch_and_rewrite_hls_playlist(token)
    return Response(content=txt, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@app.api_route("/hls/variant/{token}.m3u8", methods=["GET", "HEAD"])
def get_hls_variant(token: str):
    txt = _fetch_and_rewrite_hls_playlist(token)
    return Response(content=txt, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@app.api_route("/hls/seg/{token}", methods=["GET", "HEAD"])
def get_hls_segment(token: str, request: Request):
    with _HLS_LOCK:
        inflight = _HLS_INFLIGHT.get(token)
        nxt = (_HLS_SEG_TOKENS.get(token) or {}).get("next")
    try:
        data = inflight.result(timeout=20) if inflight else _fetch_hls_seg_bytes(token)
    except KeyError:
        raise HTTPException(status_code=404, detail="HLS segment expired")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"HLS segment failed: {str(e)[:80]}")
    if nxt:
        _trigger_hls_prefetch(nxt, depth=2)
    return Response(
        content=b"" if request.method == "HEAD" else data,
        media_type="video/mp4",
        headers={"Content-Length": str(len(data)), "Cache-Control": "no-store"},
    )


def _is_direct_http_fmt(f: dict) -> bool:
    url_s = (f.get("url") or "").lower()
    proto = (f.get("protocol") or "").lower()
    if not url_s or not (url_s.startswith("https://") or url_s.startswith("http://")):
        return False
    if proto and proto not in ("https", "http"):
        return False
    if ".m3u8" in url_s or "/manifest/hls" in url_s or "/hls_playlist" in url_s:
        return False
    return True


def _codec_compat_rank(vcodec: str) -> int:
    vc = (vcodec or "").lower()
    if "avc" in vc or "h264" in vc:
        return 3
    if "vp9" in vc or "vp09" in vc:
        return 2
    if "av01" in vc or "av1" in vc:
        return 1
    return 0


def _v_playback_score(f: dict) -> tuple:
    h = f.get("height") or 0
    is_direct = 1 if _is_direct_http_fmt(f) else 0
    codec_rank = _codec_compat_rank(f.get("vcodec") or "")
    tbr = f.get("tbr") or 0
    return (h, is_direct, codec_rank, tbr)


def _select_playback_streams(
    formats: list,
    fmt_lower: str,
    audio_lang: Optional[str],
    is_youtube: bool,
    is_online_play: bool,
    allow_ffmpeg: bool = True,
) -> tuple:
    video_fmts = sorted([f for f in formats if f.get("vcodec") != "none" and f.get("url")], key=_v_playback_score)
    audio_fmts = sorted(
        [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")],
        key=lambda x: (1 if _is_direct_http_fmt(x) else 0, x.get("abr") or x.get("tbr") or 0),
    )
    if not audio_fmts:
        audio_fmts = sorted(
            [f for f in formats if f.get("acodec") != "none" and f.get("url")],
            key=lambda x: (1 if _is_direct_http_fmt(x) else 0, x.get("abr") or x.get("tbr") or 0),
        )
    prog = sorted(
        [f for f in formats if f.get("vcodec") != "none" and f.get("acodec") != "none" and f.get("url")],
        key=lambda x: (1 if _is_direct_http_fmt(x) else 0, x.get("height") or 0, x.get("tbr") or 0),
    )

    max_dash_h = (video_fmts[-1].get("height") or 0) if video_fmts else 0
    max_prog_h = (prog[-1].get("height") or 0) if prog else 0

    chosen_prog_fmt = None
    if prog:
        if fmt_lower in ("720p", "720"):
            m = [f for f in prog if (f.get("height") or 0) == 720]
            if m:
                chosen_prog_fmt = m[-1]
        elif fmt_lower in ("480p", "480"):
            m = [f for f in prog if (f.get("height") or 0) == 480]
            if m:
                chosen_prog_fmt = m[-1]
        elif fmt_lower in ("360p", "360"):
            m = [f for f in prog if (f.get("height") or 0) == 360]
            if m:
                chosen_prog_fmt = m[-1]
        elif fmt_lower in ("240p", "240"):
            m = [f for f in prog if (f.get("height") or 0) <= 240]
            if m:
                chosen_prog_fmt = m[-1]
        elif fmt_lower in ("144p", "144"):
            m = [f for f in prog if (f.get("height") or 0) <= 144]
            if m:
                chosen_prog_fmt = m[-1]

    is_best_req = fmt_lower in ("best", "stream", "auto", "default", "")
    if not is_youtube and prog and is_best_req and not (max_dash_h > max_prog_h):
        chosen_prog_fmt = prog[-1]
    elif is_best_req and prog and max_prog_h >= max_dash_h:
        chosen_prog_fmt = prog[-1]

    chosen_a_fmt = None
    if audio_lang:
        al_clean = audio_lang.lower().strip()
        for f in audio_fmts:
            if al_clean == (f.get("language") or "").lower() or al_clean in (f.get("format_note") or "").lower():
                chosen_a_fmt = f
                break
    if not chosen_a_fmt:
        orig_audio = [f for f in audio_fmts if "original" in (f.get("format_note") or "").lower()]
        pool_a = orig_audio or audio_fmts
        direct_m4a = [f for f in pool_a if _is_direct_http_fmt(f) and ("mp4a" in (f.get("acodec") or "") or f.get("ext") == "m4a")]
        m4a_audio = direct_m4a or [f for f in pool_a if "mp4a" in (f.get("acodec") or "") or f.get("ext") == "m4a"]
        chosen_a_fmt = m4a_audio[-1] if m4a_audio else (pool_a[-1] if pool_a else None)

    use_ffmpeg_mux = False
    chosen_v_fmt = None
    if video_fmts and chosen_a_fmt and allow_ffmpeg and not chosen_prog_fmt:
        use_ffmpeg_mux = True
        cap_map = {
            "8k": 4320, "4320p": 4320, "4320": 4320,
            "4k": 2160, "2160p": 2160, "2160": 2160,
            "2k": 1440, "1440p": 1440, "1440": 1440,
            "1080p": 1080, "1080": 1080,
            "720p": 720, "720": 720,
            "480p": 480, "480": 480,
            "360p": 360, "360": 360,
            "240p": 240, "240": 240,
            "144p": 144, "144": 144,
        }
        if fmt_lower in cap_map:
            cap_h = cap_map[fmt_lower]
            matches = [f for f in video_fmts if (f.get("height") or 0) <= cap_h]
            chosen_v_fmt = matches[-1] if matches else video_fmts[0]
        elif is_online_play and is_youtube and is_best_req:
            # Default online playback on YouTube to crisp 1080p H.264/VP9 for instant lag-free start
            matches = [f for f in video_fmts if (f.get("height") or 0) <= 1080]
            chosen_v_fmt = matches[-1] if matches else video_fmts[-1]
        else:
            chosen_v_fmt = video_fmts[-1]

    if not use_ffmpeg_mux and not chosen_prog_fmt:
        if prog:
            chosen_prog_fmt = prog[-1]
        elif video_fmts:
            chosen_v_fmt = video_fmts[-1]
            use_ffmpeg_mux = bool(allow_ffmpeg and chosen_a_fmt)

    return chosen_prog_fmt, chosen_v_fmt, chosen_a_fmt, use_ffmpeg_mux


def _register_stream_token(fmt_dict: dict, mime_type: str) -> str:
    tok = secrets.token_urlsafe(24)
    now = time.time()
    entry = {
        "url": fmt_dict["url"],
        "headers": dict(fmt_dict.get("http_headers") or {"User-Agent": _get_random_user_agent()}),
        "mime": mime_type,
        "created_at": now,
    }
    with _STREAM_TOKEN_LOCK:
        expired = [k for k, v in _STREAM_TOKENS.items() if now - v["created_at"] > _STREAM_TOKEN_TTL]
        for k in expired:
            _STREAM_TOKENS.pop(k, None)
        while len(_STREAM_TOKENS) >= 400:
            _STREAM_TOKENS.popitem(last=False)
        _STREAM_TOKENS[tok] = entry
    return tok


@app.get("/playback-sources")
def get_playback_sources(url: str, format: Optional[str] = None, audio_lang: Optional[str] = None, request: Request = None):
    """Returns separate HTTP-206 seekable video/audio track URLs for native ExoPlayer MergingMediaSource."""
    is_remote = _is_remote_request(request)
    if request:
        client_ip = _get_real_client_ip(request)
        if not _check_rate_limit(client_ip):
            raise HTTPException(status_code=429, detail="Rate limit exceeded.")

    extracted = _extract_urls(url)
    raw_target = extracted[0] if extracted else url.strip()
    if not raw_target or not _is_ssrf_safe_url(raw_target, is_remote):
        raise HTTPException(status_code=400, detail="Restricted target URL: Private network access not allowed.")
    target_url = _normalize_media_url(raw_target)
    if not target_url or not _is_ssrf_safe_url(target_url, is_remote):
        raise HTTPException(status_code=400, detail="Restricted target URL: Private network access not allowed.")

    fmt_lower = (format or "best").lower()
    t_lower = target_url.lower()
    extract_target = target_url
    if "spotify.com" in t_lower:
        sp_meta = _fetch_spotify_metadata(target_url)
        extract_target = sp_meta["yt_query"]
        if fmt_lower == "best":
            fmt_lower = "mp3"

    info = _get_cached_info(extract_target, require_formats=True) or _get_cached_info(url, require_formats=True)
    if not info:
        try:
            with yt_dlp.YoutubeDL(_info_ydl_opts()) as ydl:
                info = ydl.extract_info(extract_target, download=False)
                if "entries" in info:
                    entries = [e for e in (info["entries"] or []) if e]
                    if not entries:
                        raise Exception("No matching media found")
                    info = entries[0]
                _set_cached_info(extract_target, info)
                if extract_target == target_url:
                    _set_cached_info(url, info)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Cannot resolve playback sources: {_clean_error_message(str(e), target_url)}")

    formats = info.get("formats") or []
    dur_sec = int(info.get("duration") or 0)
    fallback_q = f"/stream.mp4?url={urllib.parse.quote(target_url, safe='')}&format={urllib.parse.quote(fmt_lower, safe='')}&online=true"
    if audio_lang:
        fallback_q += f"&audio_lang={urllib.parse.quote(audio_lang, safe='')}"

    # Pure audio stream mode
    if fmt_lower in ("mp3", "audio", "m4a", "wav", "320k", "256k", "192k", "128k"):
        pure_a = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")]
        a_list = sorted(pure_a or [f for f in formats if f.get("acodec") != "none" and f.get("url")], key=lambda x: (1 if _is_direct_http_fmt(x) else 0, x.get("abr") or x.get("tbr") or 0), reverse=True)
        chosen_a = None
        if audio_lang:
            al_c = audio_lang.lower().strip()
            chosen_a = next((f for f in a_list if al_c == (f.get("language") or "").lower() or al_c in (f.get("format_note") or "").lower()), None)
        chosen_a = chosen_a or (a_list[0] if a_list else None)
        if chosen_a and _is_direct_http_fmt(chosen_a):
            a_ext = (chosen_a.get("ext") or "m4a").lower()
            a_mime = "audio/webm" if a_ext == "webm" else "audio/mp4"
            a_tok = _register_stream_token(chosen_a, a_mime)
            return {
                "mode": "progressive",
                "video_url": f"/proxy-track/{a_tok}",
                "audio_url": "",
                "video_mime": a_mime,
                "audio_mime": "",
                "video_height": 0,
                "video_codec": chosen_a.get("acodec") or "",
                "duration_sec": dur_sec,
                "fallback_url": fallback_q.replace("/stream.mp4?", "/stream.mp3?"),
            }
        return {
            "mode": "progressive",
            "video_url": fallback_q.replace("/stream.mp4?", "/stream.mp3?"),
            "audio_url": "",
            "video_mime": "audio/mpeg",
            "audio_mime": "",
            "video_height": 0,
            "video_codec": "mp3",
            "duration_sec": dur_sec,
            "fallback_url": fallback_q.replace("/stream.mp4?", "/stream.mp3?"),
        }

    is_youtube = "youtube.com" in t_lower or "youtu.be" in t_lower

    # Fast CMAF HLS Master Playlist path for YouTube (contains 144p..2160p 4K + multi-audio tracks!)
    hls_manifest_url = next(
        (
            f.get("manifest_url")
            for f in formats
            if f.get("manifest_url") and ("hls_variant" in f.get("manifest_url", "") or ".m3u8" in f.get("manifest_url", ""))
        ),
        None,
    )
    if is_youtube and hls_manifest_url and fmt_lower not in ("mp3", "audio", "m4a", "wav"):
        hls_hdrs = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"}
        master_tok = _register_hls_playlist_token(hls_manifest_url, hls_hdrs, kind="master")
        # Trigger warm fetch of master.m3u8 immediately in background
        _HLS_PREFETCH_POOL.submit(_fetch_and_rewrite_hls_playlist, master_tok)
        return {
            "mode": "hls",
            "video_url": f"/hls/master/{master_tok}.m3u8",
            "audio_url": "",
            "direct_video_url": hls_manifest_url,
            "direct_audio_url": "",
            "direct_headers": hls_hdrs,
            "video_mime": "application/x-mpegURL",
            "audio_mime": "",
            "video_height": 2160,
            "video_codec": "hls-cmaf",
            "duration_sec": dur_sec,
            "fallback_url": fallback_q,
        }

    chosen_prog, chosen_v, chosen_a, _ = _select_playback_streams(
        formats=formats,
        fmt_lower=fmt_lower,
        audio_lang=audio_lang,
        is_youtube=is_youtube,
        is_online_play=True,
        allow_ffmpeg=True,
    )

    if chosen_v and chosen_a and _is_direct_http_fmt(chosen_v) and _is_direct_http_fmt(chosen_a):
        v_ext = (chosen_v.get("ext") or "mp4").lower()
        v_mime = "video/webm" if v_ext == "webm" else "video/mp4"
        a_ext = (chosen_a.get("ext") or "m4a").lower()
        a_mime = "audio/webm" if a_ext == "webm" else "audio/mp4"
        v_tok = _register_stream_token(chosen_v, v_mime)
        a_tok = _register_stream_token(chosen_a, a_mime)
        v_hdrs = {str(k): str(v) for k, v in (chosen_v.get("http_headers") or {}).items() if k and v and str(k).lower() != "accept-encoding"}
        return {
            "mode": "merging",
            "video_url": f"/proxy-track/{v_tok}",
            "audio_url": f"/proxy-track/{a_tok}",
            "direct_video_url": chosen_v["url"],
            "direct_audio_url": chosen_a["url"],
            "direct_headers": v_hdrs,
            "video_mime": v_mime,
            "audio_mime": a_mime,
            "video_height": int(chosen_v.get("height") or 0),
            "video_codec": chosen_v.get("vcodec") or "",
            "duration_sec": dur_sec,
            "fallback_url": fallback_q,
        }

    if chosen_prog and _is_direct_http_fmt(chosen_prog):
        p_ext = (chosen_prog.get("ext") or "mp4").lower()
        p_mime = "video/webm" if p_ext == "webm" else "video/mp4"
        p_tok = _register_stream_token(chosen_prog, p_mime)
        p_hdrs = {str(k): str(v) for k, v in (chosen_prog.get("http_headers") or {}).items() if k and v and str(k).lower() != "accept-encoding"}
        return {
            "mode": "progressive",
            "video_url": f"/proxy-track/{p_tok}",
            "audio_url": "",
            "direct_video_url": chosen_prog["url"],
            "direct_audio_url": "",
            "direct_headers": p_hdrs,
            "video_mime": p_mime,
            "audio_mime": "",
            "video_height": int(chosen_prog.get("height") or 0),
            "video_codec": chosen_prog.get("vcodec") or "",
            "duration_sec": dur_sec,
            "fallback_url": fallback_q,
        }

    return {
        "mode": "progressive",
        "video_url": fallback_q,
        "audio_url": "",
        "direct_video_url": "",
        "direct_audio_url": "",
        "direct_headers": {},
        "video_mime": "video/mp4",
        "audio_mime": "",
        "video_height": int((chosen_v or chosen_prog or {}).get("height") or 0),
        "video_codec": (chosen_v or chosen_prog or {}).get("vcodec") or "",
        "duration_sec": dur_sec,
        "fallback_url": fallback_q,
    }


def _fetch_range_bytes(url: str, base_hdrs: dict, start: int, end: int) -> bytes:
    hdrs = dict(base_hdrs)
    hdrs["Range"] = f"bytes={start}-{end}"
    with _UPSTREAM_SESSION.get(url, timeout=(10, 20), headers=hdrs) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.content


@app.api_route("/proxy-track/{token}", methods=["GET", "HEAD"])
def proxy_track(token: str, request: Request):
    """High-speed parallel-prefetch HTTP 206 Byte-Range proxy (64KB probe agility + 3-worker 1MB read-ahead)."""
    with _STREAM_TOKEN_LOCK:
        entry = _STREAM_TOKENS.get(token)
        if not entry or (time.time() - entry["created_at"] > _STREAM_TOKEN_TTL):
            _STREAM_TOKENS.pop(token, None)
            entry = None
    if not entry:
        raise HTTPException(status_code=404, detail="Stream token expired")

    req_hdrs = dict(entry["headers"])
    req_hdrs["Accept-Encoding"] = "identity"
    range_h = request.headers.get("range")
    is_head = request.method == "HEAD"

    # Parse client Range if explicit
    parsed_start: Optional[int] = None
    parsed_end: Optional[int] = None
    is_small_probe = False
    if range_h and range_h.lower().startswith("bytes="):
        spec = range_h[6:].strip().split(",")[0].strip()
        if "-" in spec:
            s_p, e_p = spec.split("-", 1)
            s_p, e_p = s_p.strip(), e_p.strip()
            if s_p.isdigit():
                parsed_start = int(s_p)
                if e_p.isdigit():
                    parsed_end = int(e_p)
                    if parsed_end >= parsed_start and (parsed_end - parsed_start) < 1_048_576:
                        is_small_probe = True

    # Fast single pass-through for HEAD, suffix range, or small bounded metadata probe
    if is_head or is_small_probe or (range_h and parsed_start is None):
        if range_h:
            req_hdrs["Range"] = range_h
        try:
            if is_head and not range_h:
                up = _UPSTREAM_SESSION.head(entry["url"], allow_redirects=True, timeout=10, headers=req_hdrs)
                if up.status_code == 405 or up.status_code >= 400:
                    up.close()
                    up = _UPSTREAM_SESSION.get(entry["url"], stream=True, timeout=(10, 25), headers=req_hdrs)
            else:
                up = _UPSTREAM_SESSION.get(entry["url"], stream=True, timeout=(10, 25), headers=req_hdrs)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Track upstream failed: {str(e)[:100]}")

        if up.status_code >= 400:
            st = up.status_code
            up.close()
            raise HTTPException(status_code=502, detail=f"Track upstream HTTP {st}")

        out_hdrs = {"Accept-Ranges": up.headers.get("Accept-Ranges", "bytes"), "Cache-Control": "no-store"}
        if up.headers.get("Content-Length"):
            out_hdrs["Content-Length"] = up.headers["Content-Length"]
        if up.headers.get("Content-Range"):
            out_hdrs["Content-Range"] = up.headers["Content-Range"]
        ct = up.headers.get("Content-Type", entry["mime"]).split(";")[0]
        if is_head:
            st = up.status_code
            up.close()
            return Response(status_code=st, media_type=ct, headers=out_hdrs)

        def iter_small():
            try:
                for chunk in up.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk
            finally:
                up.close()

        return StreamingResponse(iter_small(), status_code=up.status_code, media_type=ct, headers=out_hdrs)

    # Sequential / Unbounded streaming path: 512KB fast-start Window 0 + 3-worker parallel 1MB read-ahead
    start_pos = parsed_start if parsed_start is not None else 0
    win0_end = start_pos + 524287
    if parsed_end is not None and parsed_end < win0_end:
        win0_end = parsed_end

    win0_hdrs = dict(req_hdrs)
    win0_hdrs["Range"] = f"bytes={start_pos}-{win0_end}"
    try:
        up0 = _UPSTREAM_SESSION.get(entry["url"], stream=True, timeout=(10, 25), headers=win0_hdrs)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Track upstream failed: {str(e)[:100]}")

    if up0.status_code >= 400:
        st = up0.status_code
        up0.close()
        raise HTTPException(status_code=502, detail=f"Track upstream HTTP {st}")

    total_len: Optional[int] = None
    cr = up0.headers.get("Content-Range") or ""
    if "/" in cr:
        t_str = cr.rsplit("/", 1)[-1].strip()
        if t_str.isdigit():
            total_len = int(t_str)

    ct = up0.headers.get("Content-Type", entry["mime"]).split(";")[0]
    if total_len is None or total_len <= 0:
        # Upstream didn't return total length in Content-Range: stream raw without fixed framing
        out_hdrs = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
        if up0.headers.get("Content-Length"):
            out_hdrs["Content-Length"] = up0.headers["Content-Length"]
        if cr:
            out_hdrs["Content-Range"] = cr

        def iter_unframed():
            try:
                for chunk in up0.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk
            finally:
                up0.close()

        return StreamingResponse(iter_unframed(), status_code=up0.status_code, media_type=ct, headers=out_hdrs)

    effective_end = min(parsed_end, total_len - 1) if parsed_end is not None else (total_len - 1)
    if start_pos >= total_len:
        up0.close()
        raise HTTPException(status_code=416, detail="Requested Range Not Satisfiable")

    resp_len = (effective_end - start_pos) + 1
    status_out = 206 if range_h else 200
    out_hdrs = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        "Content-Length": str(resp_len),
    }
    if range_h:
        out_hdrs["Content-Range"] = f"bytes {start_pos}-{effective_end}/{total_len}"

    def iter_parallel_prefetch():
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
        futures_q: List[concurrent.futures.Future] = []
        win0_closed = False
        try:
            # Yield fast Window 0 in 64KB slices; if ExoPlayer closes after metadata probe, zero threads wasted!
            yielded = 0
            for chunk in up0.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                rem = resp_len - yielded
                if rem <= 0:
                    break
                if len(chunk) > rem:
                    chunk = chunk[:rem]
                yield chunk
                yielded += len(chunk)
                if yielded >= resp_len:
                    return
            up0.close()
            win0_closed = True

            next_offset = start_pos + yielded
            if next_offset > effective_end:
                return

            pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
            chunk_win = 1_048_576  # 1 MB parallel prefetch windows (~3-5 MB/s through Google CDN)
            sched_pos = next_offset
            while len(futures_q) < 3 and sched_pos <= effective_end:
                w_end = min(sched_pos + chunk_win - 1, effective_end)
                futures_q.append(pool.submit(_fetch_range_bytes, entry["url"], req_hdrs, sched_pos, w_end))
                sched_pos = w_end + 1

            while futures_q:
                fut = futures_q.pop(0)
                if sched_pos <= effective_end:
                    w_end = min(sched_pos + chunk_win - 1, effective_end)
                    futures_q.append(pool.submit(_fetch_range_bytes, entry["url"], req_hdrs, sched_pos, w_end))
                    sched_pos = w_end + 1
                data = fut.result(timeout=25)
                if not data:
                    break
                for off in range(0, len(data), 65536):
                    yield data[off:off + 65536]
        finally:
            if not win0_closed:
                try:
                    up0.close()
                except Exception:
                    pass
            for f in futures_q:
                f.cancel()
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

    return StreamingResponse(iter_parallel_prefetch(), status_code=status_out, media_type=ct, headers=out_hdrs)


@app.api_route("/stream", methods=["GET", "HEAD"])
@app.api_route("/stream.mp4", methods=["GET", "HEAD"])
@app.api_route("/stream.mp3", methods=["GET", "HEAD"])
def stream_media(url: str, format: Optional[str] = None, start_time: Optional[str] = None, end_time: Optional[str] = None, audio_lang: Optional[str] = None, request: Request = None):
    """High-speed stream proxy supporting YouTube, Spotify, DPs, Pins, Trims & progressive HTTP 206 seeking."""
    is_head = bool(request and request.method == "HEAD")
    is_remote = _is_remote_request(request)
    if request:
        client_ip = _get_real_client_ip(request)
        if not _check_rate_limit(client_ip):
            raise HTTPException(status_code=429, detail="Rate limit exceeded.")
        if not format and request.url.path.endswith(".mp3"):
            format = "mp3"

    extracted = _extract_urls(url)
    raw_target = extracted[0] if extracted else url.strip()
    if not raw_target or not _is_ssrf_safe_url(raw_target, is_remote):
        raise HTTPException(status_code=400, detail="Restricted target URL: Private network access not allowed.")

    target_url = _normalize_media_url(raw_target)
    if not target_url or not _is_ssrf_safe_url(target_url, is_remote):
        raise HTTPException(status_code=400, detail="Restricted target URL: Private network access not allowed.")

    fmt_lower = (format or "best").lower()
    t_lower = target_url.lower()

    # Validate explicit trim range if provided
    ts_re = re.compile(r"^(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\.\d+)?$|^\d+(?:\.\d+)?$")
    if (start_time and not end_time) or (end_time and not start_time):
        raise HTTPException(status_code=400, detail="Both start_time and end_time are required for trimming.")
    if start_time and end_time:
        if not ts_re.match(start_time.strip()) or not ts_re.match(end_time.strip()):
            raise HTTPException(status_code=400, detail="Invalid trim timestamps: use SS, MM:SS, or HH:MM:SS.")
        try:
            if _parse_ts_seconds(end_time) <= _parse_ts_seconds(start_time):
                raise ValueError()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid trim timestamps: end_time must exceed start_time.")

    # Fast-path specialist handlers for YT Posts, YT Channel Art, Profile DPs
    yt_post_id = _extract_youtube_post_id(target_url)
    if yt_post_id:
        post_data = _fetch_youtube_post(yt_post_id)
        if not post_data:
            raise HTTPException(status_code=400, detail="Could not find YouTube community post")
        p_author = _clean_filename(post_data.get("author") or "YouTube")
        p_images = post_data.get("images") or []
        if not p_images:
            txt_b = f"YouTube Community Post by {post_data.get('author', '')}\n\n{post_data.get('text', '')}".encode("utf-8")
            return _stream_image_or_bytes(txt_b, f"YouTube_{p_author}_{yt_post_id}_Post", "txt", "text/plain", is_head, request)
        if len(p_images) == 1 or fmt_lower == "thumbnail":
            with _safe_urlopen(urllib.request.Request(p_images[0], headers={"User-Agent": _get_random_user_agent()}), timeout=15, is_remote=is_remote) as r:
                ct = r.headers.get("Content-Type", "image/jpeg")
                p_ext = "png" if "png" in ct else ("gif" if "gif" in ct else ("webp" if "webp" in ct else "jpg"))
                return _stream_image_or_bytes(r.read(), f"YouTube_{p_author}_{yt_post_id}_Post", p_ext, ct.split(";")[0], is_head, request)
        buf_p = io.BytesIO()
        with zipfile.ZipFile(buf_p, "w", zipfile.ZIP_DEFLATED) as zf_p:
            if post_data.get("text"):
                zf_p.writestr("Post_Caption.txt", f"YouTube Community Post by {post_data.get('author', '')}\n\n{post_data['text']}")
            for idx, img_u in enumerate(p_images, 1):
                try:
                    with _safe_urlopen(urllib.request.Request(img_u, headers={"User-Agent": _get_random_user_agent()}), timeout=15, is_remote=is_remote) as ri:
                        ct = ri.headers.get("Content-Type", "")
                        i_ext = "png" if "png" in ct else ("gif" if "gif" in ct else "jpg")
                        zf_p.writestr(f"Post_Image_{idx:02d}.{i_ext}", ri.read())
                except Exception:
                    pass
        return _stream_image_or_bytes(buf_p.getvalue(), f"YouTube_{p_author}_{yt_post_id}_Post", "zip", "application/zip", is_head, request)

    yt_ch = _extract_youtube_channel_handle(target_url)
    if yt_ch:
        ch_data = _fetch_youtube_channel(yt_ch)
        if not ch_data:
            raise HTTPException(status_code=400, detail="Could not load YouTube channel branding")
        av_u, bn_u = ch_data.get("avatar_hd"), ch_data.get("banner_hd")
        s_name = _clean_filename(ch_data["title"])
        if fmt_lower == "banner" and bn_u:
            with _safe_urlopen(urllib.request.Request(bn_u, headers={"User-Agent": _get_random_user_agent()}), timeout=12, is_remote=is_remote) as r:
                return _stream_image_or_bytes(r.read(), f"{s_name}_Banner", "jpg", "image/jpeg", is_head, request)
        if fmt_lower in ("avatar", "thumbnail", "channel avatar (dp hd)") and av_u:
            with _safe_urlopen(urllib.request.Request(av_u, headers={"User-Agent": _get_random_user_agent()}), timeout=12, is_remote=is_remote) as r:
                return _stream_image_or_bytes(r.read(), f"{s_name}_Avatar", "jpg", "image/jpeg", is_head, request)
        if av_u and bn_u:
            buf = io.BytesIO()
            with _safe_urlopen(urllib.request.Request(av_u, headers={"User-Agent": _get_random_user_agent()}), timeout=12, is_remote=is_remote) as r1, \
                 _safe_urlopen(urllib.request.Request(bn_u, headers={"User-Agent": _get_random_user_agent()}), timeout=12, is_remote=is_remote) as r2:
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    z.writestr(f"{s_name}_Avatar_HD.jpg", r1.read())
                    z.writestr(f"{s_name}_Banner_2560x1440_HD.jpg", r2.read())
            return _stream_image_or_bytes(buf.getvalue(), f"{s_name}_Branding", "zip", "application/zip", is_head, request)
        raise HTTPException(status_code=400, detail="No channel branding image available")

    ig_u = _extract_instagram_username(target_url)
    if ig_u and not _get_instagram_shortcode(target_url):
        dp = _fetch_instagram_profile(ig_u)
        if not dp or not dp.get("hd_pic"):
            raise HTTPException(status_code=400, detail="Could not load Instagram profile picture")
        from curl_cffi import requests as cf_req
        r_dp = cf_req.get(dp["hd_pic"], impersonate="chrome124", headers={"Referer": "https://www.instagram.com/"}, timeout=12)
        return _stream_image_or_bytes(r_dp.content, f"Instagram_{ig_u}_DP", "jpg", "image/jpeg", is_head, request)

    tw_u = _extract_twitter_username(target_url)
    if tw_u and "/status/" not in t_lower:
        tw = _fetch_twitter_profile(tw_u)
        if not tw or not tw.get("pic_hd"):
            raise HTTPException(status_code=400, detail="Could not load Twitter / X profile picture")
        ext_tw = "png" if ".png" in tw["pic_hd"] else "jpg"
        with _safe_urlopen(urllib.request.Request(tw["pic_hd"], headers={"User-Agent": _get_random_user_agent()}), timeout=12, is_remote=is_remote) as r:
            return _stream_image_or_bytes(r.read(), f"Twitter_{tw_u}_DP", ext_tw, f"image/{'png' if ext_tw == 'png' else 'jpeg'}", is_head, request)

    # Resolve Spotify links into YouTube search target (while keeping Spotify title/artist)
    sp_meta = None
    extract_target = target_url
    if "spotify.com" in t_lower:
        sp_meta = _fetch_spotify_metadata(target_url)
        if fmt_lower == "thumbnail" and sp_meta.get("thumbnail"):
            with _safe_urlopen(urllib.request.Request(sp_meta["thumbnail"], headers={"User-Agent": _get_random_user_agent()}), timeout=10, is_remote=is_remote) as r:
                return _stream_image_or_bytes(r.read(), _clean_filename(sp_meta["title"]) + "_Cover", "jpg", "image/jpeg", is_head, request)
        extract_target = sp_meta["yt_query"]
        if fmt_lower == "best":
            fmt_lower = "mp3"

    info = _get_cached_info(extract_target, require_formats=True) or _get_cached_info(url, require_formats=True)
    if not info:
        try:
            with yt_dlp.YoutubeDL(_info_ydl_opts()) as ydl:
                info = ydl.extract_info(extract_target, download=False)
                if "entries" in info:
                    entries = [e for e in (info["entries"] or []) if e]
                    if not entries:
                        raise Exception("No matching media found")
                    if len(entries) > 1 and "instagram.com" in t_lower and fmt_lower != "thumbnail":
                        post_id = _clean_filename(_get_instagram_shortcode(target_url) or info.get("id") or "carousel")
                        if is_head:
                            return Response(status_code=200, media_type="application/zip", headers={"Content-Disposition": _safe_content_disposition(f"Instagram_{post_id}_Carousel", "zip"), "Accept-Ranges": "bytes"})
                        buf_ig = io.BytesIO()
                        with zipfile.ZipFile(buf_ig, "w", zipfile.ZIP_DEFLATED) as zf_ig:
                            for idx, entry in enumerate(entries, 1):
                                fmts_e = [ef for ef in (entry.get("formats") or []) if ef.get("vcodec") != "none" and ef.get("acodec") != "none" and ef.get("url")] or (entry.get("formats") or [])
                                thumbs_e = entry.get("thumbnails") or []
                                m_url = fmts_e[-1]["url"] if fmts_e and fmts_e[-1].get("url") else (thumbs_e[-1]["url"] if thumbs_e else "")
                                m_ext = (fmts_e[-1].get("ext") or "mp4") if fmts_e and fmts_e[-1].get("url") else "jpg"
                                m_hdrs = (fmts_e[-1].get("http_headers") if fmts_e else None) or {"User-Agent": _get_random_user_agent()}
                                if m_url:
                                    try:
                                        with _safe_urlopen(urllib.request.Request(m_url, headers=m_hdrs), timeout=20, is_remote=is_remote) as rm:
                                            zf_ig.writestr(f"Instagram_{post_id}_{idx}.{m_ext}", rm.read())
                                    except Exception:
                                        pass
                        return _stream_image_or_bytes(buf_ig.getvalue(), f"Instagram_{post_id}_Carousel", "zip", "application/zip", is_head, request)
                    info = entries[0]
                if not info.get("formats") and "instagram.com" in t_lower and info.get("thumbnails"):
                    thumbs_ig = info["thumbnails"]
                    ig_img_u = thumbs_ig[-1].get("url")
                    ig_id = _clean_filename(_get_instagram_shortcode(target_url) or info.get("id") or "photo")
                    if ig_img_u:
                        with _safe_urlopen(urllib.request.Request(ig_img_u, headers={"User-Agent": _get_random_user_agent()}), timeout=15, is_remote=is_remote) as r_ig:
                            return _stream_image_or_bytes(r_ig.read(), f"Instagram_{ig_id}", "jpg", "image/jpeg", is_head, request)
                _set_cached_info(extract_target, info)
                if extract_target == target_url:
                    _set_cached_info(url, info)
        except Exception as e:
            if "No video formats found" in str(e) and ("pinterest." in t_lower or "pin.it" in t_lower):
                pin = _fetch_pinterest_media(target_url)
                if pin and pin.get("url"):
                    with _safe_urlopen(urllib.request.Request(pin["url"], headers={"User-Agent": _get_random_user_agent()}), timeout=15, is_remote=is_remote) as r:
                        ct = "video/mp4" if pin["type"] == "video" else f"image/{'png' if pin['ext']=='png' else 'jpeg'}"
                        return _stream_image_or_bytes(r.read(), _clean_filename(pin["title"]), pin["ext"], ct, is_head, request)
            if "instagram.com" in t_lower:
                sc = _get_instagram_shortcode(target_url)
                if sc:
                    try:
                        loader = _new_instaloader()
                        post = instaloader.Post.from_shortcode(loader.context, sc)
                        if not post.is_video and post.url:
                            with _safe_urlopen(urllib.request.Request(post.url, headers={"User-Agent": _get_random_user_agent()}), timeout=15, is_remote=is_remote) as rp:
                                return _stream_image_or_bytes(rp.read(), f"Instagram_{_clean_filename(sc)}", "jpg", "image/jpeg", is_head, request)
                    except Exception:
                        pass
            if re.search(r"\.(mp4|mkv|webm|mp3|wav|m4a|jpg|jpeg|png|zip|pdf)($|\?)", urllib.parse.urlparse(t_lower).path):
                import requests
                d_hdrs = {"User-Agent": _get_random_user_agent(), "Accept-Encoding": "identity"}
                if request and request.headers.get("range"):
                    d_hdrs["Range"] = request.headers["range"]
                r_dir = requests.head(target_url, allow_redirects=True, timeout=10, headers=d_hdrs) if is_head else requests.get(target_url, stream=True, timeout=(10, 30), headers=d_hdrs)
                if r_dir.status_code < 400:
                    d_ext = urllib.parse.urlparse(target_url).path.rsplit(".", 1)[-1].lower()[:5] or "bin"
                    d_name = _clean_filename(os.path.basename(urllib.parse.urlparse(target_url).path) or "direct_media")
                    d_ct = r_dir.headers.get("Content-Type", "application/octet-stream").split(";")[0]
                    out_h = {"Content-Disposition": _safe_content_disposition(d_name.rsplit(".", 1)[0], d_ext), "Accept-Ranges": r_dir.headers.get("Accept-Ranges", "none")}
                    if r_dir.headers.get("Content-Length"):
                        out_h["Content-Length"] = r_dir.headers["Content-Length"]
                    if r_dir.headers.get("Content-Range"):
                        out_h["Content-Range"] = r_dir.headers["Content-Range"]
                    if is_head:
                        r_dir.close()
                        return Response(status_code=r_dir.status_code, media_type=d_ct, headers=out_h)
                    return StreamingResponse((c for c in r_dir.iter_content(256 * 1024) if c), status_code=r_dir.status_code, media_type=d_ct, headers=out_h)
            raise HTTPException(status_code=400, detail=f"Cannot resolve media stream: {_clean_error_message(str(e), target_url)}")

    title = (sp_meta["title"] if sp_meta else None) or info.get("title") or "download"
    formats = info.get("formats") or []
    safe_name = _clean_filename(title)

    # Thumbnail cover download inside /stream
    if fmt_lower == "thumbnail":
        thumbs = info.get("thumbnails") or []
        thumb_u = info.get("thumbnail") or (thumbs[-1].get("url") if thumbs else "")
        if not thumb_u:
            raise HTTPException(status_code=400, detail="Cover photo not available")
        with _safe_urlopen(urllib.request.Request(thumb_u, headers={"User-Agent": _get_random_user_agent()}), timeout=10, is_remote=is_remote) as r:
            return _stream_image_or_bytes(r.read(), f"{safe_name}_Cover", "jpg", "image/jpeg", is_head, request)

    # Trimmed stream fast path
    if start_time and end_time:
        if not _FFMPEG_PATH:
            raise HTTPException(status_code=503, detail="FFmpeg is not installed on server for trimming")
        is_audio = fmt_lower in ("mp3", "audio", "m4a", "wav", "320k", "256k", "192k", "128k")
        trim_kbps = 256 if fmt_lower == "256k" else (192 if fmt_lower == "192k" else (128 if fmt_lower == "128k" else 320))
        trim_ext = "m4a" if fmt_lower == "m4a" else ("wav" if fmt_lower == "wav" else ("mp3" if is_audio else "mp4"))
        trim_ct = "audio/mp4" if trim_ext == "m4a" else ("audio/wav" if trim_ext == "wav" else ("audio/mpeg" if is_audio else "video/mp4"))
        s_clean = start_time.replace(":", ".")
        e_clean = end_time.replace(":", ".")
        trim_headers = {
            "Content-Disposition": _safe_content_disposition(f"{safe_name}_Clip_{s_clean}_to_{e_clean}", trim_ext),
            "Accept-Ranges": "none",
        }
        if is_head:
            return Response(status_code=200, media_type=trim_ct, headers=trim_headers)

        if is_audio:
            author = (sp_meta["artist"] if sp_meta else None) or info.get("artist") or info.get("uploader") or "Downloadivo Studio"
            pure_a = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")]
            audio_fmts = sorted(pure_a or [f for f in formats if f.get("acodec") != "none" and f.get("url")], key=lambda x: x.get("abr") or 0, reverse=True)
            chosen_a = audio_fmts[0] if audio_fmts else (formats[-1] if formats else {})
            cmd = [
                _FFMPEG_PATH, "-y", "-loglevel", "error", "-rw_timeout", "15000000",
                "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-headers", _format_ffmpeg_headers(chosen_a.get("http_headers")),
                "-ss", start_time, "-to", end_time, "-i", chosen_a.get("url", ""),
                "-vn",
            ]
            if trim_ext == "wav":
                cmd += ["-c:a", "pcm_s16le", "-f", "wav", "pipe:1"]
            elif trim_ext == "m4a":
                cmd += ["-c:a", "aac", "-b:a", "256k", "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
            else:
                cmd += ["-c:a", "libmp3lame", "-b:a", f"{trim_kbps}k", "-metadata", f"title={title}", "-metadata", f"artist={author}", "-id3v2_version", "3", "-write_id3v1", "1", "-f", "mp3", "pipe:1"]
            media_type = trim_ct
        else:
            cap_map_t = {"8k": 4320, "4k": 2160, "2160p": 2160, "2k": 1440, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480, "360p": 360}
            t_cap_h = cap_map_t.get(fmt_lower)
            prog = [f for f in formats if f.get("vcodec") != "none" and f.get("acodec") != "none" and f.get("url")]
            if t_cap_h:
                prog_m = [f for f in prog if (f.get("height") or 0) <= t_cap_h]
                prog_m.sort(key=lambda x: (x.get("height") or 0, x.get("tbr") or 0))
                if prog_m and prog_m[-1].get("height") == t_cap_h:
                    src_fmt = prog_m[-1]
                else:
                    src_fmt = None
            else:
                src_fmt = prog[-1] if prog else None
            if src_fmt:
                cmd = [
                    _FFMPEG_PATH, "-y", "-loglevel", "error", "-rw_timeout", "15000000",
                    "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                    "-headers", _format_ffmpeg_headers(src_fmt.get("http_headers")),
                    "-ss", start_time, "-to", end_time, "-i", src_fmt["url"],
                    "-c", "copy", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1",
                ]
            else:
                v_fmts = sorted([f for f in formats if f.get("vcodec") != "none" and f.get("url")], key=lambda x: (x.get("height") or 0, x.get("tbr") or 0))
                if t_cap_h:
                    v_m = [f for f in v_fmts if (f.get("height") or 0) <= t_cap_h]
                    v_f = v_m[-1] if v_m else (v_fmts[0] if v_fmts else {})
                else:
                    v_f = v_fmts[-1] if v_fmts else (formats[-1] if formats else {})
                a_fmts = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")] or [f for f in formats if f.get("acodec") != "none" and f.get("url")]
                a_f = a_fmts[-1] if a_fmts else v_f
                cmd = [
                    _FFMPEG_PATH, "-y", "-loglevel", "error", "-rw_timeout", "15000000",
                    "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                    "-headers", _format_ffmpeg_headers(v_f.get("http_headers")),
                    "-ss", start_time, "-to", end_time, "-i", v_f.get("url", ""),
                    "-rw_timeout", "15000000",
                    "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                    "-headers", _format_ffmpeg_headers(a_f.get("http_headers")),
                    "-ss", start_time, "-to", end_time, "-i", a_f.get("url", ""),
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1",
                ]
            media_type = "video/mp4"

        def iter_trimmed_pipe():
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            fd = proc.stdout.fileno()
            try:
                while True:
                    data = os.read(fd, 16384)
                    if not data:
                        break
                    yield data
            finally:
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass

        return StreamingResponse(iter_trimmed_pipe(), media_type=media_type, headers=trim_headers)

    # 1. Audio stream requested (MP3 / M4A / WAV / Bitrates)
    if fmt_lower in ("mp3", "audio", "m4a", "wav", "320k", "256k", "192k", "128k"):
        pure_audio_fmts = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")]
        audio_fmts = sorted(pure_audio_fmts or [f for f in formats if f.get("acodec") != "none" and f.get("url")], key=lambda x: (x.get("abr") or x.get("tbr") or 0), reverse=True)
        if not audio_fmts:
            raise HTTPException(status_code=400, detail="No audio stream available")
        chosen_a_fmt = None
        if audio_lang:
            al_clean = audio_lang.lower().strip()
            for f in audio_fmts:
                if al_clean == (f.get("language") or "").lower() or al_clean in (f.get("format_note") or "").lower():
                    chosen_a_fmt = f
                    break
        if not chosen_a_fmt:
            chosen_a_fmt = audio_fmts[0]
        direct_url = chosen_a_fmt["url"]

        dur_sec = info.get("duration") or 0
        bitrate_kbps = 256 if fmt_lower == "256k" else (192 if fmt_lower == "192k" else (128 if fmt_lower == "128k" else 320))
        audio_ext = "m4a" if fmt_lower == "m4a" else ("wav" if fmt_lower == "wav" else "mp3")
        media_type = "audio/mp4" if audio_ext == "m4a" else ("audio/wav" if audio_ext == "wav" else "audio/mpeg")
        audio_expected_bytes = int(bitrate_kbps * 1000 * dur_sec / 8) if dur_sec else int(chosen_a_fmt.get("filesize") or chosen_a_fmt.get("filesize_approx") or 0)

        if _FFMPEG_PATH:
            audio_headers = {
                "Content-Disposition": _safe_content_disposition(safe_name, audio_ext),
                "Accept-Ranges": "none",
                "X-Estimated-Total-Bytes": str(audio_expected_bytes),
            }
            if is_head:
                return Response(status_code=200, media_type=media_type, headers=audio_headers)

            author = (sp_meta["artist"] if sp_meta else None) or info.get("artist") or info.get("uploader") or info.get("creator") or "Downloadivo Studio"
            cmd = [
                _FFMPEG_PATH, "-y", "-loglevel", "error", "-rw_timeout", "15000000",
                "-probesize", "131072", "-analyzeduration", "400000",
                "-fflags", "+nobuffer", "-flush_packets", "1",
                "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-headers", _format_ffmpeg_headers(chosen_a_fmt.get("http_headers")),
                "-i", direct_url, "-vn",
            ]
            if audio_ext == "wav":
                cmd += ["-c:a", "pcm_s16le", "-f", "wav", "pipe:1"]
            elif audio_ext == "m4a":
                cmd += ["-c:a", "aac", "-b:a", f"{bitrate_kbps}k", "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
            else:
                cmd += ["-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k", "-metadata", f"title={title}", "-metadata", f"artist={author}", "-id3v2_version", "3", "-write_id3v1", "1", "-f", "mp3", "pipe:1"]

            def iter_audio_pipe():
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                fd = proc.stdout.fileno()
                try:
                    while True:
                        data = os.read(fd, 16384)
                        if not data:
                            break
                        yield data
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        pass

            return StreamingResponse(iter_audio_pipe(), media_type=media_type, headers=audio_headers)

        # No FFmpeg: direct upstream audio stream with real extension & headers
        import requests
        raw_ext = chosen_a_fmt.get("ext") or "m4a"
        raw_ct = "audio/webm" if raw_ext == "webm" else "audio/mp4"
        req_hdrs = dict(chosen_a_fmt.get("http_headers") or {"User-Agent": _get_random_user_agent()})
        req_hdrs["Accept-Encoding"] = "identity"
        if request and request.headers.get("range"):
            req_hdrs["Range"] = request.headers["range"]
        r_up = requests.get(direct_url, stream=True, timeout=(10, 30), headers=req_hdrs)
        if r_up.status_code >= 400:
            r_up.close()
            raise HTTPException(status_code=502, detail=f"Upstream audio returned HTTP {r_up.status_code}")
        up_hdrs = {"Content-Disposition": _safe_content_disposition(safe_name, raw_ext), "Accept-Ranges": r_up.headers.get("Accept-Ranges", "bytes" if r_up.status_code == 206 else "none")}
        if r_up.headers.get("Content-Length"):
            up_hdrs["Content-Length"] = r_up.headers["Content-Length"]
        if r_up.headers.get("Content-Range"):
            up_hdrs["Content-Range"] = r_up.headers["Content-Range"]
        if is_head:
            st_a = r_up.status_code
            r_up.close()
            return Response(status_code=st_a, media_type=raw_ct, headers=up_hdrs)

        def iter_raw_audio():
            try:
                for chunk in r_up.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        yield chunk
            finally:
                r_up.close()

        return StreamingResponse(iter_raw_audio(), status_code=r_up.status_code, media_type=raw_ct, headers=up_hdrs)

    # 2. Video stream helpers & direct HTTP 206 track proxy (for ExoPlayer MergingMediaSource)
    chosen_prog_fmt, chosen_v_fmt, chosen_a_fmt, use_ffmpeg_mux = _select_playback_streams(
        formats=formats,
        fmt_lower=fmt_lower,
        audio_lang=audio_lang,
        is_youtube=("youtube.com" in t_lower or "youtu.be" in t_lower),
        is_online_play=bool(request and request.query_params.get("online") == "true"),
        allow_ffmpeg=bool(_FFMPEG_PATH),
    )

    dur_sec = info.get("duration") or 0
    best_a_size = (chosen_a_fmt.get("filesize") or chosen_a_fmt.get("filesize_approx") or (int(128000 * dur_sec / 8) if dur_sec else 0)) if chosen_a_fmt else 0
    expected_video_bytes = 0
    if use_ffmpeg_mux and chosen_v_fmt:
        expected_video_bytes = int((chosen_v_fmt.get("filesize") or chosen_v_fmt.get("filesize_approx") or 0) + best_a_size)
    elif chosen_prog_fmt:
        expected_video_bytes = int(chosen_prog_fmt.get("filesize") or chosen_prog_fmt.get("filesize_approx") or 0)
    if not expected_video_bytes and formats:
        expected_video_bytes = int(formats[-1].get("filesize") or formats[-1].get("filesize_approx") or 0)
    if not expected_video_bytes or expected_video_bytes <= 0:
        h = (chosen_v_fmt.get("height") if chosen_v_fmt else 0) or (chosen_prog_fmt.get("height") if chosen_prog_fmt else 0) or 720
        kbps = _STANDARD_BITRATES.get(h, 2500)
        expected_video_bytes = int((kbps * 1000 * dur_sec) / 8) if dur_sec else (_STANDARD_DEFAULT_MB.get(h, 35) * 1024 * 1024)

    if use_ffmpeg_mux and chosen_v_fmt and chosen_a_fmt:
        mux_headers = {
            "Content-Disposition": _safe_content_disposition(safe_name, "mp4"),
            "Accept-Ranges": "none",
            "X-Estimated-Total-Bytes": str(expected_video_bytes),
        }
        if is_head:
            return Response(status_code=200, media_type="video/mp4", headers=mux_headers)

        chosen_v = chosen_v_fmt["url"]
        chosen_a = chosen_a_fmt["url"]
        can_copy_audio = bool("mp4a" in (chosen_a_fmt.get("acodec") or "") or chosen_a_fmt.get("ext") == "m4a")
        raw_ss = (request.query_params.get("ss") or request.query_params.get("start_time")) if request else None
        ss_seek = raw_ss if (raw_ss and ts_re.match(raw_ss.strip())) else start_time
        v_input_args = ["-ss", str(ss_seek)] if ss_seek else []
        a_input_args = ["-ss", str(ss_seek)] if ss_seek else []

        def iter_ffmpeg_pipe():
            cmd = [
                _FFMPEG_PATH, "-y", "-loglevel", "error", "-rw_timeout", "15000000",
                "-probesize", "131072", "-analyzeduration", "400000",
                "-fflags", "+genpts+discardcorrupt", "-avoid_negative_ts", "make_zero",
                "-flush_packets", "1", "-max_interleave_delta", "200000",
                "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-headers", _format_ffmpeg_headers(chosen_v_fmt.get("http_headers")),
            ] + v_input_args + [
                "-i", chosen_v,
                "-rw_timeout", "15000000",
                "-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-headers", _format_ffmpeg_headers(chosen_a_fmt.get("http_headers")),
            ] + a_input_args + [
                "-i", chosen_a,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "copy" if can_copy_audio else "aac",
            ] + ([] if can_copy_audio else ["-b:a", "192k"]) + [
                "-movflags", "frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset",
                "-f", "mp4", "pipe:1",
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            fd = proc.stdout.fileno()
            try:
                while True:
                    data = os.read(fd, 131072)
                    if not data:
                        break
                    yield data
            finally:
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass

        return StreamingResponse(iter_ffmpeg_pipe(), media_type="video/mp4", headers=mux_headers)

    # Progressive / Direct HTTP Proxy Path with Real Upstream Headers & Range Fidelity
    stream_fmt = chosen_prog_fmt or (formats[-1] if formats else None)
    if not stream_fmt or not stream_fmt.get("url"):
        raise HTTPException(status_code=400, detail="Could not resolve media stream URL")

    chosen_url = stream_fmt["url"]
    p_headers = dict(stream_fmt.get("http_headers") or {"User-Agent": _get_random_user_agent()})
    p_headers["Accept-Encoding"] = "identity"
    range_header = request.headers.get("range") if request else None
    if range_header:
        p_headers["Range"] = range_header

    stream_ext = (stream_fmt.get("ext") or "mp4").lower()
    stream_ct = "video/webm" if stream_ext == "webm" else ("video/x-matroska" if stream_ext == "mkv" else "video/mp4")

    import requests
    try:
        if is_head and not range_header:
            upstream_resp = requests.head(chosen_url, allow_redirects=True, timeout=10, headers=p_headers)
            if upstream_resp.status_code == 405 or upstream_resp.status_code >= 400:
                upstream_resp.close()
                upstream_resp = requests.get(chosen_url, stream=True, timeout=(10, 30), headers=p_headers)
        else:
            upstream_resp = requests.get(chosen_url, stream=True, timeout=(10, 30), headers=p_headers)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Upstream media connection failed: {str(e)[:120]}")

    if upstream_resp.status_code >= 400:
        st = upstream_resp.status_code
        upstream_resp.close()
        raise HTTPException(status_code=502, detail=f"Upstream media rejected request (HTTP {st})")

    resp_headers = {
        "Content-Disposition": _safe_content_disposition(safe_name, stream_ext),
        "Accept-Ranges": upstream_resp.headers.get("Accept-Ranges", "bytes" if upstream_resp.status_code == 206 else "none"),
    }
    if upstream_resp.headers.get("Content-Length"):
        resp_headers["Content-Length"] = upstream_resp.headers["Content-Length"]
    if upstream_resp.headers.get("Content-Range"):
        resp_headers["Content-Range"] = upstream_resp.headers["Content-Range"]
    if expected_video_bytes > 0:
        resp_headers["X-Estimated-Total-Bytes"] = str(expected_video_bytes)

    if is_head:
        st_code = upstream_resp.status_code
        upstream_resp.close()
        return Response(status_code=st_code, media_type=stream_ct, headers=resp_headers)

    def iter_upstream_body():
        try:
            for chunk in upstream_resp.iter_content(chunk_size=256 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream_resp.close()

    return StreamingResponse(iter_upstream_body(), status_code=upstream_resp.status_code, media_type="video/mp4", headers=resp_headers)


@app.get("/status/{task_id}")
def get_status(task_id: str):
    with _lock:
        if task_id not in downloads:
            raise HTTPException(status_code=404, detail="Task not found")
        raw = dict(downloads[task_id])
    # Strip internal server-only fields from public response
    data = {k: v for k, v in raw.items() if not k.startswith("_") and k != "file_path"}
    if data.get("status") not in ("done", "error", "cancelled"):
        elapsed = max(0.1, time.time() - data.get("start_ts", time.time()))
        data["elapsed_sec"] = round(elapsed, 1)
        data["elapsed_str"] = _format_duration(elapsed)
    return data


@app.post("/cancel/{task_id}")
def cancel_task(task_id: str):
    with _lock:
        if task_id not in downloads:
            raise HTTPException(status_code=404, detail="Task not found")
        if downloads[task_id]["status"] not in ("done", "error"):
            downloads[task_id]["status"] = "cancelled"
            downloads[task_id]["error"] = "Cancelled by user"
    _kill_task_procs(task_id)
    return {"status": "cancelled", "task_id": task_id}


@app.get("/downloads")
def list_downloads():
    files_data = []
    try:
        entries = []
        for f in DOWNLOAD_DIR.iterdir():
            try:
                if not f.is_file():
                    continue
                fname_l = f.name.lower()
                if f.name.startswith(".") or fname_l in ("cookies.txt", "youtube_cookies.txt") or fname_l.endswith((".gitkeep", ".part", ".ytdl", ".aria2")) or ".temp." in fname_l:
                    continue
                st = f.stat()
                entries.append((f, st))
            except FileNotFoundError:
                continue
        entries.sort(key=lambda pair: pair[1].st_mtime, reverse=True)
        for f, stat in entries:
            ext = f.suffix.lower().replace(".", "")
            files_data.append({
                "name": f.name,
                "size": stat.st_size,
                "size_str": _format_size(stat.st_size),
                "ext": ext.upper(),
                "is_video": ext in ("mp4", "mkv", "webm", "avi", "mov", "flv"),
                "is_audio": ext in ("mp3", "m4a", "flac", "wav", "aac", "opus", "ogg"),
                "mtime": stat.st_mtime,
                "date_str": datetime.fromtimestamp(stat.st_mtime).strftime("%d %b %Y, %H:%M"),
            })
    except Exception as e:
        print("Error listing downloads:", e)
    return files_data


@app.api_route("/file/{task_id}", methods=["GET", "HEAD"])
@app.api_route("/download-file/{task_id}", methods=["GET", "HEAD"])
def download_file_by_id(task_id: str, request: Request):
    """Direct streaming FileResponse strictly scoped to the requesting task_id."""
    target_path: Optional[Path] = None
    filename: Optional[str] = None

    with _lock:
        if task_id in downloads:
            fp = downloads[task_id].get("file_path")
            if fp and Path(fp).exists():
                target_path = Path(fp)
            filename = downloads[task_id].get("filename")

    if not target_path and filename:
        cand = DOWNLOAD_DIR / filename
        if cand.exists():
            target_path = cand

    if not target_path or not target_path.exists() or not _is_safe_file_path(target_path):
        raise HTTPException(status_code=404, detail="File not found or has expired from server disk")

    ext = target_path.suffix.lower()
    media_map = {
        ".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska",
        ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif", ".zip": "application/zip", ".txt": "text/plain",
    }
    media_type = media_map.get(ext, "application/octet-stream")
    dl_name = filename or target_path.name

    return _serve_file_with_range(
        target_path,
        dl_name,
        media_type,
        request,
        extra_headers={"Cache-Control": "private, max-age=600"},
    )


@app.post("/open-file")
def open_file(req: FileActionRequest, request: Request):
    if _is_remote_request(request) or not hasattr(os, "startfile"):
        return {"ok": True, "is_remote": True, "download_url": f"/file/{req.task_id}" if req.task_id else None}

    target_path: Optional[Path] = None
    if req.task_id:
        with _lock:
            fp = downloads.get(req.task_id, {}).get("file_path")
        if fp and Path(fp).exists():
            target_path = Path(fp)

    if not target_path and req.filename:
        cand = DOWNLOAD_DIR / _clean_filename(req.filename)
        if cand.exists():
            target_path = cand

    if not target_path or not target_path.exists() or not _is_safe_file_path(target_path):
        raise HTTPException(status_code=404, detail="File could not be found on disk")

    try:
        os.startfile(str(target_path.resolve()))
    except Exception:
        subprocess.Popen(["explorer", str(target_path.resolve())])
    return {"ok": True, "path": str(target_path)}


@app.api_route("/open-folder", methods=["GET", "POST"])
def open_folder(request: Request, req: Optional[FileActionRequest] = None):
    if _is_remote_request(request) or not hasattr(os, "startfile"):
        return {"ok": True, "is_remote": True}

    target_path: Optional[Path] = None
    if req:
        if req.task_id:
            with _lock:
                fp = downloads.get(req.task_id, {}).get("file_path")
            if fp and Path(fp).exists():
                target_path = Path(fp)
        if not target_path and req.filename:
            cand = DOWNLOAD_DIR / _clean_filename(req.filename)
            if cand.exists():
                target_path = cand

    if target_path and target_path.exists() and _is_safe_file_path(target_path):
        subprocess.Popen(["explorer", f"/select,{str(target_path.resolve())}"])
    else:
        os.startfile(str(DOWNLOAD_DIR.resolve()))
    return {"ok": True}


# ──────────────────────────────────────────────────────────────
# Application Lifecycle
# ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    port = int(os.environ.get("PORT", 8899))
    print(f"\n[OK] Downloadivo Multi-Engine running at http://0.0.0.0:{port}\n")
    if hasattr(os, "startfile") and not os.environ.get("HEADLESS"):
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
