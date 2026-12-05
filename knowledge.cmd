@echo off
rem ============================================================================
rem  knowledge.cmd - catalog side entry (python -m core.cli)
rem  Portable: no absolute paths, interpreter auto-detected.
rem  New machine: run setup.cmd first, see docs/USER-GUIDE.md
rem ============================================================================
setlocal
set "ROOT=%~dp0"
set "DOUYIN_FAVORITES_CONFIG=%ROOT%config\config.json"
set "DOUYIN_FAVORITES_PROFILE_DIR=%ROOT%profile"
set "HF_HUB_CACHE=%ROOT%models"

rem ---- interpreter: project venv first, PATH fallback for uninitialized machines
set "PY=%ROOT%douyin-favorites-to-knowledge\.venv\Scripts\python.exe"
if exist "%PY%" goto :have_py
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Run setup.cmd first.
  exit /b 9009
)
set "PY=python"
:have_py

rem ---- offline only when the whisper model is fully cached.
rem      refs\main is written by huggingface_hub after a complete download,
rem      so a fresh machine stays online and fetches the model automatically.
set "HF_HUB_OFFLINE="
if exist "%ROOT%models\models--Systran--faster-whisper-large-v3\refs\main" set "HF_HUB_OFFLINE=1"

pushd "%ROOT%" >nul
"%PY%" -m core.cli %*
set "CODE=%ERRORLEVEL%"
popd >nul
exit /b %CODE%
