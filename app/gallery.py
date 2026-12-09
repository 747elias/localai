"""Galerie: alle erzeugten und bearbeiteten Bilder/Videos (data/images).

Zu jeder Datei <name>.<ext> liegt (wenn bekannt) <name>.json mit den Einstellungen: Beschreibung, Seed,
Grösse, Schritte, Modell, Chat, Herkunft (erzeugt, hochskaliert, freigestellt …). Ältere Bilder ohne diese
Datei werden über die Chats zugeordnet. Vorschaubilder (klein, WebP) liegen in cache/thumbs.
"""
from __future__ import annotations

import io
import json
import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image

from . import chats
from .paths import CACHE_DIR, DATA_DIR, IS_WINDOWS

log = logging.getLogger("gallery")

IMAGES_DIR = DATA_DIR / "images"
THUMBS_DIR = CACHE_DIR / "thumbs"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}\.(png|webm|mp4|webp|avi|jpg)$")
MEDIA_TYPES = {"png": "image/png", "webm": "video/webm", "mp4": "video/mp4", "webp": "image/webp",
               "avi": "video/x-msvideo", "jpg": "image/jpeg"}
VIDEO_EXT = ("webm", "mp4", "avi")

KINDS = {"generated": "Erzeugt", "upscale": "Hochskaliert", "faces": "Gesichter verbessert",
         "background": "Hintergrund entfernt", "inpaint": "Bereich neu gemalt", "outpaint": "Erweitert",
         "sketch": "Aus Skizze", "pose": "Aus Pose", "animate": "Animiert", "interpolate": "Flüssiger gemacht",
         "video_upscale": "Video hochskaliert", "upload": "Hochgeladen", "variation": "Variante"}

_lock = threading.Lock()
_chat_index: dict[str, Any] = {"at": 0.0, "map": {}}


def is_video(name: str) -> bool:
    ext = name.rsplit(".", 1)[-1].lower()
    if ext in VIDEO_EXT:
        return True
    if ext == "webp":  # animiertes WebP (OpenVINO-Videos)
        meta = read_meta(name)
        if meta.get("video") is not None:
            return bool(meta["video"])
        try:
            with Image.open(IMAGES_DIR / name) as im:
                return bool(getattr(im, "is_animated", False))
        except OSError:
            return False
    return False


def meta_path(name: str) -> Path:
    return IMAGES_DIR / (name.rsplit(".", 1)[0] + ".json")


def read_meta(name: str) -> dict[str, Any]:
    try:
        d = json.loads(meta_path(name).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def meta_for(name: str) -> dict[str, Any]:
    """Infos zu einem Bild: Info-Datei, sonst aus den Chats."""
    return read_meta(name) or dict(_from_chats().get(name) or {})


def write_meta(name: str, meta: dict[str, Any]) -> None:
    try:
        IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        meta = {k: v for k, v in meta.items() if v not in (None, "")}
        meta.setdefault("created", time.time())
        meta_path(name).write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        log.exception("Bild-Infos speichern")


def save_image(img: Image.Image, name_stem: str, meta: dict[str, Any]) -> str:
    """PNG speichern (mit Infos) und den Dateinamen zurückgeben."""
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{name_stem}.png"
    img.save(IMAGES_DIR / name, format="PNG", optimize=False)
    write_meta(name, {**meta, "width": img.width, "height": img.height})
    return name


def _walk(obj: Any, chat: dict[str, Any], out: dict[str, Any]) -> None:
    if isinstance(obj, dict):
        url = obj.get("image_url") or obj.get("video_url")
        if isinstance(url, str) and url.startswith("/api/images/"):
            meta = obj.get("image_meta") if isinstance(obj.get("image_meta"), dict) else {}
            info = {"prompt": obj.get("prompt") or "", "model": obj.get("model") or "",
                    "chat_id": chat.get("id"), "chat_title": chat.get("title") or "", **meta}
            out[url.rsplit("/", 1)[-1]] = info
            for extra in obj.get("images") or []:
                if isinstance(extra, dict) and isinstance(extra.get("url"), str):
                    out[extra["url"].rsplit("/", 1)[-1]] = {**info, **(extra.get("meta") or {})}
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk(v, chat, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, chat, out)


def _from_chats() -> dict[str, Any]:
    """Bilder, die in Chats vorkommen (für ältere Bilder ohne Info-Datei). 20 s zwischengespeichert."""
    with _lock:
        if time.time() - _chat_index["at"] < 20:
            return _chat_index["map"]
    chats.load()
    out: dict[str, Any] = {}
    with chats._lock:  # noqa: SLF001 - nur lesen
        for c in list(chats._chats.values()):  # noqa: SLF001
            _walk(c.get("messages"), c, out)
    with _lock:
        _chat_index.update(at=time.time(), map=out)
    return out


def items(q: str = "", kind: str = "", offset: int = 0, limit: int = 60) -> dict[str, Any]:
    if not IMAGES_DIR.is_dir():
        return {"items": [], "total": 0}
    from_chats = None
    rows = []
    for f in IMAGES_DIR.iterdir():
        if not NAME_RE.match(f.name):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        meta = read_meta(f.name)
        if not meta:
            if from_chats is None:
                from_chats = _from_chats()
            meta = dict(from_chats.get(f.name) or {})
            meta.setdefault("kind", "generated")  # ältere Dateien stammen alle aus dem Chat
        video = meta.get("video") if meta.get("video") is not None else f.suffix[1:] in VIDEO_EXT
        rows.append({"name": f.name, "url": f"/api/images/{f.name}", "size": st.st_size,
                     "created": float(meta.get("created") or st.st_mtime), "video": bool(video), **meta})
    if q:
        words = [w for w in q.lower().split() if w]
        rows = [r for r in rows if all(w in " ".join(str(r.get(k) or "") for k in
                                                     ("prompt", "model", "chat_title", "name", "kind_label", "style"))
                                       .lower() for w in words)]
    if kind == "video":
        rows = [r for r in rows if r["video"]]
    elif kind == "image":
        rows = [r for r in rows if not r["video"]]
    elif kind in KINDS:
        rows = [r for r in rows if (r.get("kind") or "generated") == kind]
    rows.sort(key=lambda r: -r["created"])
    for r in rows:
        r["kind_label"] = KINDS.get(r.get("kind") or "generated", "")
    return {"items": rows[offset:offset + limit], "total": len(rows)}


def delete(names: list[str]) -> int:
    n = 0
    for name in names:
        name = str(name).rsplit("/", 1)[-1]
        if NAME_RE.match(name) and (IMAGES_DIR / name).is_file():
            (IMAGES_DIR / name).unlink(missing_ok=True)
            meta_path(name).unlink(missing_ok=True)
            for t in THUMBS_DIR.glob(name.rsplit(".", 1)[0] + ".*"):
                t.unlink(missing_ok=True)
            n += 1
    return n


def thumb(name: str, size: int = 384) -> Path | None:
    """Vorschaubild (WebP). Für Videos das erste Bild (WebP direkt, sonst über ffmpeg, falls vorhanden)."""
    src = IMAGES_DIR / name
    if not NAME_RE.match(name) or not src.is_file():
        return None
    dst = THUMBS_DIR / (name.rsplit(".", 1)[0] + f".{size}.webp")
    try:
        if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
            return dst
    except OSError:
        pass
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    img = None
    ext = name.rsplit(".", 1)[-1].lower()
    try:
        if ext in VIDEO_EXT:
            from . import media
            exe = media.ffmpeg_exe()
            if not exe:
                return None
            kw: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {}
            r = subprocess.run([exe, "-v", "error", "-i", str(src), "-frames:v", "1", "-f", "image2pipe",
                                "-vcodec", "png", "-"], capture_output=True, timeout=30, **kw)
            if r.returncode != 0 or not r.stdout:
                return None
            img = Image.open(io.BytesIO(r.stdout))
        else:
            img = Image.open(src)
            img.seek(0)
        img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
        img.thumbnail((size, size), Image.LANCZOS)
        img.save(dst, format="WEBP", quality=82)
        return dst
    except Exception:  # noqa: BLE001
        log.exception("Vorschaubild %s", name)
        return None
