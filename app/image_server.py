"""Kleiner Bild-Server um openvino_genai.Text2ImagePipeline (Text → Bild) und Image2ImagePipeline (Bild → Bild).

Endpunkte:
  GET  /health            200 = bereit, 503 = lädt, 500 = Fehler (JSON {"error": ...})
  GET  /info              Modellart und Standardwerte (Schritte, Grösse, Guidance)
  POST /v1/images/stream  {"prompt", "negative_prompt", "width", "height", "steps", "seed", "guidance",
                           "image": <data-URL für Bild → Bild>, "strength"} -> Server-Sent Events:
                          {"type": "progress", "step": i, "total": n} ... {"type": "image", "png": <base64>, ...}
  POST /v1/cancel         laufende Erzeugung abbrechen

Unterstützt (OpenVINO GenAI): Stable Diffusion 1.5/2.x, LCM, SDXL, SD3, FLUX u. a. - Ordner mit model_index.json.
Start (vom Webserver als Unterprozess):
  python -m app.image_server --model <ordner> --device GPU --port 8782 --cache-dir cache/openvino/GPU/image
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import logging
import os
import queue
import threading
import time
import traceback
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

log = logging.getLogger("image_server")

STATE: dict[str, Any] = {"status": "loading", "error": None, "t2i": None, "i2i": None, "inpaint": None,
                         "lora_key": "", "adapter_cfg": None, "adapters": None, "lora_dir": "", "name": "", "device": "",
                         "cls": "", "loaded_at": None, "model": "", "cfg": {}, "video": False}
GEN_LOCK = threading.Lock()
CURRENT_CANCEL: dict[str, threading.Event | None] = {"ev": None}

app = FastAPI(title="LocalAI Bild-Server")


def is_video_class(cls: str) -> bool:
    c = cls.lower()
    return "ltx" in c or "video" in c or c.startswith("wan")


def defaults(cls: str) -> dict[str, Any]:
    """Sinnvolle Standardwerte je Modellart (Schritte, Grösse, Guidance)."""
    c = cls.lower()
    if is_video_class(cls):  # LTX-Video: 704 x 480, ca. 1,6 s bei 25 Bildern/s
        return {"steps": 25, "size": 704, "width": 704, "height": 480, "guidance": 3.0, "negative": True,
                "frames": 41, "fps": 25}
    if "latentconsistency" in c or "lcm" in c:
        return {"steps": 4, "size": 512, "guidance": 8.0, "negative": False}
    if "flux" in c:
        return {"steps": 4, "size": 1024, "guidance": 0.0, "negative": False}
    if "xl" in c:
        return {"steps": 25, "size": 1024, "guidance": 7.0, "negative": True}
    if "stablediffusion3" in c:
        return {"steps": 28, "size": 1024, "guidance": 7.0, "negative": True}
    return {"steps": 25, "size": 512, "guidance": 7.5, "negative": True}


def load_pipeline(args: argparse.Namespace) -> None:
    t0 = time.time()
    try:
        import openvino_genai as ov_genai

        try:
            with open(os.path.join(args.model, "model_index.json"), encoding="utf-8") as f:
                STATE["cls"] = str(json.load(f).get("_class_name") or "")
        except (OSError, ValueError):
            STATE["cls"] = ""
        if "turbo" in os.path.basename(args.model.rstrip("/\\")).lower():
            STATE["cfg"] = {"steps": 2, "size": 512, "guidance": 0.0, "negative": False}
        else:
            STATE["cfg"] = defaults(STATE["cls"])
        props: dict[str, Any] = {}
        if not args.device.upper().startswith("CPU"):
            os.makedirs(args.cache_dir, exist_ok=True)
            props["CACHE_DIR"] = args.cache_dir
        log.info("Lade %s (%s) auf %s ...", args.model, STATE["cls"] or "?", args.device)
        STATE["props"] = props
        if is_video_class(STATE["cls"]):
            STATE["video"] = True
            STATE["t2i"] = ov_genai.Text2VideoPipeline(args.model, args.device, **props)
        else:
            STATE["t2i"] = ov_genai.Text2ImagePipeline(args.model, args.device, **props)
        STATE["status"] = "ready"
        STATE["loaded_at"] = time.time()
        log.info("Bildmodell geladen in %.1f s", time.time() - t0)
    except Exception as exc:  # noqa: BLE001
        STATE["status"] = "error"
        STATE["error"] = f"{type(exc).__name__}: {exc}"
        log.error("Laden fehlgeschlagen:\n%s", traceback.format_exc())
        threading.Timer(3.0, lambda: os._exit(3)).start()


def _image_to_tensor(data_url: str, width: int, height: int) -> Any:
    import numpy as np
    import openvino as ov
    from PIL import Image

    raw = data_url.split(",", 1)[1] if data_url.startswith("data:") else data_url
    img = Image.open(io.BytesIO(base64.b64decode(raw))).convert("RGB")
    img = img.resize((width, height), Image.LANCZOS)
    arr = np.array(img, dtype=np.uint8)[None]  # 1 x H x W x 3
    return ov.Tensor(arr)


def _mask_to_tensor(data_url: str, width: int, height: int) -> Any:
    """Maske (weiss = neu malen) als 1 × H × W × 3-Tensor; bei transparenten Masken zählt die Deckkraft."""
    import numpy as np
    import openvino as ov
    from PIL import Image

    raw = data_url.split(",", 1)[1] if data_url.startswith("data:") else data_url
    img = Image.open(io.BytesIO(base64.b64decode(raw)))
    img = img.getchannel("A") if img.mode in ("RGBA", "LA") else img.convert("L")
    img = img.resize((width, height), Image.BILINEAR).convert("RGB")
    return ov.Tensor(np.array(img, dtype=np.uint8)[None])


def _pipe_kw() -> dict[str, Any]:
    kw = dict(STATE.get("props") or {})
    if STATE.get("adapter_cfg") is not None:
        kw["adapters"] = STATE["adapter_cfg"]
    return kw


def _set_loras(loras: list[dict[str, Any]], q: "queue.Queue[tuple[str, Any]]", steps: int) -> None:
    """LoRA-Dateien (models/loras/…) einbinden. Ändert sich die Auswahl der Dateien, werden die Pipelines
    neu aufgebaut; nur die Stärke zu ändern geht ohne Neuaufbau."""
    import openvino_genai as ov_genai

    files = []
    for x in loras:
        p = os.path.realpath(os.path.join(STATE["lora_dir"], str(x["file"])))
        if not p.startswith(os.path.realpath(STATE["lora_dir"]) + os.sep) or not os.path.isfile(p):
            raise RuntimeError(f"LoRA-Datei nicht gefunden: {x['file']}")
        files.append((p, max(-2.0, min(2.0, float(x.get("weight") or 1.0)))))
    key = "|".join(sorted(p for p, _w in files))
    if key != STATE.get("lora_key"):
        q.put(("progress", {"step": 0, "total": steps, "stage": "LoRA einbinden"}))
        if files:
            cfg = ov_genai.AdapterConfig()
            STATE["adapter_objs"] = {p: ov_genai.Adapter(p) for p, _w in files}
            for p, w in files:
                cfg.add(STATE["adapter_objs"][p], w)
            STATE["adapter_cfg"] = cfg
        else:
            STATE["adapter_cfg"] = None
            STATE["adapter_objs"] = {}
        STATE["t2i"] = ov_genai.Text2ImagePipeline(STATE["model"], STATE["device"], **_pipe_kw())
        STATE["i2i"] = None
        STATE["inpaint"] = None
        STATE["lora_key"] = key
    if files:
        cfg = ov_genai.AdapterConfig()
        for p, w in files:
            cfg.add(STATE["adapter_objs"][p], w)
        STATE["adapters"] = cfg
    else:
        STATE["adapters"] = None


def _to_png(tensor: Any) -> bytes:
    import numpy as np
    from PIL import Image

    arr = np.asarray(tensor.data)
    if arr.ndim == 4:
        arr = arr[0]
    buf = io.BytesIO()
    Image.fromarray(arr.astype("uint8")).save(buf, format="PNG")
    return buf.getvalue()


def _round8(v: Any, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    return max(256, min(2048, n // 64 * 64))


def _worker(body: dict[str, Any], q: "queue.Queue[tuple[str, Any]]", cancel_ev: threading.Event) -> None:
    import openvino_genai as ov_genai

    with GEN_LOCK:  # eine Erzeugung nach der anderen (weitere Anfragen warten)
        if cancel_ev.is_set():
            q.put(("done", {"stopped": True}))
            return
        CURRENT_CANCEL["ev"] = cancel_ev
        t0 = time.time()
        try:
            d = STATE["cfg"]
            width = _round8(body.get("width"), d["size"])
            height = _round8(body.get("height"), d["size"])
            steps = max(1, min(150, int(body.get("steps") or d["steps"])))
            seed = body.get("seed")
            seed = int(seed) if seed not in (None, "", -1, "-1") else int.from_bytes(os.urandom(4), "little") & 0x7FFFFFFF
            kw: dict[str, Any] = {"width": width, "height": height, "num_inference_steps": steps,
                                  "rng_seed": seed}
            g = body.get("guidance")
            kw["guidance_scale"] = float(g) if g not in (None, "") else float(d["guidance"])
            neg = str(body.get("negative_prompt") or "").strip()
            if neg and d.get("negative"):
                kw["negative_prompt"] = neg
            prompt = str(body.get("prompt") or "").strip()
            total = {"n": steps}

            def callback(step: int, num_steps: int, _latent: Any) -> bool:
                total["n"] = num_steps
                q.put(("progress", {"step": step + 1, "total": num_steps}))
                return cancel_ev.is_set()  # True = abbrechen

            kw["callback"] = callback
            if STATE["video"]:
                _video(body, prompt, kw, d, width, height, seed, t0, q, cancel_ev)
                return
            loras = [x for x in (body.get("loras") or []) if isinstance(x, dict) and x.get("file")]
            if loras or STATE.get("lora_key"):
                _set_loras(loras, q, steps)
                if STATE.get("adapters") is not None:
                    kw["adapters"] = STATE["adapters"]
            if body.get("control"):
                raise RuntimeError("Skizze/Pose (ControlNet) geht nur mit GGUF-Bildmodellen (stable-diffusion.cpp), "
                                   "nicht mit OpenVINO.")
            if body.get("mask") and body.get("image"):
                if STATE.get("inpaint") is None:
                    q.put(("progress", {"step": 0, "total": steps, "stage": "Neumalen vorbereiten"}))
                    STATE["inpaint"] = ov_genai.InpaintingPipeline(STATE["model"], STATE["device"],
                                                                   **_pipe_kw())
                img = _image_to_tensor(str(body["image"]), width, height)
                mask = _mask_to_tensor(str(body["mask"]), width, height)
                kw["strength"] = max(0.05, min(1.0, float(body.get("strength") or 1.0)))
                out = STATE["inpaint"].generate(prompt, img, mask, **kw)
            elif body.get("image"):
                if STATE["i2i"] is None:
                    q.put(("progress", {"step": 0, "total": steps, "stage": "Bild → Bild vorbereiten"}))
                    STATE["i2i"] = ov_genai.Image2ImagePipeline(STATE["model"], STATE["device"], **_pipe_kw())
                img = _image_to_tensor(str(body["image"]), width, height)
                kw["strength"] = max(0.05, min(1.0, float(body.get("strength") or 0.6)))
                kw.pop("width"), kw.pop("height")
                out = STATE["i2i"].generate(prompt, img, **kw)
            else:
                out = STATE["t2i"].generate(prompt, **kw)
            if cancel_ev.is_set():
                q.put(("done", {"stopped": True}))
                return
            png = _to_png(out)
            q.put(("image", {"png": base64.b64encode(png).decode("ascii"), "width": width, "height": height,
                             "steps": total["n"], "seed": seed, "guidance": kw["guidance_scale"],
                             "seconds": round(time.time() - t0, 2)}))
            q.put(("done", {"stopped": False}))
        except Exception as exc:  # noqa: BLE001
            log.error("Bild-Erzeugung fehlgeschlagen:\n%s", traceback.format_exc())
            q.put(("error", f"{type(exc).__name__}: {exc}"))
        finally:
            CURRENT_CANCEL["ev"] = None


def _video(body: dict[str, Any], prompt: str, kw: dict[str, Any], d: dict[str, Any], width: int, height: int,
           seed: int, t0: float, q: "queue.Queue[tuple[str, Any]]", cancel_ev: threading.Event) -> None:
    """Text → Video (bzw. Bild → Video) mit OpenVINO GenAI; Ergebnis als animiertes WebP."""
    import numpy as np
    import openvino_genai as ov_genai
    from PIL import Image

    width = _round32(body.get("width"), d.get("width") or d["size"])
    height = _round32(body.get("height"), d.get("height") or d["size"])
    frames = max(9, min(257, int(body.get("frames") or d.get("frames") or 41)))
    frames = (frames - 1) // 8 * 8 + 1  # LTX: 8n + 1 Bilder
    fps = int(body.get("fps") or d.get("fps") or 25)
    gen = dict(kw, width=width, height=height, num_frames=frames, frame_rate=fps)
    gen.pop("rng_seed", None)
    gen["generator"] = ov_genai.TorchGenerator(seed) if hasattr(ov_genai, "TorchGenerator") else None
    if gen["generator"] is None:
        gen.pop("generator")
    if body.get("image"):
        if STATE["i2i"] is None:
            q.put(("progress", {"step": 0, "total": kw["num_inference_steps"], "stage": "Bild → Video vorbereiten"}))
            STATE["i2i"] = ov_genai.Image2VideoPipeline(STATE["model"], STATE["device"], **(STATE.get("props") or {}))
        img = _image_to_tensor(str(body["image"]), width, height)
        call = lambda g: STATE["i2i"].generate(img, prompt, **g)  # noqa: E731
    else:
        call = lambda g: STATE["t2i"].generate(prompt, **g)  # noqa: E731
    try:
        out = call(gen)
    except TypeError:  # ältere Versionen ohne Fortschritts-Rückruf / Generator
        gen.pop("callback", None)
        gen.pop("generator", None)
        out = call(gen)
    if cancel_ev.is_set():
        q.put(("done", {"stopped": True}))
        return
    arr = np.asarray(out.video.data)
    if arr.ndim == 5:
        arr = arr[0]
    if arr.dtype != np.uint8:
        arr = np.clip(arr * (255 if arr.max() <= 1.0 else 1), 0, 255).astype("uint8")
    pics = [Image.fromarray(f) for f in arr]
    buf = io.BytesIO()
    pics[0].save(buf, format="WEBP", save_all=True, append_images=pics[1:], duration=int(1000 / max(1, fps)),
                 loop=0, quality=85)
    q.put(("video", {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mime": "image/webp",
                     "format": "webp", "fps": fps, "frames": len(pics), "width": width, "height": height,
                     "steps": kw["num_inference_steps"], "seed": seed, "guidance": kw["guidance_scale"],
                     "seconds": round(time.time() - t0, 2)}))
    q.put(("done", {"stopped": False}))


def _round32(v: Any, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    return max(128, min(1280, n // 32 * 32))


@app.get("/health")
def health() -> JSONResponse:
    if STATE["status"] == "ready":
        return JSONResponse({"status": "ok"})
    if STATE["status"] == "error":
        return JSONResponse({"status": "error", "error": STATE["error"]}, status_code=500)
    return JSONResponse({"status": "loading"}, status_code=503)


@app.get("/info")
def info() -> dict[str, Any]:
    return {"kind": "video" if STATE["video"] else "image", "class": STATE["cls"], "defaults": STATE["cfg"],
            "name": STATE["name"], "device": STATE["device"], "image_to_image": True, "video": STATE["video"],
            "engine": "openvino", "inpaint": not STATE["video"], "lora": not STATE["video"], "control_net": ""}


@app.post("/v1/cancel")
def cancel() -> dict[str, Any]:
    ev = CURRENT_CANCEL["ev"]
    if ev:
        ev.set()
    return {"ok": True}


@app.post("/v1/images/stream")
async def images_stream(request: Request) -> Any:
    if STATE["status"] != "ready":
        return JSONResponse({"error": {"message": "Bildmodell ist noch nicht geladen"}}, status_code=503)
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
            cancel_ev.set()  # Client weg oder fertig -> Erzeugung stoppen

    return StreamingResponse(gen(), media_type="text/event-stream")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--device", default="CPU")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--cache-dir", default="cache/openvino")
    ap.add_argument("--name", default="")
    ap.add_argument("--lora-dir", default="")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    STATE["name"] = args.name or os.path.basename(args.model.rstrip("/\\"))
    STATE["device"] = args.device
    STATE["model"] = args.model
    STATE["lora_dir"] = args.lora_dir or os.path.join(os.path.dirname(os.path.dirname(args.model.rstrip("/\\"))), "loras")
    threading.Thread(target=load_pipeline, args=(args,), daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
