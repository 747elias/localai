"""Warteschlange für Bild- und Videowerkzeuge (eine Arbeit nach der anderen, im Hintergrund).

Jede Arbeit hat eine ID; der Browser fragt den Fortschritt ab (GET /api/tools/jobs/<id>). Ergebnisse
landen in der Galerie (data/images) mit einer Info-Datei (Herkunft, Einstellungen, Ausgangsbild).
"""
from __future__ import annotations

import base64
import io
import logging
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from . import gallery, imgtools, media

log = logging.getLogger("tooljobs")

IMAGE_TOOLS = ("upscale", "faces", "background", "ocr")
VIDEO_TOOLS = ("interpolate", "video_upscale")
MAX_UPLOAD = 60 * 1024 * 1024

_jobs: dict[str, dict[str, Any]] = {}
_queue: deque[str] = deque()
_cv = threading.Condition()
_started = False


def _image_from(src: dict[str, Any]) -> tuple[Image.Image, str]:
    """Bild aus {"image": data-URL} oder {"name": Galerie-Datei}. Ergebnis: (Bild, Herkunft)."""
    name = str(src.get("name") or "")
    if name:
        name = name.rsplit("/", 1)[-1]
        if not gallery.NAME_RE.match(name) or not (gallery.IMAGES_DIR / name).is_file():
            raise ValueError("Bild nicht gefunden (gelöscht?).")
        im = Image.open(gallery.IMAGES_DIR / name)
        im.seek(0)
        return ImageOps.exif_transpose(im).copy(), name
    data = str(src.get("image") or "")
    if not data.startswith("data:image/"):
        raise ValueError("Bitte ein Bild wählen.")
    raw = base64.b64decode(data.split(",", 1)[1])
    if len(raw) > MAX_UPLOAD:
        raise ValueError("Das Bild ist zu gross (höchstens 60 MB).")
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Das Bild kann nicht gelesen werden.") from exc
    return ImageOps.exif_transpose(im), ""


def _video_from(src: dict[str, Any], jid: str) -> tuple[Path, str, bool]:
    """Video aus der Galerie oder hochgeladen (Base64). Ergebnis: (Pfad, Herkunft, temporär?)."""
    name = str(src.get("name") or "")
    if name:
        name = name.rsplit("/", 1)[-1]
        p = gallery.IMAGES_DIR / name
        if not gallery.NAME_RE.match(name) or not p.is_file():
            raise ValueError("Video nicht gefunden (gelöscht?).")
        return p, name, False
    data = str(src.get("video") or "")
    if not data.startswith("data:"):
        raise ValueError("Bitte ein Video wählen.")
    head, b64 = data.split(",", 1)
    ext = "webm" if "webm" in head else "webp" if "webp" in head else "mov" if "quicktime" in head else "mp4"
    raw = base64.b64decode(b64)
    if len(raw) > 400 * 1024 * 1024:
        raise ValueError("Das Video ist zu gross (höchstens 400 MB).")
    from .paths import CACHE_DIR
    tmp = CACHE_DIR / "upload" / f"{jid}.{ext}"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(raw)
    return tmp, "", True


def submit(tool: str, src: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any]:
    if tool not in IMAGE_TOOLS + VIDEO_TOOLS:
        raise ValueError("Unbekanntes Werkzeug.")
    need = {"upscale": "upscale_anime" if opts.get("style") == "anime" else "upscale",
            "faces": "faces_codeformer" if opts.get("model") == "codeformer" else "faces",
            "background": "background", "ocr": "ocr",
            "interpolate": None, "video_upscale": "upscale_anime" if opts.get("style") == "anime" else "upscale"}[tool]
    st = imgtools.tool_status()
    if need and not st[need]["ready"]:
        raise LookupError(need)
    if tool == "upscale" and opts.get("faces"):
        fk = "faces_codeformer" if opts.get("face_model") == "codeformer" else "faces"
        if not st[fk]["ready"]:
            raise LookupError(fk)
    jid = uuid.uuid4().hex[:16]
    job: dict[str, Any] = {"id": jid, "tool": tool, "state": "queued", "progress": 0.0, "stage": "Warteschlange",
                           "created": time.time(), "result": None, "error": None, "opts": opts,
                           "cancel": threading.Event()}
    # Eingabe gleich prüfen/lesen (schnelle Fehlermeldung)
    if tool in VIDEO_TOOLS:
        job["video"], job["source"], job["tmp"] = _video_from(src, jid)
        info = media.probe(job["video"])
        job["info"] = info
    else:
        job["image"], job["source"] = _image_from(src)
    with _cv:
        _jobs[jid] = job
        _queue.append(jid)
        _cv.notify_all()
        _ensure_worker()
    _prune()
    return public(job)


def public(job: dict[str, Any]) -> dict[str, Any]:
    pos = 0
    if job["state"] == "queued":
        try:
            pos = list(_queue).index(job["id"]) + 1
        except ValueError:
            pos = 0
    return {"id": job["id"], "tool": job["tool"], "state": job["state"], "progress": round(job["progress"], 4),
            "stage": job["stage"], "result": job["result"], "error": job["error"], "queue_pos": pos,
            "seconds": round((job.get("finished") or time.time()) - (job.get("started") or time.time()), 1)}


def get(jid: str) -> dict[str, Any] | None:
    job = _jobs.get(jid)
    return public(job) if job else None


def cancel(jid: str) -> bool:
    job = _jobs.get(jid)
    if not job or job["state"] not in ("queued", "running"):
        return False
    job["cancel"].set()
    with _cv:
        if job["state"] == "queued":
            try:
                _queue.remove(jid)
            except ValueError:
                pass
            job["state"] = "cancelled"
            job["stage"] = "Abgebrochen"
    return True


def busy() -> bool:
    return any(j["state"] in ("queued", "running") for j in _jobs.values())


def _prune() -> None:
    now = time.time()
    for jid in [j for j, v in _jobs.items() if v["state"] not in ("queued", "running")
                and now - (v.get("finished") or now) > 3600]:
        _jobs.pop(jid, None)


def _ensure_worker() -> None:
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="tooljobs").start()
        threading.Thread(target=_janitor, daemon=True, name="tooljobs-idle").start()


def _janitor() -> None:
    while True:
        time.sleep(60)
        if not busy():
            imgtools.unload_idle(300)


def _loop() -> None:
    while True:
        with _cv:
            while not _queue:
                _cv.wait()
            jid = _queue.popleft()
            job = _jobs.get(jid)
            if not job or job["state"] != "queued":
                continue
            job["state"] = "running"
            job["started"] = time.time()
        try:
            job["result"] = _run(job)
            job["state"] = "done"
            job["progress"] = 1.0
            job["stage"] = "Fertig"
        except (imgtools.Cancelled, InterruptedError):
            job["state"] = "cancelled"
            job["stage"] = "Abgebrochen"
        except MemoryError:
            job["state"] = "error"
            job["error"] = "Nicht genug Arbeitsspeicher. Bitte ein kleineres Bild wählen oder Modelle entladen."
        except Exception as exc:  # noqa: BLE001
            log.exception("Werkzeug %s fehlgeschlagen", job["tool"])
            job["state"] = "error"
            msg = str(exc) or type(exc).__name__
            if "memory" in msg.lower() or "bad_alloc" in msg.lower():
                msg = "Nicht genug Speicher. Bitte ein kleineres Bild wählen oder ein Modell entladen."
            job["error"] = msg[:400]
        finally:
            job["finished"] = time.time()
            job.pop("image", None)  # Speicher freigeben
            if job.get("tmp") and job.get("video"):
                Path(job["video"]).unlink(missing_ok=True)


def _run(job: dict[str, Any]) -> dict[str, Any]:
    tool, o, cancel_ev = job["tool"], job["opts"], job["cancel"]

    def prog(p: float, stage: str) -> None:
        job["progress"] = max(0.0, min(1.0, p))
        job["stage"] = stage

    meta: dict[str, Any] = {"source": job["source"] or None}
    if job["source"]:  # Beschreibung/Seed des Ausgangsbildes übernehmen (für die Suche)
        old = gallery.meta_for(job["source"])
        for k in ("prompt", "model", "seed", "chat_id", "chat_title"):
            if old.get(k):
                meta[k] = old[k]
    stem = job["id"]

    if tool == "upscale":
        scale = 2 if int(o.get("scale") or 4) == 2 else 4
        style = "anime" if o.get("style") == "anime" else "photo"
        faces = bool(o.get("faces"))
        img = imgtools.upscale(job["image"], scale, style, prog if not faces else
                               (lambda p, s: prog(p * 0.8, s)), cancel_ev)
        n = 0
        if faces:
            img, n = imgtools.enhance_faces(img, str(o.get("face_model") or "gfpgan"), 0.8, 0.5, prog, cancel_ev,
                                            0.8, 1.0)
        name = gallery.save_image(img, stem, {**meta, "kind": "upscale", "scale": scale, "style": style,
                                              "faces": n or None})
        return {"name": name, "url": f"/api/images/{name}", "width": img.width, "height": img.height, "faces": n}
    if tool == "faces":
        model = "codeformer" if o.get("model") == "codeformer" else "gfpgan"
        img, n = imgtools.enhance_faces(job["image"], model, float(o.get("blend") or 0.8),
                                        float(o.get("fidelity") if o.get("fidelity") is not None else 0.5),
                                        prog, cancel_ev)
        if not n:
            raise RuntimeError("Auf diesem Bild wurde kein Gesicht gefunden.")
        name = gallery.save_image(img, stem, {**meta, "kind": "faces", "face_model": model, "faces": n})
        return {"name": name, "url": f"/api/images/{name}", "width": img.width, "height": img.height, "faces": n}
    if tool == "background":
        img = imgtools.remove_background(job["image"], prog, cancel_ev)
        bg = str(o.get("bg") or "transparent")
        if bg != "transparent":
            img = imgtools.flatten(img, bg)
        name = gallery.save_image(img, stem, {**meta, "kind": "background", "bg": bg})
        return {"name": name, "url": f"/api/images/{name}", "width": img.width, "height": img.height}
    if tool == "ocr":
        res = imgtools.ocr(job["image"], prog, cancel_ev)
        if not res["text"].strip():
            raise RuntimeError("Auf diesem Bild wurde kein Text gefunden.")
        return {"text": res["text"], "lines": len(res["lines"])}
    if tool == "interpolate":
        out = gallery.IMAGES_DIR / f"{stem}.mp4"
        gallery.IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        info = media.interpolate(Path(job["video"]), out, int(o.get("factor") or 2), prog, cancel_ev)
        name = out.name
        gallery.write_meta(name, {**meta, "kind": "interpolate", "video": True, **info})
        return {"name": name, "url": f"/api/images/{name}", **info}
    if tool == "video_upscale":
        out = gallery.IMAGES_DIR / f"{stem}.mp4"
        gallery.IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        style = "anime" if o.get("style") == "anime" else "photo"
        info = media.upscale_video(Path(job["video"]), out, int(o.get("scale") or 2), style, prog, cancel_ev)
        name = out.name
        gallery.write_meta(name, {**meta, "kind": "video_upscale", "video": True, "style": style, **info})
        return {"name": name, "url": f"/api/images/{name}", **info}
    raise ValueError("Unbekanntes Werkzeug.")
