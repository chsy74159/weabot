@echo off
setlocal EnableExtensions

cd /d "%~dp0"
set "APP_PORT=8001"
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /I "%%A"=="PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
)

echo [Weabot] Stopping processes on port %APP_PORT% or running weabot.cli ...
powershell -NoProfile -Command "$stopped = 0; $conns = Get-NetTCPConnection -LocalPort %APP_PORT% -State Listen -ErrorAction SilentlyContinue; foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue; $stopped++ }; Get-CimInstance Win32_Process | Where-Object { @echo off
setlocal EnableExtensions

cd /d "%~dp0"
set "APP_PORT=8001"
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /I "%%A"=="PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
)

echo [Weabot] Stopping processes on port %APP_PORT% or running weabot.cli ...
powershell -NoProfile -Command "$stopped = 0; $conns = Get-NetTCPConnection -LocalPort %APP_PORT% -State Listen -ErrorAction SilentlyContinue; foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue; $stopped++ }; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*weabot.cli*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $stopped++ }; if ($stopped -gt 0) { Write-Host ('[Weabot] Stopped ' + $stopped + ' process(es).') -ForegroundColor Green } else { Write-Host '[Weabot] No running Weabot service found.' -ForegroundColor Yellow }"
pause
.Name -like 'python*' -and @echo off
setlocal EnableExtensions

cd /d "%~dp0"
set "APP_PORT=8001"
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /I "%%A"=="PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
)

echo [Weabot] Stopping processes on port %APP_PORT% or running weabot.cli ...
powershell -NoProfile -Command "$stopped = 0; $conns = Get-NetTCPConnection -LocalPort %APP_PORT% -State Listen -ErrorAction SilentlyContinue; foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue; $stopped++ }; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*weabot.cli*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $stopped++ }; if ($stopped -gt 0) { Write-Host ('[Weabot] Stopped ' + $stopped + ' process(es).') -ForegroundColor Green } else { Write-Host '[Weabot] No running Weabot service found.' -ForegroundColor Yellow }"
pause
.CommandLine -like '*weabot.cli*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $stopped++ }; if ($stopped -gt 0) { Write-Host ('[Weabot] Stopped ' + $stopped + ' process(es).') -ForegroundColor Green } else { Write-Host '[Weabot] No running Weabot service found.' -ForegroundColor Yellow }"
pause
