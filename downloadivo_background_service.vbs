' Downloadivo Silent 24/7 Background Service Launcher
' Runs both Python Server and Cloudflare Tunnel invisibly without console windows

Set WshShell = CreateObject("WScript.Shell")
Set Env = WshShell.Environment("Process")
Env("HEADLESS") = "1"

' 1. Clear stale cloudflared.log so _get_public_tunnel_url picks only current active tunnel
On Error Resume Next
Set fso = CreateObject("Scripting.FileSystemObject")
If fso.FileExists("C:\Users\DELL\.gemini\antigravity\scratch\FastDownloader\cloudflared.log") Then
    fso.DeleteFile "C:\Users\DELL\.gemini\antigravity\scratch\FastDownloader\cloudflared.log", True
End If
On Error GoTo 0

' 2. Start Downloadivo Python Engine in Background (Hidden, Headless)
WshShell.Run "cmd /c cd /d C:\Users\DELL\.gemini\antigravity\scratch\FastDownloader && set HEADLESS=1 && C:\Users\DELL\AppData\Local\Python\pythoncore-3.14-64\python.exe main.py", 0, False

' 3. Wait 2 seconds for server to bind port 8899
WScript.Sleep 2000

' 4. Start Cloudflare Live Tunnel in Background (Hidden) with clean log file
WshShell.Run "cmd /c cd /d C:\Users\DELL\.gemini\antigravity\scratch\FastDownloader && cloudflared tunnel --url http://localhost:8899 --logfile cloudflared.log --no-autoupdate", 0, False
