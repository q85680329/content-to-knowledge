@echo off
rem ============================================================================
rem  console.cmd - open the local console (no cloud, no window in taskbar)
rem  Serves admin-panel/index.html from 127.0.0.1:18888 using local data only.
rem ============================================================================
setlocal
set "ROOT=%~dp0"
set "PORT=18888"
set "PY=%ROOT%douyin-favorites-to-knowledge\.venv\Scripts\pythonw.exe"

if exist "%PY%" goto :have_py
where pythonw >nul 2>nul
if errorlevel 1 (
  echo [ERROR] pythonw not found. Run setup.cmd first.
  pause
  exit /b 9009
)
set "PY=pythonw"
:have_py

rem already running? just open the page
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
  start "" "http://127.0.0.1:%PORT%/"
  exit /b 0
)

start "" "%PY%" "%ROOT%scripts\console_server.py"
timeout /t 2 >nul
start "" "http://127.0.0.1:%PORT%/"
exit /b 0
