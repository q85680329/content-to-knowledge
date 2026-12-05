@echo off
rem ============================================================================
rem  douyin.cmd - collection side entry (douyin-favorites-knowledge)
rem  Portable: no absolute paths, executable auto-detected.
rem  Login happens here:  douyin.cmd login
rem  New machine: run setup.cmd first, see docs/USER-GUIDE.md
rem ============================================================================
setlocal
set "ROOT=%~dp0"
set "DOUYIN_FAVORITES_CONFIG=%ROOT%config\config.json"
set "DOUYIN_FAVORITES_PROFILE_DIR=%ROOT%profile"
set "HF_HUB_CACHE=%ROOT%models"

set "HF_HUB_OFFLINE="
if exist "%ROOT%models\models--Systran--faster-whisper-large-v3\refs\main" set "HF_HUB_OFFLINE=1"

set "EXE=%ROOT%douyin-favorites-to-knowledge\.venv\Scripts\douyin-favorites-knowledge.exe"
if exist "%EXE%" goto :run_exe

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Run setup.cmd first.
  exit /b 9009
)
python -m douyin_favorites_knowledge.cli %*
exit /b %ERRORLEVEL%

:run_exe
"%EXE%" %*
exit /b %ERRORLEVEL%
