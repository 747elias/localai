"""Download-Unterprozess: schneller, paralleler Download von Hugging-Face-Dateien.

Jede Datei wird in Stücke (Standard 16 MB) zerlegt, die über mehrere gleichzeitige
HTTP-Verbindungen (Standard 8) per Range-Request geladen werden. Eine einzelne Verbindung
schafft über WLAN oft nur wenige MB/s - mehrere Verbindungen nutzen die Leitung voll aus.

Wird als eigener Prozess gestartet, damit ein Abbruch sauber möglich ist (Prozess beenden).
Aufruf: python -m app.hf_worker --repo owner/name --dest <ordner> [--files a.gguf b.gguf]
Token kommt über die Umgebungsvariable HF_TOKEN.
Fortschritt: <dest>/.cache/localai-progress.json  {"done", "total", "waiting"}

Robustheit:
* Netzwerkfehler (WLAN weg, PC im Standby, Server-Fehler 5xx) brechen den Download NICHT ab:
  der Prozess wartet und macht automatisch weiter, sobald die Verbindung wieder da ist.
* Fertige Stücke werden in <datei>.part.json vermerkt. Wird der Download unterbrochen
  (Pause, Alles stoppen, Konsole geschlossen), geht beim nächsten Start nur das gerade
  laufende Stück (max. 16 MB pro Verbindung) verloren.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

HF = "https://huggingface.co"
CHUNK = 16 * 1024 * 1024
READ_BLOCK = 1024 * 1024
RETRIES = 6  # nur für unklare Fehler; Netzwerkfehler werden unbegrenzt wiederholt
NET_WAIT_MAX = 20  # Sekunden zwischen zwei Versuchen ohne Verbindung


class DownloadError(Exception):
    """Endgültiger Fehler (Zugriff verweigert, nicht gefunden, Festplatte voll)."""


def _is_network(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code in (408, 425, 429)
    return isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError))


def _auth(url: str, token: str | None) -> dict[str, str]:
    h = {"User-Agent": "LocalAI/1.0", "Accept-Encoding": "identity"}
    host = urlparse(url).hostname or ""
    if token and (host == "huggingface.co" or host.endswith(".huggingface.co")):
        h["Authorization"] = f"Bearer {token}"
    return h


def _check(r: httpx.Response, what: str) -> None:
    if r.status_code in (401, 403):
        raise DownloadError(f"HTTP {r.status_code} unauthorized/gated: {what}")
    if r.status_code == 404:
        raise DownloadError(f"HTTP 404 not found: {what}")
    if r.status_code >= 400:
        raise httpx.HTTPStatusError(f"HTTP {r.status_code}: {what}", request=r.request, response=r)


def list_files(client: httpx.Client, repo: str, rev: str, token: str | None) -> list[dict]:
    files: list[dict] = []
    url: str | None = f"{HF}/api/models/{repo}/tree/{quote(rev, safe='')}?recursive=true"
    while url:
        r = client.get(url, headers=_auth(url, token), follow_redirects=True, timeout=30)
        _check(r, repo)
        files.extend({"path": f["path"], "size": int((f.get("lfs") or {}).get("size") or f.get("size") or 0)}
                     for f in r.json() if f.get("type") == "file")
        url = r.links.get("next", {}).get("url") if r.links else None
    return files


class FileJob:
    def __init__(self, path: str, size: int, target: Path, part: Path) -> None:
        self.path, self.size, self.target, self.part = path, size, target, part
        self.url: str | None = None
        self.url_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.fh = None
        self.remaining = 0
        self.ranges = False
        self.chunks_done: set[int] = set()
        self.state_file = part.with_name(part.name + ".json")

    def save_state(self) -> None:
        try:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"size": self.size, "chunk": CHUNK, "done": sorted(self.chunks_done)}),
                           encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def load_state(self) -> set[int]:
        try:
            st = json.loads(self.state_file.read_text(encoding="utf-8"))
            if st.get("size") == self.size and st.get("chunk") == CHUNK and self.part.exists():
                return set(int(i) for i in st.get("done", []))
        except (OSError, ValueError):
            pass
        return set()


class Downloader:
    def __init__(self, repo: str, rev: str, dest: Path, token: str | None, connections: int) -> None:
        self.repo, self.rev, self.dest, self.token = repo, rev, dest, token
        self.connections = max(1, connections)
        self.client = httpx.Client(timeout=httpx.Timeout(30.0, read=60.0),
                                   limits=httpx.Limits(max_connections=self.connections + 4,
                                                       max_keepalive_connections=self.connections + 4))
        self.done = 0
        self.total = 0
        self.lock = threading.Lock()
        self.error: BaseException | None = None
        self.tasks: queue.Queue = queue.Queue()
        self.progress_file = dest / ".cache" / "localai-progress.json"
        self.waiting: str | None = None  # Text, solange auf das Netzwerk gewartet wird
        self.last_ok = time.time()

    def net_wait(self, exc: BaseException, n: int) -> None:
        """Wartet nach einem Netzwerkfehler; der Download läuft danach von selbst weiter."""
        if self.waiting is None:
            print(f"Keine Verbindung ({type(exc).__name__}: {str(exc)[:120]}) - warte ...", flush=True)
        self.waiting = "Keine Verbindung zu Hugging Face - wartet und macht automatisch weiter …"
        time.sleep(min(NET_WAIT_MAX, 1 + n * 2))

    def net_ok(self) -> None:
        if self.waiting is not None:
            print("Verbindung wieder da - Download läuft weiter.", flush=True)
        self.waiting = None
        self.last_ok = time.time()

    def retry_net(self, fn):  # noqa: ANN001, ANN201
        n = 0
        while True:
            try:
                res = fn()
                self.net_ok()
                return res
            except BaseException as exc:  # noqa: BLE001
                if not _is_network(exc):
                    raise
                n += 1
                self.net_wait(exc, n)

    # ---------------------------------------------------------------- helpers
    def resolve_url(self, fj: FileJob, force: bool = False) -> str:
        """Löst die Download-Adresse auf (Weiterleitung zum CDN) und merkt sie sich."""
        with fj.url_lock:
            if fj.url and not force:
                return fj.url
            url = f"{HF}/{self.repo}/resolve/{quote(self.rev, safe='')}/{quote(fj.path)}"
            for _ in range(10):
                r = self.client.get(url, headers={**_auth(url, self.token), "Range": "bytes=0-0"},
                                    follow_redirects=False)
                if r.status_code in (301, 302, 303, 307, 308) and "location" in r.headers:
                    url = str(r.url.join(r.headers["location"]))
                    r.close()
                    continue
                _check(r, fj.path)
                fj.ranges = r.status_code == 206
                break
            fj.url = url
            return url

    def add_bytes(self, n: int) -> None:
        with self.lock:
            self.done += n

    def write_progress(self) -> None:
        try:
            tmp = self.progress_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"done": self.done, "total": self.total, "t": time.time(),
                                       "waiting": self.waiting}), encoding="utf-8")
            os.replace(tmp, self.progress_file)
        except OSError:
            pass

    # ---------------------------------------------------------------- worker
    def fetch(self, fj: FileJob, start: int, end: int | None) -> None:
        """Lädt Bytes [start, end] (end inklusive; None = ganze Datei ohne Range)."""
        pos = start
        attempt = 0
        net_tries = 0
        while True:
            if self.error:
                return
            try:
                url = self.resolve_url(fj)
            except BaseException as exc:  # noqa: BLE001
                if not _is_network(exc):
                    raise
                net_tries += 1
                self.net_wait(exc, net_tries)
                continue
            headers = _auth(url, self.token)
            if end is not None:
                headers["Range"] = f"bytes={pos}-{end}"
            try:
                with self.client.stream("GET", url, headers=headers, follow_redirects=True) as r:
                    if r.status_code in (401, 403, 410) and attempt < RETRIES and not url.startswith(HF):
                        # signierte CDN-Adresse abgelaufen -> neu auflösen
                        fj.url = None
                        attempt += 1
                        continue
                    _check(r, fj.path)
                    if end is not None and r.status_code != 206:
                        raise DownloadError(f"Server unterstützt keine Teil-Downloads ({r.status_code})")
                    for block in r.iter_bytes(READ_BLOCK):
                        if self.error:
                            return
                        if end is not None and pos + len(block) > end + 1:
                            block = block[: end + 1 - pos]
                        with fj.write_lock:
                            fj.fh.seek(pos)
                            fj.fh.write(block)
                        pos += len(block)
                        self.add_bytes(len(block))
                        attempt = 0
                        if net_tries or self.waiting:
                            net_tries = 0
                            self.net_ok()
                if end is None or pos > end:
                    return
                raise httpx.ReadError("Verbindung vorzeitig beendet")
            except DownloadError:
                raise
            except (httpx.HTTPError, OSError) as exc:
                if isinstance(exc, OSError) and not isinstance(exc, (ConnectionError, TimeoutError)):
                    raise  # z. B. Festplatte voll
                if end is None:  # ohne Range: von vorne
                    self.add_bytes(-(pos - start))
                    pos = start
                if _is_network(exc):
                    net_tries += 1
                    self.net_wait(exc, net_tries)
                    continue
                attempt += 1
                if attempt > RETRIES:
                    raise
                print(f"Wiederhole {fj.path} ab {pos} ({type(exc).__name__}: {exc})", flush=True)
                time.sleep(min(30, 2 ** attempt))

    def worker(self) -> None:
        while not self.error:
            try:
                item = self.tasks.get_nowait()
            except queue.Empty:
                return
            fj, start, end = item
            try:
                self.fetch(fj, start, end)
                self.chunk_done(fj, start)
            except BaseException as exc:  # noqa: BLE001
                with self.lock:
                    if self.error is None:
                        self.error = exc

    def chunk_done(self, fj: FileJob, start: int) -> None:
        with fj.write_lock:
            fj.remaining -= 1
            last = fj.remaining == 0
            if fj.ranges and not last:
                fj.fh.flush()
                fj.chunks_done.add(start // CHUNK)
                fj.save_state()
        if last:
            fj.fh.close()
            fj.state_file.unlink(missing_ok=True)
            got = fj.part.stat().st_size
            if fj.size and got != fj.size:
                raise DownloadError(f"Dateigrösse stimmt nicht: {fj.path} ({got} statt {fj.size} Bytes)")
            fj.target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(fj.part, fj.target)
            print(f"Fertig: {fj.path}", flush=True)

    # ---------------------------------------------------------------- main
    def run(self, wanted: list[str] | None) -> None:
        all_files = self.retry_net(lambda: list_files(self.client, self.repo, self.rev, self.token))
        sizes = {f["path"]: f["size"] for f in all_files}
        if wanted:
            missing = [w for w in wanted if w not in sizes]
            if missing:
                raise DownloadError("404 not found: " + ", ".join(missing))
            selected = [(w, sizes[w]) for w in wanted]
        else:
            # Bildmodelle (diffusers): der "safety_checker" (ca. 1,2 GB) wird von OpenVINO GenAI nicht benutzt
            selected = [(f["path"], f["size"]) for f in all_files if not f["path"].startswith("safety_checker/")]
        self.total = sum(s for _, s in selected)
        part_dir = self.dest / ".cache" / "parts"
        part_dir.mkdir(parents=True, exist_ok=True)
        jobs: list[FileJob] = []
        for path, size in selected:
            target = self.dest / path
            if target.exists() and (not size or target.stat().st_size == size):
                self.done += size
                print(f"Schon vorhanden: {path}", flush=True)
                continue
            fj = FileJob(path, size, target, part_dir / (path.replace("/", "__") + ".part"))
            jobs.append(fj)
        print(f"Lade {len(jobs)} Datei(en), {self.total / 1e9:.2f} GB, {self.connections} Verbindungen",
              flush=True)
        self.write_progress()

        # Grosse Dateien zuerst auflösen (Range-Unterstützung prüfen) und in Stücke teilen
        resumed = 0
        for fj in jobs:
            if fj.size >= 2 * CHUNK:
                self.retry_net(lambda fj=fj: self.resolve_url(fj))
            if fj.ranges and fj.size >= 2 * CHUNK:
                chunks = [(o, min(o + CHUNK, fj.size) - 1) for o in range(0, fj.size, CHUNK)]
                fj.chunks_done = fj.load_state()
                if fj.chunks_done:  # Fortsetzen: fertige Stücke überspringen
                    fj.fh = open(fj.part, "r+b")  # noqa: SIM115
                    kept = [(s, e) for s, e in chunks if s // CHUNK not in fj.chunks_done]
                    got = sum(e - s + 1 for s, e in chunks) - sum(e - s + 1 for s, e in kept)
                    self.done += got
                    resumed += got
                    chunks = kept
                else:
                    fj.fh = open(fj.part, "wb")  # noqa: SIM115
                    fj.save_state()
            else:
                chunks = [(0, None)]
                fj.fh = open(fj.part, "wb")  # noqa: SIM115
            fj.remaining = len(chunks)
            if not chunks:  # alle Stücke waren schon da
                fj.remaining = 1
                chunks = []
                self.chunk_done(fj, 0)
            for s, e in chunks:
                self.tasks.put((fj, s, e))
        if resumed:
            print(f"Setze fort: {resumed / 1e6:.0f} MB waren schon geladen.", flush=True)

        threads = [threading.Thread(target=self.worker, daemon=True, name=f"dl{i}")
                   for i in range(self.connections)]
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            self.write_progress()
            time.sleep(0.5)
        self.write_progress()
        if self.error:
            raise self.error
        for fj in jobs:
            if fj.fh and not fj.fh.closed:
                fj.fh.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument("--files", nargs="*", default=None)
    ap.add_argument("--revision", default="main")
    ap.add_argument("--connections", type=int, default=int(os.environ.get("LOCALAI_DL_CONNECTIONS") or 8))
    args = ap.parse_args()
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        token = os.environ.get("HF_TOKEN") or None
        print(f"Starte Download {args.repo} -> {dest} Dateien={args.files or 'alle'}", flush=True)
        t0 = time.time()
        d = Downloader(args.repo, args.revision, dest, token, args.connections)
        d.run(args.files or None)
        dt = max(0.001, time.time() - t0)
        print(f"FERTIG ({d.done / 1e6:.0f} MB in {dt:.0f} s, {d.done / 1e6 / dt:.1f} MB/s)", flush=True)
        return 0
    except BaseException as exc:  # noqa: BLE001
        traceback.print_exc()
        text = f"{type(exc).__name__}: {exc}"
        print("@@ERROR@@" + text.replace("\n", " ")[:800], flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
