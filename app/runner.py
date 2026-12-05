"""Engine-Manager: genau EIN Modell gleichzeitig (llama-server oder ov_server)."""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import psutil

from . import config, devices, engines, proc, stats
from .paths import IS_WINDOWS, ENGINE_PORT_START, HF_HOME_DIR, LOGS_DIR, OV_CACHE_DIR, ROOT, python_exe

log = logging.getLogger("localai.runner")

ENGINE_LOG = LOGS_DIR / "engine.log"
LOAD_TIMEOUT = 30 * 60  # NPU-Erstkompilierung grosser Modelle kann dauern


def find_free_port(start: int = ENGINE_PORT_START, count: int = 100) -> int:
    for port in range(start, start + count):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if os.name != "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("Kein freier Port für die Engine gefunden (8781-8880 belegt).")


def tail(path: Path, n: int = 200) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256_000))
            data = f.read().decode("utf-8", "replace")
        return data.splitlines()[-n:]
    except OSError:
        return []


_ERR_RE = re.compile(r"error|failed|exception|traceback|unknown|unsupported|out of memory|cannot|can't|"
                     r"invalid|not found|abort|fehler", re.I)


def explain_failure(lines: list[str], exit_code: int | None) -> str:
    text = "\n".join(lines).lower()
    if "unknown model architecture" in text or "unknown architecture" in text:
        return ("Diese llama.cpp-Version kennt die Modellarchitektur noch nicht. Bitte unter "
                "Einstellungen \"Engines aktualisieren\" klicken und erneut laden.")
    if "out of memory" in text or "outofdevicememory" in text or "failed to allocate" in text or \
            "unable to allocate" in text or "bad_alloc" in text:
        return ("Nicht genug Speicher. Kleineres Modell, kleinere Kontextgrösse oder (GPU) weniger "
                "GPU-Layers wählen. Für Modelle, die grösser als der RAM sind: \"SSD-Modus\" einschalten.")
    if "max_prompt_len" in text or "prompt is too long" in text:
        return "Der Prompt ist für die NPU-Konfiguration zu lang. Kontextgrösse erhöhen oder Chat kürzen."
    if "intel_npu" in text or ("npu" in text and "exception" in text):
        return ("Die NPU konnte das Modell nicht laden. NPU-Modelle brauchen symmetrische INT4-Quantisierung "
                "(\"int4-cw\") und einen aktuellen NPU-Treiber. Alternativ GPU oder CPU wählen.")
    if re.search(r"vk_error|errordevicelost|vk::\w*error|ggml_vulkan[^\n]*(error|fail)", text):
        return ("Fehler im Vulkan-GPU-Treiber. Tipp: Grafiktreiber aktualisieren oder ein OpenVINO-Modell "
                "auf der GPU verwenden.")
    if "failed to load model" in text or "error loading model" in text:
        return "Die Modelldatei konnte nicht geladen werden (beschädigt, unvollständig oder nicht unterstützt)."
    if exit_code is not None and exit_code in (-9, 137):
        return ("Das Betriebssystem hat die Engine beendet - der Arbeitsspeicher war voll. Kleinere Kontextgrösse "
                "wählen, andere Programme schliessen oder (bei grossen Modellen) den SSD-Modus einschalten.")
    if exit_code is not None:
        code = exit_code & 0xFFFFFFFF
        if code in (0xC0000017, 0xC000012D):
            return ("Windows meldet: zu wenig Arbeitsspeicher. Kleinere Kontextgrösse wählen, andere Programme "
                    "schliessen oder (bei grossen Modellen) den SSD-Modus einschalten.")
        if code == 0xC0000135:
            return ("Eine benötigte DLL fehlt (z. B. Visual-C++-Laufzeit oder Vulkan-Treiber). Bitte "
                    "\"Engines aktualisieren\" ausführen bzw. Grafiktreiber aktualisieren.")
        if code == 0xC000001D:
            return "Die Engine nutzt CPU-Befehle, die dieser Prozessor nicht unterstützt."
        if code == 0xC0000005:
            return "Die Engine ist abgestürzt (Speicherzugriffsfehler)."
    return "Das Modell konnte nicht geladen werden."


def error_excerpt(lines: list[str], max_lines: int = 14) -> str:
    hits = [l for l in lines if _ERR_RE.search(l)]
    sel = hits[-max_lines:] if hits else []
    last = [l for l in lines[-6:] if l not in sel]
    return "\n".join(sel + (["..."] if sel and last else []) + last).strip()


def _private_mem(p: psutil.Process) -> int:
    """Eigener (privater) Speicher eines Prozesses - ohne eingeblendete Modelldateien.

    Im SSD-Modus (mmap) zählen die eingeblendeten Dateiseiten zur RSS, gehören aber zum
    Datei-Cache des Systems und sind in "verfügbar" schon enthalten - sonst doppelt gezählt."""
    mi = p.memory_info()
    if IS_WINDOWS:
        return int(getattr(mi, "private", 0) or mi.rss)
    shared = getattr(mi, "shared", None)
    return int(mi.rss - shared) if shared is not None else int(mi.rss)


class EngineManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._gen = 0
        self.state: dict[str, Any] = self._idle()

    @staticmethod
    def _idle() -> dict[str, Any]:
        return {"state": "idle", "model_id": None, "model_name": None, "format": None, "device": None,
                "ctx": None, "ngl": None, "port": None, "pid": None, "error": None, "error_detail": None,
                "started_at": None, "ready_at": None, "vision": False, "engine": None, "ssd": None,
                "progress": None, "stage": "", "eta": None, "eta_note": "", "reasoning": None,
                "size": 0, "stopped_by_watchdog": False}

    # ------------------------------------------------------------------ public
    def status(self) -> dict[str, Any]:
        st = dict(self.state)
        rss = 0
        if self._proc and self._proc.poll() is None:
            try:
                p = psutil.Process(self._proc.pid)
                for c in [p] + p.children(recursive=True):
                    try:
                        rss += _private_mem(c)
                    except psutil.Error:
                        pass
            except psutil.Error:
                pass
        st["rss"] = rss
        if st["state"] == "loading":
            st.update(self._eta())
        for k in ("_w_first", "_w_done", "_p"):
            st.pop(k, None)
        return st

    # ------------------------------------------------------------------ Restzeit beim Laden
    def _load_key(self) -> str:
        s = self.state
        return stats.device_key(s.get("device") or "", bool(s.get("ssd")))

    def _guess_total(self) -> float:
        """Ladezeit ohne frühere Messung grob schätzen (Sekunden)."""
        s, gb = self.state, (self.state.get("size") or 0) / (1024 ** 3)
        dev = (s.get("device") or "CPU").upper()
        if s.get("format") == "gguf":
            return 3 + gb / (0.8 if dev == "GPU" else 1.2)
        if dev.startswith("NPU"):
            return 15 + gb * 25      # erstes Kompilieren für die NPU dauert lange (danach Cache)
        if dev.startswith("GPU"):
            return 10 + gb * 12
        return 4 + gb * 2.5

    def _eta(self) -> dict[str, Any]:
        s = self.state
        now = time.time()
        el = now - (s.get("started_at") or now)
        hist = stats.load_time(s.get("model_id") or "", self._load_key())
        total = float(hist["total"]) if hist and hist.get("total") else self._guess_total()
        source = "letztes Laden" if hist else "geschätzt"
        p = s.get("_p")
        if p is not None:
            w_hist = hist.get("weights") if hist else None
            tail = max(1.0, total - w_hist) if w_hist else max(2.0, total * 0.12)
            w_share = min(0.97, max(0.3, (w_hist / total) if w_hist and total else 0.85))
            if p < 1:
                w_el = now - (s.get("_w_first") or now)
                if p >= 0.03 and w_el >= 0.5:
                    rem_w = w_el * (1 - p) / p
                    source = "Ladefortschritt"
                else:
                    rem_w = max(0.0, (w_hist or total * w_share) - el)
                eta = rem_w + tail
                prog = p * w_share
            else:
                t_el = now - (s.get("_w_done") or now)
                eta = tail - t_el
                prog = w_share + (1 - w_share) * min(0.95, t_el / tail if tail else 1)
        else:
            eta = total - el
            prog = min(0.95, el / total) if total else None
        note = ""
        if eta < 0:
            eta, note = None, "dauert länger als erwartet"
        return {"eta": round(eta, 1) if eta is not None else None, "progress": prog, "eta_note": note,
                "eta_source": source, "elapsed": round(el, 1)}

    def base_url(self) -> str | None:
        if self.state["state"] == "ready" and self.state["port"]:
            return f"http://127.0.0.1:{self.state['port']}"
        return None

    def load(self, model: dict[str, Any], device: str, ctx: int, ngl: int | None = None,
             use_mmproj: bool = True, ssd: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._stop_proc()
            self._gen += 1
            gen = self._gen
            self.state = self._idle()
            self.state.update({"state": "loading", "model_id": model["id"], "model_name": model["name"],
                               "format": model["format"], "device": device, "ctx": ctx,
                               "ngl": ngl, "started_at": time.time(), "ssd": ssd,
                               "size": int(model.get("size") or 0), "stage": "Engine starten"})
        threading.Thread(target=self._load_worker, args=(gen, model, device, ctx, ngl, use_mmproj, ssd),
                         daemon=True, name="engine-load").start()

    def unload(self) -> None:
        with self._lock:
            self._gen += 1
            self._stop_proc()
            self.state = self._idle()

    def shutdown(self) -> None:
        self.unload()

    def engine_pid(self) -> int | None:
        return self._proc.pid if self._proc and self._proc.poll() is None else None

    # ------------------------------------------------------------------ intern
    def _stop_proc(self) -> None:
        p = self._proc
        self._proc = None
        if p is not None:
            log.info("Beende Engine (PID %s)", p.pid)
            proc.kill_tree(p.pid)

    def _fail(self, gen: int, msg: str, detail: str) -> None:
        with self._lock:
            if gen != self._gen:
                return
            log.error("Laden fehlgeschlagen: %s\n%s", msg, detail)
            self._stop_proc()
            self.state["state"] = "error"
            self.state["error"] = msg
            self.state["error_detail"] = detail
            self.state["pid"] = None

    def _build_cmd(self, model: dict[str, Any], device: str, ctx: int, ngl: int | None,
                   use_mmproj: bool, port: int,
                   ssd: dict[str, Any] | None = None) -> tuple[list[str], Path, dict[str, str]]:
        env = dict(os.environ)
        if model["format"] == "gguf":
            kind = "vulkan" if device == "GPU" else "cpu"
            exe = engines.engine_exe(kind)
            if not exe:
                raise RuntimeError(f"{engines.ENGINE_KINDS[kind]['label']} ist nicht installiert. "
                                   "Bitte unter Einstellungen \"Engines aktualisieren\".")
            layers = 0 if device == "CPU" else (999 if ngl is None or ngl < 0 else int(ngl))
            cmd = [str(exe), "-m", model["path"], "--host", "127.0.0.1", "--port", str(port),
                   "-c", str(ctx), "-ngl", str(layers), "--jinja"]
            if use_mmproj and model.get("mmproj"):
                cmd += ["--mmproj", model["mmproj"]]
            if ssd:
                cmd += ssd_flags(exe, ssd, device, model, ngl)
                if device == "GPU" and model.get("experts") and ssd.get("cpu_moe") \
                        and "--cpu-moe" in engines.help_text(exe):
                    cmd[cmd.index("-ngl") + 1] = "999"  # alles ausser den Experten auf die GPU
            return cmd, exe.parent, engines.lib_env(exe.parent, env)
        # OpenVINO
        ov_dev = devices.ov_device_id(device)
        cache = OV_CACHE_DIR / device.split(".")[0]
        cmd = [python_exe(), "-m", "app.ov_server", "--model", model["path"], "--device", ov_dev,
               "--port", str(port), "--ctx", str(ctx), "--cache-dir", str(cache), "--name", model["name"]]
        env["HF_HOME"] = str(HF_HOME_DIR)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return cmd, ROOT, env

    def _load_worker(self, gen: int, model: dict[str, Any], device: str, ctx: int, ngl: int | None,
                     use_mmproj: bool, ssd: dict[str, Any] | None = None) -> None:
        try:
            port = find_free_port()
            cmd, cwd, env = self._build_cmd(model, device, ctx, ngl, use_mmproj, port, ssd)
            log.info("Engine-Befehl: %s", " ".join(cmd))
        except Exception as exc:  # noqa: BLE001
            self._fail(gen, str(exc), "")
            return
        with self._lock:
            if gen != self._gen:
                return
            try:
                p = proc.spawn(cmd, log_file=ENGINE_LOG, cwd=cwd, env=env, kind="engine")
            except OSError as exc:
                self._fail(gen, f"Engine konnte nicht gestartet werden: {exc}", "")
                return
            self._proc = p
            self.state.update({"port": port, "pid": p.pid,
                               "engine": "llama.cpp" if model["format"] == "gguf" else "OpenVINO GenAI",
                               "vision": bool(model["format"] == "gguf" and use_mmproj and model.get("mmproj"))})
        if model["format"] == "gguf":
            threading.Thread(target=self._follow_progress, args=(gen, port), daemon=True,
                             name="load-progress").start()
        else:
            dev = device.upper()
            self.state["stage"] = ("Modell für die NPU kompilieren (beim ersten Mal einige Minuten)" if dev.startswith("NPU")
                                   else "Modell für die GPU kompilieren" if dev.startswith("GPU") else "Modell laden")
        url = f"http://127.0.0.1:{port}/health"
        deadline = time.time() + LOAD_TIMEOUT
        with httpx.Client(timeout=3, trust_env=False) as client:
            while time.time() < deadline:
                if gen != self._gen:
                    return
                code = p.poll()
                if code is not None:
                    time.sleep(0.3)
                    lines = tail(ENGINE_LOG, 200)
                    self._fail(gen, explain_failure(lines, code),
                               error_excerpt(lines) or f"Engine beendet mit Code {code}")
                    return
                try:
                    r = client.get(url)
                    if r.status_code == 200:
                        with self._lock:
                            if gen != self._gen:
                                return
                            self.state["state"] = "ready"
                            self.state["ready_at"] = time.time()
                            self.state["stage"] = ""
                            st0 = self.state["started_at"] or time.time()
                            total = self.state["ready_at"] - st0
                            wd = self.state.get("_w_done")
                            key = self._load_key()
                        log.info("Modell bereit: %s auf %s (Port %s) nach %.1f s", model["name"], device, port, total)
                        try:
                            stats.record_load(model["id"], key, total, (wd - st0) if wd else None)
                        except Exception:  # noqa: BLE001
                            log.exception("Ladezeit speichern")
                        self._read_caps(gen, port)
                        return
                    if r.status_code == 500 and model["format"] == "openvino":
                        try:
                            err = r.json().get("error") or ""
                        except ValueError:
                            err = r.text
                        lines = tail(ENGINE_LOG, 200)
                        self._fail(gen, explain_failure(lines + [err], None), err or error_excerpt(lines))
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(0.5)
        self._fail(gen, "Zeitüberschreitung beim Laden des Modells.", error_excerpt(tail(ENGINE_LOG)))

    def _follow_progress(self, gen: int, port: int) -> None:
        """llama-server meldet den Ladefortschritt über /models/sse (neuere Versionen)."""
        url = f"http://127.0.0.1:{port}/models/sse"
        names = {"text_model": "Modellgewichte laden", "mmproj_model": "Bildverständnis (mmproj) laden",
                 "spec_model": "Zusatzmodell laden"}
        while gen == self._gen and self.state["state"] == "loading":
            try:
                with httpx.Client(timeout=httpx.Timeout(5, read=60), trust_env=False) as c:
                    with c.stream("GET", url) as r:
                        if r.status_code == 404:
                            return  # ältere llama.cpp-Version ohne Fortschrittsmeldung
                        if r.status_code != 200:
                            time.sleep(0.5)
                            continue
                        for line in r.iter_lines():
                            if gen != self._gen or self.state["state"] != "loading":
                                return
                            if not line.startswith("data:"):
                                continue
                            try:
                                d = (json.loads(line[5:]).get("data") or {})
                            except ValueError:
                                continue
                            pr = d.get("progress")
                            if d.get("status") == "loading" and isinstance(pr, dict):
                                stages = pr.get("stages") or ["text_model"]
                                cur = pr.get("current") or "text_model"
                                i = stages.index(cur) if cur in stages else 0
                                val = float(pr.get("value") or 0)
                                frac = min(1.0, (i + val) / max(1, len(stages)))
                                if self.state.get("_w_first") is None and val > 0:
                                    self.state["_w_first"] = time.time()
                                self.state["_p"] = frac
                                if frac >= 1.0:
                                    self.state.setdefault("_w_done", None)
                                    if not self.state.get("_w_done"):
                                        self.state["_w_done"] = time.time()
                                    self.state["stage"] = "Kontext anlegen und aufwärmen"
                                else:
                                    self.state["stage"] = names.get(cur, "Modell laden")
                            elif d.get("status") == "loaded":
                                if not self.state.get("_w_done"):
                                    self.state["_w_done"] = time.time()
                                self.state["_p"] = 1.0
                                return
            except httpx.ConnectError:
                time.sleep(0.3)  # Server lauscht noch nicht
            except (httpx.HTTPError, ValueError):
                time.sleep(0.5)

    def _read_caps(self, gen: int, port: int) -> None:
        """Was kann das Modell beim Denken (Thinking)? Aus der Chat-Vorlage (/props)."""
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/props", timeout=5, trust_env=False)
            d = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            d = {}
        tpl = str(d.get("chat_template") or "")
        caps = d.get("chat_template_caps") or {}
        levels = [x for x in (caps.get("reasoning_effort_levels") or []) if x not in ("none", "off")]
        low = tpl.lower()
        if not levels and "reasoning_effort" in low:
            levels = ["low", "medium", "high"]  # z. B. gpt-oss (OpenVINO liefert keine Vorlagen-Infos)
        thinks = bool(levels) or any(k in low for k in ("<think>", "enable_thinking", "reasoning_content",
                                                        "reasoning_effort", "thinking", "<|channel|>"))
        toggle = bool(levels) or "enable_thinking" in low or "reasoning_effort" in low
        with self._lock:
            if gen == self._gen:
                self.state["reasoning"] = {"thinks": thinks, "levels": levels, "toggle": toggle,
                                           "budget": self.state.get("format") == "gguf" or toggle}

    # ------------------------------------------------------------------ RAM-Wächter
    def start_watchdog(self) -> None:
        threading.Thread(target=self._watchdog, daemon=True, name="ram-watchdog").start()

    def _engine_file_pages(self) -> int:
        """Windows: eingeblendete Modelldatei-Seiten der Engine (vom System jederzeit freigebbar,
        zählen aber nicht als "verfügbar"). Linux zählt sie schon in "available" mit."""
        if not IS_WINDOWS or not self._proc:
            return 0
        total = 0
        try:
            p = psutil.Process(self._proc.pid)
            for c in [p] + p.children(recursive=True):
                try:
                    mi = c.memory_info()
                    total += max(0, int(mi.rss) - int(getattr(mi, "private", mi.rss) or 0))
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
        return total

    def _watchdog(self) -> None:
        """Hält immer die eingestellte RAM-Reserve frei (Standard 500 MB): fällt der freie RAM darunter,
        wird das Laden abgebrochen bzw. das Modell gestoppt - bevor der Rechner hängt."""
        low = 0
        while True:
            time.sleep(0.3)
            try:
                st = self.state.get("state")
                reserve = config.ram_reserve()
                if st not in ("loading", "ready") or self._proc is None or reserve <= 0:
                    low = 0
                    continue
                avail = psutil.virtual_memory().available + self._engine_file_pages()
                low = low + 1 if avail < reserve else 0
                if low < 2:
                    continue
                low = 0
                mb, res_mb = avail // (1024 * 1024), reserve // (1024 * 1024)
                with self._lock:
                    if self.state.get("state") not in ("loading", "ready"):
                        continue
                    was = self.state["state"]
                    self._gen += 1
                    self._stop_proc()
                    if was == "loading":
                        msg = (f"Laden abgebrochen: Es wären weniger als {res_mb} MB RAM frei geblieben "
                               f"(nur noch {mb} MB). Kleinere Kontextgrösse, kleineres Modell oder den "
                               "SSD-Modus wählen, bzw. andere Programme schliessen.")
                    else:
                        msg = (f"Modell gestoppt: Nur noch {mb} MB RAM frei (Mindestreserve {res_mb} MB). "
                               "Andere Programme schliessen oder ein kleineres Modell / kleineren Kontext wählen.")
                    log.warning("RAM-Wächter: %s", msg)
                    self.state["state"] = "error"
                    self.state["error"] = msg
                    self.state["error_detail"] = ""
                    self.state["pid"] = None
                    self.state["stopped_by_watchdog"] = True
            except Exception:  # noqa: BLE001
                log.exception("RAM-Wächter")
                time.sleep(2)

    def check_alive(self) -> None:
        """Abgestuerzte Engine erkennen (wird vom Status-Endpunkt aufgerufen)."""
        with self._lock:
            p = self._proc
            if self.state["state"] == "ready" and p is not None and p.poll() is not None:
                lines = tail(ENGINE_LOG, 200)
                code = p.returncode
                self._proc = None
                proc.unregister(p.pid)
                self.state["state"] = "error"
                self.state["error"] = "Die Engine wurde unerwartet beendet. " + explain_failure(lines, code)
                self.state["error_detail"] = error_excerpt(lines)


def ssd_flags(exe: Path, ssd: dict[str, Any], device: str, model: dict[str, Any],
              ngl: int | None) -> list[str]:
    """llama-server-Optionen für den SSD-Modus (Modell grösser als der freie RAM).

    * --load-mode mmap: Modelldatei nur einblenden; das Betriebssystem liest fehlende Teile bei
      Bedarf von der SSD und wirft selten genutzte wieder aus dem RAM (statt alles zu laden).
    * --no-repack: sonst kopiert llama.cpp Gewichte für schnellere CPU-Kerne in eigenen RAM -
      das würde das Einblenden aushebeln und bei zu grossen Modellen den RAM sprengen.
    * KV-Cache 8 Bit (-ctk/-ctv q8_0, braucht Flash-Attention): halbiert den Kontext-Speicher.
    * kleinere Batches: weniger Rechenpuffer im RAM (etwas langsameres Einlesen langer Prompts).
    * --no-warmup: kein Probedurchlauf beim Laden (der würde das ganze Modell einmal einlesen).
    * GPU + MoE: --cpu-moe lässt die Experten (der grösste Teil) auf CPU/SSD, Rest auf der GPU.
    Optionen, die die installierte llama.cpp-Version nicht kennt, werden weggelassen.
    """
    h = engines.help_text(exe)
    out: list[str] = []
    if "--load-mode" in h:
        out += ["--load-mode", "mmap"]
    if "--no-repack" in h:
        out += ["--no-repack"]
    if not ssd.get("warmup") and "--no-warmup" in h:
        out += ["--no-warmup"]
    if ssd.get("kv_quant") and "--cache-type-k" in h:
        out += (["-fa", "on"] if "[on|off|auto]" in h else ["-fa"]) + ["-ctk", "q8_0", "-ctv", "q8_0"]
    if ssd.get("small_batch"):
        out += ["-b", "256", "-ub", "256"]
    if ssd.get("threads"):
        out += ["-t", str(int(ssd["threads"]))]
    if device == "GPU" and model.get("experts") and ssd.get("cpu_moe") and "--cpu-moe" in h:
        out += ["--cpu-moe"]
    return out


manager = EngineManager()
