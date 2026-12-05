@echo off
setlocal EnableExtensions

cd /d "%~dp0"
title Weabot 2.0 - Live Weather Trading Console

set "OPEN_BROWSER=1"
set "FORCE_REBUILD=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-browser" set "OPEN_BROWSER=0"
if /I "%~1"=="--rebuild" set "FORCE_REBUILD=1"
shift
goto parse_args
:args_done

set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_EXE%" (
    echo [ERROR] Python virtualenv not found: "%PY_EXE%"
    echo Please run: python -m venv .venv ^&^& .venv\Scripts\pip install -e ".[dev]"
    pause
    exit /b 1
)

if not exist "%~dp0.env" (
    echo [INFO] .env not found - starting in Read-Only Observation Mode.
    echo        Configure POLYMARKET_PRIVATE_KEY in .env to enable live trading.
)

if "%FORCE_REBUILD%"=="1" (
    echo [Weabot] Rebuilding frontend web\dist ...
    pushd "%~dp0web"
    call npm.cmd run build
    set "BUILD_RC=%ERRORLEVEL%"
    popd
    if not "%BUILD_RC%"=="0" (
        echo [ERROR] Frontend build failed ^(exit code %BUILD_RC%^).
        pause
        exit /b %BUILD_RC%
    )
) else if not exist "%~dp0web\dist\index.html" (
    echo [Weabot] Frontend bundle missing, building web\dist ...
    pushd "%~dp0web"
    call npm.cmd run build
    set "BUILD_RC=%ERRORLEVEL%"
    popd
    if not "%BUILD_RC%"=="0" (
        echo [ERROR] Frontend build failed ^(exit code %BUILD_RC%^).
        pause
        exit /b %BUILD_RC%
    )
)

set "APP_PORT=8001"
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /I "%%A"=="PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
)
set "APP_URL=http://127.0.0.1:%APP_PORT%"

echo ============================================================
echo   Weabot 2.0 - Polymarket Weather Trading Console
echo   Console URL: %APP_URL%
echo   Press Ctrl+C to stop cleanly.
echo ============================================================
echo.

if "%OPEN_BROWSER%"=="1" (
    start "" /B powershell -NoProfile -WindowStyle Hidden -Command "for ($i = 0; $i -lt 30; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing -Uri '%APP_URL%/api/health' -TimeoutSec 1; if ($r.StatusCode -eq 200) { Start-Process '%APP_URL%'; break } } catch {} ; Start-Sleep -Milliseconds 500 }"
)

set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
"%PY_EXE%" -m weabot.cli
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [Weabot] Exited with error code %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
