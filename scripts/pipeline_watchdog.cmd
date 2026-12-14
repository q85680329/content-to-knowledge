@echo off
rem Pipeline watchdog: every 5 min, restart the daemon if its lock port is free.
rem The daemon itself holds a single-instance lock on port 18735, so a duplicate
rem launch exits immediately - safe to trigger repeatedly.
setlocal
set "ROOT=D:\douyin-knowledge"
set "PY=%ROOT%\douyin-favorites-to-knowledge\.venv\Scripts\python.exe"
set "PYW=%ROOT%\douyin-favorites-to-knowledge\.venv\Scripts\pythonw.exe"

:loop
netstat -ano | findstr ":18735 " | findstr "LISTENING" >nul
if errorlevel 1 (
  echo [%date% %time%] daemon down, starting >> "%ROOT%\logs\watchdog.log"
  start "" /b "%PYW%" "%ROOT%\scripts\pipeline_daemon.py"
)
timeout /t 300 /nobreak >nul
goto loop
