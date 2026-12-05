#!/usr/bin/env bash
# ======================================================================
#  LocalAI - Start (Linux)
#  Installiert beim ersten Start alles selbst (uv, Python 3.12, Pakete,
#  llama.cpp) - nur in diesen Ordner, ohne Root-Rechte.
#  Starten:  bash start.sh      (oder ./start.sh)
# ======================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT" || exit 1

export UV_DIR="$ROOT/tools/uv"
UV="$UV_DIR/uv"
export LOCALAI_UV="$UV"
export UV_PYTHON_INSTALL_DIR="$ROOT/tools/python"
export UV_CACHE_DIR="$ROOT/tools/uv-cache"
export UV_PYTHON_PREFERENCE=only-managed
export UV_PROJECT_ENVIRONMENT="$ROOT/.venv"
export UV_LINK_MODE=copy
unset VIRTUAL_ENV CONDA_PREFIX PYTHONHOME PYTHONPATH
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export HF_HOME="$ROOT/cache/hf"
PY="$ROOT/.venv/bin/python"
URL="http://127.0.0.1:8765"
mkdir -p "$ROOT/logs"
LOG="$ROOT/logs/start.log"
printf '\n===== Start %s =====\n' "$(date '+%Y-%m-%d %H:%M:%S')" >>"$LOG"
OPENBROWSER="--open-browser"
RESTART=0
if [ "${1:-}" = restart ]; then OPENBROWSER=""; RESTART=1; fi

pause_exit() {
    echo
    if [ -t 0 ]; then read -r -p "  Enter druecken zum Schliessen ... " _; fi
    exit "$1"
}

open_browser() {
    for b in xdg-open gio sensible-browser x-www-browser firefox google-chrome chromium; do
        if command -v "$b" >/dev/null 2>&1; then
            if [ "$b" = gio ]; then gio open "$URL" >/dev/null 2>&1 & else "$b" "$URL" >/dev/null 2>&1 & fi
            return 0
        fi
    done
    echo "  Bitte im Browser oeffnen: $URL"
}

fetch() {  # fetch <url> <datei>
    if command -v curl >/dev/null 2>&1; then
        curl -fL --retry 3 --progress-bar -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q --show-progress -O "$2" "$1"
    else
        echo "  FEHLER: Weder curl noch wget gefunden. Bitte eines davon installieren (z. B. sudo apt install curl)."
        return 1
    fi
}

is_running() {
    local out=""
    if command -v curl >/dev/null 2>&1; then
        out="$(curl -s -m 2 "$URL/api/health" 2>/dev/null)"
    elif command -v wget >/dev/null 2>&1; then
        out="$(wget -q -T 2 -O - "$URL/api/health" 2>/dev/null)"
    fi
    case "$out" in *'"localai"'*) return 0 ;; esac
    return 1
}

echo
echo "  =================================================="
echo "    LocalAI - lokale KI-Modelle im Browser"
echo "  =================================================="
echo

# ---------------------------------------------------------------------
#  Laeuft LocalAI schon? Dann nur den Browser oeffnen.
# ---------------------------------------------------------------------
if [ "$RESTART" = 0 ] && is_running; then
    echo "  LocalAI laeuft bereits - oeffne nur den Browser ..."
    open_browser
    sleep 2
    exit 0
fi

# ---------------------------------------------------------------------
#  1. uv herunterladen (Paket- und Python-Verwaltung)
# ---------------------------------------------------------------------
if [ ! -x "$UV" ]; then
    case "$(uname -m)" in
        x86_64|amd64) ARCH=x86_64 ;;
        aarch64|arm64) ARCH=aarch64 ;;
        *) echo "  FEHLER: Prozessor-Architektur $(uname -m) wird nicht unterstuetzt."; pause_exit 1 ;;
    esac
    echo "  [1/4] Lade uv herunter (einmalig, ca. 20 MB) ..."
    echo "uv fehlt - Download ($ARCH)" >>"$LOG"
    mkdir -p "$UV_DIR"
    TGZ="$UV_DIR/uv-download.tar.gz"
    if fetch "https://github.com/astral-sh/uv/releases/latest/download/uv-$ARCH-unknown-linux-gnu.tar.gz" "$TGZ" 2>>"$LOG" \
        && tar -xzf "$TGZ" -C "$UV_DIR" --strip-components=1 2>>"$LOG"; then
        rm -f "$TGZ"
        chmod +x "$UV_DIR/uv" "$UV_DIR/uvx" 2>/dev/null
    fi
    if [ ! -x "$UV" ]; then
        echo
        echo "  FEHLER: uv konnte nicht heruntergeladen werden."
        echo "  Bitte Internetverbindung pruefen und start.sh erneut starten."
        echo "  Details stehen in: logs/start.log"
        pause_exit 1
    fi
fi
echo "  [1/4] uv vorhanden."

# ---------------------------------------------------------------------
#  2. Python 3.12 + Pakete einrichten (uv sync)
# ---------------------------------------------------------------------
echo "  [2/4] Python-Umgebung einrichten/pruefen (beim ersten Mal einige Minuten) ..."
if ! "$UV" sync --frozen; then
    echo "uv sync fehlgeschlagen - Wiederholung mit Details" >>"$LOG"
    if ! "$UV" sync --frozen -v >>"$LOG" 2>&1; then
        echo
        echo "  FEHLER: Die Python-Umgebung konnte nicht eingerichtet werden."
        echo "  Moegliche Ursachen: keine Internetverbindung, zu wenig Speicherplatz."
        echo "  Details stehen in: logs/start.log"
        pause_exit 1
    fi
fi
if [ ! -x "$PY" ]; then
    echo "  FEHLER: .venv/bin/python fehlt nach uv sync. Details: logs/start.log"
    pause_exit 1
fi

# ---------------------------------------------------------------------
#  3. llama.cpp-Engines (CPU + Vulkan) beim ersten Start herunterladen
# ---------------------------------------------------------------------
echo "  [3/4] llama.cpp-Engines pruefen ..."
if ! "$PY" -m app.setup_engines; then
    echo
    echo "  HINWEIS: Mindestens eine llama.cpp-Engine fehlt. LocalAI startet trotzdem."
    echo "  OpenVINO-Modelle funktionieren. Spaeter erneut versuchen unter:"
    echo "  Einstellungen und System - Engines aktualisieren"
    echo
fi

# ---------------------------------------------------------------------
#  4. Webserver starten (oeffnet den Browser, sobald er bereit ist)
# ---------------------------------------------------------------------
echo "  [4/4] Starte LocalAI ..."
"$PY" -m app $OPENBROWSER
EXITCODE=$?
if [ "$EXITCODE" = 42 ]; then
    # Update installiert (start.sh evtl. ersetzt) oder Einstellung geaendert, die einen
    # Neustart braucht (z. B. Zugriff aus dem Heimnetz) -> neu starten, ohne neues Browserfenster
    echo
    echo "  LocalAI startet neu ..."
    echo "Neustart (Update oder geaenderte Einstellung)" >>"$LOG"
    exec bash "$ROOT/start.sh" restart
fi
if [ "$EXITCODE" = 0 ]; then
    echo
    echo "  LocalAI wurde beendet. Zum Neustarten start.sh ausfuehren."
    sleep 3
    exit 0
fi
if [ "$EXITCODE" = 3 ]; then
    echo
    echo "  FEHLER: Port 8765 ist von einem anderen Programm belegt."
    echo "  Bitte das andere Programm beenden oder den PC neu starten."
    pause_exit 3
fi
if [ "$EXITCODE" -ge 128 ] 2>/dev/null; then
    exit 0  # per Signal beendet (z. B. Strg+C oder Terminal geschlossen)
fi
echo
echo "  FEHLER: Der LocalAI-Server wurde mit Fehlercode $EXITCODE beendet."
echo "  Details stehen in: logs/server.log"
pause_exit "$EXITCODE"
