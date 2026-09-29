@echo off
REM ============================================================
REM  SUPREME-UB deploy / start script (Windows)
REM
REM  Usage:
REM    start.bat                normal start (auto sharding)
REM    start.bat --headless     no management bot (SUPREME_SKIP_BOT=true)
REM    start.bat --single       force one process (no supervisor)
REM    start.bat --check        run preflight only, do not start
REM
REM  Environment knobs (all optional - defaults come from CPU count):
REM    SUPREME_MODE=auto|sharded|single
REM    SUPREME_SHARD_COUNT=N     hosted-bot shards
REM    SUPREME_UB_SHARDS=N       userbot shards
REM    SUPREME_HTTP_VERSION=1.1|2   (default 1.1; HTTP/2 measured 60x more
REM                                  CPU per Bot API call)
REM
REM  NOTE: install cryptg. Without it Telethon uses pure-Python AES on the
REM  event loop thread and a 500KB photo upload blocks every bot for ~1s.
REM    pip install -r requirements.txt
REM ============================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"

if not exist ".env" (
    echo [start] .env not found - copying .env.example as template
    copy /Y ".env.example" ".env" >nul
    echo [start] EDIT .env and set BOT_TOKEN + OWNER_ID before first run
    exit /b 1
)

set "PY=py"
where py >nul 2>nul || set "PY=python"
if defined PYTHON set "PY=%PYTHON%"

set "CHECK_ONLY=0"
:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="--headless" set "SUPREME_SKIP_BOT=true"
if /i "%~1"=="--single"   set "SUPREME_MODE=single"
if /i "%~1"=="--sharded"  set "SUPREME_MODE=sharded"
if /i "%~1"=="--check"    set "CHECK_ONLY=1"
shift
goto parse_args
:args_done

echo [start] preflight check...
%PY% preflight.py
if errorlevel 1 (
    echo [start] preflight FAILED - fix the issues above
    exit /b 1
)

if "%CHECK_ONLY%"=="1" (
    echo [start] --check: preflight passed, not starting
    exit /b 0
)

REM Show how many processes are about to exist: one supreme.py becomes a
REM supervisor plus one process per shard.
echo [start] resolved topology:
%PY% -c "import os;from shard.topology import default_shard_counts;m=os.getenv('SUPREME_MODE','auto').lower();h,u=default_shard_counts();h=int(os.getenv('SUPREME_SHARD_COUNT') or 0) or h;u=int(os.getenv('SUPREME_UB_SHARDS') or 0) or u;c=os.cpu_count() or 1;print('[start]   mode=single  -> 1 process (%d CPU visible)'%c) if m=='single' else print('[start]   mode=%-8s -> %d processes (%d host + %d ub + 1 lead) on %d CPU'%(m or 'auto',h+u+1,h,u,c));print('[start]   HTTP/%s'%(os.getenv('SUPREME_HTTP_VERSION') or '1.1'))"
if errorlevel 1 echo [start]   (topology preview unavailable - continuing)

echo [start] launching SUPREME-UB...
%PY% supreme.py
endlocal
