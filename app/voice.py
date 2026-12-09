"""Spracheingabe im Webserver: Einstellungen, Sprachmodelle finden, Dienst (voice_server) starten/stoppen.

Die Whisper-Modelle werden ganz normal unter "Modelle finden" (OpenVINO) heruntergeladen, erscheinen aber
NICHT unter "Meine Modelle" - sie werden nur in Einstellungen -> Spracheingabe ausgewählt.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from . import config, devices, proc
from .paths import LOGS_DIR, OV_CACHE_DIR, OV_DIR, ROOT, WEB_HOST, WEB_PORT, python_exe

log = logging.getLogger("localai.voice")

VOICE_LOG = LOGS_DIR / "voice.log"
VOICE_PORT_START = 8890
from .models import DOWNLOAD_MARKER  # noqa: E402

DEFAULTS: dict[str, Any] = {"voice_model": "", "voice_device": "", "voice_language": "de",
                            "voice_hotkey": "ctrl+win", "voice_mode": "hold", "voice_words": "",
                            "voice_polish": False, "voice_autostart": False, "voice_sounds": True,
                            "voice_restore_clipboard": True, "voice_translate": False, "voice_translate_to": "en"}
HOTKEY_LABELS = {"ctrl+win": "Strg + Windows-Taste", "ctrl_r": "Strg rechts", "alt+space": "Alt + Leertaste",
                 "f8": "F8", "f9": "F9", "f10": "F10", "pause": "Pause-Taste", "off": "Aus (nur Mikrofon-Knopf im Chat)"}
LANGUAGES = {"auto": "Automatisch erkennen", "de": "Deutsch", "en": "Englisch", "fr": "Französisch",
             "it": "Italienisch", "es": "Spanisch", "pt": "Portugiesisch", "nl": "Niederländisch",
             "pl": "Polnisch", "tr": "Türkisch", "ru": "Russisch", "uk": "Ukrainisch", "ja": "Japanisch",
             "zh": "Chinesisch"}
# Empfehlungen (offizielle Intel/OpenVINO-Umwandlungen)
RECOMMENDED = [
    {"repo": "OpenVINO/whisper-large-v3-turbo-int8-ov", "label": "Whisper large-v3 turbo (INT8)", "size_mb": 900,
     "note": "Beste Erkennung, auch für Deutsch/Schweizerdeutsch-Hochdeutsch. Empfohlen auf GPU oder NPU."},
    {"repo": "OpenVINO/whisper-small-int8-ov", "label": "Whisper small (INT8)", "size_mb": 280,
     "note": "Guter Kompromiss: schnell, ordentliche Erkennung."},
    {"repo": "OpenVINO/whisper-base-int8-ov", "label": "Whisper base (INT8)", "size_mb": 90,
     "note": "Sehr schnell und klein, Erkennung einfacher Sätze."},
]


def settings() -> dict[str, Any]:
    cfg = config.load()
    return {k: cfg.get(k, v) for k, v in DEFAULTS.items()}


def is_speech_dir(d: Path) -> bool:
    return (d / "openvino_encoder_model.xml").exists() and (d / "openvino_decoder_model.xml").exists()


def scan() -> list[dict[str, Any]]:
    """Heruntergeladene Whisper-Modelle (OpenVINO-Ordner mit Encoder + Decoder)."""
    out = []
    if not OV_DIR.exists():
        return out
    for enc in sorted(OV_DIR.rglob("openvino_encoder_model.xml")):
        d = enc.parent
        top = OV_DIR / d.relative_to(OV_DIR).parts[0]
        if (top / DOWNLOAD_MARKER).exists() or not is_speech_dir(d):
            continue
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        name = d.name.split("--")[-1]
        english_only = ".en" in name.lower()
        try:
            cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
            arch = (cfg.get("architectures") or [""])[0]
        except (OSError, ValueError):
            arch = ""
        out.append({"id": "speech:" + d.relative_to(OV_DIR).as_posix(), "name": name, "path": str(d), "size": size,
                    "english_only": english_only, "arch": arch,
                    "repo": d.relative_to(OV_DIR).parts[0].replace("--", "/", 1)})
    return out


def get_model(model_id: str) -> dict[str, Any] | None:
    return next((m for m in scan() if m["id"] == model_id), None)


def default_device() -> str:
    av = (devices.device_availability().get("openvino") or {})
    for d in ("GPU", "CPU"):
        if (av.get(d) or {}).get("available"):
            return d
    return "CPU"


def _free_port() -> int:
    import socket
    for port in range(VOICE_PORT_START, VOICE_PORT_START + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("Kein freier Port für die Spracheingabe (8890-8939 belegt).")


class VoiceManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.state: dict[str, Any] = {"state": "off", "error": None, "model": None, "device": None,
                                      "started_at": None}

    # ------------------------------------------------------------------ Status
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def status(self, detail: bool = True) -> dict[str, Any]:
        st = dict(self.state)
        p = self._proc
        if p is not None and p.poll() is not None and st["state"] in ("loading", "ready"):
            from .runner import explain_failure, error_excerpt, tail
            lines = tail(VOICE_LOG, 120)
            with self._lock:
                self._proc = None
                self.state.update({"state": "error", "error": "Die Spracheingabe wurde unerwartet beendet. "
                                   + explain_failure(lines, p.returncode), "detail": error_excerpt(lines)})
            st = dict(self.state)
        if detail and self.running() and self.port:
            try:
                r = httpx.get(f"http://127.0.0.1:{self.port}/state", timeout=0.4, trust_env=False)
                svc = r.json()
                st["svc"] = svc
                if svc.get("status") == "ready" and st["state"] == "loading":
                    with self._lock:
                        self.state["state"] = st["state"] = "ready"
                        self.state["ready_at"] = time.time()
                elif svc.get("status") == "error" and st["state"] != "error":
                    msg = "Spracherkennung konnte nicht geladen werden: " + str(svc.get("error") or "")
                    self._stop_proc()
                    with self._lock:
                        self.state.update({"state": "error", "error": msg[:600]})
                    st = dict(self.state)
            except (httpx.HTTPError, ValueError):
                pass
        return st

    # ------------------------------------------------------------------ Start / Stopp
    def start(self) -> dict[str, Any]:
        s = settings()
        m = get_model(s["voice_model"]) if s["voice_model"] else None
        if not m:
            models = scan()
            if not models:
                raise RuntimeError("Noch kein Spracherkennungs-Modell heruntergeladen (Einstellungen → Spracheingabe).")
            m = models[0]
            config.save({"voice_model": m["id"]})
        dev = (s["voice_device"] or default_device()).upper()
        av = (devices.device_availability().get("openvino") or {}).get(dev) or {}
        if not av.get("available", dev == "CPU") and devices.snapshot()["detected"]:
            raise RuntimeError(av.get("reason") or f"{dev} ist nicht verfügbar.")
        with self._lock:
            self._stop_proc()
            port = _free_port()
            cmd = [python_exe(), "-m", "app.voice_server", "--model", m["path"], "--device", devices.ov_device_id(dev),
                   "--port", str(port), "--cache-dir", str(OV_CACHE_DIR / dev / "speech"),
                   "--language", "" if m["english_only"] else str(s["voice_language"] or "de"),
                   "--hotkey", str(s["voice_hotkey"] or "off"), "--mode", str(s["voice_mode"] or "hold"),
                   "--words", str(s["voice_words"] or "")[:800], "--app-url", f"http://{WEB_HOST}:{WEB_PORT}"]
            if s["voice_translate"]:
                cmd += ["--translate-to", str(s["voice_translate_to"] or "en")]
            for flag, key in (("--polish", "voice_polish"), ("--sounds", "voice_sounds"),
                              ("--restore-clipboard", "voice_restore_clipboard")):
                if s[key]:
                    cmd.append(flag)
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            self._proc = proc.spawn(cmd, log_file=VOICE_LOG, cwd=ROOT, env=env, kind="voice")
            self.port = port
            self.state = {"state": "loading", "error": None, "model": m["name"], "model_id": m["id"],
                          "device": dev, "started_at": time.time(), "pid": self._proc.pid}
        log.info("Spracheingabe gestartet: %s auf %s (Port %s)", m["name"], dev, port)
        return self.status(detail=False)

    def stop(self) -> None:
        with self._lock:
            self._stop_proc()
            self.state = {"state": "off", "error": None, "model": None, "device": None, "started_at": None}

    def restart_if_running(self) -> None:
        if self.running():
            self.start()

    def _stop_proc(self) -> None:
        p, self._proc = self._proc, None
        self.port = None
        if p is not None:
            proc.kill_tree(p.pid)

    # ------------------------------------------------------------------ Erkennen (Mikrofon-Knopf im Chat)
    def wait_ready(self, timeout: float = 180) -> None:
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = self.status()
            if st["state"] == "ready":
                return
            if st["state"] in ("error", "off"):
                raise RuntimeError(st.get("error") or "Spracheingabe ist aus.")
            time.sleep(0.3)
        raise RuntimeError("Die Spracherkennung lädt noch - bitte gleich nochmals versuchen.")

    def transcribe(self, raw: bytes, language: str | None = None, timestamps: bool = False) -> dict[str, Any]:
        if not self.running():
            self.start()
        self.wait_ready()
        params = {"language": language} if language else {}
        if timestamps:
            params["timestamps"] = "true"
        timeout = max(300, min(4 * 3600, len(raw) / (4 * 16000) * 5))
        r = httpx.post(f"http://127.0.0.1:{self.port}/transcribe", content=raw, params=params,
                       headers={"Content-Type": "application/octet-stream"}, timeout=timeout, trust_env=False)
        d = r.json()
        if r.status_code != 200:
            raise RuntimeError(d.get("error") or f"Fehler {r.status_code}")
        return d


manager = VoiceManager()
