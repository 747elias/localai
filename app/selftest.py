"""Diagnose (/api/selftest): prüft Umgebung, Engines, Geräte, Netzwerk und Ports."""
from __future__ import annotations

import platform
import socket
import subprocess
import sys
import time
from typing import Any

import httpx

from . import devices, engines, runner
from .paths import DATA_DIR, IS_WINDOWS, START_SCRIPT, WEB_PORT, find_uv


def _row(name: str, status: str, detail: str = "", hint: str = "") -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def run() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []

    v = sys.version_info
    rows.append(_row("Python", "ok" if (v.major, v.minor) == (3, 12) else "warn",
                     f"{platform.python_version()} ({sys.executable})",
                     "" if (v.major, v.minor) == (3, 12) else f"Empfohlen ist Python 3.12 (wird von {START_SCRIPT} eingerichtet)."))

    uv = find_uv()
    if uv:
        try:
            kw: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {}
            out = subprocess.run([uv, "--version"], capture_output=True, text=True, timeout=20, **kw).stdout.strip()
            rows.append(_row("uv (Paketverwaltung)", "ok", f"{out} - {uv}"))
        except Exception as exc:  # noqa: BLE001
            rows.append(_row("uv (Paketverwaltung)", "fail", str(exc)))
    else:
        rows.append(_row("uv (Paketverwaltung)", "warn", "nicht gefunden",
                         f"{START_SCRIPT} lädt uv automatisch nach tools/uv/ herunter."))

    try:
        t = DATA_DIR / ".write_test"
        t.write_text("ok", encoding="utf-8")
        t.unlink()
        rows.append(_row("Schreibrechte im App-Ordner", "ok", str(DATA_DIR.parent)))
    except OSError as exc:
        rows.append(_row("Schreibrechte im App-Ordner", "fail", str(exc),
                         "Ordner liegt evtl. an einem geschützten Ort (z. B. Programme)."))

    for kind in ("cpu", "vulkan"):
        info = engines.engine_info(kind)
        label = engines.ENGINE_KINDS[kind]["label"]
        if info:
            rows.append(_row(label, "ok", f"Version {info.get('tag')} - {info['exe_path']}"))
        else:
            rows.append(_row(label, "fail" if kind == "cpu" else "warn", "nicht installiert",
                             "Einstellungen > \"Engines aktualisieren\" klicken."))

    snap = devices.detect(force=False)
    vk = snap.get("vulkan") or {}
    if vk.get("ok"):
        rows.append(_row("GPU über Vulkan", "ok", ", ".join(d["name"] for d in vk.get("devices", []))))
    else:
        rows.append(_row("GPU über Vulkan", "warn", vk.get("reason", "nicht erkannt"),
                         "Intel-Grafiktreiber aktualisieren - oder OpenVINO-Modelle auf der GPU verwenden."))

    ov = snap.get("openvino") or {}
    if ov.get("ok"):
        rows.append(_row("OpenVINO", "ok", f"OpenVINO {ov.get('version', '')} / GenAI {ov.get('genai_version', '')}"))
        ids = [d["id"] for d in ov.get("devices", [])]
        names = {d["id"]: d["name"] for d in ov.get("devices", [])}
        for dev, label, hint in (("CPU", "OpenVINO-Gerät CPU", ""),
                                 ("GPU", "OpenVINO-Gerät GPU (Arc)", "Intel-Grafiktreiber installieren/aktualisieren."),
                                 ("NPU", "OpenVINO-Gerät NPU (AI Boost)", "Intel-NPU-Treiber installieren/aktualisieren.")):
            hit = [i for i in ids if i == dev or i.startswith(dev + ".")]
            if hit:
                rows.append(_row(label, "ok", names.get(hit[0], hit[0])))
            else:
                rows.append(_row(label, "fail" if dev == "CPU" else "warn", "nicht erkannt", hint))
    else:
        rows.append(_row("OpenVINO", "fail", str(ov.get("error", "nicht verfügbar"))[:300],
                         f"{START_SCRIPT} erneut ausführen (uv sync installiert openvino-genai)."))

    def reach(name: str, url: str, warn_only: bool, hint: str) -> None:
        t0 = time.time()
        try:
            r = httpx.get(url, timeout=8, follow_redirects=True, headers={"User-Agent": "LocalAI"})
            ok = r.status_code < 400
            rows.append(_row(name, "ok" if ok else ("warn" if warn_only else "fail"),
                             f"HTTP {r.status_code} in {int((time.time() - t0) * 1000)} ms", "" if ok else hint))
        except httpx.HTTPError as exc:
            rows.append(_row(name, "warn" if warn_only else "fail", str(exc)[:200], hint))

    reach("Hugging Face erreichbar", "https://huggingface.co/api/models?limit=1", False,
          "Internetverbindung / Firewall / Proxy prüfen.")
    reach("GitHub erreichbar (für Engine-Updates)", "https://github.com/ggml-org/llama.cpp/releases/latest", True,
          "Ohne GitHub können keine llama.cpp-Updates geladen werden.")

    try:
        with socket.create_connection(("127.0.0.1", WEB_PORT), timeout=1):
            rows.append(_row(f"Port {WEB_PORT} (Weboberfläche)", "ok", "von LocalAI belegt"))
    except OSError:
        rows.append(_row(f"Port {WEB_PORT} (Weboberfläche)", "warn", "nicht erreichbar"))
    try:
        p = runner.find_free_port()
        rows.append(_row("Ports für Engines (ab 8781)", "ok", f"nächster freier Port: {p}"))
    except RuntimeError as exc:
        rows.append(_row("Ports für Engines (ab 8781)", "fail", str(exc)))

    d = devices.disk()
    free_gb = d["free"] / 1e9
    rows.append(_row("Freier Speicherplatz", "ok" if free_gb > 30 else ("warn" if free_gb > 10 else "fail"),
                     f"{free_gb:.0f} GB frei von {d['total'] / 1e9:.0f} GB"))
    r = devices.ram()
    rows.append(_row("Arbeitsspeicher", "ok" if r["total"] > 15e9 else "warn",
                     f"{r['available'] / 1e9:.1f} GB frei von {r['total'] / 1e9:.1f} GB"))
    return rows
