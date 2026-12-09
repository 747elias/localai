"""Bild-/Video-Server für GGUF-Modelle: kleiner Adapter um stable-diffusion.cpp (sd-server).

Spricht nach aussen dieselbe Sprache wie image_server.py (OpenVINO), damit der Chat beide gleich nutzt:
  GET  /health            200 = bereit, 503 = lädt ({"stage", "progress", "downloading"}), 500 = Fehler
  GET  /info              Modellart (Bild/Video) und Standardwerte
  POST /v1/images/stream  {"prompt", "negative_prompt", "width", "height", "steps", "seed", "guidance",
                           "image": <data-URL>, "strength", "frames", "fps"} -> Server-Sent Events:
                          progress ... image {"png": <base64>} bzw. video {"data": <base64>, "mime"} ... done
  POST /v1/cancel         laufende Erzeugung abbrechen

Beim ersten Start werden fehlen Teile automatisch geladen: die Engine (stable-diffusion.cpp von GitHub)
und die Zusatzdateien des Modells (Textencoder, VAE von Hugging Face, siehe sdcpp.py).
Start (vom Webserver als Unterprozess):
  python -m app.sd_server --model <datei.gguf> --family z_image_turbo --device GPU --port 8782
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import engines, sdcpp
from .paths import CACHE_DIR, IS_WINDOWS

log = logging.getLogger("sd_server")

STATE: dict[str, Any] = {"status": "loading", "error": None, "stage": "Start", "progress": None,
                         "downloading": False, "name": "", "device": "", "family": "", "mode": "image",
                         "cfg": {}, "base": None, "proc": None, "modes": []}
GEN_LOCK = threading.Lock()
CURRENT_CANCEL: dict[str, threading.Event | None] = {"ev": None}

app = FastAPI(title="LocalAI Bild-/Video-Server (stable-diffusion.cpp)")

STAGES = {"queued": "Warteschlange", "waiting": "Warten", "preparing": "Modell laden (beim ersten Mal länger)",
          "loading": "Modell laden (beim ersten Mal länger)", "downloading": "Herunterladen",
          "conditioning": "Beschreibung verarbeiten", "sampling": "Erzeugen",
          "vae_encode": "Vorlage einlesen", "vae_decode": "Bild fertigstellen", "audio_decode": "Ton erzeugen",
          "upscaling": "Vergrössern", "adetailer": "Details verbessern", "encoding": "Speichern", "executing": "Erzeugen", "running": "Erzeugen"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _fail(msg: str) -> None:
    STATE["status"] = "error"
    STATE["error"] = msg
    log.error("%s", msg)
    threading.Timer(3.0, lambda: os._exit(3)).start()


def _set(stage: str, progress: float | None = None, downloading: bool = False) -> None:
    STATE["stage"], STATE["progress"], STATE["downloading"] = stage, progress, downloading


def prepare_and_start(args: argparse.Namespace) -> None:
    try:
        fam = sdcpp.FAMILIES[args.family]
        STATE["family"], STATE["mode"] = args.family, fam["mode"]
        STATE["cfg"] = dict(fam["defaults"])
        # 1) Engine (einmalig von GitHub)
        kind = "sd-vulkan" if args.device.upper().startswith("GPU") else "sd-cpu"
        exe = engines.engine_exe(kind)
        if not exe:
            label = engines.ENGINE_KINDS[kind]["label"]
            _set(f"{label} herunterladen (einmalig)", 0.0, True)
            log.info("%s fehlt - wird installiert", label)

            def cb(done: int, total: int) -> None:
                STATE["progress"] = (done / total) if total else None
            engines.install(kind, None, cb)
            exe = engines.engine_exe(kind)
            if not exe:
                raise RuntimeError(f"{label} konnte nicht installiert werden.")
        # 2) Zusatzdateien (Textencoder, VAE) - gemeinsam für alle Modelle derselben Familie
        comps = sdcpp.components_for(args.family)
        missing = [c for c in comps if not c["present"]]
        total_b = sum(c["size"] for c in missing) or 1
        done_b = 0
        for i, c in enumerate(missing, 1):
            _set(f"Zusatzdatei laden ({i}/{len(missing)}): {c['label']} – einmalig", done_b / total_b, True)
            log.info("Lade Zusatzdatei %s (%s/%s)", c["label"], c["repo"], c["file"])
            base = done_b

            def cb2(done: int, _total: int, base: int = base) -> None:
                STATE["progress"] = min(1.0, (base + done) / total_b)
            sdcpp.download_component(c["key"], cb2)
            done_b += c["size"]
        # 3) sd-server starten
        _set("Engine starten", None)
        port = _free_port()
        work = Path(args.work_dir)
        work.mkdir(parents=True, exist_ok=True)
        cmd = [str(exe), "--listen-ip", "127.0.0.1", "--listen-port", str(port), fam["arg"], args.model,
               "--no-media-view", "--max-pending-jobs", "4"]
        for c in sdcpp.components_for(args.family):
            cmd += [c["arg"], c["path"]]
        if fam["mode"] == "video" or args.vae_tiling:
            cmd += ["--vae-tiling"]  # weniger Speicher beim Fertigstellen grosser Bilder/Videos
        if args.threads:
            cmd += ["--threads", str(args.threads)]
        if args.lora_dir:
            Path(args.lora_dir).mkdir(parents=True, exist_ok=True)
            cmd += ["--lora-model-dir", args.lora_dir]
        if args.control_net:
            cmd += ["--control-net", args.control_net]
            STATE["control_net"] = args.control_net
        log.info("Starte: %s", " ".join(cmd))
        kw: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {"env": engines.lib_env(exe.parent)}
        p = subprocess.Popen(cmd, cwd=str(work), stdout=sys.stdout, stderr=subprocess.STDOUT, **kw)
        STATE["proc"] = p
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 300
        with httpx.Client(timeout=3, trust_env=False) as cl:
            while time.time() < deadline:
                if p.poll() is not None:
                    raise RuntimeError(f"stable-diffusion.cpp wurde beendet (Code {p.returncode}).")
                try:
                    r = cl.get(base_url + "/sdcpp/v1/capabilities")
                    if r.status_code == 200:
                        caps = r.json()
                        STATE["modes"] = caps.get("supported_modes") or []
                        break
                except (httpx.HTTPError, ValueError):
                    pass
                time.sleep(0.4)
            else:
                raise RuntimeError("stable-diffusion.cpp antwortet nicht.")
        STATE["base"] = base_url
        STATE["status"] = "ready"
        _set("", None)
        log.info("Bereit (%s, Modi: %s)", fam["label"], STATE["modes"])
        threading.Thread(target=_watch_proc, args=(p,), daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        log.error("Start fehlgeschlagen:\n%s", traceback.format_exc())
        _fail(str(exc) or type(exc).__name__)


def _watch_proc(p: subprocess.Popen) -> None:
    code = p.wait()
    _fail(f"stable-diffusion.cpp wurde unerwartet beendet (Code {code}).")


def _size(v: Any, default: int, mult: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    return max(mult * 4, min(2048, n // mult * mult))


def _worker(body: dict[str, Any], q: "queue.Queue[tuple[str, Any]]", cancel_ev: threading.Event) -> None:
    with GEN_LOCK:
        if cancel_ev.is_set():
            q.put(("done", {"stopped": True}))
            return
        CURRENT_CANCEL["ev"] = cancel_ev
        t0 = time.time()
        try:
            fam = sdcpp.FAMILIES[STATE["family"]]
            d = STATE["cfg"]
            video = STATE["mode"] == "video"
            mult = d.get("multiple") or (64 if STATE["family"] in ("sd", "sdxl", "sd_turbo") else 16)
            width = _size(body.get("width"), d.get("width") or d["size"], mult)
            height = _size(body.get("height"), d.get("height") or d["size"], mult)
            steps = max(1, min(150, int(body.get("steps") or d["steps"])))
            seed = body.get("seed")
            seed = int(seed) if seed not in (None, "", -1, "-1") else int.from_bytes(os.urandom(4), "little") & 0x7FFFFFFF
            g = body.get("guidance")
            guidance = float(g) if g not in (None, "") else float(d["guidance"])
            sp: dict[str, Any] = {"sample_steps": steps, "guidance": {"txt_cfg": guidance}}
            if d.get("sampler"):
                sp["sample_method"] = d["sampler"]
            if d.get("distilled_guidance") is not None:
                sp["guidance"]["distilled_guidance"] = float(d["distilled_guidance"])
            if d.get("flow_shift") is not None:
                sp["flow_shift"] = float(d["flow_shift"])
            if d.get("sigmas") and steps == d["steps"]:  # feste Schrittfolge (z. B. Qwen-Image 2.1 Turbo)
                sp["custom_sigmas"] = list(d["sigmas"])
            req: dict[str, Any] = {"prompt": str(body.get("prompt") or "").strip(), "width": width,
                                   "height": height, "seed": seed, "sample_params": sp}
            neg = str(body.get("negative_prompt") or "").strip()
            if neg and d.get("negative"):
                req["negative_prompt"] = neg
            loras = [{"path": str(x.get("path")), "multiplier": float(x.get("weight") or 1.0)}
                     for x in (body.get("loras") or []) if isinstance(x, dict) and x.get("path")]
            if loras:
                req["lora"] = loras
            ctrl = body.get("control")
            if isinstance(ctrl, str) and ctrl.startswith("data:image/"):
                if not STATE.get("control_net"):
                    raise RuntimeError("Für Skizze/Pose wird ein ControlNet gebraucht (wird automatisch geladen).")
                req["control_image"] = _rgb_png(ctrl, (width, height))
                req["control_strength"] = max(0.0, min(2.0, float(body.get("control_strength") or 0.9)))
            mask = body.get("mask")
            img = body.get("image")
            if isinstance(mask, str) and mask.startswith("data:image/"):
                if not (isinstance(img, str) and img.startswith("data:image/")):
                    raise RuntimeError("Zum Neumalen eines Bereichs wird das Bild gebraucht.")
                if not fam.get("i2i") or video:
                    raise RuntimeError("Dieses Modell kann keine Bereiche neu malen. Bitte ein Bildmodell wie "
                                       "SD-Turbo, Stable Diffusion 1.5/XL oder FLUX laden.")
                req["init_image"] = _rgb_png(img, (width, height))
                req["mask_image"] = _mask_png(mask, (width, height))
                req["strength"] = max(0.05, min(1.0, float(body.get("strength") or 1.0)))
            elif isinstance(img, str) and img.startswith("data:image/"):
                if fam.get("ref"):
                    req["ref_images"] = [img]  # FLUX.2: Vorlage als Referenzbild (Bild bearbeiten)
                elif fam.get("i2i"):
                    req["init_image"] = img
                    if not video:
                        req["strength"] = max(0.05, min(1.0, float(body.get("strength") or 0.6)))
            elif fam.get("needs_image"):
                raise RuntimeError("Dieses Modell braucht ein Startbild: bitte mit 📎 ein Bild anhängen.")
            if video:
                frames = int(body.get("frames") or d.get("frames") or 33)
                req["video_frames"] = max(1, min(241, frames))
                req["fps"] = int(body.get("fps") or d.get("fps") or 16)
                endpoint = "/sdcpp/v1/vid_gen"
            else:
                req["batch_count"] = 1
                endpoint = "/sdcpp/v1/img_gen"
            base = STATE["base"]
            with httpx.Client(timeout=httpx.Timeout(30, read=120), trust_env=False) as cl:
                job = None
                for fmt in (["webm", "mp4", "webp"] if video else ["png"]):
                    req["output_format"] = fmt
                    r = cl.post(base + endpoint, json=req)
                    if r.status_code == 202:
                        job = r.json()
                        break
                    msg = _err_text(r)
                    if not (video and "format" in msg.lower()):
                        raise RuntimeError(msg)
                if not job:
                    raise RuntimeError("Kein Videoformat verfügbar.")
                jid = job["id"]
                cancelled_sent = False
                last: tuple[Any, ...] = ()
                while True:
                    if cancel_ev.is_set() and not cancelled_sent:
                        try:
                            cl.post(f"{base}/sdcpp/v1/jobs/{jid}/cancel")
                        except httpx.HTTPError:
                            pass
                        cancelled_sent = True
                    r = cl.get(f"{base}/sdcpp/v1/jobs/{jid}")
                    if r.status_code != 200:
                        raise RuntimeError(_err_text(r))
                    st = r.json()
                    status = st.get("status")
                    if status == "completed":
                        break
                    if status == "cancelled":
                        q.put(("done", {"stopped": True}))
                        return
                    if status == "failed":
                        e = st.get("error") or {}
                        raise RuntimeError(e.get("message") if isinstance(e, dict) else str(e))
                    pr = st.get("progress") or {}
                    stage = str(pr.get("stage") or status or "")
                    label = STAGES.get(stage, "Arbeiten …")
                    if video and stage == "vae_decode":
                        label = "Video fertigstellen"
                    if stage == "sampling" and pr.get("total"):
                        cur = (int(pr.get("completed") or 0), int(pr["total"]), "")
                    else:
                        cur = (0, steps, label)
                    if cur != last:
                        last = cur
                        q.put(("progress", {"step": cur[0], "total": cur[1], "stage": cur[2]}))
                    time.sleep(0.4)
            res = st.get("result") or {}
            info = {"width": width, "height": height, "steps": steps, "seed": seed, "guidance": guidance,
                    "seconds": round(time.time() - t0, 2)}
            if video:
                q.put(("video", {"data": res.get("b64_json") or "", "mime": res.get("mime_type") or "video/webm",
                                 "format": res.get("output_format") or "webm", "fps": res.get("fps"),
                                 "frames": res.get("frame_count"), **info}))
            else:
                imgs = res.get("images") or []
                if not imgs:
                    raise RuntimeError("Kein Bild erhalten.")
                q.put(("image", {"png": imgs[0].get("b64_json") or "", **info}))
            q.put(("done", {"stopped": False}))
        except Exception as exc:  # noqa: BLE001
            log.error("Erzeugung fehlgeschlagen:\n%s", traceback.format_exc())
            q.put(("error", str(exc) or type(exc).__name__))
        finally:
            CURRENT_CANCEL["ev"] = None


def _decode(data_url: str) -> Any:
    import base64
    import io

    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1])))


def _png_url(img: Any) -> str:
    import base64
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _mask_png(data_url: str, size: tuple[int, int]) -> str:
    """Maske als 1-Kanal-PNG (weiss = neu malen). Transparente Masken: Deckkraft zählt."""
    from PIL import Image
    im = _decode(data_url)
    if im.mode in ("RGBA", "LA"):
        im = im.getchannel("A")
    return _png_url(im.convert("L").resize(size, Image.BILINEAR))


def _rgb_png(data_url: str, size: tuple[int, int] | None = None) -> str:
    from PIL import Image
    im = _decode(data_url)
    if im.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", im.size, (0, 0, 0))
        rgba = im.convert("RGBA")
        bg.paste(rgba, (0, 0), rgba.getchannel("A"))
        im = bg
    im = im.convert("RGB")
    if size and im.size != size:
        im = im.resize(size, Image.LANCZOS)
    return _png_url(im)


def _err_text(r: httpx.Response) -> str:
    try:
        d = r.json()
        e = d.get("error")
        if isinstance(e, dict):
            return str(e.get("message") or e)
        return str(e or d.get("message") or d)
    except ValueError:
        return r.text[:300] or f"HTTP {r.status_code}"


@app.get("/health")
def health() -> JSONResponse:
    if STATE["status"] == "ready":
        return JSONResponse({"status": "ok"})
    if STATE["status"] == "error":
        return JSONResponse({"status": "error", "error": STATE["error"]}, status_code=500)
    return JSONResponse({"status": "loading", "stage": STATE["stage"], "progress": STATE["progress"],
                         "downloading": STATE["downloading"]}, status_code=503)


@app.get("/info")
def info() -> dict[str, Any]:
    fam = sdcpp.FAMILIES.get(STATE["family"]) or {}
    return {"kind": STATE["mode"], "class": fam.get("label", ""), "defaults": STATE["cfg"], "name": STATE["name"],
            "device": STATE["device"], "image_to_image": bool(fam.get("i2i") or fam.get("ref")),
            "needs_image": bool(fam.get("needs_image")), "video": STATE["mode"] == "video",
            "engine": "stable-diffusion.cpp", "family": STATE["family"],
            "inpaint": bool(fam.get("i2i")) and STATE["mode"] != "video", "lora": True,
            "control_net": STATE.get("control_net") or ""}


@app.post("/v1/cancel")
def cancel() -> dict[str, Any]:
    ev = CURRENT_CANCEL["ev"]
    if ev:
        ev.set()
    return {"ok": True}


@app.post("/v1/images/stream")
async def images_stream(request: Request) -> Any:
    if STATE["status"] != "ready":
        return JSONResponse({"error": {"message": "Modell ist noch nicht geladen"}}, status_code=503)
    body = await request.json()
    q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
    cancel_ev = threading.Event()
    threading.Thread(target=_worker, args=(body, q, cancel_ev), daemon=True).start()
    loop = asyncio.get_running_loop()

    async def gen() -> Any:
        try:
            while True:
                kind, val = await loop.run_in_executor(None, q.get)
                if kind == "error":
                    yield "data: " + json.dumps({"type": "error", "message": val}, ensure_ascii=False) + "\n\n"
                    break
                yield "data: " + json.dumps({"type": kind, **val}, ensure_ascii=False) + "\n\n"
                if kind == "done":
                    break
        finally:
            cancel_ev.set()

    return StreamingResponse(gen(), media_type="text/event-stream")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--family", required=True, choices=sorted(sdcpp.FAMILIES))
    ap.add_argument("--device", default="CPU")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--work-dir", default=str(CACHE_DIR / "sdcpp"))
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--vae-tiling", action="store_true")
    ap.add_argument("--lora-dir", default="")
    ap.add_argument("--control-net", default="")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # sonst jede Statusabfrage im Log
    STATE["name"] = args.name or os.path.basename(args.model)
    STATE["device"] = args.device
    threading.Thread(target=prepare_and_start, args=(args,), daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
