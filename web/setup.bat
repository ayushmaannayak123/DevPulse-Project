@echo off
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
%PY% -c "import sys; sys.exit(sys.version_info < (3, 12))"
if errorlevel 1 (
  echo DevPulse needs Python 3.12 or newer from https://www.python.org/downloads/
  pause
  exit /b 1
)
if not exist .venv %PY% -m venv .venv
.venv\Scripts\python -m pip install -q -r requirements.txt
if errorlevel 1 (
  echo Installing the packages failed. The reason is above.
  pause
  exit /b 1
)
if not exist .env copy .env.example .env >nul
echo Paste your two keys into .env and save it. Then double-click run.bat.
if not defined CI notepad .env
