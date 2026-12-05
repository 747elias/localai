"""Hardware- und Geräteerkennung.

OpenVINO wird bewusst in einem eigenen Prozess abgefragt: So lädt der Webserver selbst nie
OpenVINO-DLLs, und "Engines aktualisieren" kann das Paket ohne gesperrte Dateien ersetzen.
"""
from __future__ import annotations

import json
import logging
import os
import platform
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any

import psutil

from . import engines
from .paths import IS_WINDOWS, ROOT

log = logging.getLogger("localai.devices")

_OV_PROBE = r"""
import json
out = {"ok": False, "devices": [], "version": "", "genai_version": "", "error": ""}
try:
    import openvino as ov
    out["version"] = ov.get_version()
    core = ov.Core()
    for d in core.available_devices:
        try:
            name = str(core.get_property(d, "FULL_DEVICE_NAME"))
        except Exception:
            name = d
        out["devices"].append({"id": d, "name": name})
    out["ok"] = True
    try:
        import openvino_genai
        out["genai_version"] = getattr(openvino_genai, "__version__", "") or openvino_genai.get_version()
    except Exception as e:
        out["genai_error"] = repr(e)
except Exception as e:
    out["error"] = repr(e)
print("@@JSON@@" + json.dumps(out))
"""

_state: dict[str, Any] = {"openvino": None, "vulkan": None, "detected_at": 0.0, "running": False}
_lock = threading.Lock()


def _probe_openvino() -> dict[str, Any]:
    from .paths import python_exe

    kw: dict[str, Any] = {}
    if IS_WINDOWS:
        kw["creationflags"] = 0x08000000
    try:
        r = subprocess.run([python_exe(), "-c", _OV_PROBE], capture_output=True, text=True, timeout=180,
                           cwd=str(ROOT), errors="replace", **kw)
        for line in (r.stdout or "").splitlines():
            if line.startswith("@@JSON@@"):
                return json.loads(line[8:])
        return {"ok": False, "devices": [], "error": (r.stderr or r.stdout or "keine Ausgabe")[-1500:]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "devices": [], "error": str(exc)}


def detect(force: bool = False) -> dict[str, Any]:
    """Geräte erkennen (blockierend). Ergebnis wird gecacht."""
    with _lock:
        _state["running"] = True
    try:
        if force or _state["openvino"] is None:
            _state["openvino"] = _probe_openvino()
        if force or _state["vulkan"] is None:
            _state["vulkan"] = engines.list_vulkan_devices()
        _state["detected_at"] = time.time()
        log.info("Geräte: OpenVINO=%s, Vulkan=%s",
                 [d["id"] for d in (_state["openvino"] or {}).get("devices", [])],
                 [d["id"] for d in (_state["vulkan"] or {}).get("devices", [])])
    finally:
        _state["running"] = False
    return snapshot()


def detect_async(force: bool = False) -> None:
    threading.Thread(target=detect, kwargs={"force": force}, daemon=True, name="device-detect").start()


def snapshot() -> dict[str, Any]:
    return {"openvino": _state["openvino"], "vulkan": _state["vulkan"],
            "detected": _state["openvino"] is not None, "running": _state["running"]}


def ov_device_ids() -> list[str]:
    ov = _state["openvino"] or {}
    return [d["id"] for d in ov.get("devices", [])]


def device_availability() -> dict[str, dict[str, dict[str, Any]]]:
    """Welche Geräte pro Format waehlbar sind, mit Begründung falls nicht."""
    ov = _state["openvino"]
    vk = _state["vulkan"]
    cpu_engine = engines.engine_exe("cpu") is not None
    vk_engine = engines.engine_exe("vulkan") is not None
    ids = ov_device_ids()

    def ovdev(prefix: str, label: str) -> dict[str, Any]:
        if ov is None:
            return {"available": False, "reason": "Geräteerkennung läuft noch ..."}
        if not ov.get("ok"):
            return {"available": False, "reason": "OpenVINO nicht verfügbar: " + str(ov.get("error", ""))[:200]}
        if any(i == prefix or i.startswith(prefix + ".") for i in ids):
            return {"available": True, "reason": ""}
        return {"available": False, "reason": _missing_reason(prefix, label)}

    gguf_gpu: dict[str, Any]
    if not vk_engine:
        gguf_gpu = {"available": False, "reason": "Vulkan-Engine fehlt (Einstellungen > Engines aktualisieren)"}
    elif vk is None:
        gguf_gpu = {"available": False, "reason": "Geräteerkennung läuft noch ..."}
    elif vk.get("ok"):
        gguf_gpu = {"available": True, "reason": ""}
    else:
        gguf_gpu = {"available": False, "reason": vk.get("reason") or "Keine Vulkan-GPU gefunden"}

    # GGUF-Bild-/Videomodelle (stable-diffusion.cpp): die Engine wird beim ersten Laden automatisch geladen
    if gguf_gpu["available"]:
        media_gpu = gguf_gpu
    elif ov is not None and any(i == "GPU" or i.startswith("GPU.") for i in ids):
        media_gpu = {"available": True, "reason": ""}
    elif vk is not None and vk.get("ok"):
        media_gpu = {"available": True, "reason": ""}
    else:
        media_gpu = {"available": False, "reason": "Keine GPU gefunden" if ov is not None else
                     "Geräteerkennung läuft noch ..."}
    return {
        "gguf_media": {"CPU": {"available": True, "reason": ""}, "GPU": media_gpu},
        "gguf": {
            "CPU": {"available": cpu_engine, "reason": "" if cpu_engine else
                    "llama.cpp-CPU-Engine fehlt (Einstellungen > Engines aktualisieren)"},
            "GPU": gguf_gpu,
        },
        "openvino": {
            "CPU": ovdev("CPU", "CPU"),
            "GPU": ovdev("GPU", "Die GPU (Intel Arc)"),
            "NPU": ovdev("NPU", "Die NPU (Intel AI Boost)"),
        },
    }


def ov_device_id(dev: str) -> str:
    """'GPU' -> konkrete OpenVINO-ID (z. B. 'GPU' oder 'GPU.0')."""
    ids = ov_device_ids()
    if dev in ids:
        return dev
    for i in ids:
        if i.startswith(dev + "."):
            return i
    return dev


def _missing_reason(prefix: str, label: str) -> str:
    if IS_WINDOWS:
        return f"{label} wurde von OpenVINO nicht erkannt (Treiber installiert?)"
    if prefix == "GPU":
        if not any(Path("/dev/dri").glob("renderD*")):
            return "Keine Intel-GPU gefunden (/dev/dri fehlt)."
        if not os.access(next(Path("/dev/dri").glob("renderD*")), os.R_OK | os.W_OK):
            return ("Kein Zugriff auf die GPU: Benutzer zur Gruppe 'render' hinzufügen "
                    "('sudo usermod -aG render $USER', danach neu anmelden).")
        return ("Intel-GPU-Rechentreiber fehlt: einmalig 'sudo apt install intel-opencl-icd libze-intel-gpu1' "
                "ausführen (siehe README).")
    if prefix == "NPU":
        accel = sorted(Path("/dev/accel").glob("accel*")) if Path("/dev/accel").exists() else []
        if not accel:
            return ("NPU-Kerneltreiber fehlt (intel_vpu, Linux-Kernel 6.8 oder neuer nötig). "
                    "Siehe README, Abschnitt Linux-Treiber.")
        if not os.access(accel[0], os.R_OK | os.W_OK):
            return ("Kein Zugriff auf die NPU: Benutzer zur Gruppe 'render' hinzufügen "
                    "('sudo usermod -aG render $USER', danach neu anmelden).")
        return ("Intel-NPU-Treiber (linux-npu-driver) fehlt - Installation siehe README, "
                "Abschnitt Linux-Treiber.")
    return f"{label} wurde von OpenVINO nicht erkannt (Treiber installiert?)"


# --------------------------------------------------------------------------- System
def cpu_name() -> str:
    if IS_WINDOWS:
        try:
            import winreg

            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    else:
        try:
            for line in open("/proc/cpuinfo", encoding="utf-8", errors="replace"):
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def ram() -> dict[str, int]:
    vm = psutil.virtual_memory()
    return {"total": vm.total, "available": vm.available, "used": vm.total - vm.available}


def disk() -> dict[str, int]:
    du = shutil.disk_usage(ROOT)
    return {"total": du.total, "free": du.free, "used": du.used}


def system_info() -> dict[str, Any]:
    return {
        "cpu": cpu_name(),
        "cores_physical": psutil.cpu_count(logical=False),
        "cores_logical": psutil.cpu_count(logical=True),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "python": platform.python_version(),
        "ram": ram(),
        "disk": disk(),
        "root": str(ROOT),
        "pid": os.getpid(),
    }
