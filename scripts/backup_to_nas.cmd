@echo off
rem NAS backup (stage 1): mirror the knowledge base + catalog to UGREEN DXP4800 SMB.
rem STATUS: skeleton - fill NAS_HOST / NAS_SHARE / NAS_USER before first run.
rem Uses robocopy /MIR: DESTINATION MIRRORS SOURCE (deleted local files get deleted on NAS).
rem Safety: always run with /L (dry-run) first by calling with --dry argument.
setlocal
set "ROOT=D:\douyin-knowledge"
set "NAS_HOST=192.168.1.100"
set "NAS_SHARE=backup"
set "NAS_USER=replace_me"
set "NAS_PASS=replace_me"
set "DEST=\\%NAS_HOST%\%NAS_SHARE%\douyin-knowledge"

if "%~1"=="--dry" (
  set "FLAGS=/L /NP"
) else (
  set "FLAGS=/NP /R:2 /W:5"
)

net use "%DEST%" /user:"%NAS_USER%" "%NAS_PASS%" >nul 2>&1
if errorlevel 1 (
  echo 连接 NAS 失败，请检查地址/账号/密码
  exit /b 1
)

rem 1) catalog + config + review drafts (small, critical)
robocopy "%ROOT%\config" "%DEST%\config" /E %FLAGS%
robocopy "%ROOT%\review" "%DEST%\review" /E %FLAGS%
robocopy "%ROOT%\ima-export" "%DEST%\ima-export" /E %FLAGS%

rem 2) knowledge base markdown (the actual content)
robocopy "%ROOT%\douyin-kb" "%DEST%\douyin-kb" /E %FLAGS%

rem 3) transcripts/summaries are IN catalog.sqlite3 (backed up above).
rem    media/ is intentionally excluded - too large, re-downloadable.

echo 备份完成：%DEST%
endlocal
