"""Erststart: llama.cpp-Engines (CPU + Vulkan) herunterladen, falls sie fehlen.

Aufruf durch start.bat / start.sh:  python -m app.setup_engines
Exit-Code 0 = alles da, 1 = mindestens eine Engine fehlt (App startet trotzdem).
"""
from __future__ import annotations

import logging
import sys
import traceback

from . import engines
from .paths import IS_WINDOWS, LOGS_DIR, ensure_dirs

LOG_HINT = "logs\\start.log" if IS_WINDOWS else "logs/start.log"


def main() -> int:
    ensure_dirs()
    logging.basicConfig(filename=str(LOGS_DIR / "start.log"), level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    missing = [k for k in engines.ENGINE_KINDS if engines.engine_info(k) is None]
    if not missing:
        print("  llama.cpp-Engines vorhanden.")
        return 0
    print("  Erster Start: lade llama.cpp-Engines herunter (einmalig, ca. 30-80 MB je Engine) ...")
    try:
        rel = engines.latest_release()
    except Exception as exc:  # noqa: BLE001
        logging.error("Release-Abfrage fehlgeschlagen:\n%s", traceback.format_exc())
        print()
        print("  FEHLER: Die neueste llama.cpp-Version konnte nicht ermittelt werden.")
        print("  Ist das Internet verbunden? Details: " + LOG_HINT)
        print(f"  ({exc})")
        return 1
    print(f"  Neueste Version: {rel['tag']}")
    failed = False
    for kind in missing:
        label = engines.ENGINE_KINDS[kind]["label"]
        try:
            engines.install(kind, rel, engines.progress_printer(label))
            print(f"\n  OK: {label} installiert.")
        except Exception as exc:  # noqa: BLE001
            failed = True
            logging.error("Installation %s fehlgeschlagen:\n%s", kind, traceback.format_exc())
            print()
            print(f"  FEHLER bei {label}: {exc}")
            print("  Details: " + LOG_HINT + " - spaeter erneut: Einstellungen > 'Engines aktualisieren'.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
