@echo off
setlocal EnableExtensions

cd /d "%~dp0"
set "APP_PORT=8001"
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /I "%%A"=="PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
)

echo ============================================================
echo   Weabot 2.0 Service Status Check (Port %APP_PORT%)
echo ============================================================
powershell -NoProfile -Command "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:%APP_PORT%/api/health' -TimeoutSec 3; Write-Host ('Status:         RUNNING (v' + $r.version + ')') -ForegroundColor Green; Write-Host ('Live Signer:    ' + $(if ($r.signer_ready) {'READY'} else {'NOT CONFIGURED (Read-Only)'})); Write-Host ('Auto Strategy:  ' + $(if ($r.bot_running) {'RUNNING'} else {'PAUSED'})); Write-Host ('Emergency Halt: ' + $(if ($r.emergency_halted) {'ACTIVE'} else {'NORMAL'})); } catch { Write-Host 'Status:         NOT RUNNING (cannot reach /api/health)' -ForegroundColor Red }"
echo.
pause
