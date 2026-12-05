@echo off
rem ======================================================================
rem  LocalAI - Start
rem  Installiert beim ersten Start alles selbst (uv, Python 3.12, Pakete,
rem  llama.cpp) - nur in diesen Ordner, ohne Admin-Rechte.
rem ======================================================================
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
title LocalAI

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
set "OPENBROWSER=--open-browser"
if /i "%~1"=="restart" set "OPENBROWSER="
if not exist "%ROOT%\logs" mkdir "%ROOT%\logs"
echo.>>"%LOG%"
echo ===== Start %date% %time% =====>>"%LOG%"

echo.
echo  ==================================================
echo    LocalAI - lokale KI-Modelle im Browser
echo  ==================================================
echo.

rem ---------------------------------------------------------------------
rem  Laeuft LocalAI schon? Dann nur den Browser oeffnen.
rem ---------------------------------------------------------------------
if /i "%~1"=="restart" goto :after_check
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/api/health' -TimeoutSec 2; if ($r.app -eq 'localai') { exit 0 } else { exit 1 } } catch { exit 1 }"
if not errorlevel 1 (
    echo  LocalAI laeuft bereits - oeffne nur den Browser ...
    start "" "http://127.0.0.1:8765"
    timeout /t 3 >nul
    exit /b 0
)
:after_check

rem ---------------------------------------------------------------------
rem  1. uv herunterladen (Paket- und Python-Verwaltung)
rem ---------------------------------------------------------------------
if exist "%UV%" goto :have_uv
echo  [1/4] Lade uv herunter (einmalig, ca. 20 MB) ...
echo uv fehlt - Download>>"%LOG%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = $env:UV_DIR; New-Item -ItemType Directory -Force -Path $d | Out-Null; $zip = Join-Path $d 'uv-download.zip'; Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile $zip; Expand-Archive -Path $zip -DestinationPath $d -Force; Remove-Item $zip; if (-not (Test-Path (Join-Path $d 'uv.exe'))) { Get-ChildItem -Path $d -Recurse -Filter 'uv*.exe' | Move-Item -Destination $d -Force }" >>"%LOG%" 2>&1
if exist "%UV%" goto :have_uv
echo.
echo  FEHLER: uv konnte nicht heruntergeladen werden.
echo  Bitte Internetverbindung pruefen und start.bat erneut starten.
echo  Details stehen in: logs\start.log
echo.
pause
exit /b 1

:have_uv
echo  [1/4] uv vorhanden.

rem ---------------------------------------------------------------------
rem  2. Python 3.12 + Pakete einrichten (uv sync)
rem ---------------------------------------------------------------------
echo  [2/4] Python-Umgebung einrichten/pruefen (beim ersten Mal einige Minuten) ...
"%UV%" sync --frozen
if not errorlevel 1 goto :synced
echo uv sync fehlgeschlagen - Wiederholung mit Details>>"%LOG%"
"%UV%" sync --frozen -v >>"%LOG%" 2>&1
if not errorlevel 1 goto :synced
echo.
echo  FEHLER: Die Python-Umgebung konnte nicht eingerichtet werden.
echo  Moegliche Ursachen: keine Internetverbindung, zu wenig Speicherplatz,
echo  Virenscanner blockiert Dateien. Details stehen in: logs\start.log
echo.
pause
exit /b 1

:synced
if exist "%PY%" goto :have_py
echo.
echo  FEHLER: .venv\Scripts\python.exe fehlt nach uv sync. Details: logs\start.log
echo.
pause
exit /b 1

:have_py
rem ---------------------------------------------------------------------
rem  3. llama.cpp-Engines (CPU + Vulkan) beim ersten Start herunterladen
rem ---------------------------------------------------------------------
echo  [3/4] llama.cpp-Engines pruefen ...
"%PY%" -m app.setup_engines
if errorlevel 1 (
    echo.
    echo  HINWEIS: Mindestens eine llama.cpp-Engine fehlt. LocalAI startet trotzdem.
    echo  OpenVINO-Modelle funktionieren. Spaeter erneut versuchen unter:
    echo  Einstellungen und System - Engines aktualisieren
    echo.
)

rem ---------------------------------------------------------------------
rem  4. Webserver starten (oeffnet den Browser, sobald er bereit ist)
rem ---------------------------------------------------------------------
echo  [4/4] Starte LocalAI ...
"%PY%" -m app %OPENBROWSER%
set "EXITCODE=%errorlevel%"
if "%EXITCODE%"=="0" goto :ended
if "%EXITCODE%"=="42" goto :updated
if "%EXITCODE%"=="3" (
    echo.
    echo  FEHLER: Port 8765 ist von einem anderen Programm belegt.
    echo  Bitte das andere Programm beenden oder den PC neu starten.
    echo.
    pause
    exit /b 3
)
echo.
echo  FEHLER: Der LocalAI-Server wurde mit Fehlercode %EXITCODE% beendet.
echo  Details stehen in: logs\server.log
echo.
pause
exit /b %EXITCODE%

:updated
rem  Update wurde installiert: neue start.bat uebernehmen und neu starten (ohne neues
rem  Browserfenster). Muss EINE Zeile sein - danach ist diese Datei bereits ersetzt.
echo.
echo  Update installiert - LocalAI startet neu ...
echo Update installiert - Neustart>>"%LOG%"
if exist "%ROOT%\start.bat.new" (move /y "%ROOT%\start.bat.new" "%ROOT%\start.bat" >nul & "%ROOT%\start.bat" restart) else ("%ROOT%\start.bat" restart)

:ended
echo.
echo  LocalAI wurde beendet. Zum Neustarten start.bat ausfuehren.
timeout /t 5 >nul
exit /b 0
