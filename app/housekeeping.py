"""Haushalt: automatisches Entladen bei Leerlauf, Favoriten beim Start laden, Benchmark, Speicher-Übersicht."""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from . import config, stats
from .paths import CACHE_DIR, ROOT

log = logging.getLogger("localai.housekeeping")

IDLE_MIN_MINUTES = 5       # kürzer ist nicht sinnvoll (lange Antworten dürfen nicht unterbrochen werden)
IDLE_MAX_MINUTES = 1440

BENCH_PROMPT = ("Schreibe einen zusammenhängenden Text über die Geschichte der Schweizer Uhrenindustrie. "
                "Antworte ausführlich, ohne Aufzählungen.")
BENCH_TOKENS = 128


# --------------------------------------------------------------------------- Leerlauf-Entladen
def idle_minutes() -> int:
    try:
        v = int(config.load().get("auto_unload_minutes") or 0)
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    return max(IDLE_MIN_MINUTES, min(v, IDLE_MAX_MINUTES))


def idle_candidates(engines: list[Any], busy_ids: set[str], now: float, minutes: int) -> list[str]:
    """Modell-IDs, die länger als `minutes` nicht benutzt wurden und gerade nichts erzeugen."""
    out: list[str] = []
    if minutes <= 0:
        return out
    for e in engines:
        st = e.state
        mid = st.get("model_id")
        if st.get("state") != "ready" or not mid or mid in busy_ids:
            continue
        if now - float(e.last_used or now) >= minutes * 60:
            out.append(mid)
    return out


def start_idle_watch(manager: Any, busy_ids: Callable[[], set[str]]) -> None:
    def run() -> None:
        while True:
            time.sleep(30)
            try:
                minutes = idle_minutes()
                if not minutes:
                    continue
                for mid in idle_candidates(manager.list(), busy_ids(), time.time(), minutes):
                    log.info("Modell %s seit %s Minuten ungenutzt - wird entladen.", mid, minutes)
                    manager.unload(mid)
            except Exception:  # noqa: BLE001
                log.exception("Leerlauf-Prüfung fehlgeschlagen")

    threading.Thread(target=run, daemon=True, name="idle-unload").start()


# --------------------------------------------------------------------------- Favoriten beim Start laden
def remember_load(model_id: str, device: str, ctx: int) -> None:
    """Letzte Lade-Einstellungen merken (für 'Favoriten beim Start laden')."""
    cfg = config.load()
    ll = dict(cfg.get("last_loads") or {})
    ll[model_id] = {"device": device, "ctx": int(ctx)}
    if len(ll) > 200:
        for k in list(ll)[:len(ll) - 200]:
            ll.pop(k, None)
    config.save({"last_loads": ll})


def autoload_plan(cfg: dict[str, Any], known: dict[str, dict[str, Any]]) -> list[tuple[str, str | None, int | None]]:
    """Favoriten, die geladen werden sollen: (Modell-ID, Gerät, Kontext). Nur Chat-/VLM-Modelle, die vollständig sind."""
    if not cfg.get("autoload_favorites"):
        return []
    last = cfg.get("last_loads") or {}
    plan: list[tuple[str, str | None, int | None]] = []
    for mid in cfg.get("favorites") or []:
        m = known.get(mid)
        if not m or not m.get("complete", True) or m.get("kind") in ("image", "video"):
            continue
        ll = last.get(mid) or {}
        plan.append((mid, ll.get("device"), ll.get("ctx")))
    return plan


# --------------------------------------------------------------------------- Benchmark
def run_benchmark(base: str, state: dict[str, Any], extra_body: dict[str, Any]) -> dict[str, Any]:
    """Feste Aufgabe an das geladene Modell schicken und Tokens/s sowie Zeit bis zum ersten Token messen.
    Das Ergebnis fliesst in die normale Statistik ein (Ø Tokens/s pro Gerät)."""
    body: dict[str, Any] = {"messages": [{"role": "user", "content": BENCH_PROMPT}], "stream": True,
                            "stream_options": {"include_usage": True}, "max_tokens": BENCH_TOKENS,
                            "temperature": 0.7}
    body.update(extra_body)
    t0 = time.perf_counter()
    first: float | None = None
    chunks = 0
    usage_tokens: int | None = None
    timings_rate: float | None = None
    with httpx.Client(timeout=httpx.Timeout(600, connect=10), trust_env=False) as c:
        with c.stream("POST", base + "/v1/chat/completions", json=body) as r:
            if r.status_code != 200:
                raise RuntimeError(f"Das Modell antwortete mit Fehler {r.status_code}.")
            for line in r.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if obj.get("usage") and isinstance(obj["usage"].get("completion_tokens"), (int, float)):
                    usage_tokens = int(obj["usage"]["completion_tokens"])
                tm = obj.get("timings") or {}
                if isinstance(tm.get("predicted_per_second"), (int, float)) and tm["predicted_per_second"] > 0:
                    timings_rate = float(tm["predicted_per_second"])
                for ch in obj.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("content") or d.get("reasoning_content"):
                        if first is None:
                            first = time.perf_counter()
                        chunks += 1
    end = time.perf_counter()
    if first is None:
        raise RuntimeError("Das Modell hat nichts geantwortet.")
    tokens = usage_tokens or chunks
    gen = max(end - first, 1e-6)
    tps = timings_rate or ((tokens - 1) / gen if tokens > 1 else None)
    ttft = first - t0
    if tps:
        stats.record(state.get("model_id") or "", state.get("device") or "", bool(state.get("ssd")),
                     tokens, tps, ttft)
    return {"tokens": tokens, "tps": round(tps, 2) if tps else None, "ttft": round(ttft, 2),
            "device": state.get("device")}


# --------------------------------------------------------------------------- Speicher-Übersicht
def _dir_size(p: Path) -> int:
    total = 0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def storage_report(model_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Wie viel Platz belegen Modelle und Zwischenspeicher, was wurde lange nicht benutzt?"""
    now = time.time()
    items = []
    for m in model_list:
        s = stats.summary(m["id"])
        last = s.get("last_used")
        items.append({"id": m["id"], "name": m.get("name") or m["id"], "format": m.get("format"),
                      "size": int(m.get("size") or 0), "last_used": last,
                      "days_unused": int((now - last) // 86400) if last else None})
    items.sort(key=lambda x: (x["days_unused"] is None, x["days_unused"] or 0, x["size"]), reverse=True)
    try:
        du = shutil.disk_usage(ROOT)
        disk = {"free": du.free, "total": du.total}
    except OSError:
        disk = {"free": 0, "total": 0}
    return {"models": items, "models_total": sum(i["size"] for i in items),
            "cache": {"openvino": _dir_size(CACHE_DIR / "openvino"), "hf": _dir_size(CACHE_DIR / "hf")},
            "disk": disk}


def clear_hf_cache() -> int:
    p = CACHE_DIR / "hf"
    size = _dir_size(p)
    shutil.rmtree(p, ignore_errors=True)
    p.mkdir(parents=True, exist_ok=True)
    return size
