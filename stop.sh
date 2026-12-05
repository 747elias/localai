#!/usr/bin/env bash
# ======================================================================
#  LocalAI - Notfall-Stopp (Linux): beendet ALLE Prozesse dieser App
#  (Webserver, Modell-Engines, Downloads).
#  Starten:  bash stop.sh
# ======================================================================
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT" || exit 1
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8

echo
echo "  Stoppe LocalAI ..."
echo

if [ -x "$ROOT/.venv/bin/python" ]; then
    "$ROOT/.venv/bin/python" -m app.stop_all
else
    if command -v curl >/dev/null 2>&1; then
        curl -s -m 5 -X POST http://127.0.0.1:8765/api/shutdown >/dev/null 2>&1
    elif command -v wget >/dev/null 2>&1; then
        wget -q -T 5 -O /dev/null --post-data= http://127.0.0.1:8765/api/shutdown 2>/dev/null
    fi
    sleep 3
fi

# Sicherheitsnetz: alle uebrigen Prozesse, deren Programm in diesem Ordner liegt
for d in /proc/[0-9]*; do
    pid="${d#/proc/}"
    [ "$pid" = "$$" ] && continue
    exe="$(readlink "$d/exe" 2>/dev/null)" || continue
    case "$exe" in
        "$ROOT"/*)
            echo "  Beende $(basename "$exe") (PID $pid)"
            kill -9 "$pid" 2>/dev/null
            ;;
    esac
done

echo
echo "  Fertig - LocalAI ist gestoppt. Zum Neustarten start.sh ausfuehren."
echo
