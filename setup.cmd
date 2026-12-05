@echo off
rem ============================================================================
rem  setup.cmd - one-shot environment bootstrap for a fresh clone
rem
rem  What it does automatically (stage 1):
rem    1. verify Python 3.11 + ffmpeg
rem    2. create venv
rem    3. install dependencies (+ optional CUDA runtime)
rem    4. install the collector sub-project and its bundled wheel
rem    5. download the Playwright chromium driver
rem    6. create data directories
rem    7. initialize the catalog index
rem    8. run the toolchain self-check
rem
rem  Where it STOPS for you (see docs/USER-GUIDE.md):
rem    - GPU question (yes/no)
rem    - transcription choice + QR login  (handed to: douyin.cmd setup)
rem
rem  Prompts are English on purpose: .cmd files are read in the OEM code page,
rem  so non-ASCII text can garble on other machines. Full Chinese walkthrough
rem  lives in docs/USER-GUIDE.md.
rem ============================================================================
setlocal
set "ROOT=%~dp0"
set "COLLECTOR=%ROOT%douyin-favorites-to-knowledge"
set "VENV=%COLLECTOR%\.venv"
set "PY=%VENV%\Scripts\python.exe"
set "CHECK_ONLY="
if /i "%~1"=="--check" set "CHECK_ONLY=1"

echo.
echo ============================================================
echo   Douyin favorites to local knowledge base - setup
echo   Target folder: %ROOT%
if defined CHECK_ONLY echo   MODE: check only, nothing will be installed
echo ============================================================
echo.

rem ---------------------------------------------------------------- [1] Python
echo [1/8] Checking Python 3.11 ...
py -3.11 -V >nul 2>nul
if errorlevel 1 (
  echo   [FAIL] Python 3.11 not found.
  echo.
  echo   Install it, then run this script again:
  echo     https://www.python.org/downloads/release/python-3119/
  echo   During install, tick "Add python.exe to PATH".
  echo.
  echo   Do NOT use 3.12 / 3.13: numpy 2.4 and ctranslate2 4.9 are
  echo   only verified on 3.11 here.
  exit /b 9009
)
for /f "tokens=*" %%V in ('py -3.11 -V 2^>^&1') do echo   ok: %%V

rem ---------------------------------------------------------------- [2] ffmpeg
echo [2/8] Checking ffmpeg ...
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo   [WARN] ffmpeg not found on PATH.
  echo          Video download / keyframe extraction will fail without it.
  echo          Windows: winget install Gyan.FFmpeg    then reopen the terminal.
) else (
  echo   ok
)

rem ------------------------------------------------ [3] collector sub-project
echo [3/8] Checking collector sub-project ...
if not exist "%COLLECTOR%\pyproject.toml" (
  echo   [FAIL] %COLLECTOR% is missing.
  echo.
  echo   This folder is a separate open-source project. Clone it first:
  echo     git clone https://gitee.com/tars123/douyin-favorites-to-knowledge.git "%COLLECTOR%"
  echo   then run setup.cmd again.
  exit /b 9009
)
echo   ok

if defined CHECK_ONLY (
  echo.
  if exist "%PY%" (
    echo   venv: already present at %VENV%
  ) else (
    echo   venv: not yet created
  )
  echo.
  echo   Check complete - nothing installed.
  echo   Run "setup.cmd" without --check to proceed.
  exit /b 0
)

rem ---------------------------------------------------------------- [4] venv
echo [4/8] Creating virtual environment ...
if exist "%PY%" (
  echo   already exists, reusing
) else (
  py -3.11 -m venv "%VENV%"
  if errorlevel 1 (
    echo   [FAIL] venv creation failed.
    exit /b 1
  )
  echo   created
)

rem ---------------------------------------------------------------- [5] deps
echo [5/8] Installing dependencies ...
"%PY%" -m pip install --upgrade pip --quiet
"%PY%" -m pip install -r "%ROOT%requirements.txt"
if errorlevel 1 (
  echo   [FAIL] core dependencies failed to install.
  exit /b 1
)
echo   installing collector package ...
"%PY%" -m pip install -e "%COLLECTOR%"
if errorlevel 1 (
  echo   [FAIL] collector install failed. If it complains about the local
  echo          wheel, check %COLLECTOR%\vendor\wheels\ has the .whl file.
  exit /b 1
)

rem ------------------------------------------------------------ [6] GPU (STOP)
echo.
echo [6/8] GPU acceleration - YOUR CHOICE
echo.
echo   Do you have an NVIDIA graphics card?
echo     Y = install CUDA runtime (transcription ~82x realtime)
echo     N = CPU only (transcription ~10x realtime, int8)
echo   Either way works. You can change this later by installing
echo   requirements-gpu.txt.
echo.
set "GPU_ANS="
set /p "GPU_ANS=  Your choice [Y/N]: "
if /i "%GPU_ANS%"=="Y" (
  echo   installing CUDA runtime ...
  "%PY%" -m pip install -r "%ROOT%requirements-gpu.txt"
  if errorlevel 1 (
    echo   [WARN] CUDA runtime install failed; falling back to CPU at runtime.
  ) else (
    echo   ok - GPU runtime ready
  )
) else (
  echo   ok - CPU mode
)

rem ------------------------------------------------------------ [7] playwright
echo [7/8] Downloading Playwright chromium ...
"%PY%" -m playwright install chromium
if errorlevel 1 (
  echo   [WARN] chromium download failed. Login and sync need it.
  echo          Retry manually: "%PY%" -m playwright install chromium
)

rem --------------------------------------------------------- [8] dirs + index
echo [8/8] Creating data folders and initializing catalog ...
for %%D in (config\state config\backup profile models media logs output douyin-kb) do (
  if not exist "%ROOT%%%D" mkdir "%ROOT%%%D" >nul 2>nul
)
echo   folders ready

if exist "%ROOT%config\config.json" (
  echo   config found, rebuilding index ...
  call "%ROOT%knowledge.cmd" rebuild >nul
) else (
  echo   no config yet - skipped, run "setup" below to create it
)

if exist "%ROOT%config\config.json" (
  echo.
  echo ============================================================
  echo   Config already exists - first-time setup is done.
  echo.
  echo   To log in again:      douyin.cmd login
  echo   To change the folder: douyin.cmd setup --force
  echo ============================================================
  endlocal
  exit /b 0
)

echo.
echo ============================================================
echo   Environment ready.
echo.
echo   Next step is interactive, two stops:
echo     1. choose transcription (pick 3 = local Whisper for offline use)
echo     2. scan the QR code with the Douyin app on your phone
echo.
echo   The knowledge folder is preset to:  %ROOT%douyin-kb
echo   Change it later with:  douyin.cmd setup --force
echo ============================================================
echo.
set "GO="
set /p "GO=Start first-time setup now? [Y/N]: "
if /i not "%GO%"=="Y" (
  echo.
  echo   Skipped. Run this when ready:
  echo     douyin.cmd setup --knowledge-dir "%ROOT%douyin-kb"
  echo   Then verify with:
  echo     "%PY%" scripts\check_toolchain.py
  exit /b 0
)

call "%ROOT%douyin.cmd" setup --knowledge-dir "%ROOT%douyin-kb"
if errorlevel 1 (
  echo.
  echo [WARN] setup returned an error. Re-run:  douyin.cmd setup
)

echo.
echo Running toolchain self-check ...
"%PY%" "%ROOT%scripts\check_toolchain.py"
echo.
echo Done. See docs\USER-GUIDE.md for the daily workflow.
endlocal
exit /b 0
