"""Einstellungen in data/config.json."""
from __future__ import annotations

import json
import threading
from typing import Any

from .paths import CONFIG_FILE, DATA_DIR

_lock = threading.Lock()

DEFAULTS: dict[str, Any] = {
    "hf_token": "",
    "ram_reserve_mb": 500,   # so viel RAM muss immer frei bleiben (Modelle werden sonst gestoppt)
}


def load() -> dict[str, Any]:
    with _lock:
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
    merged = dict(DEFAULTS)
    merged.update(data)
    return merged


def save(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = load()
    cfg.update(updates)
    with _lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CONFIG_FILE)
    return cfg


def hf_token() -> str:
    return (load().get("hf_token") or "").strip()


def ram_reserve() -> int:
    """Mindestens frei zu haltender Arbeitsspeicher in Bytes (Einstellung, Standard 500 MB)."""
    try:
        mb = int(load().get("ram_reserve_mb", 500))
    except (TypeError, ValueError):
        mb = 500
    return max(0, min(mb, 16384)) * 1024 * 1024
