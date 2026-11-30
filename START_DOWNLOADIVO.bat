@echo off
title Downloadivo Auto-Launcher
cd /d "C:\Users\DELL\.gemini\antigravity\scratch\FastDownloader"

echo [1/4] Starting backend server (headless)...
set HEADLESS=1
start /min "" "C:\Users\DELL\AppData\Local\Python\pythoncore-3.14-64\python.exe" main.py
timeout /t 3 /nobreak >nul

echo [2/4] Starting Cloudflare tunnel...
if exist cloudflared.log del /f /q cloudflared.log
start /min "" "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel --url http://localhost:8899 --logfile cloudflared.log --no-autoupdate

echo [3/4] Waiting for tunnel URL (15s)...
timeout /t 15 /nobreak >nul

echo [4/4] Extracting tunnel URL & syncing to GitHub...
powershell -NoProfile -Command ^
  "$url = (Get-Content cloudflared.log | Select-String 'trycloudflare\.com' | Select-Object -Last 1).Line; ^
   if ($url -match 'https://([a-z0-9-]+\.trycloudflare\.com)') { ^
     $tunnel = 'https://' + $matches[1]; ^
     Write-Host 'Active Tunnel: ' $tunnel; ^
     $prev = if (Test-Path 'tunnel_url.txt') { (Get-Content 'tunnel_url.txt' -Raw).Trim() } else { '' }; ^
     if ($tunnel -ne $prev) { ^
       Set-Content -Path 'tunnel_url.txt' -Value $tunnel -NoNewline -Encoding UTF8; ^
       git add tunnel_url.txt 2>$null; ^
       git commit -m 'chore(tunnel): auto-sync active tunnel_url.txt' 2>$null; ^
       git push origin main 2>$null; ^
       Write-Host 'Synced new tunnel URL to GitHub!' ^
     } else { Write-Host 'Tunnel URL unchanged.' } ^
   } else { Write-Host 'WARN: Could not find tunnel URL in log yet.' }"

echo.
echo Downloadivo Local + Tunnel is LIVE!
pause
