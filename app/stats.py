"""Nutzungsstatistik pro Modell: Ø Tokens/s (wird mit jeder Antwort genauer), Zeit bis zum
ersten Token, Anzahl Antworten, zuletzt benutzt. Gespeichert in data/stats.json."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

from .paths import DATA_DIR

log = logging.getLogger("localai.stats")

STATS_FILE = DATA_DIR / "stats.json"
MIN_TOKENS = 8          # sehr kurze Antworten verfälschen den Schnitt -> nicht zählen
_lock = threading.Lock()
_data: dict[str, Any] | None = None


def _load() -> dict[str, Any]:
    global _data
    if _data is None:
        try:
            _data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
            if not isinstance(_data, dict):
                _data = {}
        except (OSError, ValueError):
            _data = {}
    return _data


def _save() -> None:
    try:
        STATS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATS_FILE)
    except OSError as exc:
        log.warning("Statistik nicht gespeichert: %s", exc)


def device_key(device: str, ssd: bool) -> str:
    return f"{device}+SSD" if ssd else device


def touch(model_id: str) -> None:
    """Modell wurde geladen -> 'zuletzt benutzt' aktualisieren."""
    if not model_id:
        return
    with _lock:
        d = _load()
        e = d.setdefault(model_id, {"devices": {}})
        e["last_used"] = time.time()
        e["loads"] = int(e.get("loads", 0)) + 1
        _save()


def record(model_id: str, device: str, ssd: bool, tokens: int, tps: float | None, ttft: float | None,
           prompt_tps: float | None = None) -> None:
    """Eine fertige Antwort einrechnen. Der Schnitt ist nach Tokens gewichtet
    (Summe Tokens / Summe Rechenzeit) - lange Antworten zählen also mehr als kurze."""
    if not model_id or not tps or tps <= 0 or tokens < MIN_TOKENS:
        return
    with _lock:
        d = _load()
        e = d.setdefault(model_id, {"devices": {}})
        dev = e.setdefault("devices", {}).setdefault(device_key(device, ssd), {})
        dev["n"] = int(dev.get("n", 0)) + 1
        dev["tokens"] = int(dev.get("tokens", 0)) + int(tokens)
        dev["gen_time"] = float(dev.get("gen_time", 0.0)) + tokens / tps
        if ttft is not None and ttft >= 0:
            dev["ttft_sum"] = float(dev.get("ttft_sum", 0.0)) + ttft
            dev["ttft_n"] = int(dev.get("ttft_n", 0)) + 1
        if prompt_tps and prompt_tps > 0:
            dev["ptps_last"] = round(float(prompt_tps), 1)
        dev["tps_last"] = round(float(tps), 2)
        dev["updated"] = time.time()
        e["last_used"] = time.time()
        _save()


def summary(model_id: str) -> dict[str, Any]:
    """Für die Weboberfläche: pro Gerät Ø Tokens/s, Ø Zeit bis zum ersten Token, Anzahl."""
    with _lock:
        e = _load().get(model_id) or {}
        out: dict[str, Any] = {"last_used": e.get("last_used"), "devices": {}}
        best = None
        for key, dev in (e.get("devices") or {}).items():
            if not dev.get("gen_time"):
                continue
            tps = dev["tokens"] / dev["gen_time"]
            item = {"tps": round(tps, 2), "n": dev.get("n", 0), "tokens": dev.get("tokens", 0),
                    "ttft": round(dev["ttft_sum"] / dev["ttft_n"], 2) if dev.get("ttft_n") else None,
                    "tps_last": dev.get("tps_last"), "ptps_last": dev.get("ptps_last")}
            out["devices"][key] = item
            if best is None or tps > best:
                best = tps
        out["best_tps"] = round(best, 2) if best is not None else None
        return out


def reset(model_id: str) -> None:
    with _lock:
        d = _load()
        if model_id in d:
            d[model_id]["devices"] = {}
            _save()


def forget(model_id: str) -> None:
    with _lock:
        if _load().pop(model_id, None) is not None:
            _save()


# --------------------------------------------------------------------------- Ladezeiten
def record_load(model_id: str, key: str, total: float, weights: float | None) -> None:
    """Gemessene Ladezeit merken (für die Restzeit-Anzeige beim nächsten Laden)."""
    if not model_id or total <= 0:
        return
    with _lock:
        d = _load()
        e = d.setdefault(model_id, {"devices": {}})
        lt = e.setdefault("load_times", {})
        old = lt.get(key) or {}
        # gleitender Mittelwert: neue Messung zählt 60 % (Cache/SSD-Zustand ändert sich)
        def mix(a: float | None, b: float | None) -> float | None:
            if b is None:
                return a
            return round(b, 2) if a is None else round(0.4 * a + 0.6 * b, 2)
        lt[key] = {"total": mix(old.get("total"), total), "weights": mix(old.get("weights"), weights),
                   "n": int(old.get("n", 0)) + 1, "last": round(total, 2)}
        _save()


def load_time(model_id: str, key: str) -> dict[str, Any] | None:
    with _lock:
        return ((_load().get(model_id) or {}).get("load_times") or {}).get(key)
