"""Prozessverwaltung: Unterprozesse starten, Prozessbaeume beenden, pids.json, Windows Job Object.

- Windows: Der Webserver-Prozess tritt beim Start einem Job Object mit
  JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE bei. Alle danach gestarteten Unterprozesse (Engines,
  Downloads) erben die Job-Mitgliedschaft. Stirbt der Webserver (z. B. Konsolenfenster
  geschlossen), schliesst Windows das Job-Handle und beendet alle Prozesse im Job.
- Linux: PR_SET_PDEATHSIG sorgt für das gleiche Verhalten.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psutil

from .paths import IS_WINDOWS, PIDS_FILE

log = logging.getLogger("localai.proc")
_lock = threading.Lock()
_job_handle = None  # Windows job handle (muss bis zum Prozessende offen bleiben)
_self_in_job = False

CREATE_NO_WINDOW = 0x08000000
_SPAWNER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spawner")


# --------------------------------------------------------------------------- Job Object
def setup_job_object() -> bool:
    """Webserver-Prozess einem Kill-on-close Job Object zuordnen (nur Windows)."""
    global _job_handle, _self_in_job
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW")
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
        _job_handle = job
        if k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            _self_in_job = True
            log.info("Windows Job Object aktiv (Unterprozesse enden mit dem Webserver).")
        else:
            log.warning("Webserver konnte dem Job Object nicht beitreten (Fehler %s) - "
                        "Unterprozesse werden einzeln zugeordnet.", ctypes.get_last_error())
        return True
    except Exception as exc:  # pragma: no cover - nur Windows
        log.warning("Job Object nicht verfügbar: %s", exc)
        return False


def _assign_to_job(popen: subprocess.Popen) -> None:
    if not IS_WINDOWS or _job_handle is None or _self_in_job:
        return
    try:  # pragma: no cover - nur Windows
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject(_job_handle, int(popen._handle))  # type: ignore[attr-defined]
    except Exception as exc:
        log.warning("Prozess %s nicht im Job Object: %s", popen.pid, exc)


def _linux_pdeathsig() -> None:  # pragma: no cover - läuft im Kindprozess
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


# --------------------------------------------------------------------------- Start
def spawn(cmd: list[str], *, log_file: Path, cwd: Path | None = None, env: dict[str, str] | None = None,
          kind: str = "engine", append_log: bool = False) -> subprocess.Popen:
    """Unterprozess ohne Fenster starten, Ausgabe in log_file, in pids.json registrieren."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = open(log_file, "ab" if append_log else "wb")
    kwargs: dict[str, Any] = dict(stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  cwd=str(cwd) if cwd else None, env=env)
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["preexec_fn"] = _linux_pdeathsig
    log.info("Starte (%s): %s", kind, " ".join(str(c) for c in cmd))
    try:
        # Linux: PDEATHSIG gilt pro *Thread* -> immer aus demselben langlebigen Thread starten
        p = _SPAWNER.submit(subprocess.Popen, cmd, **kwargs).result() if not IS_WINDOWS \
            else subprocess.Popen(cmd, **kwargs)
    finally:
        fh.close()  # Kindprozess hat eigenes Handle
    _assign_to_job(p)
    register(p.pid, kind)
    return p


# --------------------------------------------------------------------------- Beenden
def kill_tree(pid: int, timeout: float = 5.0) -> None:
    """Prozess inkl. aller Kindprozesse beenden (erst freundlich, dann hart)."""
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        unregister(pid)
        return
    try:
        procs = root.children(recursive=True)
    except psutil.Error:
        procs = []
    procs.append(root)
    for p in procs:
        try:
            p.terminate()
        except psutil.Error:
            pass
    gone, alive = psutil.wait_procs(procs, timeout=timeout)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
    if alive:
        psutil.wait_procs(alive, timeout=3)
    unregister(pid)


# --------------------------------------------------------------------------- pids.json
def _read() -> dict[str, Any]:
    try:
        data = json.loads(PIDS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data: dict[str, Any]) -> None:
    try:
        PIDS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PIDS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(PIDS_FILE)
    except OSError as exc:
        log.warning("pids.json nicht schreibbar: %s", exc)


def _ctime(pid: int) -> float:
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return 0.0


def register(pid: int, kind: str) -> None:
    with _lock:
        data = _read()
        data.setdefault("procs", [])
        data["procs"] = [e for e in data["procs"] if e.get("pid") != pid]
        data["procs"].append({"pid": pid, "kind": kind, "create_time": _ctime(pid)})
        _write(data)


def unregister(pid: int) -> None:
    with _lock:
        data = _read()
        procs = data.get("procs", [])
        new = [e for e in procs if e.get("pid") != pid]
        if len(new) != len(procs):
            data["procs"] = new
            _write(data)


def register_server() -> None:
    with _lock:
        data = _read()
        data["server"] = {"pid": os.getpid(), "create_time": _ctime(os.getpid())}
        _write(data)


def _matches(entry: dict[str, Any]) -> bool:
    pid = int(entry.get("pid") or 0)
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        p = psutil.Process(pid)
        return abs(p.create_time() - float(entry.get("create_time") or 0)) < 2.0
    except psutil.Error:
        return False


def cleanup_orphans(include_server: bool = False) -> int:
    """Verwaiste Prozesse aus pids.json beenden. Gibt Anzahl beendeter Prozesse zurück."""
    data = _read()
    killed = 0
    entries = list(data.get("procs", []))
    if include_server and data.get("server"):
        entries.append(data["server"])
    for e in entries:
        if _matches(e):
            log.info("Beende verwaisten Prozess %s (%s)", e.get("pid"), e.get("kind", "server"))
            kill_tree(int(e["pid"]))
            killed += 1
    with _lock:
        data = _read()
        data["procs"] = []
        if include_server:
            data.pop("server", None)
        _write(data)
    return killed


def clear_server_entry() -> None:
    with _lock:
        data = _read()
        if data.get("server", {}).get("pid") == os.getpid():
            data.pop("server", None)
            _write(data)


def wait_or_kill(p: subprocess.Popen, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline and p.poll() is None:
        time.sleep(0.1)
    if p.poll() is None:
        kill_tree(p.pid)
