@echo off
setlocal EnableExtensions

cd /d "%~dp0"
set "APP_PORT=8001"
set "WEABOT_ENV=%~dp0.env"
if exist "%WEABOT_ENV%" (
    for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$p = 8001; foreach ($line in (Get-Content -Path $env:WEABOT_ENV -ErrorAction SilentlyContinue)) { if ($line -match '^\s*PORT\s*=\s*([^#]*?)\s*(?:#.*)?$') { $raw = $Matches[1].Trim().Trim([char]34).Trim([char]39).Trim(); if ($raw -match '^\d{1,5}$') { $n = [int]$raw; if ($n -ge 1 -and $n -le 65535) { $p = $n } else { $p = 8001 } } else { $p = 8001 } } }; Write-Output $p"`) do set "APP_PORT=%%P"
)

echo ============================================================
echo   Weabot 2.0 Service Status Check (Port %APP_PORT%)
echo ============================================================
powershell -NoProfile -Command "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:%APP_PORT%/api/health' -TimeoutSec 3; Write-Host ('Status:         RUNNING (v' + $r.version + ')') -ForegroundColor Green; Write-Host ('Live Signer:    ' + $(if ($r.signer_ready) {'READY'} else {'NOT CONFIGURED (Read-Only)'})); Write-Host ('Auto Strategy:  ' + $(if ($r.bot_running) {'RUNNING'} else {'PAUSED'})); Write-Host ('Emergency Halt: ' + $(if ($r.emergency_halted) {'ACTIVE'} else {'NORMAL'})); } catch { Write-Host 'Status:         NOT RUNNING (cannot reach /api/health)' -ForegroundColor Red }"
echo.
pause
