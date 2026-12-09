"""Spracheingabe-Dienst (eigener Prozess, wie die Engines): Diktieren mit lokaler KI.

* Spracherkennung: Whisper über OpenVINO GenAI (WhisperPipeline) auf CPU, GPU oder NPU.
* Windows: Tastenkürzel überall im System (pynput). Kürzel halten (oder einmal drücken) -> Mikrofon
  nimmt auf (sounddevice) -> loslassen -> Text erkennen -> optional mit dem Chat-Modell glätten ->
  in das gerade aktive Programm einfügen (Zwischenablage + Strg+V, danach alte Zwischenablage zurück).
* Überall (auch Linux): POST /transcribe nimmt Audio aus dem Browser entgegen (Mikrofon-Knopf im Chat).

Endpunkte (nur 127.0.0.1):
  GET  /health       200 = bereit, 503 = lädt, 500 = Fehler
  GET  /state        Zustand (Aufnahme läuft, letzter Text, Tastenkürzel aktiv ...)
  POST /transcribe   Rohdaten: float32, mono, 16 kHz (little endian) -> {"text": ...}

Start (vom Webserver): python -m app.voice_server --model <ordner> --device GPU --port 8790 ...
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
from array import array
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("localai.voice")
IS_WINDOWS = os.name == "nt"
SAMPLE_RATE = 16000
MAX_SECONDS = 5 * 60
MAX_TRANSCRIBE_SECONDS = 2 * 60 * 60
MIN_SECONDS = 0.35          # kürzer = versehentlich gedrückt -> ignorieren

STATE: dict[str, Any] = {"status": "loading", "error": None, "device": "", "model": "", "recording": False,
                         "transcribing": False, "last_text": "", "last_seconds": None, "last_at": None,
                         "hotkey": "", "hotkey_ok": False, "hotkey_note": "", "count": 0}
ARGS: argparse.Namespace | None = None
PIPE_LOCK = threading.Lock()

app = FastAPI(title="LocalAI Spracheingabe")

HOTKEYS = {  # Name -> Tasten (pynput-Namen)
    "ctrl+win": ("ctrl", "cmd"), "ctrl_r": ("ctrl_r",), "alt+space": ("alt", "space"),
    "f8": ("f8",), "f9": ("f9",), "f10": ("f10",), "pause": ("pause",),
}


# --------------------------------------------------------------------------- Spracherkennung
def load_pipe() -> None:
    a = ARGS
    try:
        import openvino_genai as ov_genai
        props: dict[str, Any] = {}
        if a.cache_dir:
            os.makedirs(a.cache_dir, exist_ok=True)
            props["CACHE_DIR"] = a.cache_dir
        t0 = time.time()
        pipe = ov_genai.WhisperPipeline(a.model, a.device, **props)
        STATE["pipe"] = pipe
        STATE["status"] = "ready"
        log.info("Whisper bereit auf %s nach %.1f s", a.device, time.time() - t0)
    except Exception as exc:  # noqa: BLE001
        log.exception("Whisper laden")
        STATE["status"] = "error"
        STATE["error"] = str(exc)


def transcribe(samples: Any, language: str | None = None, timestamps: bool = False) -> str | dict[str, Any]:
    """samples: float32-Werte (-1..1), 16 kHz mono."""
    pipe = STATE.get("pipe")
    if pipe is None:
        raise RuntimeError("Spracherkennung ist noch nicht geladen.")
    a = ARGS
    lang = (language if language is not None else a.language) or ""
    with PIPE_LOCK:
        cfg = pipe.get_generation_config()
        cfg.task = "transcribe"
        cfg.return_timestamps = timestamps
        multilingual = bool(getattr(cfg, "is_multilingual", True))
        if lang and lang != "auto" and multilingual:
            tok = f"<|{lang}|>"
            if not getattr(cfg, "lang_to_id", None) or tok in cfg.lang_to_id:
                cfg.language = tok
        if a.words:
            cfg.initial_prompt = a.words  # eigene Wörter/Namen -> werden zuverlässiger erkannt
        n = len(samples)
        try:
            import numpy as np
            data: Any = np.frombuffer(samples, dtype=np.float32) if isinstance(samples, array) else samples
        except ImportError:
            data = list(samples)
        res = pipe.generate(data, cfg)
    text = (res.texts[0] if getattr(res, "texts", None) else str(res)).strip()
    # Whisper "hört" in Stille gern Floskeln - typische Halluzinationen verwerfen
    if text.lower().strip(" .!") in ("", "untertitel im auftrag des zdf", "vielen dank", "thank you",
                                     "untertitelung des zdf, 2020", "you", "danke"):
        if n < SAMPLE_RATE * 1.5 or _rms(samples) < 0.004:
            return {"text": "", "chunks": []} if timestamps else ""
    if not timestamps:
        return text
    chunks = []
    for chunk in getattr(res, "chunks", []) or []:
        start, end = float(chunk.start_ts), float(chunk.end_ts)
        content = str(chunk.text).strip()
        if content and end > start >= 0:
            chunks.append({"start": start, "end": end, "text": content})
    return {"text": text, "chunks": chunks}


def _rms(samples: Any) -> float:
    if not len(samples):
        return 0.0
    step = max(1, len(samples) // 4000)
    sub = samples[::step]
    return (sum(float(x) * float(x) for x in sub) / len(sub)) ** 0.5


def polish(text: str) -> str:
    """Optional: Text mit dem geladenen Chat-Modell glätten (Füllwörter, Satzzeichen)."""
    a = ARGS
    target = getattr(a, "translate_to", "")
    if not text or not a.app_url or not (a.polish or target):
        return text
    try:
        import httpx
        if target:
            url = a.app_url.rstrip("/") + "/api/voice/translate"
            payload = {"text": text, "target": target}
        else:
            url = a.app_url.rstrip("/") + "/api/voice/polish"
            payload = {"text": text}
        r = httpx.post(url, json=payload, timeout=60, trust_env=False)
        if r.status_code == 200:
            out = (r.json().get("text") or "").strip()
            if out:
                return out
            if target:
                raise RuntimeError("Das Chatmodell hat keine Übersetzung geliefert.")
        elif target:
            raise RuntimeError(f"Übersetzung fehlgeschlagen (HTTP {r.status_code}).")
    except Exception as exc:  # noqa: BLE001
        if target:
            raise RuntimeError(f"Übersetzung fehlgeschlagen: {exc}") from exc
        log.warning("Glätten fehlgeschlagen: %s", exc)
    return text


# --------------------------------------------------------------------------- Windows: Aufnahme + Einfügen
class Recorder:
    def __init__(self) -> None:
        import sounddevice as sd
        self.sd = sd
        self.stream: Any = None
        self.buf = array("f")
        self.t0 = 0.0

    def start(self) -> None:
        self.buf = array("f")
        self.t0 = time.time()

        def cb(indata: Any, frames: int, _t: Any, _status: Any) -> None:
            if len(self.buf) < SAMPLE_RATE * MAX_SECONDS:
                self.buf.frombytes(indata.tobytes())

        self.stream = self.sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=cb)
        self.stream.start()

    def stop(self) -> array:
        s, self.stream = self.stream, None
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception:  # noqa: BLE001
                pass
        return self.buf


def _beep(freq: int, ms: int) -> None:
    if IS_WINDOWS and ARGS.sounds:
        def run() -> None:
            try:
                import winsound
                winsound.Beep(freq, ms)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=run, daemon=True).start()


class Clipboard:
    """Windows-Zwischenablage (nur Text) über ctypes - keine Zusatzpakete nötig."""
    CF_UNICODETEXT = 13

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes
        self.ct = ctypes
        self.u = ctypes.WinDLL("user32", use_last_error=True)
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.u.OpenClipboard.argtypes = [wintypes.HWND]
        self.u.GetClipboardData.restype = wintypes.HANDLE
        self.u.GetClipboardData.argtypes = [wintypes.UINT]
        self.u.SetClipboardData.restype = wintypes.HANDLE
        self.u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        self.k.GlobalAlloc.restype = wintypes.HGLOBAL
        self.k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        self.k.GlobalLock.restype = wintypes.LPVOID
        self.k.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self.k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

    def _open(self) -> bool:
        for _ in range(20):
            if self.u.OpenClipboard(None):
                return True
            time.sleep(0.02)
        return False

    def get(self) -> str | None:
        if not self._open():
            return None
        try:
            h = self.u.GetClipboardData(self.CF_UNICODETEXT)
            if not h:
                return None
            p = self.k.GlobalLock(h)
            try:
                return self.ct.wstring_at(p) if p else None
            finally:
                self.k.GlobalUnlock(h)
        finally:
            self.u.CloseClipboard()

    def set(self, text: str) -> bool:
        data = (text + "\0").encode("utf-16-le")
        if not self._open():
            return False
        try:
            self.u.EmptyClipboard()
            h = self.k.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            p = self.k.GlobalLock(h)
            self.ct.memmove(p, data, len(data))
            self.k.GlobalUnlock(h)
            return bool(self.u.SetClipboardData(self.CF_UNICODETEXT, h))
        finally:
            self.u.CloseClipboard()


class Dictation:
    """Tastenkürzel halten (oder drücken) -> aufnehmen -> erkennen -> einfügen."""

    def __init__(self, hotkey: str, mode: str) -> None:
        from pynput import keyboard
        self.kb = keyboard
        self.ctl = keyboard.Controller()
        self.rec = Recorder()
        self.clip = Clipboard()
        self.mode = mode
        self.need = {self._key(n) for n in HOTKEYS.get(hotkey, HOTKEYS["ctrl+win"])}
        self.down: set[Any] = set()
        self.active = False
        self.spoiled = False   # während des Haltens eine andere Taste gedrückt -> war ein normales Kürzel
        self.lock = threading.Lock()
        self.listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)

    def _key(self, name: str) -> Any:
        return getattr(self.kb.Key, name)

    def _norm(self, key: Any) -> Any:
        k = self.kb.Key
        alias = {k.ctrl_l: k.ctrl, k.ctrl_r: k.ctrl_r, k.alt_l: k.alt, k.alt_r: k.alt, k.alt_gr: k.alt,
                 k.cmd_l: k.cmd, k.cmd_r: k.cmd, k.shift_l: k.shift, k.shift_r: k.shift}
        if k.ctrl_r in self.need:  # rechte Strg-Taste: nicht mit der linken zusammenlegen
            alias.pop(k.ctrl_r, None)
        else:
            alias[k.ctrl_r] = k.ctrl
        return alias.get(key, key)

    def start(self) -> None:
        self.listener.start()

    def on_press(self, key: Any) -> None:
        key = self._norm(key)
        if key in self.down:
            return  # Tastenwiederholung
        self.down.add(key)
        if self.active and key not in self.need:
            self.spoiled = True  # z. B. Strg+C mit gehaltener Kürzel-Taste
            return
        if self.need <= self.down and not self.active and len(self.down) == len(self.need):
            if self.mode == "toggle" and STATE["recording"]:
                self._finish()
            else:
                self._begin()

    def on_release(self, key: Any) -> None:
        key = self._norm(key)
        self.down.discard(key)
        if self.mode == "hold" and self.active and key in self.need:
            self._finish()
        elif self.mode == "toggle" and self.active and key in self.need:
            self.active = False  # Kürzel losgelassen; Aufnahme läuft bis zum nächsten Drücken

    def _begin(self) -> None:
        with self.lock:
            if STATE["recording"] or STATE["transcribing"]:
                return
            if STATE.get("pipe") is None:
                _beep(300, 150)
                return
            try:
                self.rec.start()
            except Exception as exc:  # noqa: BLE001
                log.error("Mikrofon: %s", exc)
                STATE["error_mic"] = f"Mikrofon nicht verfügbar: {exc}"
                _beep(300, 200)
                return
            STATE["error_mic"] = ""
            self.active = True
            self.spoiled = False
            STATE["recording"] = True
        _beep(880, 60)

    def _finish(self) -> None:
        with self.lock:
            if not STATE["recording"]:
                return
            self.active = False
            samples = self.rec.stop()
            STATE["recording"] = False
            secs = len(samples) / SAMPLE_RATE
            if self.spoiled or secs < MIN_SECONDS:
                return
            STATE["transcribing"] = True
        _beep(620, 60)
        threading.Thread(target=self._process, args=(samples,), daemon=True).start()

    def _process(self, samples: array) -> None:
        t0 = time.time()
        try:
            text = polish(transcribe(samples))
            STATE.update({"last_text": text, "last_error": "", "last_seconds": round(time.time() - t0, 2),
                          "last_at": time.time()})
            if text:
                STATE["count"] += 1
                self._paste(text + " ")
        except Exception as exc:  # noqa: BLE001
            log.exception("Diktat")
            STATE["last_error"] = str(exc)
            _beep(300, 200)
        finally:
            STATE["transcribing"] = False

    def _paste(self, text: str) -> None:
        # warten, bis die Kürzel-Tasten losgelassen sind (sonst z. B. Win+V statt Strg+V)
        for _ in range(100):
            if not (self.need & self.down):
                break
            time.sleep(0.02)
        old = self.clip.get()
        if not self.clip.set(text):
            log.warning("Zwischenablage nicht verfügbar - tippe den Text")
            self.ctl.type(text)
            return
        time.sleep(0.05)
        k = self.kb.Key
        with self.ctl.pressed(k.ctrl):
            self.ctl.press("v")
            self.ctl.release("v")
        time.sleep(0.35)  # Zielprogramm liest die Zwischenablage
        if old is not None and ARGS.restore_clipboard:
            self.clip.set(old)


def start_hotkey() -> None:
    a = ARGS
    if not a.hotkey or a.hotkey == "off":
        STATE["hotkey_note"] = "Tastenkürzel ausgeschaltet"
        return
    if not IS_WINDOWS:
        STATE["hotkey_note"] = "Tastenkürzel überall im System gibt es nur unter Windows - im Chat den Mikrofon-Knopf benutzen"
        return
    try:
        d = Dictation(a.hotkey, a.mode)
        d.start()
        STATE.update({"hotkey": a.hotkey, "hotkey_ok": True, "hotkey_note": ""})
        log.info("Tastenkürzel aktiv: %s (%s)", a.hotkey, a.mode)
    except Exception as exc:  # noqa: BLE001
        log.exception("Tastenkürzel")
        STATE["hotkey_note"] = f"Tastenkürzel nicht verfügbar: {exc}"


# --------------------------------------------------------------------------- HTTP
@app.get("/health")
def health() -> Any:
    if STATE["status"] == "ready":
        return {"status": "ready"}
    if STATE["status"] == "error":
        return JSONResponse({"status": "error", "error": STATE["error"]}, status_code=500)
    return JSONResponse({"status": "loading"}, status_code=503)


@app.get("/state")
def state() -> dict[str, Any]:
    return {k: v for k, v in STATE.items() if k != "pipe"}


@app.post("/transcribe")
async def transcribe_http(request: Request, language: str | None = None, timestamps: bool = False) -> Any:
    raw = await request.body()
    if len(raw) < 4 or len(raw) % 4:
        return JSONResponse({"error": "Keine gültigen Audiodaten."}, status_code=400)
    max_samples = SAMPLE_RATE * (MAX_TRANSCRIBE_SECONDS if timestamps else MAX_SECONDS)
    if len(raw) > max_samples * 4:
        return JSONResponse({"error": "Die Audiodatei ist länger als erlaubt."}, status_code=413)
    samples = array("f")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    if len(samples) < SAMPLE_RATE * MIN_SECONDS:
        return {"text": "", "seconds": 0}
    import asyncio
    t0 = time.time()
    STATE["transcribing"] = True
    try:
        result = await asyncio.get_running_loop().run_in_executor(None, transcribe, samples, language, timestamps)
    except Exception as exc:  # noqa: BLE001
        log.exception("Erkennen")
        return JSONResponse({"error": str(exc)}, status_code=500)
    finally:
        STATE["transcribing"] = False
    text = result.get("text", "") if isinstance(result, dict) else result
    STATE.update({"last_text": text, "last_seconds": round(time.time() - t0, 2), "last_at": time.time()})
    data = dict(result) if isinstance(result, dict) else {"text": result}
    data.update({"seconds": round(time.time() - t0, 2), "audio_seconds": round(len(samples) / SAMPLE_RATE, 1)})
    return data


def main() -> None:
    global ARGS
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--device", default="CPU")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--cache-dir", default="")
    ap.add_argument("--language", default="de")
    ap.add_argument("--hotkey", default="ctrl+win")
    ap.add_argument("--mode", default="hold", choices=["hold", "toggle"])
    ap.add_argument("--words", default="")
    ap.add_argument("--polish", action="store_true")
    ap.add_argument("--sounds", action="store_true")
    ap.add_argument("--restore-clipboard", action="store_true")
    ap.add_argument("--translate-to", default="")
    ap.add_argument("--app-url", default="")
    ARGS = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    STATE.update({"device": ARGS.device, "model": os.path.basename(ARGS.model.rstrip("/\\"))})
    threading.Thread(target=load_pipe, daemon=True).start()
    start_hotkey()
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=ARGS.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
