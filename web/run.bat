@echo off
cd /d "%~dp0"
if not exist .venv (
  echo Double-click setup.bat first.
  pause
  exit /b 1
)
echo DevPulse: http://127.0.0.1:8000  (close this window to stop it)
start "" /b powershell -NoProfile -Command "for ($i = 0; $i -lt 60; $i++) { try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/health | Out-Null; Start-Process http://127.0.0.1:8000; break } catch { Start-Sleep 1 } }"
.venv\Scripts\python -m uvicorn app.main:app
pause
