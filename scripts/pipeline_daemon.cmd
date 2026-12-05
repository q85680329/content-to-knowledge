@echo off
rem Resident pipeline wrapper. Called by Windows Task Scheduler / watchdog.
rem NOTE: keep this file ASCII-only with CRLF line endings - Chinese comments
rem break cmd.exe parsing under the system codepage (2026-12-04 lesson).
setlocal
set "ROOT=D:\douyin-knowledge"
set "PY=%ROOT%\douyin-favorites-to-knowledge\.venv\Scripts\python.exe"
if not exist "%ROOT%\logs" mkdir "%ROOT%\logs"
set "DOUYIN_FAVORITES_PROFILE_DIR=%ROOT%\profile"
set "HF_HUB_CACHE=%ROOT%\models"
set "HF_HUB_OFFLINE=1"
cd /d "%ROOT%"
rem Do NOT redirect to pipeline.log here: daemon log() already writes it,
rem a second append handle deadlocks on Windows (no shared write).
"%PY%" "%ROOT%\scripts\pipeline_daemon.py" %*
endlocal
