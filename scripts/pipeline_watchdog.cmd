@echo off
rem Pipeline watchdog: every 5 min, restart the daemon if its lock port is free.
rem The daemon itself holds a single-instance lock on port 18735, so a duplicate
rem launch exits immediately - safe to trigger repeatedly.
setlocal
set "ROOT=D:\douyin-knowledge"
set "PY=%ROOT%\douyin-favorites-to-knowledge\.venv\Scripts\python.exe"

:loop
netstat -ano | findstr ":18735 " | findstr "LISTENING" >nul
if errorlevel 1 (
  echo [%date% %time%] daemon down, starting >> "%ROOT%\logs\watchdog.log"
  start "" /b cmd /c ""%ROOT%\scripts\pipeline_daemon.cmd""
)
timeout /t 300 /nobreak >nul
goto loop
