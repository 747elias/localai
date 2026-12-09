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


def _vlm_messages(raw: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[Any]]:
    """OpenAI-Nachrichten mit Bildern -> Text mit Bild-Markern (<ov_genai_image_N>, über den ganzen Chat
    durchnummeriert) + Liste der Bilder in derselben Reihenfolge."""
    msgs: list[dict[str, Any]] = []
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
        item = {"role": m.get("role", "user"), "content": (tags + "\n" + text) if tags else text}
        if item["role"] == "assistant" and isinstance(m.get("tool_calls"), list):
            item.update(_chat_messages([m])[0])
            item["content"] = (tags + "\n" + text) if tags else text
        if item["role"] == "tool":
            item.update({"tool_call_id": m.get("tool_call_id", ""), "name": m.get("name", "")})
        msgs.append(item)
    return msgs, images


def _chat_messages(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages = []
    for msg in raw:
        item: dict[str, Any] = {"role": msg.get("role", "user"), "content": _flatten(msg.get("content"))}
        if item["role"] == "assistant" and isinstance(msg.get("tool_calls"), list):
            item["tool_calls"] = []
            for call in msg["tool_calls"]:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        pass
                item["tool_calls"].append({"id": call.get("id", ""), "type": "function",
                                           "function": {"name": fn.get("name", ""), "arguments": args}})
        if item["role"] == "tool":
            item["tool_call_id"] = msg.get("tool_call_id", "")
            item["name"] = msg.get("name", "")
        messages.append(item)
    return messages


def _parse_tool_call(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    fn = value.get("function") if isinstance(value.get("function"), dict) else value
    name = fn.get("name") or fn.get("tool")
    args = fn.get("arguments", fn.get("args", fn.get("parameters", {})))
    if not isinstance(name, str) or not name:
        return None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if not isinstance(args, dict):
        return None
    return {"id": str(value.get("id") or "call_" + uuid.uuid4().hex[:16]), "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def _parse_tool_output(text: str) -> list[dict[str, Any]]:
    raw = text.strip()
    if raw.startswith("[TOOL_CALLS]"):
        raw = raw[len("[TOOL_CALLS]"):].strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, dict) and isinstance(data.get("tool_calls"), list):
        values = data["tool_calls"]
    elif isinstance(data, list):
        values = data
    else:
        values = [data]
    return [call for value in values if (call := _parse_tool_call(value))]


class _ToolOutputParser:
    """Hält Tool-Markierungen zurück und reicht normalen Text inkrementell weiter."""

    OPEN = "<tool_call>"
    CLOSE = "</tool_call>"
    THINK_OPEN = "<think>"
    THINK_CLOSE = "</think>"

    def __init__(self) -> None:
        self.pending = ""
        self.visible = ""
        self.capture: str | None = None
        self.in_think = False
        self.probe = ""
        self.raw_mode: bool | None = None

    @staticmethod
    def _partial_suffix(text: str, tokens: tuple[str, ...]) -> int:
        return max((n for token in tokens for n in range(1, min(len(token), len(text)) + 1)
                    if text.endswith(token[:n])), default=0)

    def _process(self, text: str) -> tuple[list[str], list[dict[str, Any]]]:
        self.pending += text
        chunks: list[str] = []
        calls: list[dict[str, Any]] = []
        while self.pending:
            if self.capture is not None:
                end = self.pending.find(self.CLOSE)
                if end < 0:
                    keep = self._partial_suffix(self.pending, (self.CLOSE,))
                    self.capture += self.pending[:-keep] if keep else self.pending
                    self.pending = self.pending[-keep:] if keep else ""
                    break
                self.capture += self.pending[:end]
                parsed = _parse_tool_output(self.capture)
                if parsed:
                    calls.extend(parsed)
                else:
                    literal = self.OPEN + self.capture + self.CLOSE
                    chunks.append(literal)
                    self.visible += literal
                self.capture = None
                self.pending = self.pending[end + len(self.CLOSE):]
                continue
            if self.in_think:
                end = self.pending.find(self.THINK_CLOSE)
                if end >= 0:
                    piece = self.pending[:end + len(self.THINK_CLOSE)]
                    chunks.append(piece)
                    self.visible += piece
                    self.pending = self.pending[end + len(self.THINK_CLOSE):]
                    self.in_think = False
                else:
                    keep = self._partial_suffix(self.pending, (self.THINK_CLOSE,))
                    piece, self.pending = self.pending[:-keep] if keep else self.pending, \
                        self.pending[-keep:] if keep else ""
                    if piece:
                        chunks.append(piece)
                        self.visible += piece
                    break
                continue
            positions = [(self.pending.find(token), token) for token in (self.THINK_OPEN, self.OPEN)]
            positions = [(pos, token) for pos, token in positions if pos >= 0]
            if positions:
                pos, token = min(positions)
                piece = self.pending[:pos]
                if piece:
                    chunks.append(piece)
                    self.visible += piece
                self.pending = self.pending[pos + len(token):]
                if token == self.THINK_OPEN:
                    chunks.append(token)
                    self.visible += token
                    self.in_think = True
                else:
                    self.capture = ""
                continue
            keep = self._partial_suffix(self.pending, (self.THINK_OPEN, self.OPEN))
            piece, self.pending = self.pending[:-keep] if keep else self.pending, \
                self.pending[-keep:] if keep else ""
            if piece:
                chunks.append(piece)
                self.visible += piece
            break
        return chunks, calls

    def feed(self, text: str) -> tuple[list[str], list[dict[str, Any]]]:
        if self.raw_mode is True:
            self.probe += text
            return [], []
        if self.raw_mode is None:
            self.probe += text
            stripped = self.probe.lstrip()
            marker = "[TOOL_CALLS]"
            if stripped.startswith("{") or stripped.startswith(marker):
                self.raw_mode = True
                return [], []
            if marker.startswith(stripped) or not stripped:
                return [], []
            self.raw_mode = False
            text, self.probe = self.probe, ""
        return self._process(text)

    def finish(self) -> tuple[list[str], list[dict[str, Any]]]:
        if self.raw_mode is True:
            parsed = _parse_tool_output(self.probe)
            if parsed:
                return [], parsed
            self.raw_mode = False
            self.pending = self.probe
            self.probe = ""
        elif self.raw_mode is None:
            self.pending = self.probe
            self.probe = ""
        chunks, calls = self._process("")
        if self.capture is not None:
            literal = self.OPEN + self.capture
            chunks.append(literal)
            self.visible += literal
            self.capture = None
        if self.pending:
            chunks.append(self.pending)
            self.visible += self.pending
            self.pending = ""
        return chunks, calls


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


def _worker(messages: list[dict[str, Any]], body: dict[str, Any], q: "queue.Queue[tuple[str, Any]]",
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
            if body.get("tools"):
                history.set_tools(body["tools"])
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
            parser = _ToolOutputParser() if body.get("tools") else None

            def emit(sub: str) -> Any:
                if sub:
                    if parser:
                        pieces, calls = parser.feed(sub)
                        for piece in pieces:
                            q.put(("delta", piece))
                        if calls:
                            q.put(("tool_calls", calls))
                    else:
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
                emit(close)
                cfg2 = _make_config(pipe, body)
                cfg2.max_new_tokens = max(16, cfg.max_new_tokens - len(out))
                cfg2.apply_chat_template = False
                res = pipe.generate(prompt_text + "".join(out) + close, cfg2, emit)
            if parser:
                pieces, calls = parser.finish()
                for piece in pieces:
                    q.put(("delta", piece))
                if calls:
                    q.put(("tool_calls", calls))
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
        messages = _chat_messages(body.get("messages", []))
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
        tool_calls: list[dict[str, Any]] = []
        while True:
            kind, val = await next_item()
            if kind == "delta":
                parts.append(val)
            elif kind == "tool_calls":
                tool_calls.extend(val)
            elif kind == "error":
                return JSONResponse({"error": {"message": val}}, status_code=500)
            else:
                return {"id": cid, "object": "chat.completion", "created": created, "model": STATE["name"],
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(parts),
                                                              **({"tool_calls": tool_calls} if tool_calls else {})},
                                     "finish_reason": "tool_calls" if tool_calls else "stop"}],
                        "usage": val.get("usage", {})}

    async def gen() -> Any:
        try:
            yield _chunk(cid, created, {"role": "assistant", "content": ""})
            tool_calls: list[dict[str, Any]] = []
            while True:
                kind, val = await next_item()
                if kind == "delta":
                    yield _chunk(cid, created, {"content": val})
                elif kind == "tool_calls":
                    start = len(tool_calls)
                    tool_calls.extend(val)
                    chunk_calls = [{"index": start + i, **call} for i, call in enumerate(val)]
                    yield _chunk(cid, created, {"tool_calls": chunk_calls})
                elif kind == "error":
                    yield "data: " + json.dumps({"error": {"message": val}}, ensure_ascii=False) + "\n\n"
                    break
                else:
                    obj = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": STATE["name"],
                           "choices": [{"index": 0, "delta": {},
                                        "finish_reason": "tool_calls" if tool_calls else "stop"}],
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
