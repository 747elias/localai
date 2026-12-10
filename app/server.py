"""FastAPI-Webserver: API + statische Weboberfläche."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import (APP_VERSION, chats, config, devices, engines, export, gallery, hf, housekeeping, imgtools, knowledge, lan, media,
               models,
               monitor, proc, runner, selftest, selfupdate, stats, store, tooljobs, tools as chat_tools, voice)
from .paths import (IS_WINDOWS, START_SCRIPT, LOGS_DIR, OV_CACHE_DIR, OV_DIR, ROOT, STATIC_DIR, ensure_dirs,
                    find_uv)

log = logging.getLogger("localai.server")

SERVER_HOLDER: dict[str, Any] = {"server": None}
manager = runner.manager
STATE: dict[str, Any] = {"shutting_down": False}


# --------------------------------------------------------------------------- Lebenszyklus
@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ANN201
    ensure_dirs()
    chat_tools.cleanup_runs()
    n = proc.cleanup_orphans(include_server=False)
    if n:
        log.info("%s verwaiste Prozesse beendet.", n)
    proc.register_server()
    devices.detect_async()
    hf.downloads.restore()
    try:
        chats.load()  # gespeicherte Chats (für alle Geräte); unterbrochene Antworten markieren
    except Exception:  # noqa: BLE001
        log.exception("Chats konnten nicht geladen werden")
    monitor.start()
    manager.start_watchdog()
    housekeeping.start_idle_watch(manager, _busy_model_ids)
    threading.Thread(target=_autoload_favorites, daemon=True, name="autoload-favorites").start()
    imgtools.set_device(str(config.load().get("tools_device") or "AUTO"))
    if voice.settings()["voice_autostart"] and voice.scan():
        threading.Thread(target=_voice_autostart, daemon=True, name="voice-autostart").start()
    if not (ROOT / ".git").exists():  # bei jedem Programmstart einmal nach Updates suchen (nur prüfen, nichts installieren)
        threading.Thread(target=_startup_update_check, daemon=True, name="update-check").start()
    log.info("LocalAI %s bereit.", APP_VERSION)
    yield
    log.info("Webserver wird beendet - räume auf ...")
    _stop_everything()
    proc.clear_server_entry()


def _busy_model_ids() -> set[str]:
    """Modelle, mit denen gerade eine Antwort erzeugt wird (werden nie wegen Leerlauf entladen)."""
    return {str(j.model.get("id")) for j in list(CHAT_JOBS.values()) if not j.done and j.model.get("id")}


def _autoload_favorites() -> None:
    """Optional: Favoriten beim Programmstart laden (Einstellung 'Favoriten beim Start laden')."""
    try:
        cfg = config.load()
        if not cfg.get("autoload_favorites"):
            return
        for _ in range(60):  # Geräteerkennung abwarten (max. 60 s)
            if devices.snapshot()["detected"]:
                break
            time.sleep(1)
        known = {m["id"]: m for m in models.scan()}
        for mid, device, ctx in housekeeping.autoload_plan(cfg, known):
            m = known[mid]
            fmt_ok = ["CPU", "GPU"] if m["format"] == "gguf" or m.get("vlm") else ["CPU", "GPU", "NPU"]
            dev = (device or default_device(m["format"])).upper()
            if dev not in fmt_ok:
                dev = default_device(m["format"])
            try:
                load_model({"id": mid, "device": dev, "ctx": ctx or (4096 if dev == "NPU" else 8192)})
                log.info("Favorit beim Start geladen: %s (%s)", mid, dev)
            except Exception as exc:  # noqa: BLE001
                log.warning("Favorit %s konnte nicht automatisch geladen werden: %s", mid, exc)
            # nacheinander laden, sonst konkurrieren die Modelle um RAM
            for _ in range(900):
                if not any(e.state["state"] == "loading" for e in manager.list()):
                    break
                time.sleep(1)
    except Exception:  # noqa: BLE001
        log.exception("Automatisches Laden der Favoriten fehlgeschlagen")


BOOT_ID = f"{os.getpid()}-{int(time.time())}"  # ändert sich bei jedem Programmstart


def _voice_autostart() -> None:
    time.sleep(2.0)  # Geräteerkennung abwarten
    try:
        voice.manager.start()
    except Exception as exc:  # noqa: BLE001
        log.warning("Spracheingabe nicht gestartet: %s", exc)


def _startup_update_check() -> None:
    res = selfupdate.check(force=True)
    if res.get("available"):
        log.info("Neue LocalAI-Version verfügbar (%s) - die Weboberfläche fragt, ob installiert werden soll.",
                 (res.get("latest") or {}).get("sha", "")[:7])
    elif res.get("error"):
        log.info("Update-Prüfung: %s", res["error"])


def _stop_everything() -> None:
    try:
        voice.manager.stop()
    except Exception:  # noqa: BLE001
        log.exception("Spracheingabe stoppen")
    try:
        hf.downloads.stop_all()
    except Exception:  # noqa: BLE001
        log.exception("Downloads stoppen")
    try:
        manager.shutdown()
    except Exception:  # noqa: BLE001
        log.exception("Engine stoppen")
    upd = UPDATE.get("proc")
    if upd is not None and upd.poll() is None:
        proc.kill_tree(upd.pid)
    proc.cleanup_orphans(include_server=False)


app = FastAPI(title="LocalAI", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)


@app.middleware("http")
async def no_cache(request: Request, call_next):  # noqa: ANN001, ANN201
    resp = await call_next(request)
    if request.url.path.startswith("/vendor/"):  # Bibliotheken mit Versionsnummer im Pfad
        resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    elif not request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.middleware("http")
async def lan_guard(request: Request, call_next):  # noqa: ANN001, ANN201
    """Andere Geräte im Heimnetz nur mit freigegebener MAC-Adresse (dieser Rechner selbst immer)."""
    ip = request.client.host if request.client else ""
    if lan.is_local(ip):
        return await call_next(request)
    ok, mac = await asyncio.to_thread(lan.check, ip, request.headers.get("user-agent", ""))
    path = request.url.path
    if not ok:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Dieses Gerät ist nicht freigegeben."}, status_code=403)
        return HTMLResponse(lan.blocked_page(mac, ip), status_code=403, headers={"Cache-Control": "no-store"})
    if path.startswith("/api/lan") and request.method != "GET":
        return JSONResponse({"detail": "Freigaben können nur am Laptop selbst geändert werden."}, status_code=403)
    return await call_next(request)


@app.exception_handler(hf.HFError)
async def hf_error(_: Request, exc: hf.HFError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


# --------------------------------------------------------------------------- Status
@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"app": "localai", "version": APP_VERSION, "pid": os.getpid(),
            "os": "windows" if IS_WINDOWS else "linux", "start_script": START_SCRIPT}


@app.get("/api/status")
def status() -> dict[str, Any]:
    manager.check_alive()
    vs = voice.manager.status()
    svc = vs.get("svc") or {}
    vstat = {"state": vs["state"], "recording": bool(svc.get("recording")), "transcribing": bool(svc.get("transcribing")),
             "device": vs.get("device"), "model": vs.get("model"), "error": vs.get("error")}
    return {"engines": manager.status_list(), "engine": manager.primary_status(), "voice": vstat, "ram": devices.ram(), "downloads_active": hf.downloads.active_count(),
            "update": {k: v for k, v in UPDATE.items() if k != "proc"}, "devices_detected": devices.snapshot()["detected"],
            "selfupdate": selfupdate.STATE, "util": monitor.snapshot(), "ram_reserve": config.ram_reserve()}


@app.get("/api/system")
def system() -> dict[str, Any]:
    return {"system": devices.system_info(), "devices": devices.snapshot(),
            "availability": devices.device_availability(),
            "engines": {k: engines.engine_info(k) for k in engines.ENGINE_KINDS}}


@app.post("/api/devices/redetect")
def redetect() -> dict[str, Any]:
    devices.detect_async(force=True)
    return {"ok": True}


# --------------------------------------------------------------------------- Modelle
@app.get("/api/models")
def list_models() -> dict[str, Any]:
    sts = {s["model_id"]: s for s in manager.status_list()}
    cfg = config.load()
    favs = set(cfg.get("favorites") or [])
    notes = cfg.get("notes") or {}
    ram = devices.ram()
    avail = ram["available"]  # weitere Modelle kommen ZUSÄTZLICH zu den schon geladenen dazu
    items = models.scan()
    for m in items:
        st = sts.get(m["id"]) or {}
        avail_m = avail + (st.get("rss") or 0)  # dieses Modell selbst neu laden: sein Speicher wird frei
        ctx = 4096 if m["format"] == "openvino" else 8192
        if m.get("kind") in ("image", "video"):  # Gewichte + Zwischenergebnisse beim Erzeugen (grob)
            need = int(m["size"] * 1.25 + 1.5 * 1024 ** 3)
        else:
            need = models.ram_need(m["size"] + (m.get("mmproj_size") or 0), ctx, m["format"])
        m["ram_need"] = need
        m["ram_light"] = models.ram_light(need, avail_m)
        if m["format"] == "gguf" and m.get("kind") not in ("image", "video"):
            moe = models.moe_fraction(m.get("experts"), m.get("experts_used"), m["name"])
            m["moe"] = moe is not None
            m["ssd"] = {c: models.ssd_estimate(m["size"], c, avail_m, moe) for c in (2048, 4096, 8192, 16384, 32768)}
        m["loaded"] = st.get("state") in ("loading", "ready")
        m["favorite"] = m["id"] in favs
        m["note"] = str(notes.get(m["id"]) or "")
        m["stats"] = stats.summary(m["id"])
    return {"models": items, "availability": devices.device_availability(), "ram": ram,
            "ram_available_for_model": avail, "unsupported": models.unsupported_ov_folders(),
            "disk": models.disk_summary()}


def _avail_key(m: dict[str, Any]) -> str:
    return "gguf_media" if m["format"] == "gguf" and m.get("kind") in ("image", "video") else m["format"]


@app.post("/api/models/load")
def load_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    m = models.get(str(payload.get("id", "")))
    if not m:
        raise HTTPException(404, "Modell nicht gefunden.")
    if not m.get("complete", True):
        raise HTTPException(400, "Das Modell ist unvollständig (es fehlen Teildateien). Bitte erneut herunterladen.")
    if m.get("sd_supported") is False:
        raise HTTPException(400, m.get("sd_unsupported_text") or "Dieses Bildmodell wird nicht unterstützt.")
    allowed = ["CPU", "GPU"] if m["format"] == "gguf" or m.get("kind") in ("image", "video") or m.get("vlm") \
        else ["CPU", "GPU", "NPU"]
    device = str(payload.get("device") or default_device(m["format"])).upper()
    if device not in allowed:
        raise HTTPException(400, f"Gerät {device} ist für dieses Format nicht möglich.")
    avail = devices.device_availability()[_avail_key(m)][device]
    if not avail["available"] and devices.snapshot()["detected"]:
        raise HTTPException(400, avail["reason"] or f"{device} ist nicht verfügbar.")
    ctx = int(payload.get("ctx") or (4096 if device == "NPU" else 8192))
    ctx = max(512, min(ctx, 262144))
    ngl = payload.get("ngl")
    ngl = None if ngl in (None, "", "all") else int(ngl)
    ssd = _ssd_options(payload.get("ssd"), m)
    eng = manager.load(m, device, ctx, ngl, bool(payload.get("mmproj", True)), ssd)
    stats.touch(m["id"])
    try:
        housekeeping.remember_load(m["id"], device, ctx)
    except Exception:  # noqa: BLE001
        log.debug("Lade-Einstellungen nicht gemerkt", exc_info=True)
    return {"ok": True, "engine": eng.status()}


def default_device(fmt: str) -> str:
    """Standardgerät: immer die GPU, wenn sie für dieses Format verfügbar ist, sonst CPU."""
    av = devices.device_availability().get(fmt) or {}
    return "GPU" if (av.get("GPU") or {}).get("available") or not devices.snapshot()["detected"] else "CPU"


def _ssd_options(raw: Any, m: dict[str, Any]) -> dict[str, Any] | None:
    """Optionen für den SSD-Modus (grosse Modelle, die nicht in den RAM passen)."""
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None
    if m["format"] != "gguf":
        raise HTTPException(400, "Der SSD-Modus funktioniert nur mit GGUF-Modellen (llama.cpp). "
                                 "OpenVINO-Modelle müssen komplett in den Arbeitsspeicher passen.")
    try:
        threads = max(0, min(int(raw.get("threads") or 0), 256))
    except (TypeError, ValueError):
        threads = 0
    return {"enabled": True,
            "kv_quant": bool(raw.get("kv_quant", True)),
            "small_batch": bool(raw.get("small_batch", True)),
            "warmup": bool(raw.get("warmup", False)),
            "cpu_moe": bool(raw.get("cpu_moe", True)),
            "threads": threads}


@app.post("/api/models/favorite")
def set_favorite(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Modell als Favorit markieren ({"id": ..., "on": true/false}); gespeichert in data/config.json."""
    mid = str(payload.get("id", ""))
    if not models.get(mid):
        raise HTTPException(404, "Modell nicht gefunden.")
    favs = [f for f in (config.load().get("favorites") or []) if f != mid]
    if payload.get("on", True):
        favs.append(mid)
    config.save({"favorites": favs})
    return {"ok": True, "favorite": mid in favs}


NOTE_MAX = 4000


@app.post("/api/models/note")
def set_note(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Persönliche Notiz zu einem Modell ({"id": ..., "text": ...}); gespeichert in data/config.json.
    Bleibt auch nach dem Löschen erhalten - lädt man das Modell wieder herunter, ist die Notiz wieder da."""
    mid = str(payload.get("id", ""))
    if not mid:
        raise HTTPException(400, "Modell fehlt.")
    text = str(payload.get("text") or "")[:NOTE_MAX]
    notes = dict(config.load().get("notes") or {})
    if text.strip():
        notes[mid] = text
    else:
        notes.pop(mid, None)
    config.save({"notes": notes})
    return {"ok": True, "note": notes.get(mid, "")}


@app.post("/api/models/stats/reset")
def reset_model_stats(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    stats.reset(str(payload.get("id", "")))
    return {"ok": True}


@app.post("/api/models/unload")
def unload_model(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Ein Modell entladen ({"id": ...}) - ohne ID alle."""
    manager.unload(str(payload.get("id") or "") or None)
    return {"ok": True}


@app.post("/api/models/delete")
def delete_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    m = models.get(str(payload.get("id", "")))
    if not m:
        raise HTTPException(404, "Modell nicht gefunden.")
    if manager.get(m["id"]):
        manager.unload(m["id"])
        time.sleep(0.5)
    try:
        models.delete(m)
    except OSError as exc:
        raise HTTPException(500, f"Löschen fehlgeschlagen: {exc}") from exc
    stats.forget(m["id"])
    favs = config.load().get("favorites") or []
    if m["id"] in favs:
        config.save({"favorites": [f for f in favs if f != m["id"]]})
    log.info("Modell gelöscht: %s", m["id"])
    return {"ok": True}


# --------------------------------------------------------------------------- Hugging Face
@app.get("/api/hf/search")
def hf_search(q: str = "", kind: str = "gguf", sort: str = "downloads", type: str = "chat",  # noqa: A002
              pmin: str = "", pmax: str = "", arch: str = "", fit: str = "", author: str = "",
              trusted: bool = False, license: str = "", ungated: bool = False, days: int = 0,  # noqa: A002
              min_dl: int = 0, min_ctx: int = 0, npu: bool = False, cursor: str = "") -> dict[str, Any]:
    def num(v: str) -> float | None:
        try:
            x = float(str(v).replace(",", "."))
            return x if x > 0 else None
        except ValueError:
            return None

    filters = {"type": type, "pmin": num(pmin), "pmax": num(pmax), "arch": arch, "fit": fit, "author": author,
               "trusted": trusted, "license": license, "ungated": ungated, "days": max(0, days),
               "min_dl": max(0, min_dl), "min_ctx": max(0, min_ctx), "npu": npu}
    avail = devices.ram()["available"]
    res = hf.search(q, "gguf" if kind == "gguf" else "openvino", sort, filters, cursor or None, avail)
    res["ram_available"] = avail
    return res


@app.get("/api/hf/filters")
def hf_filter_options() -> dict[str, Any]:
    return {"types": {k: v["label"] for k, v in hf.TYPES.items()}, "trusted": list(hf.TRUSTED)}


@app.get("/api/hf/files")
def hf_files(repo: str, kind: str = "gguf") -> dict[str, Any]:
    res = hf.repo_files(repo, "gguf" if kind == "gguf" else "openvino")
    avail = devices.ram()["available"]
    media = res.get("media")
    for e in res["entries"]:
        if media:  # Bild-/Videomodell: Modell + Textencoder + VAE + Rechenpuffer
            need = int((e["size"] + media.get("extra_total", 0)) * 1.1) + (2 << 30 if media["mode"] == "video" else 1 << 30)
        else:
            need = models.ram_need(e["size"], 4096 if kind == "openvino" else 8192, kind)
        e["ram_need"] = need
        e["ram_light"] = models.ram_light(need, avail)
        if kind == "gguf" and not media:
            e["ssd"] = models.ssd_estimate(e["size"], 4096, avail, models.moe_fraction(name=repo + " " + e["name"]))
    res["ram_available"] = avail
    res["ram_total"] = devices.ram()["total"]
    return res


@app.get("/api/hf/recommended")
def hf_recommended() -> dict[str, Any]:
    return {"items": hf.RECOMMENDED}


@app.get("/api/hf/resolve")
def hf_resolve(url: str) -> dict[str, Any]:
    """Eingefuegten Hugging-Face-Link auswerten: GGUF-/OpenVINO-Repo oder Originalmodell (-> Varianten)."""
    return hf.resolve_link(url)


@app.get("/api/downloads")
def list_downloads() -> dict[str, Any]:
    return {"jobs": hf.downloads.list()}


@app.post("/api/downloads")
def add_download(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    repo = str(payload.get("repo", ""))
    kind = "gguf" if payload.get("kind") == "gguf" else "openvino"
    files = payload.get("files") or None
    if kind == "gguf" and not files:
        raise HTTPException(400, "Keine Datei ausgewählt.")
    job = hf.downloads.add(repo, kind, files, str(payload.get("label") or repo), int(payload.get("total") or 0))
    return {"ok": True, "job": job}


@app.post("/api/downloads/{jid}/cancel")
def cancel_download(jid: str) -> dict[str, Any]:
    return {"ok": hf.downloads.cancel(jid)}


@app.post("/api/downloads/{jid}/pause")
def pause_download(jid: str) -> dict[str, Any]:
    return {"ok": hf.downloads.pause(jid)}


@app.post("/api/downloads/{jid}/resume")
def resume_download(jid: str) -> dict[str, Any]:
    return {"ok": hf.downloads.resume(jid)}


@app.post("/api/downloads/clear")
def clear_downloads() -> dict[str, Any]:
    hf.downloads.clear_finished()
    return {"ok": True}


# --------------------------------------------------------------------------- Chat
ACTIVE_CHATS: set[asyncio.Event] = set()


class ChatJob:
    """Eine Antwort, die im Server erzeugt wird - unabhängig vom Browser.

    Lädt man die Seite neu (Strg+R) oder bricht die Verbindung ab, läuft die Antwort weiter;
    der Browser hängt sich danach wieder an (/api/chat/jobs/<id>/stream?from=N) und bekommt
    alle Teile, die er verpasst hat."""

    def __init__(self, jid: str, chat_id: str, model: dict[str, Any] | None = None) -> None:
        self.id, self.chat_id = jid, chat_id
        self.model = model or {}  # model_id, device, ssd - für die Tokens/s-Statistik
        self.events: list[str] = []
        self.done = False
        self.created = time.time()
        self.finished: float | None = None
        self.stop_ev = asyncio.Event()
        self.changed = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.user_cancel = False  # vom Nutzer gestoppt, bevor die Engine angefangen hat
        self.after: dict[str, Any] = {}  # nach der Antwort: automatischer Titel, Gedächtnis
        self.text = ""  # fertiger Antworttext (für Titel/Gedächtnis)

    def push(self, obj: dict[str, Any]) -> None:
        self.events.append(_sse(obj))
        self.changed.set()

    def finish(self) -> None:
        self.done = True
        self.finished = time.time()
        self.changed.set()
        if self.chat_id:  # fertige Antwort im gespeicherten Chat ablegen (für alle Geräte)
            try:
                chats.finish_job(self.chat_id, self.id, self.events)
            except Exception:  # noqa: BLE001
                log.exception("Antwort konnte nicht im Chat gespeichert werden")


CHAT_JOBS: dict[str, ChatJob] = {}
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _prune_chat_jobs() -> None:
    now = time.time()
    for jid, j in list(CHAT_JOBS.items()):
        if j.done and j.finished and now - j.finished > 1800:  # 30 min aufheben
            CHAT_JOBS.pop(jid, None)
    done = sorted((j for j in CHAT_JOBS.values() if j.done), key=lambda j: j.finished or 0)
    for j in done[:-30]:
        CHAT_JOBS.pop(j.id, None)


def _sse(obj: dict[str, Any]) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


async def _produce(job: ChatJob, base: str, body: dict[str, Any], fmt: str) -> None:
    stop_ev = job.stop_ev
    ACTIVE_CHATS.add(stop_ev)
    t0 = time.perf_counter()
    first: float | None = None
    n_chunks = 0
    usage: dict[str, Any] = {}
    timings: dict[str, Any] = {}
    stopped = False
    try:
        groups = [g for g in body.get("tools", []) if g in chat_tools.GROUPS] \
            if isinstance(body.get("tools"), list) else []
        if body.get("_tools_supported") and body.get("_memory") and store.get("memory").get("enabled", True):
            groups = list(dict.fromkeys([*groups, "memory"]))
        messages = [dict(m) if isinstance(m, dict) else m for m in body.get("messages", [])]
        if groups:
            hint = chat_tools.system_hint(groups)
            if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
                messages[0]["content"] = str(messages[0].get("content") or "").rstrip() + "\n\n" + hint
            else:
                messages.insert(0, {"role": "system", "content": hint})
        sources = list(body.get("_sources") or [])
        tool_ctx = chat_tools.Ctx(sources=sources, knowledge=body.get("_knowledge") or [],
                                  profile=str(body.get("_profile") or ""), cancelled=stop_ev.is_set)
        async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5), trust_env=False) as client:
            for turn in range(6):
                request_body = {k: v for k, v in body.items() if not k.startswith("_")}
                request_body["messages"] = messages
                if groups and turn < 5:
                    request_body["tools"] = chat_tools.specs_for(groups)
                else:
                    request_body.pop("tools", None)
                assistant_text = ""
                calls: dict[int, dict[str, Any]] = {}
                async with client.stream("POST", base + "/v1/chat/completions", json=request_body) as r:
                    if r.status_code != 200:
                        raw = (await r.aread()).decode("utf-8", "replace")
                        try:
                            err = json.loads(raw).get("error")
                            err = err.get("message") if isinstance(err, dict) else err
                        except (ValueError, AttributeError):
                            err = raw
                        job.push({"type": "error", "message": _friendly_chat_error(str(err or raw))})
                        return
                    async for line in r.aiter_lines():
                        if stop_ev.is_set():
                            stopped = True
                            break
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            obj = json.loads(data)
                        except ValueError:
                            continue
                        if obj.get("error"):
                            e = obj["error"]
                            job.push({"type": "error", "message": _friendly_chat_error(
                                e.get("message") if isinstance(e, dict) else str(e))})
                            return
                        if obj.get("usage"):
                            current = obj["usage"]
                            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                                if isinstance(current.get(key), (int, float)):
                                    usage[key] = usage.get(key, 0) + current[key]
                            for key, value in current.items():
                                if key not in ("prompt_tokens", "completion_tokens", "total_tokens"):
                                    usage[key] = value
                        if obj.get("timings"):
                            round_timings = obj["timings"]
                            for key in ("prompt_n", "predicted_n"):
                                if isinstance(round_timings.get(key), (int, float)):
                                    timings[key] = timings.get(key, 0) + round_timings[key]
                            round_tokens = round_timings.get("predicted_n")
                            round_rate = round_timings.get("predicted_per_second")
                            if isinstance(round_tokens, (int, float)) and isinstance(round_rate, (int, float)) \
                                    and round_rate > 0:
                                timings["_generation_seconds"] = timings.get("_generation_seconds", 0) + \
                                    round_tokens / round_rate
                            timings.update({k: v for k, v in round_timings.items()
                                            if k not in ("prompt_n", "predicted_n")})
                        if obj.get("usage") and not obj.get("timings") and \
                                isinstance(obj["usage"].get("tokens_per_second"), (int, float)) \
                                and obj["usage"]["tokens_per_second"] > 0:
                            round_tokens = obj["usage"].get("completion_tokens")
                            if isinstance(round_tokens, (int, float)):
                                timings["_generation_seconds"] = timings.get("_generation_seconds", 0) + \
                                    round_tokens / obj["usage"]["tokens_per_second"]
                        for ch in obj.get("choices") or []:
                            delta = ch.get("delta") or {}
                            for key, typ in (("reasoning_content", "think"), ("content", "delta")):
                                txt = delta.get(key)
                                if txt:
                                    if first is None:
                                        first = time.perf_counter()
                                    n_chunks += 1
                                    if typ == "delta":
                                        assistant_text += txt
                                        job.text += txt
                                    job.push({"type": typ, "text": txt})
                            for partial in delta.get("tool_calls") or []:
                                index = int(partial.get("index") or 0)
                                call = calls.setdefault(index, {"id": "", "type": "function",
                                                                 "function": {"name": "", "arguments": ""}})
                                if partial.get("id"):
                                    call["id"] = str(partial["id"])
                                fn = partial.get("function") or {}
                                call["function"]["name"] += str(fn.get("name") or "")
                                arg_part = fn.get("arguments")
                                if isinstance(arg_part, dict):
                                    call["function"]["arguments"] = arg_part
                                elif arg_part:
                                    current = call["function"]["arguments"]
                                    call["function"]["arguments"] = (current if isinstance(current, str) else
                                                                     json.dumps(current, ensure_ascii=False)) + str(arg_part)
                                if first is None:
                                    first = time.perf_counter()
                                n_chunks += 1
                if stopped:
                    break
                ordered_calls = [calls[k] for k in sorted(calls)]
                if not ordered_calls:
                    break
                for call in ordered_calls:
                    if not call["id"]:
                        call["id"] = "call_" + uuid.uuid4().hex[:16]
                if turn >= 5 or not groups:
                    notice = "Das Modell wollte erneut ein Werkzeug aufrufen; die Werkzeugrunde wurde beendet."
                    job.text += notice
                    job.push({"type": "delta", "text": notice})
                    break
                messages.append({"role": "assistant", "content": assistant_text or None,
                                 "tool_calls": ordered_calls})
                for call in ordered_calls:
                    if stop_ev.is_set():
                        stopped = True
                        break
                    fn = call["function"]
                    name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except ValueError:
                        args = raw_args
                    error = None
                    try:
                        result = await chat_tools.run(name, args, tool_ctx)
                    except chat_tools.ToolError as exc:
                        error = str(exc)
                        result = error
                    except Exception:
                        log.exception("Unerwarteter Fehler im Chat-Werkzeug %s", name)
                        error = "Das Werkzeug konnte wegen eines internen Fehlers nicht ausgeführt werden."
                        result = error
                    result = str(result)[:12000]
                    job.push({"type": "tool", "name": name, "args": args, "result": result, "error": error})
                    if tool_ctx.files:
                        for info in tool_ctx.files:
                            job.push({"type": "file", **info})
                        tool_ctx.files.clear()
                    if tool_ctx.sources_changed:
                        job.push({"type": "sources", "sources": tool_ctx.sources})
                        tool_ctx.sources_changed = False
                    messages.append({"role": "tool", "tool_call_id": call["id"] or uuid.uuid4().hex,
                                     "name": name, "content": result})
                if stopped:
                    break
        if stopped and fmt == "openvino":
            try:
                async with httpx.AsyncClient(timeout=3, trust_env=False) as c:
                    await c.post(base + "/v1/cancel")
            except httpx.HTTPError:
                pass
        end = time.perf_counter()
        tokens = int(usage.get("completion_tokens") or timings.get("predicted_n") or n_chunks)
        ttft = (first - t0) if first else None
        gen_time = (end - first) if first else None
        tps = None
        if timings.get("_generation_seconds"):
            tps = max(0.0, tokens - 1) / timings["_generation_seconds"] if tokens > 1 else 0.0
        elif timings.get("predicted_per_second"):
            tps = float(timings["predicted_per_second"])
        elif usage.get("tokens_per_second"):
            tps = float(usage["tokens_per_second"])
        elif gen_time and tokens > 1:
            tps = (tokens - 1) / gen_time
        try:
            stats.record(job.model.get("id", ""), job.model.get("device", ""), bool(job.model.get("ssd")),
                         tokens, tps, ttft, timings.get("prompt_per_second"))
        except Exception:  # noqa: BLE001
            log.exception("Statistik")
        job.push({"type": "done", "stopped": stopped,
                  "stats": {"tokens": tokens, "ttft": ttft, "tps": tps, "total": end - t0,
                            "prompt_tokens": usage.get("prompt_tokens") or timings.get("prompt_n")}})
        if not stopped and job.after:
            await _after_answer(job, base)
    except httpx.HTTPError as exc:
        log.warning("Chat-Verbindung zur Engine verloren: %s", exc)
        job.push({"type": "error", "message": "Verbindung zur Engine verloren. Ist das Modell noch geladen?"})
    except asyncio.CancelledError:
        if job.user_cancel:  # wartete noch auf die Engine (z. B. dasselbe Modell schreibt gerade in einem anderen Chat)
            job.push({"type": "done", "stopped": True, "stats": {"tokens": 0, "ttft": None, "tps": None,
                                                                 "total": time.perf_counter() - t0}})
            return
        job.push({"type": "error", "message": "Der Server wurde beendet."})
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Chat-Fehler")
        job.push({"type": "error", "message": f"Unerwarteter Fehler: {exc}"})
    finally:
        ACTIVE_CHATS.discard(stop_ev)
        job.finish()


async def _follow(job: ChatJob, start: int) -> Any:
    """Liefert die Teile der Antwort ab Position `start` - verpasste sofort, neue live."""
    i = max(0, start)
    idle = 0.0
    while True:
        if i < len(job.events):
            yield "".join(job.events[i:])
            i = len(job.events)
            idle = 0.0
        if job.done and i >= len(job.events):
            return
        job.changed.clear()
        if i < len(job.events) or job.done:
            continue
        try:  # mehrere Zuhörer möglich (z. B. zwei Tabs) -> kurzes Timeout statt Verlass auf clear()
            await asyncio.wait_for(job.changed.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            idle += 0.5
            if idle >= 15:
                idle = 0.0
                yield ": keepalive\n\n"  # hält die Verbindung offen


def _stream(job: ChatJob, start: int) -> StreamingResponse:
    return StreamingResponse(_follow(job, start), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "X-Chat-Job": job.id})


@app.post("/api/chat")
async def chat(payload: dict[str, Any] = Body(...)) -> Any:
    want = str(payload.get("model_id") or "") or None
    eng = manager.get(want)
    base = eng.base_url() if eng else None
    if not base:
        st = eng.state["state"] if eng else "idle"
        if st == "loading":
            msg = "Das Modell wird noch geladen - bitte kurz warten."
        elif want:
            msg = "Das gewählte Modell ist nicht (mehr) geladen. Bitte im Chat ein geladenes Modell wählen."
        else:
            msg = "Kein Modell geladen. Bitte unter \"Meine Modelle\" ein Modell laden."
        raise HTTPException(409, msg)
    eng.last_used = time.time()
    if eng.state.get("kind") == "image":
        return _start_image_job(eng, base, payload)
    messages = payload.get("messages") or []
    question = _last_user_text(messages)
    if payload.get("memory"):
        messages = _with_memory(messages, str(payload.get("profile") or ""))
    messages, kn_sources = await _knowledge_for(payload, messages, eng.state)
    body: dict[str, Any] = {"messages": messages, "stream": True,
                            "stream_options": {"include_usage": True}}
    if isinstance(payload.get("tools"), list) and eng.state.get("supports_tools"):
        body["tools"] = payload["tools"]
    if payload.get("knowledge"):
        body["_knowledge"] = payload["knowledge"]
    if kn_sources:
        body["_sources"] = kn_sources
    body["_memory"] = bool(payload.get("memory"))
    body["_profile"] = str(payload.get("profile") or "")
    body["_tools_supported"] = bool(eng.state.get("supports_tools"))
    if payload.get("temperature") is not None:
        body["temperature"] = float(payload["temperature"])
    if payload.get("max_tokens"):
        body["max_tokens"] = int(payload["max_tokens"])
    body.update(thinking_params(str(payload.get("thinking") or "auto"), eng.state))
    jid = str(payload.get("job_id") or "")
    if not JOB_ID_RE.match(jid):
        jid = uuid.uuid4().hex[:16]
    if jid in CHAT_JOBS:  # doppelt gesendet (z. B. nach Verbindungsabbruch): einfach anhängen
        return _stream(CHAT_JOBS[jid], 0)
    _prune_chat_jobs()
    ms = eng.state
    job = ChatJob(jid, str(payload.get("chat_id") or ""),
                  {"id": ms.get("model_id"), "device": ms.get("device"), "ssd": bool(ms.get("ssd")),
                   "name": ms.get("model_name"), "base": base, "format": ms.get("format")})
    CHAT_JOBS[jid] = job
    if kn_sources:
        job.push({"type": "sources", "sources": kn_sources})
    if payload.get("auto_title") and job.chat_id:
        job.after["title"] = str(payload.get("title_old") or "")
    if payload.get("memory") and store.get("memory").get("auto"):
        job.after["memory"] = str(payload.get("profile") or "")
    job.after["question"] = question
    if len(job.after) == 1:
        job.after = {}
    job.task = asyncio.create_task(_produce(job, base, body, ms["format"]))
    return _stream(job, 0)


@app.get("/api/outputs/{oid}/{name}")
def output_download(oid: str, name: str) -> Any:
    path = chat_tools.out_path(oid, name)
    if path is None:
        raise HTTPException(404, "Die Datei wurde nicht gefunden.")
    from fastapi.responses import FileResponse

    return FileResponse(path, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}"})


def _last_user_text(messages: list[Any]) -> str:
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            return str(c or "")
    return ""


def _with_memory(messages: list[Any], profile: str) -> list[Any]:
    """Gedächtnis (gespeicherte Fakten über den Nutzer) in die Systemanweisung einfügen."""
    facts = store.memory_facts(profile)
    if not facts:
        return messages
    note = ("Was du aus früheren Gesprächen über den Nutzer weisst (nutze es nur, wenn es passt):\n"
            + "\n".join("- " + f for f in facts))
    msgs = [dict(m) if isinstance(m, dict) else m for m in messages]
    if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        msgs[0]["content"] = msgs[0]["content"].rstrip() + "\n\n" + note
    else:
        msgs.insert(0, {"role": "system", "content": note})
    return msgs


async def complete_text(base: str, messages: list[dict[str, Any]], st: dict[str, Any], max_tokens: int = 64,
                        temperature: float = 0.2, timeout: float = 60) -> str:
    """Kurze Antwort ohne Streaming (für Titel, Gedächtnis, Prompt-Verbesserer ...). Denken ist aus."""
    body: dict[str, Any] = {"messages": messages, "stream": False, "max_tokens": max_tokens, "temperature": temperature}
    body.update(thinking_params("off", st))
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5), trust_env=False) as client:
        r = await client.post(base + "/v1/chat/completions", json=body)
        r.raise_for_status()
        data = r.json()
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    txt = str(msg.get("content") or "")
    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S)
    if "</think>" in txt:
        txt = txt.split("</think>", 1)[1]
    return txt.strip()


def _clean_title(t: str) -> str:
    t = t.strip().splitlines()[0] if t.strip() else ""
    t = re.sub(r"^(titel|title)\s*:\s*", "", t, flags=re.I)
    t = re.sub(r"\s*\[\d{1,2}\]", "", t)  # Quellenverweise
    t = t.strip(" \"'„“«»*#`.")
    return t[:60]


async def _after_answer(job: ChatJob, base: str) -> None:
    """Nach einer Antwort: automatischer Chat-Titel und (optional) Gedächtnis aktualisieren."""
    eng = manager.get(job.model.get("id"))
    st = eng.state if eng else {"format": job.model.get("format")}
    q = job.after.get("question", "")[:1500]
    a = job.text[:1500]
    if "title" in job.after:
        try:
            t = _clean_title(await complete_text(base, [
                {"role": "system", "content": "Du gibst kurzen Gesprächen einen Titel. Antworte NUR mit dem Titel: "
                                              "2 bis 6 Wörter, in der Sprache des Gesprächs, ohne Anführungszeichen, ohne Punkt."},
                {"role": "user", "content": f"Frage: {q}\n\nAntwort: {a}\n\nTitel:"}], st, max_tokens=24, timeout=30))
            if t and len(t) >= 3:
                job.push({"type": "title", "title": t})
                chats.set_title(job.chat_id, job.after["title"], t)
        except Exception as exc:  # noqa: BLE001
            log.info("Automatischer Titel nicht möglich: %s", exc)
    if "memory" in job.after and q.strip():
        asyncio.create_task(_extract_memory(base, st, q, job.after["memory"]))


async def _extract_memory(base: str, st: dict[str, Any], question: str, profile: str) -> None:
    try:
        known = store.memory_facts(profile)
        out = await complete_text(base, [
            {"role": "system", "content":
                "Du pflegst ein Gedächtnis über den Nutzer. Lies seine Nachricht und schreibe dauerhaft nützliche, "
                "persönliche Fakten über IHN heraus (Name, Wohnort, Beruf, Vorlieben, Familie, Projekte, Geräte). "
                "Keine Fakten über die Welt, keine Fragen, nichts Vorübergehendes. Jeder Fakt eine Zeile, beginnend "
                "mit '- ', kurz und in der dritten Person (z. B. '- Heisst Anna'). Gibt es nichts Neues, antworte "
                "nur mit: KEINE"},
            {"role": "user", "content": ("Schon bekannt:\n" + "\n".join("- " + k for k in known[-30:]) + "\n\n" if known else "")
                + "Nachricht des Nutzers:\n" + question}], st, max_tokens=120, timeout=60)
        facts = [ln.strip()[2:].strip() for ln in out.splitlines() if ln.strip().startswith("- ")]
        facts = [f for f in facts if f and "KEINE" not in f.upper()][:5]
        if facts:
            added = store.memory_add(facts, source="auto", profile=profile)
            if added:
                log.info("Gedächtnis: %d neue(r) Fakt(en)", len(added))
    except Exception as exc:  # noqa: BLE001
        log.info("Gedächtnis nicht aktualisiert: %s", exc)


# --------------------------------------------------------------------------- Bilder erzeugen (Text → Bild, Bild → Bild)
IMAGES_DIR = gallery.IMAGES_DIR  # erzeugte Bilder (Laufzeitdaten, bleiben bei Updates erhalten)
IMAGE_NAME_RE = gallery.NAME_RE
MEDIA_TYPES = gallery.MEDIA_TYPES

# Stil-Vorlagen: werden an die Beschreibung angehängt (Bildmodelle verstehen Englisch am besten)
IMAGE_STYLES: dict[str, dict[str, str]] = {
    "photo": {"label": "Foto", "add": "professional photograph, natural lighting, sharp focus, highly detailed, 35mm",
              "neg": "drawing, painting, cartoon, blurry, deformed"},
    "cinematic": {"label": "Kinofilm", "add": "cinematic film still, dramatic lighting, shallow depth of field, "
                  "anamorphic, color graded", "neg": "cartoon, drawing, flat lighting"},
    "portrait": {"label": "Porträt", "add": "studio portrait photo, soft light, bokeh background, 85mm lens, "
                 "detailed skin", "neg": "cartoon, deformed face, extra fingers"},
    "anime": {"label": "Anime", "add": "anime style illustration, clean line art, vibrant colors, cel shading",
              "neg": "photo, realistic, 3d render"},
    "comic": {"label": "Comic", "add": "comic book style, bold ink outlines, halftone shading, vivid colors",
              "neg": "photo, realistic"},
    "watercolor": {"label": "Aquarell", "add": "watercolor painting, soft washes, paper texture, delicate colors",
                   "neg": "photo, 3d render, harsh lines"},
    "oil": {"label": "Ölgemälde", "add": "oil painting on canvas, visible brush strokes, rich colors, classical",
            "neg": "photo, 3d render"},
    "pencil": {"label": "Bleistiftzeichnung", "add": "detailed pencil sketch, graphite, cross hatching, "
               "monochrome, paper texture", "neg": "color, photo"},
    "render3d": {"label": "3D-Grafik", "add": "3d render, octane render, global illumination, highly detailed, "
                 "studio lighting", "neg": "drawing, sketch, flat"},
    "pixel": {"label": "Pixel-Art", "add": "pixel art, 16-bit retro game style, limited palette, crisp pixels",
              "neg": "photo, blurry, smooth gradients"},
    "fantasy": {"label": "Fantasy", "add": "epic fantasy art, magical atmosphere, intricate details, "
                "dramatic sky, concept art", "neg": "photo, modern"},
    "minimal": {"label": "Minimalistisch", "add": "minimalist flat design, simple shapes, clean background, "
                "pastel colors", "neg": "cluttered, detailed texture, photo"},
    "vintage": {"label": "Vintage", "add": "vintage photograph, 1970s film, grain, faded colors, nostalgic",
                "neg": "modern, digital, oversaturated"},
    "logo": {"label": "Logo/Icon", "add": "simple vector logo, flat icon, centered, white background, "
             "clean geometric shapes", "neg": "photo, text, watermark, complex background"},
}
IMAGE_KINDS = ("generated", "variation", "inpaint", "outpaint", "sketch", "pose", "animate")


def _image_engine(model_id: str | None, video: bool | None = None) -> Any:
    """Geladenes Bild-/Videomodell: das gewünschte, sonst das zuletzt benutzte passende."""
    if model_id:
        eng = manager.get(model_id)
        if eng and eng.state.get("kind") == "image":
            return eng
    cands = [e for e in manager.list() if e.state.get("kind") == "image" and e.state.get("state") in ("ready", "loading")
             and (video is None or (e.state.get("media") == "video") == video)]
    cands.sort(key=lambda e: -(e.last_used or 0))
    return cands[0] if cands else None


def _apply_style(prompt: str, neg: str, style: str) -> tuple[str, str]:
    st = IMAGE_STYLES.get(style)
    if not st:
        return prompt, neg
    prompt = f"{prompt}, {st['add']}"
    neg = ", ".join(x for x in (neg, st.get("neg", "")) if x)
    return prompt, neg


def _start_image_job(eng: Any, base: str, payload: dict[str, Any]) -> StreamingResponse:
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:  # Fallback: letzte Nachricht des Nutzers
        for m in reversed(payload.get("messages") or []):
            if m.get("role") == "user":
                c = m.get("content")
                prompt = c if isinstance(c, str) else " ".join(
                    p.get("text", "") for p in (c or []) if isinstance(p, dict) and p.get("type") == "text")
                break
    prompt = prompt.strip()
    opts = payload.get("image_opts") if isinstance(payload.get("image_opts"), dict) else {}
    kind = str(payload.get("kind") or "generated")
    if kind not in IMAGE_KINDS:
        kind = "generated"
    if not prompt and kind not in ("inpaint", "outpaint", "animate", "variation"):
        raise HTTPException(400, "Bitte beschreiben, was auf dem Bild zu sehen sein soll.")
    style = str(opts.get("style") or "")
    req: dict[str, Any] = {}
    for k in ("width", "height", "steps", "seed", "guidance", "negative_prompt", "strength", "frames", "fps",
              "control_strength"):
        if opts.get(k) not in (None, ""):
            req[k] = opts[k]
    full_prompt, neg = _apply_style(prompt, str(req.get("negative_prompt") or ""), style)
    req["prompt"] = full_prompt[:2000]
    if neg:
        req["negative_prompt"] = neg[:1000]
    for k in ("image", "mask", "control"):
        v = payload.get(k)
        if isinstance(v, str) and v.startswith("data:image/"):
            req[k] = v
    loras = []
    for x in (opts.get("loras") or [])[:4]:
        if isinstance(x, dict) and x.get("file") and ".." not in str(x["file"]).replace("\\", "/").split("/"):
            loras.append({"file": str(x["file"]), "path": str(x["file"]).replace("\\", "/"),
                          "weight": max(-2.0, min(2.0, float(x.get("weight") or 1.0)))})
    if loras:
        req["loras"] = loras
    try:
        count = max(1, min(4, int(opts.get("count") or 1)))
    except (TypeError, ValueError):
        count = 1
    jid = str(payload.get("job_id") or "")
    if not JOB_ID_RE.match(jid):
        jid = uuid.uuid4().hex[:16]
    if jid in CHAT_JOBS:
        return _stream(CHAT_JOBS[jid], 0)
    _prune_chat_jobs()
    ms = eng.state
    job = ChatJob(jid, str(payload.get("chat_id") or ""),
                  {"id": ms.get("model_id"), "device": ms.get("device"), "ssd": False,
                   "name": ms.get("model_name"), "base": base, "format": ms.get("format"), "kind": "image"})
    CHAT_JOBS[jid] = job
    meta = {"kind": kind, "prompt": prompt, "style": style or None, "model": ms.get("model_name"),
            "model_id": ms.get("model_id"), "chat_id": job.chat_id or None,
            "source": str(payload.get("source") or "") or None,
            "loras": [x["file"] for x in loras] or None, "negative_prompt": str(opts.get("negative_prompt") or "") or None}
    job.task = asyncio.create_task(_produce_image(job, base, req, count, meta))
    return _stream(job, 0)


async def _produce_image(job: ChatJob, base: str, req: dict[str, Any], count: int = 1,
                         meta: dict[str, Any] | None = None) -> None:
    stop_ev = job.stop_ev
    ACTIVE_CHATS.add(stop_ev)
    t0 = time.perf_counter()
    stopped = False
    got = 0
    meta = meta or {}

    async def watch_stop() -> None:  # Stopp-Knopf -> Erzeugung im Bild-Server abbrechen
        await stop_ev.wait()
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as c:
                await c.post(base + "/v1/cancel")
        except httpx.HTTPError:
            pass

    watcher = asyncio.create_task(watch_stop())
    seed = req.get("seed")
    try:
        if seed in (None, "", -1, "-1"):
            seed = int.from_bytes(os.urandom(4), "little") & 0x7FFFFFFF
        seed = int(seed)
    except (TypeError, ValueError):
        seed = int.from_bytes(os.urandom(4), "little") & 0x7FFFFFFF
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5), trust_env=False) as client:
            for idx in range(count):
                if stop_ev.is_set():
                    stopped = True
                    break
                one = dict(req, seed=seed + idx)  # Varianten: gleiche Beschreibung, anderer Seed
                done_one = False
                async with client.stream("POST", base + "/v1/images/stream", json=one) as r:
                    if r.status_code != 200:
                        raw = (await r.aread()).decode("utf-8", "replace")
                        try:
                            err = json.loads(raw).get("error")
                            err = err.get("message") if isinstance(err, dict) else err
                        except (ValueError, AttributeError):
                            err = raw
                        job.push({"type": "error", "message": str(err or raw)[:500]})
                        return
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        try:
                            ev = json.loads(line[5:])
                        except ValueError:
                            continue
                        typ = ev.get("type")
                        if typ == "progress":
                            stage = ev.get("stage") or ""
                            if count > 1:
                                stage = (f"Bild {idx + 1} von {count}" + (f" · {stage}" if stage else ""))
                            job.push({"type": "progress", "step": ev.get("step"), "total": ev.get("total"),
                                      "stage": stage})
                        elif typ in ("image", "video"):
                            IMAGES_DIR.mkdir(parents=True, exist_ok=True)
                            if typ == "image":
                                name = f"{job.id}.png" if idx == 0 else f"{job.id}-{idx + 1}.png"
                                data = ev.get("png") or ""
                            else:
                                ext = str(ev.get("format") or "webm").lower()
                                ext = ext if ext in MEDIA_TYPES and ext != "png" else "webm"
                                name = f"{job.id}.{ext}" if idx == 0 else f"{job.id}-{idx + 1}.{ext}"
                                data = ev.get("data") or ""
                            (IMAGES_DIR / name).write_bytes(base64.b64decode(data))
                            got += 1
                            info = {"width": ev.get("width"), "height": ev.get("height"), "steps": ev.get("steps"),
                                    "seed": ev.get("seed"), "guidance": ev.get("guidance"),
                                    "seconds": ev.get("seconds")}
                            if typ == "video":
                                info.update(fps=ev.get("fps"), frames=ev.get("frames"))
                            gallery.write_meta(name, {**meta, **info, "video": typ == "video",
                                                      "image_to_image": bool(req.get("image"))})
                            out = {"type": typ, "url": f"/api/images/{name}", **info, "prompt": meta.get("prompt"),
                                   "image_to_image": bool(req.get("image")), "index": idx, "count": count}
                            if typ == "video":
                                out["mime"] = MEDIA_TYPES.get(name.rsplit(".", 1)[1], "video/webm")
                            job.push(out)
                        elif typ == "error":
                            job.push({"type": "error", "message": _friendly_image_error(str(ev.get("message") or ""))})
                            return
                        elif typ == "done":
                            done_one = True
                            if ev.get("stopped") or stop_ev.is_set():
                                stopped = True
                            break
                if stopped or not done_one:
                    break
        job.push({"type": "done", "stopped": stopped and not got,
                  "stats": {"tokens": 0, "ttft": None, "tps": None, "total": time.perf_counter() - t0,
                            "image": bool(got)}})
    except httpx.HTTPError as exc:
        log.warning("Verbindung zum Bild-Server verloren: %s", exc)
        job.push({"type": "error", "message": "Verbindung zum Bildmodell verloren. Ist das Modell noch geladen?"})
    except asyncio.CancelledError:
        if job.user_cancel:
            job.push({"type": "done", "stopped": True, "stats": {"tokens": 0, "ttft": None, "tps": None,
                                                                 "total": time.perf_counter() - t0}})
            return
        job.push({"type": "error", "message": "Der Server wurde beendet."})
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Bild-Fehler")
        job.push({"type": "error", "message": f"Unerwarteter Fehler: {exc}"})
    finally:
        watcher.cancel()
        ACTIVE_CHATS.discard(stop_ev)
        job.finish()


def _friendly_image_error(msg: str) -> str:
    low = msg.lower()
    if "out of memory" in low or "bad_alloc" in low or "failed to allocate" in low or "outofdevicememory" in low:
        return ("Nicht genug Speicher. Kleinere Bildgrösse (bzw. kürzeres Video) wählen oder ein anderes Modell "
                "entladen.")
    if "startbild" in low or "controlnet" in low or "neu malen" in low or "lora" in low:
        return msg
    return "Erzeugen fehlgeschlagen: " + msg[:400]


@app.get("/api/images/styles")
def image_styles() -> dict[str, Any]:
    return {"styles": [{"id": k, "label": v["label"]} for k, v in IMAGE_STYLES.items()]}


@app.get("/api/images/thumb/{name}")
def image_thumb(name: str) -> Any:
    from fastapi.responses import FileResponse
    p = gallery.thumb(name)
    if not p:
        raise HTTPException(404, "Kein Vorschaubild.")
    return FileResponse(p, media_type="image/webp", headers={"Cache-Control": "max-age=86400"})


@app.get("/api/images/{name}")
def get_image(name: str, download: int = 0) -> Any:
    from fastapi.responses import FileResponse
    if not IMAGE_NAME_RE.match(name) or not (IMAGES_DIR / name).is_file():
        raise HTTPException(404, "Bild nicht gefunden (gelöscht?).")
    headers = {"Cache-Control": "max-age=86400"}
    if download:
        headers["Content-Disposition"] = f"attachment; filename=\"localai-{name}\""
    return FileResponse(IMAGES_DIR / name, media_type=MEDIA_TYPES[name.rsplit(".", 1)[1]], headers=headers)


@app.post("/api/images/delete")
def delete_images(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Erzeugte Bilder löschen (z. B. wenn der Chat gelöscht wird): {"names": ["<job>.png", ...]}."""
    return {"ok": True, "deleted": gallery.delete([str(n) for n in payload.get("names") or []])}


@app.get("/api/gallery")
def gallery_list(q: str = "", kind: str = "", offset: int = 0, limit: int = 60) -> dict[str, Any]:
    return gallery.items(q.strip()[:200], kind, max(0, offset), max(1, min(200, limit)))


@app.post("/api/images/generate")
async def images_generate(payload: dict[str, Any] = Body(...)) -> Any:
    """Bild ausserhalb des Chats erzeugen (Werkzeuge: Neumalen, Erweitern, Skizze, Pose, Animieren, Variante).
    Antwortet wie der Chat mit Server-Sent Events; Ergebnisse landen in der Galerie."""
    kind = str(payload.get("kind") or "generated")
    want_video = True if kind == "animate" else (None if kind == "generated" else False)
    eng = _image_engine(str(payload.get("model_id") or "") or None, want_video)
    if kind == "animate" and not eng:
        raise HTTPException(409, "Zum Animieren bitte zuerst ein Videomodell laden, das Bilder als Start nimmt "
                                 "(z. B. Wan 2.1 Bild → Video oder Wan 2.2 TI2V).")
    if not eng:
        raise HTTPException(409, "Kein Bildmodell geladen. Bitte unter „Modelle“ ein Bildmodell laden "
                                 "(z. B. SD-Turbo).")
    base = eng.base_url()
    if not base:
        raise HTTPException(409, "Das Bildmodell wird noch geladen – bitte kurz warten.")
    ctype = str(payload.get("control_type") or "")
    if ctype and payload.get("control"):
        if eng.state.get("format") != "gguf" or eng.state.get("sd_family") != "sd":
            raise HTTPException(409, "Skizze/Pose mit ControlNet braucht ein Stable-Diffusion-1.5-Modell im "
                                     "GGUF-Format (z. B. „stable-diffusion-v1-5“ aus dem Hub).")
        cn = CONTROLNETS.get(ctype)
        if not cn:
            raise HTTPException(400, "Unbekannte Steuerung.")
        path = imgtools.TOOLS_DIR.parent / "controlnet" / cn["repo"].replace("/", "--") / cn["file"]
        if not path.is_file():
            raise HTTPException(409, f"Das ControlNet „{cn['label']}“ fehlt noch – bitte zuerst herunterladen.")
        if eng.state.get("controlnet") != str(path):  # Bildmodell mit diesem ControlNet neu starten
            m = models.get(eng.state["model_id"])
            if not m:
                raise HTTPException(409, "Bildmodell nicht gefunden.")
            manager.load({**m, "controlnet": str(path)}, eng.state.get("device") or "CPU", 4096)
            for _ in range(600):
                await asyncio.sleep(0.5)
                if eng.state.get("state") == "ready" and eng.base_url():
                    break
                if eng.state.get("state") == "error":
                    raise HTTPException(500, eng.state.get("error") or "Neustart fehlgeschlagen.")
            base = eng.base_url()
            if not base:
                raise HTTPException(409, "Das Bildmodell startet noch – bitte gleich nochmals versuchen.")
    elif payload.get("control"):
        payload = {k: v for k, v in payload.items() if k != "control"}
    eng.last_used = time.time()
    return _start_image_job(eng, base, payload)


ENHANCE_PROMPT = ("You turn short image ideas (often German) into one rich English prompt for an image generator: "
                  "one line of 25-60 words, comma separated phrases about the subject, setting, lighting, colors and "
                  "mood. Keep every detail the user gave. Never use labels like 'Subject:', no explanations, no quotes.")
ENHANCE_EXAMPLE = [{"role": "user", "content": "Katze auf dem Sofa"},
                   {"role": "assistant", "content": "a fluffy ginger cat curled up on a green velvet sofa, cozy living "
                    "room, warm afternoon sunlight through the window, soft shadows, shallow depth of field, calm and "
                    "peaceful mood, highly detailed photo"}]


@app.post("/api/images/enhance")
async def images_enhance(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Prompt-Verbesserer: kurze (deutsche) Idee -> ausführliche englische Bildbeschreibung (mit dem Chatmodell)."""
    text = str(payload.get("prompt") or "").strip()[:1000]
    if not text:
        raise HTTPException(400, "Bitte zuerst kurz beschreiben, was auf dem Bild sein soll.")
    cands = [e for e in manager.list() if e.state.get("kind") == "chat" and e.base_url()]
    cands.sort(key=lambda e: -(e.last_used or 0))
    if not cands:
        raise HTTPException(409, "Für den Prompt-Verbesserer muss zusätzlich ein Chatmodell geladen sein.")
    eng = cands[0]
    try:
        out = await complete_text(eng.base_url(), [{"role": "system", "content": ENHANCE_PROMPT}, *ENHANCE_EXAMPLE,
                                                   {"role": "user", "content": text}], eng.state,
                                  max_tokens=160, temperature=0.7, timeout=120)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Das Chatmodell hat nicht geantwortet: {exc}") from exc
    out = out.strip().strip("\"'„“").replace("\n", " ")
    out = re.sub(r"^(prompt|image prompt)\s*:\s*", "", out, flags=re.I).strip()
    out = re.sub(r"\b(subject|setting|composition|lighting|colou?rs|mood|style)\s*:\s*", "", out, flags=re.I)
    out = re.sub(r"\s{2,}", ", ", out).strip(" ,")
    if len(out) < 8:
        raise HTTPException(502, "Das Chatmodell hat keine brauchbare Beschreibung geliefert.")
    return {"prompt": out[:1500], "model": eng.state.get("model_name")}


# --------------------------------------------------------------------------- Bild- und Videowerkzeuge
CONTROLNETS: dict[str, dict[str, Any]] = {
    "scribble": {"label": "Skizze (Scribble)", "repo": "comfyanonymous/ControlNet-v1-1_fp16_safetensors",
                 "file": "control_v11p_sd15_scribble_fp16.safetensors", "size": 722601100},
    "openpose": {"label": "Pose (OpenPose)", "repo": "comfyanonymous/ControlNet-v1-1_fp16_safetensors",
                 "file": "control_v11p_sd15_openpose_fp16.safetensors", "size": 722601100},
}


def _cn_path(cid: str) -> Path:
    cn = CONTROLNETS[cid]
    return imgtools.TOOLS_DIR.parent / "controlnet" / cn["repo"].replace("/", "--") / cn["file"]


def _loras() -> list[dict[str, Any]]:
    out = []
    root = runner.LORA_DIR
    if root.is_dir():
        for f in sorted(root.rglob("*")):
            if f.is_file() and f.suffix.lower() in (".safetensors", ".ckpt", ".gguf") and ".cache" not in f.parts:
                rel = f.relative_to(root).as_posix()
                out.append({"file": rel, "name": f.stem, "size": f.stat().st_size,
                            "folder": rel.split("/", 1)[0] if "/" in rel else ""})
    return out


@app.get("/api/tools")
def tools_status() -> dict[str, Any]:
    img_eng = _image_engine(None, False)
    vid_eng = _image_engine(None, True)

    def eng_info(e: Any) -> dict[str, Any] | None:
        if not e:
            return None
        return {"model_id": e.state.get("model_id"), "name": e.state.get("model_name"), "state": e.state.get("state"),
                "format": e.state.get("format"), "family": e.state.get("sd_family"),
                "controlnet": bool(e.state.get("controlnet"))}

    jobs = [d for d in (hf.downloads.list()) if d.get("kind") in ("tool", "lora", "controlnet")
            and d.get("state") in ("queued", "running", "paused", "error")]
    return {"tools": imgtools.tool_status(), "device": config.load().get("tools_device") or "AUTO",
            "devices": imgtools.available_devices(), "ffmpeg": bool(media.ffmpeg_exe()),
            "controlnets": {k: {"label": v["label"], "ready": _cn_path(k).is_file(), "size": v["size"]}
                            for k, v in CONTROLNETS.items()},
            "loras": _loras(), "image_engine": eng_info(img_eng), "video_engine": eng_info(vid_eng),
            "downloads": jobs, "chat_engine": any(e.state.get("kind") == "chat" and e.base_url() for e in manager.list())}


@app.post("/api/tools/install")
def tools_install(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Modelle für ein Werkzeug herunterladen (über die normale Download-Warteschlange)."""
    tool = str(payload.get("tool") or "")
    added = []
    if tool in CONTROLNETS:
        cn = CONTROLNETS[tool]
        if not _cn_path(tool).is_file():
            try:
                added.append(hf.downloads.add(cn["repo"], "controlnet", [cn["file"]], f"ControlNet {cn['label']}",
                                              cn["size"]))
            except hf.HFError as exc:
                if exc.status != 409:
                    raise HTTPException(exc.status, str(exc)) from exc
        return {"ok": True, "jobs": added}
    if tool not in imgtools.TOOLS:
        raise HTTPException(400, "Unbekanntes Werkzeug.")
    for repo, files, size in imgtools.missing_downloads(tool):
        try:
            added.append(hf.downloads.add(repo, "tool", files, f"Werkzeug: {imgtools.TOOLS[tool]['label']}", size))
        except hf.HFError as exc:
            if exc.status != 409:
                raise HTTPException(exc.status, str(exc)) from exc
    return {"ok": True, "jobs": added}


@app.post("/api/tools/device")
def tools_device(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    dev = str(payload.get("device") or "AUTO").upper()
    if dev not in ("AUTO", "CPU", "GPU"):
        raise HTTPException(400, "Ungültiges Gerät.")
    config.save({"tools_device": dev})
    imgtools.set_device(dev)
    return {"ok": True, "device": dev}


@app.post("/api/tools/run")
def tools_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    tool = str(payload.get("tool") or "")
    opts = payload.get("opts") if isinstance(payload.get("opts"), dict) else {}
    try:
        return tooljobs.submit(tool, payload, opts)
    except LookupError as exc:
        need = str(exc.args[0]) if exc.args else tool
        raise HTTPException(409, f"Für „{imgtools.TOOLS.get(need, {}).get('label', tool)}“ fehlen noch die Modelle – "
                                 "bitte zuerst herunterladen.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/tools/jobs/{jid}")
def tools_job(jid: str) -> dict[str, Any]:
    j = tooljobs.get(jid)
    if not j:
        raise HTTPException(404, "Auftrag nicht gefunden.")
    return j


@app.post("/api/tools/jobs/{jid}/cancel")
def tools_job_cancel(jid: str) -> dict[str, Any]:
    return {"ok": tooljobs.cancel(jid)}


@app.post("/api/loras/download")
def loras_download(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """LoRA von Hugging Face laden: Link oder „besitzer/repo“ (+ optional Datei)."""
    text = str(payload.get("link") or "").strip()
    m = re.search(r"huggingface\.co/([\w.\-]+/[\w.\-]+)(?:/(?:blob|resolve)/[^/]+/(.+?))?(?:\?.*)?$", text)
    repo, file = (m.group(1), m.group(2)) if m else (text, str(payload.get("file") or ""))
    if not hf.REPO_RE.match(repo or ""):
        raise HTTPException(400, "Bitte einen Hugging-Face-Link zu einer LoRA-Datei (.safetensors) eingeben.")
    try:
        tree = hf._tree(repo)  # noqa: SLF001
    except hf.HFError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    cands = [f for f in tree if f.get("type") == "file" and str(f.get("path", "")).lower().endswith(".safetensors")]
    if file:
        cands = [f for f in cands if f["path"] == file]
    if not cands:
        raise HTTPException(404, "In diesem Repository wurde keine LoRA-Datei (.safetensors) gefunden.")
    if len(cands) > 1 and not file:
        cands.sort(key=lambda f: int(f.get("size") or 0))
        big = [f for f in cands if int(f.get("size") or 0) > 1.5e9]
        if len(big) == len(cands):
            raise HTTPException(400, "Das sieht nach einem ganzen Modell aus, nicht nach einer LoRA.")
        cands = [c for c in cands if c not in big][:1]
    f = cands[0]
    if int(f.get("size") or 0) > 2.5e9:
        raise HTTPException(400, "Die Datei ist zu gross für eine LoRA.")
    try:
        job = hf.downloads.add(repo, "lora", [f["path"]], f"LoRA: {Path(f['path']).stem}", int(f.get("size") or 0))
    except hf.HFError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"ok": True, "job": job}


@app.post("/api/loras/delete")
def loras_delete(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    rel = str(payload.get("file") or "")
    root = runner.LORA_DIR.resolve()
    p = (root / rel).resolve()
    if not rel or root not in p.parents or not p.is_file():
        raise HTTPException(404, "LoRA nicht gefunden.")
    p.unlink()
    d = p.parent
    while d != root and d.is_dir() and not any(x for x in d.rglob("*") if x.is_file() and x.name != models.META_FILE):
        shutil.rmtree(d, ignore_errors=True)
        d = d.parent
    return {"ok": True}


# --------------------------------------------------------------------------- Dateien im Chat
@app.post("/api/files/extract")
async def files_extract(request: Request, name: str = Query("datei.txt")) -> dict[str, Any]:
    """Text aus einer hochgeladenen Datei lesen (PDF, Word, Excel, PowerPoint, OpenDocument, Text, Code)."""
    from . import extract
    raw = await request.body()
    if len(raw) > 60 * 1024 * 1024:
        raise HTTPException(413, "Die Datei ist zu gross (max. 60 MB).")
    if not raw:
        raise HTTPException(400, "Die Datei ist leer.")
    try:
        return await asyncio.to_thread(extract.extract, name[:200], raw)
    except extract.ExtractError as exc:
        if raw[:5] == b"%PDF-" and "kein Text" in str(exc):  # eingescanntes PDF: Texterkennung
            if not knowledge.ocr_ready():
                raise HTTPException(400, "Im PDF ist kein Text, nur Bilder (eingescannt). Zum Lesen braucht es die "
                                         "Texterkennung: Einstellungen → Bilder & LoRA → „Text erkennen (OCR)“ "
                                         "herunterladen (10 MB), dann nochmals anhängen.") from exc
            return await asyncio.to_thread(_ocr_pdf, name[:200], raw)
        raise HTTPException(400, str(exc)) from exc


def _ocr_pdf(name: str, raw: bytes) -> dict[str, Any]:
    pages, n, ocr_n, _missing = knowledge._pdf_pages(raw, lambda p, s: None, threading.Event())
    text = "\n\n".join(f"--- Seite {i} ---\n{t}" for i, t in pages).strip()
    if not text:
        raise HTTPException(400, "Auch mit Texterkennung wurde im PDF kein Text gefunden.")
    from . import extract
    trunc = len(text) > extract.MAX_CHARS
    text = text[:extract.MAX_CHARS]
    return {"name": name, "text": text, "chars": len(text), "pages": n, "truncated": trunc, "ocr_pages": ocr_n}


# --------------------------------------------------------------------------- Wissen (eigene Dokumente)
def _kn_check(fn: Any, *a: Any) -> Any:
    try:
        return fn(*a)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _kn_autoheal() -> None:
    """Nach dem Herunterladen von Texterkennung oder Suchmodell: betroffene Dateien neu verarbeiten."""
    ocr = knowledge.ocr_ready()
    for c in knowledge.collections():
        for d in knowledge.docs(c["id"]):
            if ocr and d.get("ocr_missing") and d.get("state") in ("ready", "error"):
                knowledge.reindex(c["id"], d["id"])
    knowledge.embed_pending()


@app.get("/api/knowledge")
def knowledge_list() -> dict[str, Any]:
    _kn_autoheal()
    jobs = [d for d in hf.downloads.list() if d.get("repo") in (knowledge.EMBED_REPO, imgtools.OCR)
            and d.get("state") in ("queued", "running", "paused", "error")]
    return {"collections": knowledge.collections(), **knowledge.status(), "downloads": jobs}


@app.post("/api/knowledge/collections")
def knowledge_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return knowledge.create(str(payload.get("name") or ""))


@app.post("/api/knowledge/collections/{cid}/rename")
def knowledge_rename(cid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _kn_check(knowledge.rename, cid, str(payload.get("name") or ""))
    return {"ok": True}


@app.delete("/api/knowledge/collections/{cid}")
def knowledge_delete(cid: str) -> dict[str, Any]:
    _kn_check(knowledge.remove, cid)
    return {"ok": True}


@app.get("/api/knowledge/collections/{cid}")
def knowledge_docs(cid: str) -> dict[str, Any]:
    docs = _kn_check(knowledge.docs, cid)
    return {"id": cid, "name": knowledge.name_of(cid), "docs": docs}


@app.post("/api/knowledge/collections/{cid}/upload")
async def knowledge_upload(cid: str, request: Request, name: str = Query("datei.txt")) -> dict[str, Any]:
    raw = await request.body()
    return await asyncio.to_thread(_kn_check, knowledge.add_file, cid, name[:200], raw)


@app.post("/api/knowledge/collections/{cid}/docs/{did}/delete")
def knowledge_doc_delete(cid: str, did: str) -> dict[str, Any]:
    _kn_check(knowledge.remove_doc, cid, did)
    return {"ok": True}


@app.post("/api/knowledge/collections/{cid}/docs/{did}/reindex")
def knowledge_doc_reindex(cid: str, did: str) -> dict[str, Any]:
    _kn_check(knowledge.reindex, cid, did)
    return {"ok": True}


@app.get("/api/knowledge/file/{cid}/{did}")
def knowledge_file(cid: str, did: str, download: int = 0) -> Any:
    from fastapi.responses import FileResponse
    p = _kn_check(knowledge.file_path, cid, did)
    if not p or not p.is_file():
        raise HTTPException(404, "Datei nicht gefunden (gelöscht?).")
    name = next((d["name"] for d in knowledge.docs(cid) if d["id"] == did), p.name)
    disp = "attachment" if download else "inline"
    return FileResponse(p, headers={"Content-Disposition": f"{disp}; filename*=UTF-8''{quote(name)}"},
                        media_type=_kn_mime(p.suffix.lower()))


def _kn_mime(ext: str) -> str:
    return {".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
            ".csv": "text/plain; charset=utf-8", ".json": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")


@app.get("/api/knowledge/text/{cid}/{did}")
def knowledge_text(cid: str, did: str) -> dict[str, Any]:
    """Der gelesene Text (Abschnitte) einer Datei - zum Kontrollieren, z. B. nach der Texterkennung."""
    return {"chunks": _kn_check(knowledge.chunks_of, cid, did)}


@app.post("/api/knowledge/search")
async def knowledge_search(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    cids = payload.get("collections") or []
    if not isinstance(cids, list):
        raise HTTPException(400, "collections fehlt.")
    k = max(1, min(20, int(payload.get("k") or 8)))
    t0 = time.perf_counter()
    hits = await asyncio.to_thread(knowledge.search, [str(c) for c in cids], str(payload.get("q") or ""), k)
    return {"hits": hits, "seconds": round(time.perf_counter() - t0, 2)}


@app.post("/api/knowledge/install")
def knowledge_install(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    what = str(payload.get("what") or "")
    if what == "ocr":
        return tools_install({"tool": "ocr"})
    if what != "embed":
        raise HTTPException(400, "Unbekannt.")
    miss, size = knowledge.embed_missing()
    if not miss:
        return {"ok": True, "jobs": []}
    try:
        job = hf.downloads.add(knowledge.EMBED_REPO, "tool", miss, f"Werkzeug: {knowledge.EMBED_LABEL}", size)
    except hf.HFError as exc:
        if exc.status != 409:
            raise HTTPException(exc.status, str(exc)) from exc
        job = None
    return {"ok": True, "jobs": [job] if job else []}


def _kn_query(messages: list[Any]) -> str:
    """Suchtext für das Wissen: die letzte Frage - ist sie kurz (Nachfrage), dazu die vorherige."""
    users = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            users.append(str(c or ""))
    if not users:
        return ""
    q = users[-1]
    if len(q.split()) < 8 and len(users) > 1:
        q = users[-2][-400:] + "\n" + q
    return q[-2000:]


KN_PROMPT = ("Der Nutzer hat eigene Dokumente hinterlegt. Zu seiner Frage bekommst du passende Auszüge daraus, "
             "nummeriert mit [1], [2] usw. Beantworte die Frage in ganzen Sätzen und in der Sprache der Frage, gestützt "
             "auf diese Auszüge - erfinde nichts dazu. Setze hinter jede Aussage die Nummer des Auszugs in eckigen "
             "Klammern, z. B. „… drei Monate [2].“ Steht die Antwort nicht in den Auszügen, sag das ehrlich.")


def _with_knowledge(messages: list[Any], hits: list[dict[str, Any]]) -> list[Any]:
    """Gefundene Auszüge für das Modell einfügen (nicht im gespeicherten Chat): Anweisung in die Systemnachricht,
    Auszüge vor die letzte Frage."""
    parts = []
    for n, h in enumerate(hits, 1):
        where = h["name"] + (f", {h['unit']} {h['page']}" if h.get("page") else "")
        parts.append(f"[{n}] {where}:\n{h['text']}")
    block = "Auszüge aus den Dokumenten:\n\n" + "\n\n".join(parts) + "\n\n---\nFrage: "
    msgs = [dict(m) if isinstance(m, dict) else m for m in messages]
    if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        msgs[0]["content"] = msgs[0]["content"].rstrip() + "\n\n" + KN_PROMPT
    else:
        msgs.insert(0, {"role": "system", "content": KN_PROMPT})
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = [dict(p) for p in c]
                tp = next((p for p in c if p.get("type") == "text"), None)
                if tp is not None:
                    tp["text"] = block + str(tp.get("text") or "")
                else:
                    c.insert(0, {"type": "text", "text": block.rstrip()})
                m["content"] = c
            else:
                m["content"] = block + str(c or "")
            break
    return msgs


async def _knowledge_for(payload: dict[str, Any], messages: list[Any],
                         st: dict[str, Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    cids = payload.get("knowledge")
    if not cids or not isinstance(cids, list):
        return messages, []
    ctx = int(st.get("ctx") or 4096)
    k = 4 if ctx <= 4096 else 6 if ctx <= 8192 else 8
    try:
        hits = await asyncio.to_thread(knowledge.search, [str(c) for c in cids], _kn_query(messages), k)
    except Exception:  # noqa: BLE001
        log.exception("Wissen: Suche fehlgeschlagen")
        return messages, []
    if not hits:
        return messages, []
    srcs = [{"n": n, "file": h["name"], "page": h.get("page"), "unit": h.get("unit"), "cid": h["cid"],
             "did": h["did"], "collection": h.get("collection"), "snippet": h["text"][:1500]}
            for n, h in enumerate(hits, 1)]
    return _with_knowledge(messages, hits), srcs


# ---- Lange Dokumente zusammenfassen (in Teilen, dann zusammengeführt)
SUM_PART = ("Du liest einen Teil eines längeren Dokuments. Schreibe auf Deutsch knappe Stichpunkte mit allen "
            "wichtigen Aussagen, Zahlen, Beträgen, Daten, Namen, Fristen und Pflichten. Erfinde nichts. Setze hinter "
            "jeden Punkt die Seite, z. B. (S. 4), wenn sie bekannt ist. Antworte nur mit den Stichpunkten.")
SUM_MERGE = ("Fasse diese Stichpunkte aus mehreren Teilen eines Dokuments zu einer kürzeren Liste zusammen. "
             "Behalte wichtige Zahlen, Daten, Namen und Seitenangaben. Antworte nur mit den Stichpunkten, auf Deutsch.")
SUM_FINAL = {
    "kurz": "Schreibe eine kurze Zusammenfassung auf Deutsch: höchstens 6 Sätze, nur das Wichtigste.",
    "normal": ("Schreibe eine übersichtliche Zusammenfassung auf Deutsch: zuerst 2-3 Sätze Überblick, dann die "
               "wichtigsten Punkte als Liste unter wenigen passenden Zwischenüberschriften. Nur das Wesentliche, "
               "insgesamt höchstens etwa 350 Wörter. Wichtige Zahlen, Daten und Fristen fett. Seitenangaben (S. N) "
               "beibehalten."),
    "lang": ("Schreibe eine ausführliche, gegliederte Zusammenfassung auf Deutsch mit Zwischenüberschriften für "
             "jedes Thema, allen wichtigen Zahlen, Daten, Fristen und Pflichten (fett) und Seitenangaben (S. N), "
             "höchstens etwa 1000 Wörter. Am Schluss ein Abschnitt „Wichtig zu beachten“."),
}


async def _until_stop(job: ChatJob, coro: Any) -> Any:
    """Wartet auf coro - bricht ab, sobald der Nutzer stoppt."""
    task = asyncio.ensure_future(coro)
    stop = asyncio.ensure_future(job.stop_ev.wait())
    try:
        done, _ = await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return task.result()
        task.cancel()
        raise asyncio.CancelledError()
    finally:
        stop.cancel()


async def _produce_summary(job: ChatJob, base: str, st: dict[str, Any], name: str, chunks: list[dict[str, Any]],
                           detail: str) -> None:
    t0 = time.perf_counter()
    try:
        ctx = int(st.get("ctx") or 4096)
        budget = max(2500, int((ctx - 1200) * 2.6))
        pieces = [(f"[S. {c['p']}] " if c.get("p") else "") + c["t"] for c in chunks]
        full = "\n\n".join(pieces)
        if len(full) <= budget:
            notes = full
        else:
            parts: list[str] = []
            cur = ""
            for p in pieces:
                if cur and len(cur) + len(p) > budget:
                    parts.append(cur)
                    cur = ""
                cur = (cur + "\n\n" + p) if cur else p
            if cur:
                parts.append(cur)
            outs = []
            for i, part in enumerate(parts, 1):
                job.push({"type": "progress", "step": i - 1, "total": len(parts) + 1,
                          "stage": f"Teil {i} von {len(parts)} wird gelesen …"})
                outs.append(await _until_stop(job, complete_text(
                    base, [{"role": "system", "content": SUM_PART}, {"role": "user", "content": part}], st,
                    max_tokens=600, temperature=0.2, timeout=900)))
            notes = "\n".join(outs)
            rnd = 0
            while len(notes) > budget and rnd < 4:  # Notizen selbst zu lang: nochmals zusammenfassen
                rnd += 1
                groups, cur = [], ""
                for line in notes.splitlines():
                    if cur and len(cur) + len(line) > budget:
                        groups.append(cur)
                        cur = ""
                    cur += line + "\n"
                if cur:
                    groups.append(cur)
                outs = []
                for i, g in enumerate(groups, 1):
                    job.push({"type": "progress", "step": len(parts), "total": len(parts) + 1,
                              "stage": f"Notizen zusammenführen ({i} von {len(groups)}) …"})
                    outs.append(await _until_stop(job, complete_text(
                        base, [{"role": "system", "content": SUM_MERGE}, {"role": "user", "content": g}], st,
                        max_tokens=700, temperature=0.2, timeout=900)))
                notes = "\n".join(outs)
            notes = notes[:budget]
        job.push({"type": "progress", "step": 1, "total": 1, "stage": "Zusammenfassung wird geschrieben …"})
    except asyncio.CancelledError:
        job.push({"type": "done", "stopped": True, "stats": {"tokens": 0, "ttft": None, "tps": None,
                                                             "total": time.perf_counter() - t0}})
        job.finish()
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("Zusammenfassung")
        msg = str(exc)
        if isinstance(exc, httpx.HTTPError):
            msg = "Das Modell hat nicht geantwortet (zu langer Text oder Modell entladen?)."
        job.push({"type": "error", "message": f"Zusammenfassung fehlgeschlagen: {msg}"})
        job.finish()
        return
    body: dict[str, Any] = {"messages": [
        {"role": "system", "content": SUM_FINAL.get(detail, SUM_FINAL["normal"])},
        {"role": "user", "content": f"Dokument: {name}\n\n{notes}"}],
        "stream": True, "stream_options": {"include_usage": True}, "temperature": 0.3,
        "max_tokens": {"kurz": 500, "normal": 1500, "lang": 3500}.get(detail, 1500)}
    body.update(thinking_params("off", st))
    await _produce(job, base, body, st.get("format") or "")


@app.post("/api/knowledge/summarize")
async def knowledge_summarize(payload: dict[str, Any] = Body(...)) -> Any:
    cid, did = str(payload.get("cid") or ""), str(payload.get("did") or "")
    d = next((x for x in _kn_check(knowledge.docs, cid) if x["id"] == did), None)
    if not d:
        raise HTTPException(404, "Datei nicht gefunden.")
    chunks = knowledge.chunks_of(cid, did)
    if not chunks:
        raise HTTPException(409, "Die Datei ist noch nicht eingelesen oder enthält keinen Text.")
    eng = manager.get(str(payload.get("model_id") or "") or None, chat_only=True)
    base = eng.base_url() if eng else None
    if not eng or not base or eng.state.get("kind") == "image":
        raise HTTPException(409, "Zum Zusammenfassen bitte zuerst ein Chatmodell laden.")
    eng.last_used = time.time()
    jid = str(payload.get("job_id") or "")
    if not JOB_ID_RE.match(jid):
        jid = uuid.uuid4().hex[:16]
    if jid in CHAT_JOBS:
        return _stream(CHAT_JOBS[jid], 0)
    _prune_chat_jobs()
    ms = eng.state
    job = ChatJob(jid, str(payload.get("chat_id") or ""),
                  {"id": ms.get("model_id"), "device": ms.get("device"), "ssd": bool(ms.get("ssd")),
                   "name": ms.get("model_name"), "base": base, "format": ms.get("format")})
    CHAT_JOBS[jid] = job
    job.push({"type": "sources", "sources": [{"n": 1, "file": d["name"], "cid": cid, "did": did, "page": None,
                                              "collection": knowledge.name_of(cid)}]})
    detail = str(payload.get("detail") or "normal")
    job.task = asyncio.create_task(_produce_summary(job, base, ms, d["name"], chunks, detail))
    return _stream(job, 0)


# ---- Chats (auf dem Server gespeichert, für alle Geräte gleich) ----
@app.get("/api/store/{name}")
def store_get(name: str) -> dict[str, Any]:
    try:
        return store.get(name)
    except KeyError as exc:
        raise HTTPException(404, "Unbekannt.") from exc


@app.put("/api/store/{name}")
def store_put(name: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return store.put(name, payload)
    except KeyError as exc:
        raise HTTPException(404, "Unbekannt.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/memory/add")
def memory_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    texts = payload.get("texts") or ([payload["text"]] if payload.get("text") else [])
    added = store.memory_add([str(t) for t in texts], source=str(payload.get("source") or "manual"),
                             profile=str(payload.get("profile") or ""))
    return {"added": added, "memory": store.get("memory")}


@app.post("/api/export/docx")
def export_docx(payload: dict[str, Any] = Body(...)) -> Response:
    title = str(payload.get("title") or "LocalAI")[:200]
    sections = [s for s in (payload.get("sections") or []) if isinstance(s, dict)]
    data = export.docx(title, sections)
    fname = export.safe_filename(title, "docx")
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"})


@app.get("/api/chats")
async def chats_list(since: int = 0, epoch: str = "") -> dict[str, Any]:
    return await asyncio.to_thread(chats.changes, since, epoch)


@app.put("/api/chats/{cid}")
async def chats_put(cid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return {"rev": await asyncio.to_thread(chats.put, cid, payload)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/chats/{cid}")
async def chats_delete(cid: str) -> dict[str, Any]:
    try:
        return {"rev": await asyncio.to_thread(chats.delete, cid)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/chats/import")
async def chats_import(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    items = payload.get("chats")
    if not isinstance(items, list):
        raise HTTPException(400, "chats fehlt")
    return {"added": await asyncio.to_thread(chats.import_chats, items)}


@app.get("/api/chat/jobs")
def chat_jobs() -> dict[str, Any]:
    return {"jobs": [{"id": j.id, "chat_id": j.chat_id, "done": j.done, "events": len(j.events)}
                     for j in CHAT_JOBS.values()]}


@app.get("/api/chat/jobs/{jid}/stream")
async def chat_job_stream(jid: str, start: int = Query(0, alias="from")) -> Any:
    job = CHAT_JOBS.get(jid)
    if not job:
        raise HTTPException(404, "Diese Antwort ist nicht mehr vorhanden (Server wurde neu gestartet).")
    return _stream(job, start)


THINK_BUDGET = {"low": 512, "medium": 2048, "high": 8192, "max": -1}
THINK_MSG = "Genug überlegt - jetzt die Antwort."


def thinking_params(level: str, st: dict[str, Any]) -> dict[str, Any]:
    """Denk-Stufe (Aus / Wenig / Mittel / Viel / Maximal) in Engine-Parameter übersetzen.

    * Kennt die Chat-Vorlage Stufen (z. B. gpt-oss: low/medium/high), wird die passende Stufe
      gesetzt ("reasoning_effort").
    * Kennt sie nur an/aus (z. B. Qwen3: enable_thinking), begrenzt ein Denk-Budget in Tokens
      die Länge des Nachdenkens; danach wird das Nachdenken beendet und geantwortet.
    """
    if level not in ("off", "low", "medium", "high", "max"):
        return {}
    caps = st.get("reasoning") or {}
    gguf = st.get("format") == "gguf"
    if level == "off":
        out: dict[str, Any] = {"chat_template_kwargs": {"enable_thinking": False}}
        if gguf:
            out["reasoning_effort"] = "none"
            out["thinking_budget_tokens"] = 0
        return out
    out = {"chat_template_kwargs": {"enable_thinking": True}}
    levels = caps.get("levels") or []
    if levels:
        if level == "max":
            pick = levels[-1]
        elif level == "low":
            pick = levels[0]
        elif level in levels:
            pick = level
        else:
            pick = levels[len(levels) // 2] if level == "medium" else levels[-1]
        if gguf:
            out["reasoning_effort"] = pick
        else:
            out["chat_template_kwargs"]["reasoning_effort"] = pick
    else:
        out["thinking_budget_tokens"] = THINK_BUDGET[level]
        out["reasoning_budget_message"] = THINK_MSG
    return out


def _friendly_chat_error(msg: str) -> str:
    m = msg.lower()
    if "exceed" in m and "context" in m or "context size" in m or "context length" in m:
        return ("Der Chat ist länger als die Kontextgrösse des Modells. Neuen Chat beginnen oder das Modell "
                "mit grösserem Kontext laden. (" + msg[:200] + ")")
    if "image" in m and ("not supported" in m or "mmproj" in m or "multimodal" in m):
        return "Dieses Modell kann keine Bilder verarbeiten (mmproj-Datei fehlt oder wurde nicht geladen)."
    return msg[:600] or "Unbekannter Fehler der Engine."


@app.post("/api/chat/stop")
async def chat_stop(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Eine Antwort stoppen ({"job_id": ...}) - ohne ID alle laufenden."""
    jid = str(payload.get("job_id") or "")
    jobs = [CHAT_JOBS[jid]] if jid in CHAT_JOBS else [] if jid else [j for j in CHAT_JOBS.values() if not j.done]
    if not jid:
        for ev in list(ACTIVE_CHATS):
            ev.set()
    for job in jobs:
        job.stop_ev.set()
        if not job.events and not job.done and job.task:
            # Noch kein Text: Anfrage wartet evtl. noch auf die Engine -> nur diese Anfrage abbrechen
            # (ein /v1/cancel würde sonst die Antwort eines ANDEREN Chats am selben Modell stoppen)
            job.user_cancel = True
            job.task.cancel()
            continue
        if job.model.get("format") == "openvino" and job.model.get("base") and not job.done:
            try:
                async with httpx.AsyncClient(timeout=3, trust_env=False) as c:
                    await c.post(job.model["base"] + "/v1/cancel")
            except httpx.HTTPError:
                pass
    return {"ok": True}


# --------------------------------------------------------------------------- Spracheingabe
@app.get("/api/voice")
def voice_info() -> dict[str, Any]:
    have = {m["repo"] for m in voice.scan()}
    dl = {j.get("repo"): j.get("state") for j in hf.downloads.list() if j.get("kind") == "openvino"} \
        if hasattr(hf.downloads, "list") else {}
    rec = [dict(r, downloaded=r["repo"] in have, download_state=dl.get(r["repo"])) for r in voice.RECOMMENDED]
    return {"settings": voice.settings(), "status": voice.manager.status(), "models": voice.scan(),
            "recommended": rec, "hotkeys": voice.HOTKEY_LABELS, "languages": voice.LANGUAGES,
            "translate_languages": TRANSLATION_LANGUAGES,
            "availability": devices.device_availability().get("openvino") or {},
            "default_device": voice.default_device(), "os": "windows" if IS_WINDOWS else "linux"}


@app.post("/api/voice/settings")
def voice_settings(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    upd: dict[str, Any] = {}
    s = voice.DEFAULTS
    for k in s:
        if k not in payload:
            continue
        v = payload[k]
        if isinstance(s[k], bool):
            upd[k] = bool(v)
        else:
            upd[k] = str(v or "")[:800]
    if "voice_hotkey" in upd and upd["voice_hotkey"] not in voice.HOTKEY_LABELS:
        raise HTTPException(400, "Unbekanntes Tastenkürzel.")
    if "voice_mode" in upd and upd["voice_mode"] not in ("hold", "toggle"):
        raise HTTPException(400, "Unbekannter Modus.")
    if "voice_language" in upd and upd["voice_language"] not in voice.LANGUAGES:
        raise HTTPException(400, "Unbekannte Sprache.")
    if "voice_translate_to" in upd and upd["voice_translate_to"] not in TRANSLATION_LANGUAGES:
        raise HTTPException(400, "Unbekannte Zielsprache.")
    if upd.get("voice_model") and not voice.get_model(upd["voice_model"]):
        raise HTTPException(404, "Sprachmodell nicht gefunden.")
    config.save(upd)
    restart = any(k != "voice_autostart" for k in upd)
    if restart:
        try:
            voice.manager.restart_if_running()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, str(exc)) from exc
    return voice_info()


@app.post("/api/voice/start")
def voice_start() -> dict[str, Any]:
    try:
        voice.manager.start()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc
    return voice_info()


@app.post("/api/voice/stop")
def voice_stop() -> dict[str, Any]:
    voice.manager.stop()
    return voice_info()


@app.post("/api/voice/transcribe")
async def voice_transcribe(request: Request, language: str = "") -> dict[str, Any]:
    """Audio aus dem Browser (Mikrofon-Knopf im Chat): float32, mono, 16 kHz."""
    raw = await request.body()
    if not raw:
        raise HTTPException(400, "Keine Audiodaten.")
    try:
        return await asyncio.get_running_loop().run_in_executor(None, voice.manager.transcribe, raw, language or None)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc


TRANSLATION_LANGUAGES = {k: v for k, v in voice.LANGUAGES.items() if k != "auto"}


@app.post("/api/voice/translate")
async def voice_translate(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    text = str(payload.get("text") or "").strip()
    target = str(payload.get("target") or "")
    if not text:
        raise HTTPException(400, "Kein Diktattext zum Übersetzen.")
    if len(text) > 20000:
        raise HTTPException(413, "Der Diktattext ist zu lang zum Übersetzen.")
    if target not in TRANSLATION_LANGUAGES:
        raise HTTPException(400, "Unbekannte Zielsprache.")
    eng = manager.get(chat_only=True)
    base = eng.base_url() if eng else None
    if not base:
        raise HTTPException(503, "Zum Übersetzen zuerst ein Chatmodell laden.")
    target_name = TRANSLATION_LANGUAGES[target]
    body = {"messages": [
        {"role": "system", "content": f"Übersetze den vom Nutzer bereitgestellten Text ins {target_name}. "
         "Gib nur die Übersetzung aus, ohne Anführungszeichen oder Erklärung. Behalte Bedeutung, Namen und Zahlen bei."},
        {"role": "user", "content": text},
    ], "temperature": 0.1, "max_tokens": min(4096, max(128, len(text) * 2)), "stream": False}
    body.update(thinking_params("off", eng.state))
    try:
        async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
            response = await client.post(base + "/v1/chat/completions", json=body)
        response.raise_for_status()
        translated = ((response.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        translated = re.sub(r"(?s)^\s*<think>.*?</think>\s*", "", translated)
        translated = re.sub(r"</?diktat>", "", translated).strip().strip('"„“')
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.warning("Diktat-Übersetzung fehlgeschlagen: %s", exc)
        raise HTTPException(502, "Die Übersetzung ist fehlgeschlagen.") from exc
    if not translated:
        raise HTTPException(502, "Das Chatmodell hat keine Übersetzung geliefert.")
    return {"text": translated, "translated": True, "target": target}


def _srt_time(seconds: float) -> str:
    millis = max(0, round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    whole, millis = divmod(millis, 1000)
    return f"{hours:02}:{minutes:02}:{whole:02},{millis:03}"


def _transcript_srt(chunks: list[dict[str, Any]], duration: float | None = None) -> str:
    lines = []
    cue = 0
    for chunk in chunks:
        text = re.sub(r"\s+", " ", str(chunk.get("text") or "")).strip()
        try:
            start, end = float(chunk.get("start") or 0), float(chunk.get("end") or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(502, "Das Sprachmodell hat ungültige Zeitmarken für Untertitel geliefert.") from exc
        if not text:
            continue
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
            raise HTTPException(502, "Das Sprachmodell hat ungültige Zeitmarken für Untertitel geliefert.")
        if duration is not None:
            start, end = min(start, duration), min(end, duration)
        if end <= start:
            continue
        cue += 1
        lines.extend((str(cue), f"{_srt_time(start)} --> {_srt_time(end)}", text, ""))
    if not lines:
        raise HTTPException(502, "Das Sprachmodell hat keine Zeitmarken für Untertitel geliefert.")
    return "\n".join(lines)


@app.post("/api/voice/transcribe-file")
async def voice_transcribe_file(request: Request, filename: str = "audio", language: str = "") -> dict[str, Any]:
    """Audio oder Video lokal transkribieren; die Tonspur wird über ffmpeg auf Whisper-PCM umgewandelt."""
    import tempfile

    max_bytes = 512 * 1024 * 1024
    size = 0
    temp_path: Path | None = None
    suffix = Path(filename).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".media"
    try:
        with tempfile.NamedTemporaryFile(prefix="localai-transcript-", suffix=suffix, delete=False) as output:
            temp_path = Path(output.name)
            async for chunk in request.stream():
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(413, "Die Audio-/Videodatei darf höchstens 512 MB gross sein.")
                output.write(chunk)
        if not size:
            raise HTTPException(400, "Bitte zuerst eine Audio- oder Videodatei auswählen.")
        max_audio_seconds = 2 * 3600
        samples = await asyncio.to_thread(media.audio_pcm16k, temp_path, max_audio_seconds + 1)
        if samples.size > max_audio_seconds * 16000:
            raise HTTPException(413, "Audio- und Videodateien dürfen höchstens zwei Stunden lang sein.")
        if samples.size < 5600:
            raise HTTPException(400, "Die Datei enthält keine ausreichend lange Tonspur.")
        result = await asyncio.to_thread(voice.manager.transcribe, samples.tobytes(), language or None, True)
        text = str(result.get("text") or "").strip()
        chunks = result.get("chunks") or []
        duration = float(samples.size) / 16000
        srt = _transcript_srt(chunks, duration)
    except HTTPException:
        raise
    except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        log.exception("Audio-/Videotranskription fehlgeschlagen")
        raise HTTPException(400, str(exc)) from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)

    summary, summary_error = "", ""
    eng = manager.get(chat_only=True)
    base = eng.base_url() if eng else None
    truncated = bool(base and text and len(text) > 24000)
    if text and base:
        prompt = ("Erstelle aus dem Transkript eine prägnante Zusammenfassung und ein strukturiertes Protokoll. "
                  "Trenne die Abschnitte mit den Überschriften 'Zusammenfassung' und 'Protokoll'. "
                  "Erfinde keine Fakten; markiere unklare Stellen als unklar.")
        body = {"messages": [{"role": "system", "content": prompt},
                             {"role": "user", "content": text[:24000]}],
                "temperature": 0.2, "max_tokens": 2048, "stream": False}
        body.update(thinking_params("off", eng.state))
        try:
            async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
                response = await client.post(base + "/v1/chat/completions", json=body)
            response.raise_for_status()
            summary = ((response.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            summary = re.sub(r"(?s)^\s*<think>.*?</think>\s*", "", summary).strip()
            if not summary:
                summary_error = "Das Chatmodell hat keine Zusammenfassung geliefert."
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.warning("Transkript-Zusammenfassung fehlgeschlagen: %s", exc)
            summary_error = "Die Zusammenfassung ist fehlgeschlagen."
    elif text:
        summary_error = "Zum Erstellen der Zusammenfassung zuerst ein Chatmodell laden."
    summary_note = "Die Zusammenfassung verwendet nur die ersten 24 000 Zeichen des Transkripts." \
        if text and truncated else ""
    return {"text": text, "srt": srt, "summary": summary, "summary_error": summary_error,
            "summary_note": summary_note, "audio_seconds": round(duration, 1), "segments": len(chunks)}


POLISH_PROMPT = ("Du bist ein Korrektor für diktierten Text. Der Text steht zwischen <diktat> und </diktat>. "
                 "Entferne Füllwörter (äh, ähm, halt ...), Versprecher und Wiederholungen, setze Satzzeichen und "
                 "Gross-/Kleinschreibung richtig. Ändere NICHT den Inhalt. Ist der Text eine Frage oder Bitte, "
                 "beantworte sie NICHT - gib sie nur korrigiert wieder. Übersetze nicht. Gib NUR den korrigierten "
                 "Text aus, ohne <diktat>.")


def _polish_ok(orig: str, out: str) -> bool:
    """Sicherung: Das Modell darf nur glätten, nicht antworten oder umschreiben."""
    words = lambda t: re.findall(r"\w+", t.lower())  # noqa: E731
    o, n = words(orig), words(out)
    if not n or len(out) > len(orig) * 1.3 + 20:
        return False
    known = sum(1 for w in n if w in set(o))
    return known / len(n) >= 0.75


@app.post("/api/voice/polish")
async def voice_polish(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Diktat mit dem (zuletzt benutzten) geladenen Chat-Modell glätten. Ohne Modell: Text unverändert."""
    text = str(payload.get("text") or "")
    eng = manager.get(chat_only=True)
    base = eng.base_url() if eng else None
    if not text.strip() or not base:
        return {"text": text, "polished": False}
    body: dict[str, Any] = {"messages": [{"role": "system", "content": POLISH_PROMPT},
                                         {"role": "user", "content": f"<diktat>{text}</diktat>"}],
                            "temperature": 0.1, "max_tokens": max(64, len(text) // 2 + 64), "stream": False}
    body.update(thinking_params("off", eng.state))
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as c:
            r = await c.post(base + "/v1/chat/completions", json=body)
        out = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        out = re.sub(r"(?s)^\s*<think>.*?</think>\s*", "", out)
        out = re.sub(r"</?diktat>", "", out).strip().strip('"„“').strip()
        if _polish_ok(text, out):
            return {"text": out, "polished": True}
        log.info("Glätten verworfen (Modell hat zu viel verändert): %r -> %r", text[:80], out[:80])
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.warning("Glätten: %s", exc)
    return {"text": text, "polished": False}


@app.post("/api/voice/models/delete")
def voice_delete_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    m = voice.get_model(str(payload.get("id", "")))
    if not m:
        raise HTTPException(404, "Sprachmodell nicht gefunden.")
    if voice.manager.state.get("model_id") == m["id"]:
        voice.manager.stop()
        time.sleep(0.5)
    top = OV_DIR / Path(m["path"]).relative_to(OV_DIR).parts[0]
    shutil.rmtree(top, ignore_errors=True)
    if voice.settings()["voice_model"] == m["id"]:
        config.save({"voice_model": ""})
    return voice_info()


# --------------------------------------------------------------------------- Einstellungen
# --------------------------------------------------------------------------- Zugriff im Heimnetz
def _is_local_req(request: Request) -> bool:
    return lan.is_local(request.client.host if request.client else "")


@app.get("/api/lan")
def lan_status(request: Request) -> dict[str, Any]:
    return lan.status(_is_local_req(request))


@app.post("/api/lan/settings")
def lan_settings(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if "enabled" in payload:
        config.save({"lan_enabled": bool(payload["enabled"])})
    return lan.status(_is_local_req(request))


@app.post("/api/lan/devices")
def lan_add(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        lan.add_device(str(payload.get("mac") or ""), str(payload.get("name") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return lan.status(_is_local_req(request))


@app.post("/api/lan/devices/remove")
def lan_remove(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    lan.remove_device(str(payload.get("mac") or ""))
    return lan.status(_is_local_req(request))


@app.post("/api/lan/devices/rename")
def lan_rename(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    lan.rename_device(str(payload.get("mac") or ""), str(payload.get("name") or ""))
    return lan.status(_is_local_req(request))


@app.post("/api/lan/restart")
def lan_restart() -> dict[str, Any]:
    """Webserver neu starten, damit die Einstellung (nur dieser Rechner / Heimnetz) wirkt."""
    if STATE["shutting_down"]:
        raise HTTPException(409, "LocalAI wird gerade beendet.")
    STATE["shutting_down"] = True
    selfupdate.EXIT["code"] = selfupdate.RESTART_CODE
    log.info("Neustart für Heimnetz-Einstellung (%s).", "an" if lan.enabled() else "aus")
    _exit_soon(selfupdate.RESTART_CODE)
    return {"ok": True}


@app.get("/api/lan/qr.svg")
def lan_qr(url: str) -> Response:
    if not re.fullmatch(r"http://[0-9.]{7,15}:\d{2,5}", url):
        raise HTTPException(400, "Ungültige Adresse.")
    import io

    import segno

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", scale=6, border=2, dark="#000000", light="#ffffff")
    return Response(buf.getvalue(), media_type="image/svg+xml")


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    cfg = config.load()
    tok = cfg.get("hf_token") or ""
    return {"hf_token_set": bool(tok), "hf_token_preview": (tok[:4] + "..." + tok[-3:]) if len(tok) > 8 else "",
            "ram_reserve_mb": int(cfg.get("ram_reserve_mb", 500)),
            "auto_unload_minutes": int(cfg.get("auto_unload_minutes") or 0),
            "autoload_favorites": bool(cfg.get("autoload_favorites"))}


@app.post("/api/settings")
def set_settings(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    upd: dict[str, Any] = {}
    if "hf_token" in payload:
        upd["hf_token"] = str(payload["hf_token"] or "").strip()
    if "ram_reserve_mb" in payload:
        try:
            upd["ram_reserve_mb"] = max(0, min(int(payload["ram_reserve_mb"]), 16384))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "Ungültige RAM-Reserve.") from exc
    if "auto_unload_minutes" in payload:
        try:
            v = int(payload["auto_unload_minutes"] or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "Ungültige Minutenzahl.") from exc
        upd["auto_unload_minutes"] = 0 if v <= 0 else max(housekeeping.IDLE_MIN_MINUTES,
                                                          min(v, housekeeping.IDLE_MAX_MINUTES))
    if "autoload_favorites" in payload:
        upd["autoload_favorites"] = bool(payload["autoload_favorites"])
    config.save(upd)
    return get_settings()


@app.get("/api/storage")
def storage_info() -> dict[str, Any]:
    """Speicher-Übersicht: Modelle (nach 'am längsten ungenutzt' sortiert), Zwischenspeicher, freier Platz."""
    return housekeeping.storage_report(models.scan())


@app.post("/api/models/benchmark")
def benchmark_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Kurzer Geschwindigkeitstest (ca. 128 Tokens) mit einem geladenen Chat-Modell."""
    eng = manager.get(str(payload.get("id") or "")) or None
    if eng is None or eng.state["state"] != "ready":
        raise HTTPException(409, "Das Modell ist nicht geladen.")
    if eng.state.get("kind") in ("image", "video"):
        raise HTTPException(400, "Der Test gilt nur für Chat-Modelle.")
    if eng.state["model_id"] in _busy_model_ids():
        raise HTTPException(409, "Das Modell beantwortet gerade eine Frage. Bitte warten.")
    base = eng.base_url()
    if not base:
        raise HTTPException(409, "Das Modell ist nicht bereit.")
    eng.last_used = time.time()
    try:
        res = housekeeping.run_benchmark(base, eng.state, thinking_params("off", eng.state))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Test fehlgeschlagen: {exc}") from exc
    eng.last_used = time.time()
    return {"ok": True, **res}


@app.post("/api/cache/clear")
def clear_cache() -> dict[str, Any]:
    if any(e.state["format"] == "openvino" and e.state["state"] in ("loading", "ready") for e in manager.list()):
        raise HTTPException(409, "Bitte zuerst alle OpenVINO-Modelle entladen.")
    size = sum(f.stat().st_size for f in OV_CACHE_DIR.rglob("*") if f.is_file()) if OV_CACHE_DIR.exists() else 0
    shutil.rmtree(OV_CACHE_DIR, ignore_errors=True)
    OV_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "freed": size}


# --------------------------------------------------------------------------- Logs
LOG_SOURCES = {"server": LOGS_DIR / "server.log", "engine": runner.ENGINE_LOG,
               "downloads": hf.DL_LOG, "update": LOGS_DIR / "update.log", "start": LOGS_DIR / "start.log",
               "selfupdate": selfupdate.UPDATE_LOG, "voice": voice.VOICE_LOG}


@app.get("/api/logs")
def get_logs(source: str = "server", lines: int = 200) -> dict[str, Any]:
    path = LOG_SOURCES.get(source)
    if not path:
        raise HTTPException(404, "Unbekannte Log-Quelle")
    n = max(10, min(lines, 2000))
    engs = manager.list() if source == "engine" else []
    if len(engs) > 1:  # mehrere Modelle geladen: jedes hat sein eigenes Log
        out: list[str] = []
        for e in engs:
            out += [f"===== {e.state.get('model_name')} ({e.state.get('device')}) - {e.log_path.name} =====",
                    *runner.tail(e.log_path, max(10, n // len(engs))), ""]
        return {"source": source, "path": str(LOGS_DIR), "lines": out}
    if len(engs) == 1:
        path = engs[0].log_path
    return {"source": source, "path": str(path), "lines": runner.tail(path, n)}


# --------------------------------------------------------------------------- Diagnose
@app.get("/api/selftest")
def run_selftest() -> dict[str, Any]:
    rows = selftest.run()
    return {"results": rows, "ok": all(r["status"] != "fail" for r in rows)}


# --------------------------------------------------------------------------- Engines aktualisieren
UPDATE: dict[str, Any] = {"running": False, "step": "", "progress": None, "message": "", "error": None,
                          "finished_at": None, "proc": None, "results": [], "restarting": False}
UPDATE_LOG = LOGS_DIR / "update.log"


def _ulog(msg: str) -> None:
    log.info("[Update] %s", msg)
    with open(UPDATE_LOG, "a", encoding="utf-8") as fh:
        fh.write(time.strftime("%H:%M:%S ") + msg + "\n")


def _update_worker(parts: list[str]) -> None:
    results: list[str] = []
    errors: list[str] = []
    restart_after = False
    try:
        UPDATE_LOG.write_text("", encoding="utf-8")
        _ulog("Engine-Update gestartet: " + ", ".join(parts))
        if manager.list():
            UPDATE["step"] = "Modelle entladen"
            _ulog("Entlade geladene Modelle ...")
            manager.unload()
            time.sleep(1.0)
        if "llamacpp" in parts:
            UPDATE["step"] = "Neueste llama.cpp-Version ermitteln"
            try:
                rel = engines.latest_release()
                _ulog(f"Neueste llama.cpp-Version: {rel['tag']}")
                for kind in ("cpu", "vulkan"):
                    cur = engines.engine_info(kind)
                    label = engines.ENGINE_KINDS[kind]["label"]
                    if cur and cur.get("tag") == rel["tag"]:
                        results.append(f"{label}: bereits aktuell ({rel['tag']})")
                        _ulog(results[-1])
                        continue
                    UPDATE["step"] = f"{label} herunterladen"

                    def cb(done: int, total: int) -> None:
                        UPDATE["progress"] = (done / total) if total else None
                        UPDATE["message"] = f"{done / 1e6:.0f} / {total / 1e6:.0f} MB" if total else f"{done / 1e6:.0f} MB"

                    try:
                        info = engines.install(kind, rel, cb)
                        results.append(f"{label}: aktualisiert auf {info['tag']}")
                    except engines.EngineError as exc:
                        errors.append(f"{label}: {exc}")
                    _ulog((results + errors)[-1])
                    UPDATE["progress"] = None
                    UPDATE["message"] = ""
            except Exception as exc:  # noqa: BLE001
                errors.append(f"llama.cpp: {exc}")
                _ulog(errors[-1])
        # stable-diffusion.cpp (GGUF-Bild-/Videomodelle): nur aktualisieren, wenn schon installiert
        sd_inst = [k for k in engines.SD_KINDS if engines.engine_info(k)]
        if "llamacpp" in parts and sd_inst:
            UPDATE["step"] = "Neueste stable-diffusion.cpp-Version ermitteln"
            try:
                rel = engines.latest_sd_release()
                _ulog(f"Neueste stable-diffusion.cpp-Version: {rel['tag']}")
                for kind in sd_inst:
                    cur = engines.engine_info(kind)
                    label = engines.ENGINE_KINDS[kind]["label"]
                    if cur and cur.get("tag") == rel["tag"]:
                        results.append(f"{label}: bereits aktuell ({rel['tag']})")
                        _ulog(results[-1])
                        continue
                    UPDATE["step"] = f"{label} herunterladen"

                    def cb2(done: int, total: int) -> None:
                        UPDATE["progress"] = (done / total) if total else None
                        UPDATE["message"] = f"{done / 1e6:.0f} / {total / 1e6:.0f} MB" if total else f"{done / 1e6:.0f} MB"

                    try:
                        info = engines.install(kind, rel, cb2)
                        results.append(f"{label}: aktualisiert auf {info['tag']}")
                    except engines.EngineError as exc:
                        errors.append(f"{label}: {exc}")
                    _ulog((results + errors)[-1])
                    UPDATE["progress"] = None
                    UPDATE["message"] = ""
            except Exception as exc:  # noqa: BLE001
                errors.append(f"stable-diffusion.cpp: {exc}")
                _ulog(errors[-1])
        if "openvino" in parts:
            UPDATE["step"] = "openvino-genai aktualisieren (uv)"
            uv = find_uv()
            if not uv:
                errors.append("openvino-genai: uv nicht gefunden")
            else:
                kw: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {}
                # Nur "uv lock": das ändert uv.lock, aber nicht die laufende Umgebung. Das eigentliche "uv sync"
                # macht start.bat/start.sh beim Neustart, wenn kein Prozess mehr OpenVINO-Dateien sperrt
                # (sonst: "Zugriff verweigert" und eine halb ersetzte, kaputte Installation).
                cmds = [[uv, "lock", "--upgrade-package", "openvino-genai", "--upgrade-package", "openvino",
                         "--upgrade-package", "openvino-tokenizers"]]
                ok = True
                for cmd in cmds:
                    _ulog("$ " + " ".join(Path(cmd[0]).name if i == 0 else c for i, c in enumerate(cmd)))
                    p = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, errors="replace", **kw)
                    UPDATE["proc"] = p
                    assert p.stdout is not None
                    for line in p.stdout:
                        _ulog("  " + line.rstrip())
                    p.wait()
                    UPDATE["proc"] = None
                    if p.returncode != 0:
                        ok = False
                        errors.append(f"openvino-genai: '{cmd[1]}' fehlgeschlagen (Code {p.returncode}), "
                                      "Details im Update-Log")
                        break
                if ok:
                    restart_after = True
                    results.append("openvino-genai: neue Version vorgemerkt, wird beim Neustart installiert")
                    _ulog(results[-1])
        UPDATE["step"] = "Geräte neu erkennen"
        devices.detect(force=True)
    except Exception as exc:  # noqa: BLE001
        log.exception("Update fehlgeschlagen")
        errors.append(str(exc))
    finally:
        UPDATE.update({"running": False, "step": "", "progress": None, "message": "",
                       "error": "\n".join(errors) or None, "results": results, "finished_at": time.time()})
        _ulog("Fertig. " + ("Fehler: " + "; ".join(errors) if errors else "Alles erfolgreich."))
        if restart_after and not errors and not STATE["shutting_down"]:
            _ulog("LocalAI startet neu, um OpenVINO zu installieren ...")
            UPDATE["restarting"] = True
            STATE["shutting_down"] = True
            _exit_soon(selfupdate.RESTART_CODE)


@app.post("/api/engines/update")
def update_engines(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    if UPDATE["running"]:
        raise HTTPException(409, "Ein Update läuft bereits.")
    parts = payload.get("parts") or ["llamacpp", "openvino"]
    UPDATE.update({"running": True, "step": "Start", "progress": None, "message": "", "error": None,
                   "results": [], "finished_at": None})
    threading.Thread(target=_update_worker, args=(parts,), daemon=True, name="engine-update").start()
    return {"ok": True}


# --------------------------------------------------------------------------- LocalAI selbst aktualisieren
@app.get("/api/selfupdate")
def selfupdate_check(force: bool = False) -> dict[str, Any]:
    res = selfupdate.check(force=force)
    res["state"] = selfupdate.STATE
    res["dev"] = (ROOT / ".git").exists()
    res["boot"] = BOOT_ID
    return res


@app.post("/api/selfupdate/apply")
def selfupdate_apply(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    if STATE["shutting_down"]:
        raise HTTPException(409, "LocalAI wird gerade beendet.")

    def restart() -> None:
        STATE["shutting_down"] = True
        log.info("Update installiert - Neustart (Code %s).", selfupdate.RESTART_CODE)
        _exit_soon(selfupdate.RESTART_CODE)

    try:
        return selfupdate.start(restart, force=bool(payload.get("force")))
    except selfupdate.UpdateError as exc:
        raise HTTPException(400, str(exc)) from exc


# --------------------------------------------------------------------------- Alles stoppen
def _exit_soon(code: int = 0) -> None:
    def later() -> None:
        time.sleep(0.8)
        srv = SERVER_HOLDER.get("server")
        if srv is not None:
            srv.should_exit = True
        time.sleep(12)
        log.warning("Webserver beendet sich nicht von selbst - erzwinge Ende.")
        try:
            _stop_everything()
        finally:
            os._exit(code)

    threading.Thread(target=later, daemon=True).start()


@app.post("/api/shutdown")
def shutdown() -> dict[str, Any]:
    if STATE["shutting_down"]:
        return {"ok": True}
    STATE["shutting_down"] = True
    log.info("\"Alles stoppen\" angefordert.")
    _stop_everything()
    _exit_soon()
    return {"ok": True, "message": "Alles gestoppt"}


# --------------------------------------------------------------------------- Statische Dateien
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
