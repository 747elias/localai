"""Notfall-Stopp (von stop.bat / stop.sh aufgerufen): beendet alle Prozesse der App.

1. Freundlich: POST /api/shutdown an den laufenden Webserver.
2. Hart: alle Prozesse aus data/pids.json + alle Prozesse, deren Programm oder Kommandozeile
   im App-Ordner liegt (llama-server, ov_server, Download-Prozesse, Webserver).
"""
from __future__ import annotations

import os
import sys
import time

import psutil

from .paths import ROOT, WEB_HOST, WEB_PORT


def main() -> int:
    me = os.getpid()
    parents = {p.pid for p in psutil.Process(me).parents()}
    try:
        import httpx

        httpx.post(f"http://{WEB_HOST}:{WEB_PORT}/api/shutdown", timeout=5, trust_env=False)
        print("  Webserver hat 'Alles stoppen' bestaetigt - warte auf Ende ...")
        for _ in range(30):
            time.sleep(0.5)
            try:
                httpx.get(f"http://{WEB_HOST}:{WEB_PORT}/api/health", timeout=1, trust_env=False)
            except Exception:  # noqa: BLE001
                break
        time.sleep(1)
    except Exception:  # noqa: BLE001
        print("  Webserver antwortet nicht - beende Prozesse direkt.")

    from . import proc

    proc.cleanup_orphans(include_server=True)

    root = str(ROOT).lower()
    victims = []
    for p in psutil.process_iter(["pid", "exe", "cmdline", "name"]):
        if p.pid in (me, *parents):
            continue
        try:
            exe = (p.info.get("exe") or "").lower()
            cmd = " ".join(p.info.get("cmdline") or []).lower()
        except (psutil.Error, TypeError):
            continue
        name = (p.info.get("name") or "").lower()
        is_ours = exe.startswith(root) or (root in cmd and ("python" in name or "llama" in name))
        if is_ours:
            victims.append(p)
    for p in victims:
        try:
            print(f"  Beende {p.info.get('name')} (PID {p.pid})")
            p.terminate()
        except psutil.Error:
            pass
    gone, alive = psutil.wait_procs(victims, timeout=5)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
    print("  Fertig - alle LocalAI-Prozesse beendet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
