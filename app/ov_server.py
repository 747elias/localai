"""Kleiner OpenAI-kompatibler Server um openvino_genai.LLMPipeline.

Endpunkte:
  GET  /health                 200 = bereit, 503 = lädt, 500 = Fehler (JSON {"error": ...})
  GET  /v1/models
  POST /v1/chat/completions    (stream=true/false)
  POST /v1/cancel              laufende Generierung abbrechen

Start (vom Webserver als Unterprozess):
  python -m app.ov_server --model <ordner> --device NPU --port 8781 --ctx 4096 --cache-dir cache/openvino/NPU

NPU-Hinweise (OpenVINO GenAI):
  - Modelle brauchen symmetrische INT4-Quantisierung (kanalweise, "int4-cw").
  - Prompt-/Antwortlänge werden beim Laden fest eingestellt: MAX_PROMPT_LEN / MIN_RESPONSE_LEN
    (Standard in GenAI: 1024 / 128). Wir setzen MAX_PROMPT_LEN = ctx - MIN_RESPONSE_LEN, MIN_RESPONSE_LEN = ctx/4.
  - CACHE_DIR speichert das kompilierte Modell -> der zweite Start ist deutlich schneller.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import queue
import threading
import time
import traceback
import uuid
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

log = logging.getLogger("ov_server")

STATE: dict[str, Any] = {"status": "loading", "error": None, "pipe": None, "name": "", "device": "",
                         "max_prompt": None, "loaded_at": None, "vlm": False}
GEN_LOCK = threading.Lock()
CURRENT_CANCEL: dict[str, threading.Event | None] = {"ev": None}

app = FastAPI(title="LocalAI OpenVINO Server")


def load_pipeline(args: argparse.Namespace) -> None:
    t0 = time.time()
    try:
        import openvino_genai as ov_genai

        cfg: dict[str, Any] = {}
        dev = args.device.upper()
        if not dev.startswith("CPU"):
            os.makedirs(args.cache_dir, exist_ok=True)
            cfg["CACHE_DIR"] = args.cache_dir
        if dev.startswith("NPU"):
            min_resp = max(128, args.ctx // 4)
            max_prompt = max(256, args.ctx - min_resp)
            cfg["MAX_PROMPT_LEN"] = max_prompt
            cfg["MIN_RESPONSE_LEN"] = min_resp
            STATE["max_prompt"] = max_prompt
            log.info("NPU-Konfiguration: MAX_PROMPT_LEN=%s MIN_RESPONSE_LEN=%s", max_prompt, min_resp)
        log.info("Lade %s auf %s (Konfiguration: %s%s) ...", args.model, args.device, cfg,
                 ", mit Bildverständnis" if args.vlm else "")
        if args.vlm:  # Modell mit Bildverständnis (openvino_language_model.xml + vision_embeddings)
            pipe = ov_genai.VLMPipeline(args.model, args.device, **cfg)
            STATE["vlm"] = True
        else:
            pipe = ov_genai.LLMPipeline(args.model, args.device, cfg)
        STATE["pipe"] = pipe
        STATE["status"] = "ready"
        STATE["loaded_at"] = time.time()
        log.info("Modell geladen in %.1f s", time.time() - t0)
    except Exception as exc:  # noqa: BLE001
        STATE["status"] = "error"
        STATE["error"] = f"{type(exc).__name__}: {exc}"
        log.error("Laden fehlgeschlagen:\n%s", traceback.format_exc())
        # Prozess nach kurzer Zeit beenden, damit der Webserver den Fehler sieht
        threading.Timer(3.0, lambda: os._exit(3)).start()


@app.get("/health")
def health() -> JSONResponse:
    if STATE["status"] == "ready":
        return JSONResponse({"status": "ok"})
    if STATE["status"] == "error":
        return JSONResponse({"status": "error", "error": STATE["error"]}, status_code=500)
    return JSONResponse({"status": "loading"}, status_code=503)


@app.get("/props")
def props() -> dict[str, Any]:
    """Chat-Vorlage (damit der Webserver erkennt, ob/wie das Modell "denkt")."""
    tpl = ""
    try:
        if STATE["pipe"] is not None:
            tpl = STATE["pipe"].get_tokenizer().chat_template or ""
    except Exception:  # noqa: BLE001
        pass
    return {"chat_template": tpl, "chat_template_caps": {}}


@app.get("/v1/models")
def list_models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": STATE["name"], "object": "model", "owned_by": "local",
                                        "device": STATE["device"]}]}


@app.post("/v1/cancel")
def cancel() -> dict[str, Any]:
    ev = CURRENT_CANCEL["ev"]
    if ev:
        ev.set()
    return {"ok": True}


def _flatten(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content or "")


def _image_tensor(url: str) -> Any:
    """data:image/...;base64,... -> ov.Tensor (1 x H x W x 3, uint8) für VLMPipeline."""
    import base64
    import io

    import numpy as np
    import openvino as ov
    from PIL import Image

    raw = base64.b64decode(url.split(",", 1)[1] if url.startswith("data:") else url)
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    if max(img.size) > 1792:  # sehr grosse Fotos verkleinern (Speicher, Tempo)
        img.thumbnail((1792, 1792))
    return ov.Tensor(np.array(img, dtype=np.uint8)[None])


def _vlm_messages(raw: list[dict[str, Any]]) -> tuple[list[dict[str, str]], list[Any]]:
    """OpenAI-Nachrichten mit Bildern -> Text mit Bild-Markern (<ov_genai_image_N>, über den ganzen Chat
    durchnummeriert) + Liste der Bilder in derselben Reihenfolge."""
    msgs: list[dict[str, str]] = []
    images: list[Any] = []
    for m in raw:
        c = m.get("content")
        tags = ""
        if isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) \
                        else part.get("image_url")
                    if isinstance(url, str) and url:
                        images.append(_image_tensor(url))
                        tags += f"<ov_genai_image_{len(images) - 1}>"
        text = _flatten(c)
        msgs.append({"role": m.get("role", "user"), "content": (tags + "\n" + text) if tags else text})
    return msgs, images


def _make_config(pipe: Any, body: dict[str, Any]) -> Any:
    cfg = pipe.get_generation_config()
    cfg.max_new_tokens = int(body.get("max_tokens") or body.get("max_completion_tokens") or 1024)
    temp = body.get("temperature")
    temp = 0.7 if temp is None else float(temp)
    if temp <= 0.01:
        cfg.do_sample = False
    else:
        cfg.do_sample = True
        cfg.temperature = temp
        if body.get("top_p") is not None:
            cfg.top_p = float(body["top_p"])
    stops = body.get("stop")
    if stops:
        cfg.stop_strings = set([stops] if isinstance(stops, str) else stops)
    return cfg


def _worker(messages: list[dict[str, str]], body: dict[str, Any], q: "queue.Queue[tuple[str, Any]]",
            cancel_ev: threading.Event, images: list[Any] | None = None) -> None:
    import openvino_genai as ov_genai

    with GEN_LOCK:
        if cancel_ev.is_set():  # während des Wartens abgebrochen (Client weg / gestoppt)
            q.put(("done", {"usage": {}}))
            return
        CURRENT_CANCEL["ev"] = cancel_ev
        try:
            pipe = STATE["pipe"]
            cfg = _make_config(pipe, body)
            history = ov_genai.ChatHistory(messages)
            extra = body.get("chat_template_kwargs") or {}
            if isinstance(extra, dict) and extra:
                history.set_extra_context(extra)
            # Denk-Budget: nach so vielen Tokens im <think>-Block wird das Nachdenken beendet
            budget = int(body.get("thinking_budget_tokens") or -1)
            if STATE["vlm"]:
                budget = -1  # Bildmodelle: Denk-Budget nicht unterstützt (zweiter Durchlauf bräuchte die Bilder)
            tok = pipe.get_tokenizer()
            prompt_text = ""
            if budget >= 0:
                try:
                    prompt_text = tok.apply_chat_template(history, True, extra_context=extra or None)
                except Exception:  # noqa: BLE001
                    budget = -1
            opened_in_prompt = prompt_text.rstrip().endswith("<think>")
            out: list[str] = []
            think = {"open": opened_in_prompt, "closed": False, "n": 0, "hit": False}

            def emit(sub: str) -> Any:
                if sub:
                    q.put(("delta", sub))
                if cancel_ev.is_set():
                    return ov_genai.StreamingStatus.CANCEL
                return ov_genai.StreamingStatus.RUNNING

            def streamer(sub: str) -> Any:
                status = emit(sub)
                if not sub or budget < 0 or think["closed"]:
                    return status
                out.append(sub)
                if not think["open"]:
                    if "<think>" in "".join(out[-8:]):
                        think["open"] = True
                    elif len(out) > 20:
                        think["closed"] = True  # Modell denkt nicht -> nichts begrenzen
                    return status
                if "</think>" in "".join(out[-8:]):
                    think["closed"] = True
                    return status
                think["n"] += 1
                if think["n"] > budget and status == ov_genai.StreamingStatus.RUNNING:
                    think["hit"] = True
                    return ov_genai.StreamingStatus.STOP
                return status

            if STATE["vlm"]:
                res = pipe.generate(history, images=images or [], generation_config=cfg, streamer=streamer)
            else:
                res = pipe.generate(history, cfg, streamer)
            if think["hit"] and not cancel_ev.is_set():
                # Nachdenken beenden und die eigentliche Antwort erzeugen lassen
                close = "\n\n" + str(body.get("reasoning_budget_message") or "Genug überlegt.") + "\n</think>\n\n"
                q.put(("delta", close))
                cfg2 = _make_config(pipe, body)
                cfg2.max_new_tokens = max(16, cfg.max_new_tokens - len(out))
                cfg2.apply_chat_template = False
                res = pipe.generate(prompt_text + "".join(out) + close, cfg2, emit)
            usage: dict[str, Any] = {}
            try:
                pm = res.perf_metrics
                usage = {"prompt_tokens": int(pm.get_num_input_tokens()),
                         "completion_tokens": int(pm.get_num_generated_tokens()),
                         "ttft_ms": float(pm.get_ttft().mean),
                         "tokens_per_second": float(pm.get_throughput().mean)}
                usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            except Exception:  # noqa: BLE001
                pass
            q.put(("done", {"usage": usage, "cancelled": cancel_ev.is_set()}))
        except Exception as exc:  # noqa: BLE001
            log.error("Generierung fehlgeschlagen:\n%s", traceback.format_exc())
            msg = str(exc)
            if "MAX_PROMPT_LEN" in msg or "prompt" in msg.lower() and "long" in msg.lower():
                msg = ("Der Chat ist zu lang für die eingestellte NPU-Kontextgrösse. Neuen Chat beginnen "
                       "oder Modell mit grösserem Kontext laden. (" + msg[:300] + ")")
            q.put(("error", msg))
        finally:
            CURRENT_CANCEL["ev"] = None


def _chunk(cid: str, created: int, delta: dict[str, Any], finish: str | None = None) -> str:
    obj = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": STATE["name"],
           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Any:
    if STATE["status"] != "ready":
        return JSONResponse({"error": {"message": "Modell ist noch nicht geladen"}}, status_code=503)
    body = await request.json()
    images: list[Any] = []
    if STATE["vlm"]:
        try:
            messages, images = _vlm_messages(body.get("messages", []))
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": {"message": f"Bild konnte nicht gelesen werden: {exc}"}}, status_code=400)
    else:
        if any(isinstance(m.get("content"), list) and any(isinstance(p, dict) and p.get("type") == "image_url"
                                                          for p in m["content"]) for m in body.get("messages", [])):
            return JSONResponse({"error": {"message": "image input is not supported by this model"}}, status_code=400)
        messages = [{"role": m.get("role", "user"), "content": _flatten(m.get("content"))}
                    for m in body.get("messages", [])]
    stream = bool(body.get("stream"))
    q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
    # Läuft schon eine Antwort (z. B. aus einem anderen Chat), wartet diese Anfrage, bis das Modell frei ist.
    # Trennt ein Client die Verbindung, wird seine Anfrage sofort abgebrochen (siehe gen(): finally).
    cancel_ev = threading.Event()
    threading.Thread(target=_worker, args=(messages, body, q, cancel_ev, images), daemon=True).start()
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    loop = asyncio.get_running_loop()

    async def next_item() -> tuple[str, Any]:
        return await loop.run_in_executor(None, q.get)

    if not stream:
        parts: list[str] = []
        while True:
            kind, val = await next_item()
            if kind == "delta":
                parts.append(val)
            elif kind == "error":
                return JSONResponse({"error": {"message": val}}, status_code=500)
            else:
                return {"id": cid, "object": "chat.completion", "created": created, "model": STATE["name"],
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(parts)},
                                     "finish_reason": "stop"}], "usage": val.get("usage", {})}

    async def gen() -> Any:
        try:
            yield _chunk(cid, created, {"role": "assistant", "content": ""})
            while True:
                kind, val = await next_item()
                if kind == "delta":
                    yield _chunk(cid, created, {"content": val})
                elif kind == "error":
                    yield "data: " + json.dumps({"error": {"message": val}}, ensure_ascii=False) + "\n\n"
                    break
                else:
                    obj = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": STATE["name"],
                           "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                           "usage": val.get("usage", {})}
                    yield "data: " + json.dumps(obj) + "\n\n"
                    break
            yield "data: [DONE]\n\n"
        finally:
            cancel_ev.set()  # Client weg oder fertig -> Generierung stoppen

    return StreamingResponse(gen(), media_type="text/event-stream")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--device", default="CPU")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--ctx", type=int, default=4096)
    ap.add_argument("--cache-dir", default="cache/openvino")
    ap.add_argument("--name", default="")
    ap.add_argument("--vlm", action="store_true", help="Modell mit Bildverständnis (VLMPipeline)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    STATE["name"] = args.name or os.path.basename(args.model.rstrip("/\\"))
    STATE["device"] = args.device
    threading.Thread(target=load_pipeline, args=(args,), daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
