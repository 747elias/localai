"""Startpunkt: python -m app [--open-browser | --mark-ready]

--mark-ready (start.bat unter Windows): Sobald der Server antwortet, wird data/start-status.js auf "ready"
gesetzt - die Startseite im Browser (app/static/starting.html) wechselt dann von selbst zu LocalAI.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
import webbrowser

import httpx

from .paths import DATA_DIR, LOGS_DIR, WEB_HOST, WEB_PORT, ensure_dirs

URL = f"http://{WEB_HOST}:{WEB_PORT}"


def _bind_host() -> str:
    """127.0.0.1 (nur dieser Rechner) oder 0.0.0.0, wenn der Zugriff im Heimnetz eingeschaltet ist."""
    try:
        from . import lan
        return lan.bind_host()
    except Exception:  # noqa: BLE001
        return WEB_HOST


BIND_HOST = _bind_host()


def setup_logging() -> None:
    ensure_dirs()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(LOGS_DIR / "server.log", maxBytes=2_000_000, backupCount=3,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stdout is not None and sys.stdout.isatty():  # nur mit sichtbarem Terminal (Linux)
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        ch.setLevel(logging.INFO)
        root.addHandler(ch)
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def is_running() -> bool:
    try:
        r = httpx.get(URL + "/api/health", timeout=2, trust_env=False)
        return r.status_code == 200 and r.json().get("app") == "localai"
    except (httpx.HTTPError, ValueError):
        return False


def port_busy() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != "nt":  # wie uvicorn: TIME_WAIT-Reste nicht als "belegt" werten
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((BIND_HOST, WEB_PORT))
            return False
        except OSError:
            return True


def open_browser_when_ready() -> None:
    def run() -> None:
        for _ in range(120):
            if is_running():
                webbrowser.open(URL)
                return
            time.sleep(0.5)

    threading.Thread(target=run, daemon=True).start()


def write_start_status(step: str) -> None:
    try:
        ensure_dirs()
        (DATA_DIR / "start-status.js").write_text('window.LOCALAI_START={step:"%s",code:""};\n' % step,
                                                  encoding="ascii")
    except OSError:
        pass


def mark_ready_when_running() -> None:
    def run() -> None:
        for _ in range(1200):
            if is_running():
                write_start_status("ready")
                return
            time.sleep(0.25)

    threading.Thread(target=run, daemon=True).start()


def main() -> int:
    ap = argparse.ArgumentParser(description="LocalAI Webserver")
    ap.add_argument("--open-browser", action="store_true")
    ap.add_argument("--mark-ready", action="store_true")
    args = ap.parse_args()

    if is_running():
        print("LocalAI laeuft bereits - oeffne nur den Browser.")
        if args.mark_ready:
            write_start_status("ready")
        elif args.open_browser:
            webbrowser.open(URL)
        return 0
    for _ in range(20):  # alter Server beendet sich evtl. gerade noch
        if not port_busy():
            break
        time.sleep(0.5)
    if is_running():
        print("LocalAI laeuft bereits - oeffne nur den Browser.")
        if args.mark_ready:
            write_start_status("ready")
        elif args.open_browser:
            webbrowser.open(URL)
        return 0
    if port_busy():
        print(f"FEHLER: Port {WEB_PORT} ist von einem anderen Programm belegt. LocalAI kann nicht starten.")
        return 3

    setup_logging()
    log = logging.getLogger("localai")
    log.info("Starte LocalAI auf %s (Ordner: %s)", URL, os.getcwd())

    from . import proc
    from .server import SERVER_HOLDER, app
    import uvicorn

    proc.setup_job_object()
    from . import lan
    lan.RUNTIME["bound"] = BIND_HOST
    if BIND_HOST != WEB_HOST:
        log.info("Zugriff im Heimnetz eingeschaltet (nur freigegebene Geräte): %s", ", ".join(lan.lan_urls()) or "-")
    cfg = uvicorn.Config(app, host=BIND_HOST, port=WEB_PORT, log_config=None, log_level="info", access_log=False,
                         timeout_graceful_shutdown=5)
    server = uvicorn.Server(cfg)
    SERVER_HOLDER["server"] = server
    if args.mark_ready:
        mark_ready_when_running()
    elif args.open_browser:
        open_browser_when_ready()
    if os.name != "nt":
        # Terminal geschlossen (SIGHUP) -> sauber beenden wie bei Strg+C (Modelle beenden,
        # Download-Zustand speichern)
        import signal

        def _hup(*_: object) -> None:
            server.should_exit = True

        try:
            signal.signal(signal.SIGHUP, _hup)
        except (ValueError, OSError):
            pass
    print()
    print("  LocalAI laeuft:  " + URL)
    if BIND_HOST != "127.0.0.1" and lan.lan_urls():
        print("  Im Heimnetz (nur freigegebene Geraete):  " + "  ".join(lan.lan_urls()))
    if os.name == "nt":
        print("  LocalAI laeuft im Hintergrund. Beenden: Button 'Alles stoppen' (oder stop.bat).")
    else:
        print("  Dieses Terminal offen lassen. Beenden: Button 'Alles stoppen', Strg+C oder Terminal schliessen.")
    print()
    server.run()
    from . import selfupdate
    code = selfupdate.EXIT["code"]
    log.info("LocalAI beendet%s.", " - Neustart nach Update" if code == selfupdate.RESTART_CODE else "")
    return code


if __name__ == "__main__":
    sys.exit(main())
