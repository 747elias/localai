"""Hugging Face: Suche, Dateilisten, Empfehlungen und Download-Warteschlange."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

import httpx

from . import config, models, proc
from .paths import DATA_DIR, GGUF_DIR, HF_HOME_DIR, LOGS_DIR, OV_DIR, ROOT, python_exe

log = logging.getLogger("localai.hf")

HF = "https://huggingface.co"
UA = {"User-Agent": "LocalAI/1.0"}
DL_LOG = LOGS_DIR / "downloads.log"
DL_STATE_FILE = DATA_DIR / "downloads.json"

# Geprüft über die HF-API (Dezember 2026). Nur existierende, oeffentliche Repos.
RECOMMENDED: list[dict[str, Any]] = [
    {"repo": "OpenVINO/Qwen3-8B-int4-cw-ov", "kind": "openvino", "device": "NPU",
     "title": "Qwen3 8B (NPU)", "size_hint": "4,8 GB",
     "why": "Starkes 8B-Modell, INT4 symmetrisch kanalweise - läuft auf der NPU (stromsparend) und GPU."},
    {"repo": "OpenVINO/Phi-3.5-mini-instruct-int4-cw-ov", "kind": "openvino", "device": "NPU",
     "title": "Phi-3.5 mini 3.8B (NPU)", "size_hint": "2,0 GB",
     "why": "Kleines, schnelles Modell für die NPU - ideal zum Ausprobieren der NPU."},
    {"repo": "OpenVINO/Qwen3-4B-int4-ov", "kind": "openvino", "device": "GPU",
     "title": "Qwen3 4B (GPU, OpenVINO)", "size_hint": "2,3 GB",
     "why": "Sehr schnell auf der Arc-140V-GPU über OpenVINO."},
    {"repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF", "kind": "gguf", "device": "GPU", "quant": "Q4_K_M",
     "title": "Qwen3 4B Instruct 2507 (GGUF)", "size_hint": "2,5 GB",
     "why": "Allrounder für CPU oder GPU (Vulkan). Guter erster Test: Q4_K_M."},
    {"repo": "unsloth/gemma-3-4b-it-GGUF", "kind": "gguf", "device": "GPU", "quant": "Q4_K_M",
     "title": "Gemma 3 4B (GGUF, mit Bildverständnis)", "size_hint": "2,5 GB + 0,85 GB mmproj",
     "why": "Versteht auch Bilder, wenn die mmproj-Datei mitgeladen wird."},
    {"repo": "unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF", "kind": "gguf", "device": "CPU", "quant": "Q4_K_M",
     "title": "Qwen3 30B-A3B (MoE, CPU)", "size_hint": "18,6 GB",
     "why": "Mixture-of-Experts: nur ~3B aktive Parameter pro Token - schnell auf der CPU, braucht ~20 GB RAM."},
]


class HFError(Exception):
    def __init__(self, msg: str, status: int = 502):
        super().__init__(msg)
        self.status = status


def _headers() -> dict[str, str]:
    h = dict(UA)
    tok = config.hf_token()
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def _get(url: str, params: Any = None, timeout: float = 20) -> httpx.Response:
    try:
        r = httpx.get(url, params=params, headers=_headers(), timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise HFError("Hugging Face ist nicht erreichbar. Internetverbindung prüfen. (" + str(exc) + ")") from exc
    if r.status_code in (401, 403):
        raise HFError("Zugriff verweigert. Das Modell ist evtl. zugangsbeschränkt: auf huggingface.co Zugang "
                      "anfordern und ein HF-Token in den Einstellungen eintragen.", 403)
    if r.status_code == 404:
        raise HFError("Repository nicht gefunden.", 404)
    if r.status_code == 429:
        raise HFError("Hugging Face meldet zu viele Anfragen. Bitte kurz warten.", 429)
    if r.status_code >= 400:
        raise HFError(f"Hugging Face antwortet mit Fehler {r.status_code}.", 502)
    return r


# --------------------------------------------------------------------------- Suche
def search(q: str, kind: str, sort: str = "downloads", limit: int = 40) -> list[dict[str, Any]]:
    sort = sort if sort in ("downloads", "likes", "lastModified", "trendingScore") else "downloads"
    params: list[tuple[str, Any]] = [("filter", "gguf" if kind == "gguf" else "openvino"), ("sort", sort),
                                     ("direction", "-1"), ("limit", str(limit))]
    if kind != "gguf":
        params.append(("pipeline_tag", "text-generation"))  # nur Textmodelle (LLMPipeline)
    if q.strip():
        params.append(("search", q.strip()))
    for e in ("downloads", "likes", "lastModified", "gated", "pipeline_tag", "tags"):
        params.append(("expand[]", e))
    r = _get(f"{HF}/api/models", params=params)
    out = []
    for m in r.json():
        tags = m.get("tags") or []
        out.append({
            "id": m["id"],
            "downloads": m.get("downloads", 0),
            "likes": m.get("likes", 0),
            "lastModified": m.get("lastModified"),
            "gated": bool(m.get("gated")),
            "pipeline": m.get("pipeline_tag") or "",
            "npu_hint": kind == "openvino" and ("int4-cw" in m["id"].lower()),
            "tags": [t for t in tags if not t.startswith(("base_model:", "license:", "region:", "arxiv:"))][:8],
        })
    return out


def _tree(repo: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    url: str | None = f"{HF}/api/models/{repo}/tree/main"
    params: dict[str, str] | None = {"recursive": "true"}
    while url:
        r = _get(url, params=params)
        files.extend(f for f in r.json() if f.get("type") == "file")
        nxt = r.links.get("next", {}).get("url") if r.links else None
        url, params = (nxt, None) if nxt else (None, None)
    return files


def repo_files(repo: str, kind: str) -> dict[str, Any]:
    if not re.fullmatch(r"[\w.\-]+/[\w.\-]+", repo):
        raise HFError("Ungültiger Repository-Name.", 400)
    info = _get(f"{HF}/api/models/{repo}", params=[("expand[]", "gated"), ("expand[]", "downloads"),
                                                     ("expand[]", "lastModified"), ("expand[]", "likes")]).json()
    files = _tree(repo)
    gated = bool(info.get("gated"))
    res: dict[str, Any] = {"repo": repo, "kind": kind, "gated": gated, "has_token": bool(config.hf_token()),
                           "downloads": info.get("downloads"), "likes": info.get("likes")}
    if kind == "gguf":
        groups: dict[str, dict[str, Any]] = {}
        mmprojs = []
        for f in files:
            path = f["path"]
            if not path.lower().endswith(".gguf"):
                continue
            size = int((f.get("lfs") or {}).get("size") or f.get("size") or 0)
            name = path.rsplit("/", 1)[-1]
            if models.is_mmproj(name):
                mmprojs.append({"file": path, "size": size, "label": name})
                continue
            m = models.PART_RE.match(name)
            key = (path.rsplit("/", 1)[0] + "/" if "/" in path else "") + (m.group("base") if m else name)
            g = groups.setdefault(key, {"name": (m.group("base") if m else name[:-5]), "files": [], "size": 0,
                                        "parts_expected": int(m.group("cnt")) if m else 1})
            g["files"].append(path)
            g["size"] += size
        entries = []
        for key, g in groups.items():
            g["files"].sort()
            g["quant"] = models.quant_from_name(g["files"][0].rsplit("/", 1)[-1])
            g["parts"] = len(g["files"])
            g["complete"] = g["parts"] == g["parts_expected"]
            g["id"] = key
            g["aux"] = models.is_aux(g["files"][0])
            entries.append(g)
        entries.sort(key=lambda e: (e["aux"], e["size"]))
        mmprojs.sort(key=lambda x: (0 if "f16" in x["label"].lower() else 1, x["size"]))
        res["entries"] = entries
        res["mmproj"] = mmprojs
    else:
        total = sum(int((f.get("lfs") or {}).get("size") or f.get("size") or 0) for f in files)
        names = [f["path"] for f in files]
        has_xml = any(n.endswith("openvino_model.xml") for n in names)
        is_vlm = any("openvino_language_model.xml" in n or "vision_embeddings" in n for n in names)
        rating = models.npu_rating("", None, repo)
        res["entries"] = [{"id": "__all__", "name": repo.split("/")[-1], "files": [], "size": total,
                           "quant": _ov_quant_from_name(repo), "parts": len(files), "complete": True,
                           "npu": rating, "npu_text": models.NPU_TEXT[rating],
                           "supported": has_xml and not is_vlm,
                           "unsupported_reason": "" if has_xml and not is_vlm else (
                               "Bild-/Multimodal-Modell (VLM) - wird vom Chat nicht unterstützt" if is_vlm
                               else "Keine openvino_model.xml gefunden - kein OpenVINO-Textmodell")}]
        res["mmproj"] = []
    return res


# --------------------------------------------------------------------------- Link einfuegen
REPO_RE = re.compile(r"^[\w.\-]+/[\w.\-]+$")
# Bekannte, verlaessliche Anbieter umgewandelter Modelle (werden zuerst angezeigt)
TRUSTED = ("unsloth", "bartowski", "ggml-org", "lmstudio-community", "mradermacher", "Qwen", "OpenVINO",
           "google", "microsoft", "meta-llama", "mistralai", "intel", "Intel")


def parse_link(text: str) -> dict[str, Any]:
    """Hugging-Face-Link oder 'owner/repo' zerlegen -> {'repo', 'file'}.

    Unterstuetzt z. B.
      https://huggingface.co/Qwen/Qwen4-35B-A3B
      https://huggingface.co/unsloth/X-GGUF/blob/main/X-Q4_K_M.gguf   (Datei wird vorausgewaehlt)
      https://huggingface.co/unsloth/X-GGUF/tree/main/Q8_0
      hf.co/owner/repo, owner/repo
    """
    t = (text or "").strip().strip("<>\"' ")
    t = re.sub(r"[?#].*$", "", t)
    t = re.sub(r"^(https?://)?(www\.)?(huggingface\.co|hf\.co)/", "", t, flags=re.I)
    t = t.strip("/")
    parts = [p for p in t.split("/") if p]
    if parts and parts[0] in ("datasets", "spaces", "collections", "papers", "docs", "blog"):
        raise HFError("Das ist kein Modell-Link (Datensatz, Space o. Ä.). Bitte den Link zu einem Modell "
                      "einfügen, z. B. https://huggingface.co/Qwen/Qwen4-35B-A3B", 400)
    if parts and parts[0] == "models":
        parts = parts[1:]
    if len(parts) < 2 or not REPO_RE.match(f"{parts[0]}/{parts[1]}"):
        raise HFError("Link nicht erkannt. Beispiel: https://huggingface.co/Qwen/Qwen4-35B-A3B", 400)
    repo = f"{parts[0]}/{parts[1]}"
    file = None
    if len(parts) >= 5 and parts[2] in ("blob", "resolve", "tree"):
        sub = "/".join(parts[4:])
        file = sub or None
    return {"repo": repo, "file": file}


def _derived(repo: str, kind: str, limit: int = 12) -> list[dict[str, Any]]:
    """Umgewandelte Versionen (GGUF/OpenVINO) eines Originalmodells suchen."""
    found: dict[str, dict[str, Any]] = {}

    def add(items: list[dict[str, Any]]) -> None:
        for m in items:
            if m["id"] != repo and m["id"] not in found:
                found[m["id"]] = m

    filt = "gguf" if kind == "gguf" else "openvino"
    base = [("filter", filt), ("sort", "downloads"), ("direction", "-1"), ("limit", "40")] + \
        [("expand[]", e) for e in ("downloads", "likes", "lastModified", "gated")]
    try:
        add(_get(f"{HF}/api/models", params=base + [("filter", f"base_model:quantized:{repo}")]).json())
    except HFError:
        pass
    if len(found) < 3:  # Ersatz: Suche nach dem Modellnamen
        try:
            add(_get(f"{HF}/api/models", params=base + [("search", repo.split("/")[1])]).json())
        except HFError:
            pass
    name = repo.split("/")[1].lower()
    out = []
    for m in found.values():
        owner = m["id"].split("/")[0]
        out.append({"id": m["id"], "downloads": m.get("downloads", 0), "likes": m.get("likes", 0),
                    "lastModified": m.get("lastModified"), "gated": bool(m.get("gated")),
                    "trusted": owner in TRUSTED, "exact": name in m["id"].lower(),
                    "npu_hint": kind == "openvino" and "int4-cw" in m["id"].lower()})
    out.sort(key=lambda x: (not x["exact"], not x["trusted"], -(x["downloads"] or 0), -(x["likes"] or 0)))
    return out[:limit]


def resolve_link(text: str) -> dict[str, Any]:
    p = parse_link(text)
    repo = p["repo"]
    info = _get(f"{HF}/api/models/{repo}", params=[("expand[]", e) for e in
                                                   ("gated", "tags", "pipeline_tag", "downloads", "likes")]).json()
    repo = info.get("id") or repo  # korrekte Gross-/Kleinschreibung
    files = _tree(repo)
    names = [f["path"] for f in files]
    size = sum(int((f.get("lfs") or {}).get("size") or f.get("size") or 0) for f in files)
    has_gguf = any(n.lower().endswith(".gguf") for n in names)
    has_ov = any(n.endswith("openvino_model.xml") or n.endswith("openvino_language_model.xml") for n in names)
    has_st = any(n.endswith(".safetensors") or n.endswith(".bin") and "openvino" not in n for n in names)
    file_hint = p["file"]
    if file_hint and not file_hint.lower().endswith(".gguf"):
        # Ordner-Link (z. B. tree/main/Q8_0): erste GGUF-Datei darin vorauswaehlen
        cands = sorted(n for n in names if n.startswith(file_hint.rstrip("/") + "/") and n.lower().endswith(".gguf")
                       and not models.is_mmproj(n))
        file_hint = cands[0] if cands else None
    kinds = (["gguf"] if has_gguf else []) + (["openvino"] if has_ov else [])
    res: dict[str, Any] = {"repo": repo, "file": file_hint, "kinds": kinds, "size": size,
                           "gated": bool(info.get("gated")), "pipeline": info.get("pipeline_tag") or "",
                           "downloads": info.get("downloads"), "likes": info.get("likes"),
                           "original": not kinds, "has_safetensors": has_st,
                           "derived": {"gguf": [], "openvino": []}}
    if not kinds:
        res["derived"]["gguf"] = _derived(repo, "gguf")
        res["derived"]["openvino"] = _derived(repo, "openvino")
    return res


def _ov_quant_from_name(repo: str) -> str:
    n = repo.lower()
    for q in ("int4", "int8", "fp16", "nf4", "fp8"):
        if q in n:
            return q.upper() + (" kanalweise (cw)" if "-cw" in n else "")
    return "?"


# --------------------------------------------------------------------------- Downloads
def repo_folder(kind: str, repo: str) -> Path:
    base = GGUF_DIR if kind == "gguf" else OV_DIR
    return base / repo.replace("/", "--")


class DownloadManager:
    """Warteschlange mit Pause/Fortsetzen. Der Zustand liegt in data/downloads.json, damit
    unterbrochene Downloads (Alles stoppen, Konsole geschlossen, Absturz) beim nächsten Start
    automatisch weiterlaufen. Bereits geladene Teile bleiben erhalten - gelöscht wird nur bei
    "Abbrechen"."""

    PERSIST = ("id", "repo", "kind", "files", "label", "total", "done", "state", "error", "created",
               "dest", "existed", "pre_existing")

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.queue: deque[str] = deque()
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._current_proc: Any = None
        self._stopping = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="downloads")
        self._thread.start()

    # ------------------------------------------------------------ Speichern
    def _save(self) -> None:
        with self._lock:
            data = [{k: self.jobs[j].get(k) for k in self.PERSIST} for j in self.order
                    if self.jobs[j]["state"] in ("queued", "running", "paused", "error")]
        try:
            DL_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = DL_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, DL_STATE_FILE)
        except OSError:
            log.exception("downloads.json speichern")

    def restore(self) -> int:
        """Beim Start: unterbrochene Downloads wieder einreihen."""
        try:
            data = json.loads(DL_STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        n = 0
        with self._lock:
            for d in data if isinstance(data, list) else []:
                if not isinstance(d, dict) or not d.get("id") or d["id"] in self.jobs:
                    continue
                job = {**d, "speed": 0.0, "eta": None, "waiting": None, "started": None, "finished": None}
                if job["state"] in ("queued", "running"):
                    job["state"] = "queued"
                    self.queue.append(job["id"])
                    n += 1
                self.jobs[job["id"]] = job
                self.order.append(job["id"])
            self._cv.notify_all()
        if n:
            log.info("%s unterbrochene Downloads werden fortgesetzt.", n)
        return n

    # ------------------------------------------------------------------ API
    def add(self, repo: str, kind: str, files: list[str] | None, label: str, total: int) -> dict[str, Any]:
        if not re.fullmatch(r"[\w.\-]+/[\w.\-]+", repo):
            raise HFError("Ungültiger Repository-Name.", 400)
        for f in files or []:
            if ".." in f.split("/") or f.startswith("/") or "\\" in f:
                raise HFError("Ungültiger Dateiname.", 400)
        with self._lock:
            for j in self.jobs.values():
                if j["repo"] == repo and j["files"] == files:
                    if j["state"] in ("queued", "running"):
                        raise HFError("Dieser Download läuft bereits oder ist in der Warteschlange.", 409)
                    if j["state"] in ("paused", "error"):
                        self.resume(j["id"])
                        return dict(j)
            jid = uuid.uuid4().hex[:10]
            dest = repo_folder(kind, repo)
            job = {"id": jid, "repo": repo, "kind": kind, "files": files, "label": label, "total": int(total or 0),
                   "done": 0, "speed": 0.0, "eta": None, "waiting": None, "state": "queued", "error": None,
                   "created": time.time(), "started": None, "finished": None, "dest": str(dest),
                   "existed": dest.exists(),
                   "pre_existing": [f for f in (files or []) if (dest / f).exists()]}
            self.jobs[jid] = job
            self.order.append(jid)
            self.queue.append(jid)
            self._cv.notify_all()
            log.info("Download eingereiht: %s %s", repo, files or "(ganzes Repo)")
        self._save()
        return dict(job)

    def _kill_current(self, job: dict[str, Any], flag: str) -> None:
        with self._lock:
            job[flag] = True
            p = self._current_proc
        if p is not None:
            proc.kill_tree(p.pid, timeout=3)

    def cancel(self, jid: str) -> bool:
        """Abbrechen = stoppen UND bereits geladene Teile löschen."""
        with self._lock:
            job = self.jobs.get(jid)
            if not job:
                return False
            st = job["state"]
            if st == "running":
                pass
            elif st in ("queued", "paused", "error"):
                job["state"] = "cancelled"
                try:
                    self.queue.remove(jid)
                except ValueError:
                    pass
            else:
                return False
        if st == "running":
            self._kill_current(job, "cancel")
        else:
            self._cleanup_partial(job)
            self._save()
        return True

    def pause(self, jid: str) -> bool:
        with self._lock:
            job = self.jobs.get(jid)
            if not job:
                return False
            if job["state"] == "queued":
                job["state"] = "paused"
                try:
                    self.queue.remove(jid)
                except ValueError:
                    pass
                self._save()
                return True
            if job["state"] != "running":
                return False
        self._kill_current(job, "pause")
        return True

    def resume(self, jid: str) -> bool:
        with self._lock:
            job = self.jobs.get(jid)
            if not job or job["state"] not in ("paused", "error"):
                return False
            job.update(state="queued", error=None, speed=0.0, eta=None, waiting=None)
            self.queue.append(jid)
            self._cv.notify_all()
        self._save()
        return True

    def clear_finished(self) -> None:
        with self._lock:
            gone = [j for j in self.order if self.jobs[j]["state"] in ("done", "cancelled", "error")]
            for j in gone:
                job = self.jobs.pop(j)
                if job["state"] == "error":
                    self._cleanup_partial(job)
            self.order = [j for j in self.order if j not in gone]
        self._save()

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{k: v for k, v in self.jobs[j].items() if k not in ("cancel", "pause", "pre_existing")}
                    for j in reversed(self.order)]

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs.values() if j["state"] in ("queued", "running"))

    def stop_all(self) -> None:
        """Beim Beenden: laufenden Download anhalten. Er bleibt gespeichert und läuft beim
        nächsten Start automatisch weiter (nichts wird gelöscht)."""
        with self._lock:
            self._stopping = True
            running = [j for j in self.jobs.values() if j["state"] == "running"]
            self._cv.notify_all()
        self._save()  # laufende stehen als "running" drin -> werden beim Start fortgesetzt
        for j in running:
            self._kill_current(j, "interrupt")

    # ------------------------------------------------------------------ Worker
    def _loop(self) -> None:
        while True:
            with self._lock:
                while not self.queue and not self._stopping:
                    self._cv.wait(timeout=1.0)
                if self._stopping:
                    return
                jid = self.queue.popleft()
                job = self.jobs[jid]
                if job["state"] != "queued":
                    continue
                job["state"] = "running"
                job["started"] = time.time()
                for k in ("cancel", "pause", "interrupt"):
                    job.pop(k, None)
            self._save()
            try:
                self._run(job)
            except Exception as exc:  # noqa: BLE001
                log.exception("Download-Fehler")
                job["state"] = "error"
                job["error"] = f"Unerwarteter Fehler: {exc}"
            job["finished"] = time.time()
            job["speed"] = 0.0
            job["waiting"] = None
            if not self._stopping:
                self._save()

    @staticmethod
    def _size_of(dest: Path) -> int:
        total = 0
        if not dest.exists():
            return 0
        for f in dest.rglob("*"):
            try:
                if f.is_file() and ".cache" not in f.parts and f.name != models.META_FILE \
                        and not f.name.endswith(".lock"):
                    total += f.stat().st_size
            except OSError:
                pass
        return total

    def _run(self, job: dict[str, Any]) -> None:
        dest = Path(job["dest"])
        dest.mkdir(parents=True, exist_ok=True)
        # Speicherplatz prüfen (bereits geladene Teile zählen nicht doppelt)
        free = shutil.disk_usage(dest).free
        need = max(0, job["total"] - job.get("done", 0))
        if job["total"] and free < need + 1 * 1024 ** 3:
            job["state"] = "error"
            job["error"] = (f"Nicht genug Speicherplatz: benötigt {need / 1e9:.1f} GB, "
                            f"frei {free / 1e9:.1f} GB.")
            return
        marker = dest / models.DOWNLOAD_MARKER
        if not job.get("existed") or job["kind"] == "openvino":
            marker.write_text(job["id"], encoding="utf-8")

        env = dict(os.environ)
        env["HF_HOME"] = str(HF_HOME_DIR)
        env["HF_HUB_DISABLE_TELEMETRY"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        tok = config.hf_token()
        if tok:
            env["HF_TOKEN"] = tok
        else:
            env.pop("HF_TOKEN", None)
        cmd = [python_exe(), "-m", "app.hf_worker", "--repo", job["repo"], "--dest", str(dest)]
        if job["files"]:
            cmd += ["--files", *job["files"]]
        with open(DL_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {job['repo']} {job['files'] or 'alle'}\n")
        prog_file = dest / ".cache" / "localai-progress.json"
        prog_file.unlink(missing_ok=True)
        p = proc.spawn(cmd, log_file=DL_LOG, cwd=ROOT, env=env, kind="download", append_log=True)
        with self._lock:
            self._current_proc = p
        samples: deque[tuple[float, int]] = deque(maxlen=8)
        got_progress = False
        while p.poll() is None:
            time.sleep(0.7)
            try:  # der Worker schreibt seinen Fortschritt (parallele Teil-Downloads)
                pr = json.loads(prog_file.read_text(encoding="utf-8"))
                done = int(pr.get("done") or 0)
                if not got_progress:  # bereits vorhandene Teile nicht als Tempo zählen
                    got_progress = True
                    samples.clear()
                if pr.get("total"):
                    job["total"] = int(pr["total"])
                job["waiting"] = pr.get("waiting")
            except (OSError, ValueError):
                done = job["done"]
            if job["total"]:
                done = min(done, job["total"])
            job["done"] = done
            now = time.time()
            samples.append((now, done))
            if job["waiting"]:
                samples.clear()
                job["speed"], job["eta"] = 0.0, None
            elif len(samples) >= 2 and samples[-1][0] > samples[0][0]:
                speed = (samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0])
                job["speed"] = max(0.0, speed)
                job["eta"] = (job["total"] - done) / speed if speed > 0 and job["total"] else None
        with self._lock:
            self._current_proc = None
        proc.unregister(p.pid)
        code = p.returncode

        if job.get("cancel"):
            job["state"] = "cancelled"
            self._cleanup_partial(job)
            log.info("Download abgebrochen: %s", job["repo"])
            return
        if job.get("pause"):
            job["state"] = "paused"
            log.info("Download pausiert: %s", job["repo"])
            return
        if job.get("interrupt") or self._stopping:
            job["state"] = "queued"  # wird beim nächsten Start fortgesetzt
            log.info("Download unterbrochen (wird beim nächsten Start fortgesetzt): %s", job["repo"])
            return
        if code != 0:
            err = self._last_error()
            job["state"] = "error"
            job["error"] = self._friendly(err)
            log.error("Download fehlgeschlagen (%s): %s", code, err)
            return
        # Erfolg
        shutil.rmtree(dest / ".cache", ignore_errors=True)
        marker.unlink(missing_ok=True)
        meta = {"repo": job["repo"], "kind": job["kind"], "downloaded": time.strftime("%Y-%m-%d %H:%M:%S")}
        (dest / models.META_FILE).write_text(json.dumps(meta, indent=2), encoding="utf-8")
        job["done"] = job["total"] or job["done"]
        job["state"] = "done"
        job["eta"] = 0
        log.info("Download fertig: %s", job["repo"])

    @staticmethod
    def _cleanup_partial(job: dict[str, Any]) -> None:
        dest = Path(job["dest"])
        if not job.get("existed"):
            shutil.rmtree(dest, ignore_errors=True)
            return
        pre = set(job.get("pre_existing") or [])
        for f in job.get("files") or []:
            if f not in pre:
                (dest / f).unlink(missing_ok=True)
        shutil.rmtree(dest / ".cache", ignore_errors=True)
        (dest / models.DOWNLOAD_MARKER).unlink(missing_ok=True)
        if dest.exists() and not any(f.is_file() for f in dest.rglob("*") if f.name != models.META_FILE):
            shutil.rmtree(dest, ignore_errors=True)

    @staticmethod
    def _last_error() -> str:
        try:
            lines = DL_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        except OSError:
            return ""
        for l in reversed(lines):
            if l.startswith("@@ERROR@@"):
                return l[9:]
        return "\n".join(lines[-5:])

    @staticmethod
    def _friendly(err: str) -> str:
        e = err.lower()
        if "gated" in e or "401" in e or "403" in e or "unauthorized" in e or "forbidden" in e:
            return ("Zugriff verweigert - das Modell ist zugangsbeschränkt. Auf huggingface.co Zugang anfordern "
                    "und HF-Token in den Einstellungen eintragen.")
        if "no space" in e or "errno 28" in e or "not enough space" in e:
            return "Nicht genug Speicherplatz auf der Festplatte."
        if "connect" in e or "timeout" in e or "network" in e or "resolve" in e:
            return "Netzwerkfehler beim Download. Internetverbindung prüfen und erneut versuchen."
        if "not found" in e or "404" in e:
            return "Datei oder Repository nicht gefunden."
        return "Download fehlgeschlagen: " + err[:300]


downloads = DownloadManager()
