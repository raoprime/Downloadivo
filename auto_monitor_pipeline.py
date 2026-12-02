"""
Downloadivo Autonomous Reliability & Auto-Monitoring Pipeline
Continuous Interior & Exterior Health Checks, Multi-Platform Live Verification,
Speed Benchmarks, Self-Healing Daemon & In-App Update Engine.
"""

import os
import sys
import time
import json
import shutil
import urllib.request
import urllib.error
import urllib.parse
import subprocess
import threading
from datetime import datetime
from pathlib import Path
import concurrent.futures

BACKEND_DIR = Path(__file__).parent.resolve()
PORT = 8899
LOCAL_HEALTH = f"http://127.0.0.1:{PORT}/health"
LOCAL_VERSION = f"http://127.0.0.1:{PORT}/version"
_tunnel_file = BACKEND_DIR / "tunnel_url.txt"
def _get_public_tunnel() -> str:
    return (_tunnel_file.read_text("utf-8").strip() if _tunnel_file.exists() else "") or "https://downloadivo.onrender.com"
PUBLIC_TUNNEL = _get_public_tunnel()
REPORT_FILE = BACKEND_DIR / "monitor_report.json"

def heal_tunnel_if_needed() -> str:
    """Restarts expired/offline cloudflared quick tunnel and syncs tunnel_url.txt to GitHub."""
    current_tunnel = _get_public_tunnel()
    log_path = BACKEND_DIR / "cloudflared.log"
    log_broken = False
    try:
        if log_path.exists():
            tail = log_path.read_text("utf-8", errors="ignore")[-4096:]
            if "Unauthorized: Tunnel not found" in tail:
                log_broken = True
    except Exception:
        pass

    ok, _, _ = check_url(f"{current_tunnel}/health", timeout=6) if current_tunnel.startswith("https://") else (False, 0, "")
    if ok and not log_broken:
        return current_tunnel

    cloudflared_exe = Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe")
    if not cloudflared_exe.exists():
        return current_tunnel

    print("[TUNNEL] Tunnel offline or expired — restarting cloudflared...")
    try:
        subprocess.run(["taskkill", "/F", "/IM", "cloudflared.exe"], capture_output=True, timeout=10)
        if log_path.exists():
            log_path.unlink(missing_ok=True)
        subprocess.Popen(
            [str(cloudflared_exe), "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--logfile", str(log_path), "--no-autoupdate"],
            cwd=str(BACKEND_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        import re
        for _ in range(20):
            time.sleep(1)
            if log_path.exists():
                txt = log_path.read_text("utf-8", errors="ignore")
                m = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", txt)
                if m:
                    new_url = m[-1]
                    _tunnel_file.write_text(new_url, encoding="utf-8")
                    subprocess.run(["git", "add", "tunnel_url.txt"], cwd=str(BACKEND_DIR), capture_output=True)
                    subprocess.run(["git", "commit", "-m", "chore(tunnel): auto-heal active tunnel_url.txt"], cwd=str(BACKEND_DIR), capture_output=True)
                    subprocess.run(["git", "push", "origin", "main"], cwd=str(BACKEND_DIR), capture_output=True)
                    print(f"[TUNNEL] Recovered & synced: {new_url}")
                    return new_url
    except Exception as e:
        print(f"[TUNNEL] Recovery failed: {e}")
    return current_tunnel

PLATFORM_TEST_URLS = {
    "YouTube_Video": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "YouTube_Shorts": "https://www.youtube.com/shorts/L_LUpnjgPso",
    "TikTok": "https://www.tiktok.com/@tiktok/video/7106594312292453675",
    "Twitter_X": "https://twitter.com/Twitter/status/1278370905389649920",
    "Reddit": "https://www.reddit.com/r/NatureIsFuckingLit/comments/16p1t8a/a_stunning_peregrine_falcon/",
    "Vimeo": "https://vimeo.com/76979871",
    "SoundCloud": "https://soundcloud.com/octobersveryown/drake-gods-plan"
}

def check_url(url: str, timeout: int = 10) -> tuple[bool, int, str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Downloadivo-Monitor/5.1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(2048)
            return True, resp.getcode(), data.decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return False, e.code, str(e)
    except Exception as e:
        return False, 0, str(e)

def measure_stream_speed(stream_url: str, duration_sec: int = 5) -> float:
    """Measures download speed in MB/s over duration_sec."""
    try:
        req = urllib.request.Request(stream_url, headers={"User-Agent": "Downloadivo-SpeedTest/5.1"})
        start = time.time()
        bytes_read = 0
        with urllib.request.urlopen(req, timeout=18) as resp:
            while time.time() - start < duration_sec:
                chunk = resp.read(128 * 1024)
                if not chunk:
                    break
                bytes_read += len(chunk)
        elapsed = time.time() - start
        if elapsed > 0 and bytes_read > 0:
            mb_per_sec = (bytes_read / (1024 * 1024)) / elapsed
            return round(mb_per_sec, 2)
    except Exception as e:
        print(f"[SPEED] Error measuring speed: {e}")
    return 0.0

def run_concurrent_benchmark(num_concurrent: int = 3) -> dict:
    """Simulates multiple simultaneous downloads and records aggregate speed."""
    test_url = f"http://127.0.0.1:{PORT}/stream?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DkJQP7kiw5Fk&format=mp3"
    speeds = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=num_concurrent) as executor:
        futures = [executor.submit(measure_stream_speed, test_url, 4) for _ in range(num_concurrent)]
        for f in concurrent.futures.as_completed(futures):
            try:
                speeds.append(f.result())
            except Exception:
                speeds.append(0.0)
    total_speed = round(sum(speeds), 2)
    return {
        "concurrent_streams": num_concurrent,
        "individual_speeds_mb_s": speeds,
        "aggregate_throughput_mb_s": total_speed,
        "status": "PASS" if total_speed > 0.3 else "WARN"
    }

def test_platforms() -> dict:
    results = {}
    for name, test_url in PLATFORM_TEST_URLS.items():
        try:
            enc_url = urllib.parse.quote(test_url)
            info_api = f"http://127.0.0.1:{PORT}/info?url={enc_url}"
            start_t = time.time()
            ok, code, body = check_url(info_api, timeout=15)
            elapsed = round(time.time() - start_t, 2)
            if ok and code == 200 and "title" in body:
                results[name] = {"status": "SUCCESS", "latency_sec": elapsed, "code": code}
            else:
                results[name] = {"status": "FAILED", "latency_sec": elapsed, "code": code, "error": body[:120]}
        except Exception as e:
            results[name] = {"status": "ERROR", "error": str(e)}
    return results

def single_monitoring_cycle() -> dict:
    timestamp = datetime.now().isoformat()
    print(f"\n[{timestamp}] Running Downloadivo Quality & Stability Cycle...")

    # 1. Interior: Backend Health & Tunnel Self-Heal
    global PUBLIC_TUNNEL
    local_ok, local_code, _ = check_url(LOCAL_HEALTH, timeout=5)
    version_ok, version_code, v_body = check_url(LOCAL_VERSION, timeout=5)
    PUBLIC_TUNNEL = heal_tunnel_if_needed() if local_ok else _get_public_tunnel()
    
    # 2. Exterior: Public Cloudflare Tunnel Health
    tunnel_ok, tunnel_code, _ = check_url(f"{PUBLIC_TUNNEL}/health", timeout=10)
    tunnel_apk_ok, _, _ = check_url(f"{PUBLIC_TUNNEL}/Downloadivo_v6.1.1.apk", timeout=10)

    # 3. Concurrent Multi-Stream Speed Benchmark
    benchmark = run_concurrent_benchmark(num_concurrent=3)
    print(f"[SPEED BENCHMARK] Aggregate: {benchmark['aggregate_throughput_mb_s']} MB/s across 3 streams")

    # 4. Multi-Platform Support Verification
    platform_results = test_platforms()
    passed_platforms = sum(1 for v in platform_results.values() if v.get("status") == "SUCCESS")
    total_platforms = len(platform_results)
    print(f"[PLATFORMS] {passed_platforms}/{total_platforms} platforms responsive")

    report = {
        "timestamp": timestamp,
        "interior": {
            "backend_port_8899": "HEALTHY" if local_ok else "OFFLINE",
            "in_app_version_api": "HEALTHY" if version_ok else "OFFLINE",
            "version_data": json.loads(v_body) if version_ok and v_body else None
        },
        "exterior": {
            "public_tunnel_url": PUBLIC_TUNNEL,
            "tunnel_status": "ONLINE" if tunnel_ok else "OFFLINE",
            "apk_serving_status": "AVAILABLE" if tunnel_apk_ok else "CHECKING"
        },
        "speed_benchmark": benchmark,
        "platform_support": platform_results,
        "overall_health": "100% OPERATIONAL" if (local_ok and tunnel_ok and benchmark["aggregate_throughput_mb_s"] > 0) else "DEGRADED"
    }

    try:
        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    except Exception as e:
        print(f"Error saving report: {e}")

    return report

def monitor_loop():
    while True:
        try:
            single_monitoring_cycle()
        except Exception as e:
            print(f"[MONITOR] Unexpected cycle error: {e}")
        time.sleep(60)

if __name__ == "__main__":
    import urllib.parse
    print("=== Starting Downloadivo Continuous Watchdog Engine ===")
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        rep = single_monitoring_cycle()
        print("\nInitial Cycle Summary:")
        print(json.dumps(rep, indent=2))
    else:
        monitor_loop()
