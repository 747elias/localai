"""Videos bearbeiten mit ffmpeg (aus dem Python-Paket imageio-ffmpeg, keine Installation nötig):

* Zwischenbilder berechnen (flüssigere Videos, Bewegungsschätzung von ffmpeg „minterpolate“)
* Video hochskalieren (jedes Einzelbild mit Real-ESRGAN, siehe imgtools)
* Tonspur aus Audio-/Videodateien lesen (für die Spracherkennung)
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np
from PIL import Image

from .paths import IS_WINDOWS

log = logging.getLogger("media")

_NOWIN: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {}
MAX_FRAMES = 1200
MAX_SIDE = 3840


def ffmpeg_exe() -> str | None:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def _need() -> str:
    exe = ffmpeg_exe()
    if not exe:
        raise RuntimeError("ffmpeg fehlt (Paket imageio-ffmpeg). Bitte LocalAI neu starten, damit es installiert wird.")
    return exe


def probe(path: Path) -> dict[str, Any]:
    """Grösse, Bildrate, Dauer und Anzahl Bilder eines Videos (animiertes WebP über Pillow)."""
    if path.suffix.lower() == ".webp":
        with Image.open(path) as im:
            n = getattr(im, "n_frames", 1)
            dur = im.info.get("duration") or 40
            return {"width": im.width, "height": im.height, "fps": round(1000 / max(1, dur), 3), "frames": n,
                    "duration": n * dur / 1000, "audio": False}
    r = subprocess.run([_need(), "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", **_NOWIN)
    err = r.stderr
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    fps = re.search(r"([\d.]+) (?:fps|tbr)", err)
    d = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    if not m:
        raise RuntimeError("Das ist keine lesbare Videodatei.")
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else 0.0
    f = float(fps.group(1)) if fps else 25.0
    return {"width": int(m.group(1)), "height": int(m.group(2)), "fps": f, "duration": dur,
            "frames": int(round(dur * f)) if dur else 0, "audio": "Audio:" in err}


def frames(path: Path, info: dict[str, Any]) -> Iterator[np.ndarray]:
    """Alle Einzelbilder als RGB-Arrays."""
    if path.suffix.lower() == ".webp":
        with Image.open(path) as im:
            for i in range(getattr(im, "n_frames", 1)):
                im.seek(i)
                yield np.asarray(im.convert("RGB"))
        return
    w, h = info["width"], info["height"]
    p = subprocess.Popen([_need(), "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **_NOWIN)
    try:
        size = w * h * 3
        assert p.stdout is not None
        while True:
            buf = p.stdout.read(size)
            if len(buf) < size:
                break
            yield np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
    finally:
        p.kill()
        p.wait()


class Encoder:
    """Einzelbilder -> MP4 (H.264, läuft in jedem Browser). Optional Ton aus der Originaldatei."""

    def __init__(self, out: Path, width: int, height: int, fps: float, audio_from: Path | None = None) -> None:
        self.w, self.h = width - width % 2, height - height % 2
        cmd = [_need(), "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{self.w}x{self.h}",
               "-r", f"{fps:.4f}", "-i", "-"]
        if audio_from is not None:
            cmd += ["-i", str(audio_from), "-map", "0:v", "-map", "1:a?", "-c:a", "aac", "-shortest"]
        cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "17", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(out)]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, **_NOWIN)

    def write(self, frame: np.ndarray) -> None:
        if frame.shape[0] != self.h or frame.shape[1] != self.w:
            frame = frame[:self.h, :self.w]
        assert self.p.stdin is not None
        self.p.stdin.write(np.ascontiguousarray(frame).tobytes())

    def close(self) -> None:
        assert self.p.stdin is not None
        self.p.stdin.close()
        err = self.p.stderr.read().decode("utf-8", "replace") if self.p.stderr else ""
        if self.p.wait() != 0:
            raise RuntimeError("Video speichern fehlgeschlagen: " + err[-300:])

    def abort(self) -> None:
        self.p.kill()
        self.p.wait()


Progress = Callable[[float, str], None]


def interpolate(src: Path, out: Path, factor: int, progress: Progress, cancel: threading.Event) -> dict[str, Any]:
    """Zwischenbilder berechnen: factor 2 = doppelte Bildrate (gleiche Dauer, flüssiger)."""
    info = probe(src)
    factor = max(2, min(4, int(factor)))
    if info["frames"] > MAX_FRAMES:
        raise RuntimeError(f"Das Video ist zu lang (höchstens {MAX_FRAMES} Einzelbilder).")
    new_fps = info["fps"] * factor
    vf = f"minterpolate=fps={new_fps:.4f}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1,format=yuv420p"
    if info["width"] % 2 or info["height"] % 2:
        vf = "crop=trunc(iw/2)*2:trunc(ih/2)*2," + vf
    total = max(1, info["frames"] * factor)
    webp = src.suffix.lower() == ".webp"
    cmd = [_need(), "-v", "error", "-y"]
    if webp:  # ffmpeg liest animiertes WebP nicht zuverlässig -> Einzelbilder hineinreichen
        cmd += ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{info['width']}x{info['height']}",
                "-r", f"{info['fps']:.4f}", "-i", "-"]
    else:
        cmd += ["-i", str(src)]
    cmd += ["-vf", vf, "-c:v", "libx264", "-crf", "17", "-preset", "medium", "-movflags", "+faststart"]
    if info.get("audio"):
        cmd += ["-c:a", "aac"]
    cmd += ["-progress", "pipe:2", "-nostats", str(out)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if webp else subprocess.DEVNULL, stderr=subprocess.PIPE,
                         **_NOWIN)
    if webp:
        def feed() -> None:
            try:
                assert p.stdin is not None
                for fr in frames(src, info):
                    p.stdin.write(fr.tobytes())
                p.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    tail: list[str] = []
    assert p.stderr is not None
    for raw in p.stderr:
        line = raw.decode("utf-8", "replace").strip()
        if cancel.is_set():
            p.kill()
            break
        if line.startswith("frame="):
            try:
                n = int(line[6:])
                progress(min(0.99, n / total), f"Bild {n} von {total}")
            except ValueError:
                pass
        elif line and not line.startswith(("fps=", "stream_", "bitrate=", "total_size=", "out_time", "dup_frames",
                                           "drop_frames", "speed=", "progress=")):
            tail = (tail + [line])[-5:]
    code = p.wait()
    if cancel.is_set():
        out.unlink(missing_ok=True)
        raise InterruptedError()
    if code != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg: " + " ".join(tail)[-300:])
    return {"fps": round(new_fps, 2), "frames": total, "width": info["width"] - info["width"] % 2,
            "height": info["height"] - info["height"] % 2}


def upscale_video(src: Path, out: Path, scale: int, style: str, progress: Progress,
                  cancel: threading.Event) -> dict[str, Any]:
    from . import imgtools

    info = probe(src)
    if info["frames"] > MAX_FRAMES:
        raise RuntimeError(f"Das Video ist zu lang (höchstens {MAX_FRAMES} Einzelbilder).")
    scale = 2 if int(scale) == 2 else 4
    w, h = info["width"] * scale, info["height"] * scale
    if max(w, h) > MAX_SIDE:
        raise RuntimeError(f"Das Ergebnis wäre grösser als {MAX_SIDE} Pixel – bitte ×2 wählen.")
    enc = Encoder(out, w, h, info["fps"], src if info.get("audio") else None)
    total = max(1, info["frames"])
    n = 0
    try:
        for fr in frames(src, info):
            if cancel.is_set():
                raise InterruptedError()
            n += 1
            p0, p1 = (n - 1) / total, n / total

            def sub(p: float, _s: str, p0: float = p0, p1: float = p1) -> None:
                progress(min(0.99, p0 + (p1 - p0) * p), f"Bild {n} von {total}")
            res = imgtools.upscale(Image.fromarray(fr), scale, style, sub, cancel)
            enc.write(np.asarray(res.convert("RGB")))
        enc.close()
    except BaseException:
        enc.abort()
        out.unlink(missing_ok=True)
        raise
    return {"fps": info["fps"], "frames": n, "width": enc.w, "height": enc.h}


def audio_pcm16k(path: Path, max_seconds: int = 4 * 3600) -> np.ndarray:
    """Tonspur als 16-kHz-Mono-float32 (für Whisper)."""
    r = subprocess.run([_need(), "-v", "error", "-i", str(path), "-t", str(max_seconds), "-vn", "-ac", "1",
                        "-ar", "16000", "-f", "f32le", "-"], capture_output=True, **_NOWIN)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("Keine Tonspur gefunden oder Datei nicht lesbar.")
    return np.frombuffer(r.stdout, dtype=np.float32).copy()
