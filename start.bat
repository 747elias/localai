@echo off
rem ======================================================================
rem  LocalAI - Start (Doppelklick)
rem  Laeuft unsichtbar im Hintergrund - es bleibt kein Fenster offen.
rem  Der Browser oeffnet sofort eine Startseite (app\static\starting.html),
rem  die zu LocalAI wechselt, sobald der Webserver bereit ist.
rem  Beim ersten Start wird alles selbst installiert (uv, Python 3.12, Pakete,
rem  llama.cpp) - nur in diesen Ordner, ohne Admin-Rechte.
rem  Fortschritt/Fehler: Startseite im Browser, Details in logs\start.log.
rem  Beenden: Button "Alles stoppen" in LocalAI oder stop.bat.
rem  Fehlersuche mit sichtbarem Fenster: start.bat visible
rem ======================================================================
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"

set "MODE=%~1"
if /i "%MODE%"=="hidden" goto :main
if /i "%MODE%"=="hidden-restart" goto :main
if /i "%MODE%"=="visible" goto :main
set "NEXTMODE=hidden"
if /i "%MODE%"=="restart" set "NEXTMODE=hidden-restart"

rem ---------------------------------------------------------------------
rem  Sich selbst unsichtbar neu starten - dieses Fenster schliesst sofort.
rem ---------------------------------------------------------------------
set "LOCALAI_BAT=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "Start-Process -FilePath $env:LOCALAI_BAT -ArgumentList $env:NEXTMODE -WorkingDirectory (Split-Path -Parent $env:LOCALAI_BAT) -WindowStyle Hidden"
if not errorlevel 1 exit /b 0
rem PowerShell nicht verfuegbar: im sichtbaren Fenster weitermachen
set "MODE=%NEXTMODE%"

:main
chcp 65001 >nul
title LocalAI
set "RESTART="
if /i "%MODE%"=="hidden-restart" set "RESTART=1"

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "UV_DIR=%ROOT%\tools\uv"
set "UV=%ROOT%\tools\uv\uv.exe"
set "LOCALAI_UV=%UV%"
set "UV_PYTHON_INSTALL_DIR=%ROOT%\tools\python"
set "UV_CACHE_DIR=%ROOT%\tools\uv-cache"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_PROJECT_ENVIRONMENT=%ROOT%\.venv"
set "UV_LINK_MODE=copy"
set "VIRTUAL_ENV="
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "HF_HOME=%ROOT%\cache\hf"
set "PY=%ROOT%\.venv\Scripts\python.exe"
set "LOG=%ROOT%\logs\start.log"
set "STATUS=%ROOT%\data\start-status.js"
set "PAGE=%ROOT%\app\static\starting.html"
set "LOCK=%ROOT%\data\start.lock"
if not exist "%ROOT%\logs" mkdir "%ROOT%\logs"
if not exist "%ROOT%\data" mkdir "%ROOT%\data"

rem ---------------------------------------------------------------------
rem  Laeuft LocalAI schon? Dann nur den Browser oeffnen.
rem ---------------------------------------------------------------------
if defined RESTART goto :lock_start
curl.exe -s -m 2 http://127.0.0.1:8765/api/health 2>nul | findstr /c:"localai" >nul 2>nul
if errorlevel 1 goto :not_running
start "" "http://127.0.0.1:8765"
exit /b 0
:not_running

rem ---------------------------------------------------------------------
rem  Nur ein Start gleichzeitig: Die Sperrdatei bleibt offen, solange LocalAI laeuft.
rem  Ist sie belegt, startet LocalAI gerade - dann nur die Startseite zeigen.
rem  Die Startseite wird VOR dem Sperren geoeffnet (der Browser darf die Sperre
rem  nicht erben).
rem ---------------------------------------------------------------------
2>nul (>>"%LOCK%" type nul) || goto :busy
call :status start
start "" "%PAGE%"

:lock_start
set "TRIES=0"
:lock
set "RAN="
set "RUNCODE=0"
2>nul (9>"%LOCK%" call :run)
if defined RAN goto :after_run
if not defined RESTART exit /b 0
set /a TRIES+=1
if %TRIES% geq 20 exit /b 1
ping -n 2 127.0.0.1 >nul
goto :lock

:busy
rem LocalAI startet gerade bzw. laeuft: nur die Startseite zeigen (sie wechselt zu LocalAI)
start "" "%PAGE%"
exit /b 0

:after_run
if "%RUNCODE%"=="42" goto :updated
exit /b %RUNCODE%

:updated
rem  Update wurde installiert: neue start.bat uebernehmen und neu starten (ohne neue
rem  Startseite). Muss EINE Zeile sein - danach ist diese Datei bereits ersetzt.
if exist "%ROOT%\start.bat.new" (move /y "%ROOT%\start.bat.new" "%ROOT%\start.bat" >nul & "%ROOT%\start.bat" hidden-restart) else ("%ROOT%\start.bat" hidden-restart)
exit /b 0

rem =====================================================================
:run
set "RAN=1"
echo.>>"%LOG%"
echo ===== Start %date% %time% (%MODE%) =====>>"%LOG%"

call :status start

rem ---------------------------------------------------------------------
rem  1. uv herunterladen (Paket- und Python-Verwaltung), nur beim ersten Start
rem ---------------------------------------------------------------------
if exist "%UV%" goto :have_uv
call :status uv
echo uv fehlt - Download>>"%LOG%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = $env:UV_DIR; New-Item -ItemType Directory -Force -Path $d | Out-Null; $zip = Join-Path $d 'uv-download.zip'; Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile $zip; Expand-Archive -Path $zip -DestinationPath $d -Force; Remove-Item $zip; if (-not (Test-Path (Join-Path $d 'uv.exe'))) { Get-ChildItem -Path $d -Recurse -Filter 'uv*.exe' | Move-Item -Destination $d -Force }" >>"%LOG%" 2>&1
if exist "%UV%" goto :have_uv
echo FEHLER: uv konnte nicht heruntergeladen werden.>>"%LOG%"
call :status error uv
set "RUNCODE=1"
exit /b 1

:have_uv
rem ---------------------------------------------------------------------
rem  2. Python 3.12 + Pakete (uv sync) - nur wenn sich pyproject.toml/uv.lock
rem     seit dem letzten Mal geaendert haben (erster Start, nach Updates)
rem ---------------------------------------------------------------------
set "STAMP=%ROOT%\.venv\localai-sync.stamp"
if not exist "%PY%" goto :do_sync
if not exist "%STAMP%" goto :do_sync
copy /b "%ROOT%\pyproject.toml"+"%ROOT%\uv.lock" "%ROOT%\.venv\localai-sync.now" >nul 2>nul
fc /b "%ROOT%\.venv\localai-sync.now" "%STAMP%" >nul 2>nul
if not errorlevel 1 goto :synced
:do_sync
if exist "%PY%" (call :status sync) else (call :status install)
echo uv sync>>"%LOG%"
"%UV%" sync --frozen >>"%LOG%" 2>&1
if not errorlevel 1 goto :sync_ok
echo uv sync fehlgeschlagen - Wiederholung mit Details>>"%LOG%"
"%UV%" sync --frozen -v >>"%LOG%" 2>&1
if not errorlevel 1 goto :sync_ok
echo FEHLER: Die Python-Umgebung konnte nicht eingerichtet werden.>>"%LOG%"
call :status error sync
set "RUNCODE=1"
exit /b 1
:sync_ok
if exist "%PY%" copy /b "%ROOT%\pyproject.toml"+"%ROOT%\uv.lock" "%STAMP%" >nul 2>nul
:synced
if exist "%PY%" goto :have_py
echo FEHLER: .venv\Scripts\python.exe fehlt nach uv sync.>>"%LOG%"
call :status error nopy
set "RUNCODE=1"
exit /b 1

:have_py
rem ---------------------------------------------------------------------
rem  3. llama.cpp-Engines (CPU + Vulkan) - nur wenn eine fehlt
rem ---------------------------------------------------------------------
if exist "%ROOT%\engines\llamacpp-cpu\version.json" if exist "%ROOT%\engines\llamacpp-vulkan\version.json" goto :engines_ok
call :status engines
echo llama.cpp-Engines fehlen - Download>>"%LOG%"
"%PY%" -m app.setup_engines >nul 2>&1
if errorlevel 1 echo HINWEIS: Mindestens eine llama.cpp-Engine fehlt. LocalAI startet trotzdem.>>"%LOG%"
:engines_ok

rem ---------------------------------------------------------------------
rem  4. Webserver starten (laeuft unsichtbar, bis "Alles stoppen")
rem ---------------------------------------------------------------------
call :status server
echo Starte Webserver>>"%LOG%"
"%PY%" -m app --mark-ready >>"%LOG%" 2>&1
set "EXITCODE=%errorlevel%"
echo Webserver beendet (Code %EXITCODE%)>>"%LOG%"
set "RUNCODE=%EXITCODE%"
if "%EXITCODE%"=="0" goto :ended
if "%EXITCODE%"=="42" exit /b 42
if "%EXITCODE%"=="3" goto :portbusy
call :status error "crash %EXITCODE%"
exit /b %EXITCODE%
:portbusy
call :status error port
exit /b 3
:ended
call :status stopped
exit /b 0

rem ---------------------------------------------------------------------
rem  Status fuer die Startseite schreiben: call :status SCHRITT [CODE]
rem ---------------------------------------------------------------------
:status
>"%STATUS%" echo window.LOCALAI_START={step:"%~1",code:"%~2"};
exit /b 0
