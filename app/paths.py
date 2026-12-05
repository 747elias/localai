"""Alle Pfade der Anwendung - immer relativ zum Projektordner (dort liegt start.bat / start.sh)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

IS_WINDOWS = os.name == "nt"

# Projektordner = Ordner ueber app/
ROOT: Path = Path(__file__).resolve().parent.parent

APP_DIR = ROOT / "app"
STATIC_DIR = APP_DIR / "static"
MODELS_DIR = ROOT / "models"
GGUF_DIR = MODELS_DIR / "gguf"
OV_DIR = MODELS_DIR / "openvino"
ENGINES_DIR = ROOT / "engines"
CACHE_DIR = ROOT / "cache"
OV_CACHE_DIR = CACHE_DIR / "openvino"
HF_HOME_DIR = CACHE_DIR / "hf"
LOGS_DIR = ROOT / "logs"
DATA_DIR = ROOT / "data"
CONFIG_FILE = DATA_DIR / "config.json"
PIDS_FILE = DATA_DIR / "pids.json"
TOOLS_DIR = ROOT / "tools"

WEB_HOST = "127.0.0.1"
WEB_PORT = int(os.environ.get("LOCALAI_PORT", "8765"))
ENGINE_PORT_START = 8781

EXE_SUFFIX = ".exe" if IS_WINDOWS else ""
START_SCRIPT = "start.bat" if IS_WINDOWS else "start.sh"
STOP_SCRIPT = "stop.bat" if IS_WINDOWS else "stop.sh"


def ensure_dirs() -> None:
    for d in (GGUF_DIR, OV_DIR, ENGINES_DIR, OV_CACHE_DIR, HF_HOME_DIR, LOGS_DIR, DATA_DIR):
        d.mkdir(parents=True, exist_ok=True)


def python_exe() -> str:
    """Python-Interpreter der App (venv)."""
    return sys.executable


def find_uv() -> str | None:
    """uv.exe aus tools\\uv\\ bevorzugen, sonst PATH."""
    import shutil

    env = os.environ.get("LOCALAI_UV")
    if env and Path(env).exists():
        return env
    cand = TOOLS_DIR / "uv" / f"uv{EXE_SUFFIX}"
    if cand.exists():
        return str(cand)
    return shutil.which("uv")
