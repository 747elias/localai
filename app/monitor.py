"""Live-Auslastung von GPU und NPU (für die Anzeige oben neben dem RAM).

* Windows, GPU/NPU: Leistungsindikatoren "\\GPU Engine(*)\\Utilization Percentage" (wie im Task-Manager).
  Jede Instanz gehört zu einem Adapter (LUID) und einer Engine. Auslastung eines Adapters =
  höchste Engine-Auslastung (Summe aller Prozesse). Adapter mit 3D-Engine = GPU.
  Die NPU (Intel AI Boost) ist ein reiner Rechenadapter ("ComputeOnly"). Sie taucht in den
  Leistungsindikatoren nur auf, solange ein Programm sie benutzt - darum wird ihre LUID beim Start über
  D3DKMTEnumAdapters2 (gdi32) ermittelt: Adapter ohne Instanzen = 0 % statt "nicht messbar".
* Linux, GPU (Intel): Anteil der Zeit, in der die GPU NICHT im Stromsparzustand ist
  (xe: gtidle/idle_residency_ms, i915: rc6_residency_ms).
* Linux, NPU (intel_vpu): npu_busy_time_us.
Was nicht messbar ist, wird als None gemeldet (Anzeige "–").
"""
from __future__ import annotations

import glob
import logging
import os
import re
import threading
import time
from typing import Any

log = logging.getLogger("localai.monitor")

IS_WINDOWS = os.name == "nt"
STATE: dict[str, Any] = {"gpu": None, "npu": None, "gpu_note": "", "npu_note": "", "t": 0.0}
_started = False


# --------------------------------------------------------------------------- Windows: Adapter (D3DKMT)
# Bekannte PCI-IDs der Intel-NPU (Meteor Lake, Arrow Lake, Lunar Lake, Panther Lake)
INTEL_NPU_IDS = {0x7D1D, 0xAD1D, 0x643E, 0xB03E, 0xFD3E}


def _luid_key(high: int, low: int) -> str:
    return f"0x{high & 0xFFFFFFFF:08x}_0x{low & 0xFFFFFFFF:08x}"


def windows_npu_luids() -> set[str]:
    """LUIDs aller NPU-Adapter (ComputeOnly-Adapter oder bekannte Intel-NPU-Geräte-ID)."""
    import ctypes
    from ctypes import wintypes

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class ADAPTERINFO(ctypes.Structure):
        _fields_ = [("hAdapter", ctypes.c_uint), ("AdapterLuid", LUID), ("NumOfSources", ctypes.c_ulong),
                    ("bPrecisePresentRegionsPreferred", wintypes.BOOL)]

    class ENUMADAPTERS2(ctypes.Structure):
        _fields_ = [("NumAdapters", ctypes.c_ulong), ("pAdapters", ctypes.POINTER(ADAPTERINFO))]

    class QUERYADAPTERINFO(ctypes.Structure):
        _fields_ = [("hAdapter", ctypes.c_uint), ("Type", ctypes.c_int), ("pPrivateDriverData", ctypes.c_void_p),
                    ("PrivateDriverDataSize", ctypes.c_uint)]

    class DEVICE_IDS(ctypes.Structure):
        _fields_ = [("VendorID", ctypes.c_uint), ("DeviceID", ctypes.c_uint), ("SubVendorID", ctypes.c_uint),
                    ("SubSystemID", ctypes.c_uint), ("RevisionID", ctypes.c_uint), ("BusType", ctypes.c_uint)]

    class QUERY_DEVICE_IDS(ctypes.Structure):
        _fields_ = [("PhysicalAdapterIndex", ctypes.c_uint), ("DeviceIds", DEVICE_IDS)]

    class CLOSEADAPTER(ctypes.Structure):
        _fields_ = [("hAdapter", ctypes.c_uint)]

    KMTQAITYPE_ADAPTERTYPE = 15
    KMTQAITYPE_PHYSICALADAPTERDEVICEIDS = 31
    COMPUTE_ONLY = 1 << 11  # D3DKMT_ADAPTERTYPE.ComputeOnly (WDDM 2.6+)
    RENDER = 1 << 0

    gdi = ctypes.WinDLL("gdi32")
    enum = ENUMADAPTERS2(0, None)
    if gdi.D3DKMTEnumAdapters2(ctypes.byref(enum)) != 0 or not enum.NumAdapters:
        raise OSError("D3DKMTEnumAdapters2 fehlgeschlagen")
    arr = (ADAPTERINFO * enum.NumAdapters)()
    enum.pAdapters = ctypes.cast(arr, ctypes.POINTER(ADAPTERINFO))
    if gdi.D3DKMTEnumAdapters2(ctypes.byref(enum)) != 0:
        raise OSError("D3DKMTEnumAdapters2 fehlgeschlagen")
    out: set[str] = set()
    for i in range(enum.NumAdapters):
        a = arr[i]
        kind = ctypes.c_uint(0)
        q = QUERYADAPTERINFO(a.hAdapter, KMTQAITYPE_ADAPTERTYPE, ctypes.cast(ctypes.byref(kind), ctypes.c_void_p),
                             ctypes.sizeof(kind))
        compute_only = gdi.D3DKMTQueryAdapterInfo(ctypes.byref(q)) == 0 and \
            bool(kind.value & COMPUTE_ONLY) and not kind.value & RENDER
        ids = QUERY_DEVICE_IDS(0, DEVICE_IDS())
        q2 = QUERYADAPTERINFO(a.hAdapter, KMTQAITYPE_PHYSICALADAPTERDEVICEIDS,
                              ctypes.cast(ctypes.byref(ids), ctypes.c_void_p), ctypes.sizeof(ids))
        known = gdi.D3DKMTQueryAdapterInfo(ctypes.byref(q2)) == 0 and ids.DeviceIds.VendorID == 0x8086 and \
            ids.DeviceIds.DeviceID in INTEL_NPU_IDS
        if compute_only or known:
            out.add(_luid_key(a.AdapterLuid.HighPart, a.AdapterLuid.LowPart))
        gdi.D3DKMTCloseAdapter(ctypes.byref(CLOSEADAPTER(a.hAdapter)))
    return out


# --------------------------------------------------------------------------- Windows (PDH)
class _Pdh:
    PDH_FMT_DOUBLE = 0x00000200
    PDH_FMT_NOCAP100 = 0x00008000
    PDH_MORE_DATA = 0x800007D2
    RE = re.compile(r"luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_(\d+)_eng_(\d+)_engtype_(\w*)", re.I)

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ct, self.wt = ctypes, wintypes

        class VALUE(ctypes.Structure):
            _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]

        class ITEM(ctypes.Structure):
            _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", VALUE)]

        self.ITEM = ITEM
        self.pdh = ctypes.WinDLL("pdh")
        self.pdh.PdhOpenQueryW.restype = ctypes.c_uint32
        self.pdh.PdhAddEnglishCounterW.restype = ctypes.c_uint32
        self.pdh.PdhCollectQueryData.restype = ctypes.c_uint32
        self.pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_uint32
        self.pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        self.pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t,
                                                   ctypes.POINTER(wintypes.HANDLE)]
        self.pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self.pdh.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                          ctypes.POINTER(wintypes.DWORD),
                                                          ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self.q = wintypes.HANDLE()
        if self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.q)) != 0:
            raise OSError("PdhOpenQuery fehlgeschlagen")
        self.gpu = wintypes.HANDLE()
        if self.pdh.PdhAddEnglishCounterW(self.q, "\\GPU Engine(*)\\Utilization Percentage", 0,
                                          ctypes.byref(self.gpu)) != 0:
            raise OSError("Leistungsindikator 'GPU Engine' nicht verfügbar")
        self.pdh.PdhCollectQueryData(self.q)
        try:
            self.npu_luids = windows_npu_luids()
            log.info("NPU-Adapter: %s", ", ".join(sorted(self.npu_luids)) or "keiner gefunden")
        except Exception as exc:  # noqa: BLE001
            log.info("NPU-Adapter nicht ermittelbar (%s) - erkenne sie an den Compute-Engines", exc)
            self.npu_luids = set()
        self.seen_npu: set[str] = set(self.npu_luids)

    def _array(self, counter: Any) -> list[tuple[str, float]]:
        ct, wt = self.ct, self.wt
        size, count = wt.DWORD(0), wt.DWORD(0)
        fmt = self.PDH_FMT_DOUBLE | self.PDH_FMT_NOCAP100
        r = self.pdh.PdhGetFormattedCounterArrayW(counter, fmt, ct.byref(size), ct.byref(count), None)
        if r != self.PDH_MORE_DATA or not size.value:
            return []
        buf = (ct.c_byte * size.value)()
        r = self.pdh.PdhGetFormattedCounterArrayW(counter, fmt, ct.byref(size), ct.byref(count), buf)
        if r != 0:
            return []
        items = ct.cast(buf, ct.POINTER(self.ITEM))
        out = []
        for i in range(count.value):
            it = items[i]
            if it.FmtValue.CStatus in (0, 1):  # PDH_CSTATUS_VALID_DATA / NEW_DATA
                out.append((it.szName or "", float(it.FmtValue.doubleValue)))
        return out

    def sample(self) -> tuple[float | None, float | None]:
        if self.pdh.PdhCollectQueryData(self.q) != 0:
            return None, None
        engines: dict[str, dict[str, float]] = {}
        types: dict[str, set[str]] = {}
        for name, val in self._array(self.gpu):
            m = self.RE.search(name)
            if not m:
                continue
            luid, phys, eng, typ = m.groups()
            luid = luid.lower()
            key = f"{phys}_{eng}"
            engines.setdefault(luid, {})
            engines[luid][key] = engines[luid].get(key, 0.0) + val
            types.setdefault(luid, set()).add(typ.lower())
        gpu = npu = None
        for luid, eng in engines.items():
            util = min(100.0, max(eng.values()) if eng else 0.0)
            t = types.get(luid, set())
            if luid in self.npu_luids or (not self.npu_luids and t and all(x.startswith("compute") or not x for x in t)):
                self.seen_npu.add(luid)
                npu = util if npu is None else max(npu, util)
            elif "3d" in t:
                gpu = util if gpu is None else max(gpu, util)
        if npu is None and self.seen_npu:
            npu = 0.0  # NPU vorhanden, aber gerade von keinem Programm benutzt
        return gpu, npu


# --------------------------------------------------------------------------- Linux (sysfs)
def _read_int(path: str) -> int | None:
    try:
        with open(path) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


class _LinuxGpuNpu:
    def __init__(self) -> None:
        self.idle_files: list[str] = []
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
            if "-" in os.path.basename(card):
                continue
            if open_text(card + "/device/vendor").strip().lower() != "0x8086":
                continue  # nur Intel-GPUs
            files = glob.glob(card + "/device/tile*/gt*/gtidle/idle_residency_ms")       # xe
            files += glob.glob(card + "/gt/gt*/rc6_residency_ms")                       # i915
            if not files and os.path.exists(card + "/power/rc6_residency_ms"):
                files = [card + "/power/rc6_residency_ms"]
            if files:
                self.idle_files = files
                break
        self.npu_files = glob.glob("/sys/class/accel/accel*/device/npu_busy_time_us")
        self.prev: dict[str, tuple[float, int]] = {}

    def _busy(self, path: str, scale: float, idle: bool) -> float | None:
        v = _read_int(path)
        now = time.monotonic()
        if v is None:
            return None
        prev = self.prev.get(path)
        self.prev[path] = (now, v)
        if not prev:
            return None
        dt = (now - prev[0]) * scale
        if dt <= 0:
            return None
        frac = (v - prev[1]) / dt
        frac = 1 - frac if idle else frac
        return max(0.0, min(100.0, frac * 100))

    def sample(self) -> tuple[float | None, float | None]:
        gvals = [x for x in (self._busy(f, 1000.0, True) for f in self.idle_files) if x is not None]
        nvals = [x for x in (self._busy(f, 1e6, False) for f in self.npu_files) if x is not None]
        return (max(gvals) if gvals else None), (max(nvals) if nvals else None)


def open_text(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return ""


# --------------------------------------------------------------------------- Messschleife
def _loop() -> None:
    src: Any = None
    try:
        src = _Pdh() if IS_WINDOWS else _LinuxGpuNpu()
    except Exception as exc:  # noqa: BLE001
        log.info("GPU/NPU-Auslastung nicht messbar: %s", exc)
        STATE["gpu_note"] = STATE["npu_note"] = "Auslastung nicht messbar"
    if not IS_WINDOWS and src is not None:
        if not src.idle_files:
            STATE["gpu_note"] = "Keine Intel-GPU-Messwerte (sysfs) gefunden"
        if not src.npu_files:
            STATE["npu_note"] = "Keine NPU-Messwerte (intel_vpu, npu_busy_time_us) gefunden"
    while src is not None:
        time.sleep(1.0)
        try:
            if src is not None:
                g, n = src.sample()
                STATE["gpu"] = None if g is None else round(g, 1)
                STATE["npu"] = None if n is None else round(n, 1)
                if IS_WINDOWS:
                    STATE["npu_note"] = "" if n is not None else "Keine NPU in den Leistungsindikatoren gefunden"
                    STATE["gpu_note"] = "" if g is not None else "Keine GPU in den Leistungsindikatoren gefunden"
            STATE["t"] = time.time()
        except Exception:  # noqa: BLE001
            log.exception("Auslastung messen")
            time.sleep(5)


def start() -> None:
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="monitor").start()


def snapshot() -> dict[str, Any]:
    return dict(STATE)
