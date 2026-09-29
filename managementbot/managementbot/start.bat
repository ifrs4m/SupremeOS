@echo off
REM ============================================================
REM  SUPREME-UB deploy / start script (Windows)
REM  Usage:  start.bat   (or:  start.bat --headless)
REM  --headless  -> runs without the management bot (SUPREME_SKIP_BOT=true)
REM ============================================================
setlocal
cd /d "%~dp0"

if not exist ".env" (
    echo [start] .env not found - copying .env.example as template
    copy /Y ".env.example" ".env" >nul
    echo [start] EDIT .env and set BOT_TOKEN + OWNER_ID before first run
    exit /b 1
)

set "PY=py"
where py >nul 2>nul || set "PY=python"

if "%1"=="--headless" set "SUPREME_SKIP_BOT=true"

echo [start] preflight check...
%PY% preflight.py
if errorlevel 1 (
    echo [start] preflight FAILED - fix the issues above
    exit /b 1
)

echo [start] launching SUPREME-UB...
%PY% supreme.py
endlocal
