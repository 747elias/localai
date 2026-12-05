@echo off
rem ======================================================================
rem  LocalAI - Notfall-Stopp: beendet ALLE Prozesse dieser App
rem  (Webserver, Modell-Engines, Downloads).
rem ======================================================================
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
title LocalAI - Stopp

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo.
echo  Stoppe LocalAI ...
echo.

if exist "%ROOT%\.venv\Scripts\python.exe" (
    "%ROOT%\.venv\Scripts\python.exe" -m app.stop_all
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8765/api/shutdown' -TimeoutSec 5 | Out-Null; Start-Sleep -Seconds 3 } catch { }"
)

rem Sicherheitsnetz: alle uebrigen Prozesse, deren Programm in diesem Ordner liegt
set "LOCALAI_ROOT=%ROOT%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$root = $env:LOCALAI_ROOT; Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase) -and $_.ProcessId -ne $PID } | ForEach-Object { Write-Host ('  Beende ' + $_.Name + ' (PID ' + $_.ProcessId + ')'); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

echo.
echo  Fertig - LocalAI ist gestoppt. Zum Neustarten start.bat ausfuehren.
echo.
timeout /t 5
exit /b 0
