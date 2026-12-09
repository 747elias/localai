"""Wissen: eigene Dokumente durchsuchen und im Chat mit Quellenangabe (Datei, Seite) verwenden.

* Sammlungen (z. B. "Steuern 2025", "Handbücher") mit beliebig vielen Dateien: PDF, Word, PowerPoint, Excel,
  OpenDocument, Text, Code und Bilder/Fotos von Dokumenten.
* Gescannte PDF-Seiten und Bilder werden mit der Texterkennung (OCR, siehe imgtools) gelesen.
* Die Texte werden in kurze Abschnitte geteilt. Gesucht wird nach Stichwörtern (BM25) und - wenn das
  Suchmodell geladen ist - zusätzlich nach Bedeutung (BGE-M3, mehrsprachig, OpenVINO). Beide Ranglisten
  werden kombiniert (Reciprocal Rank Fusion).
* Alles bleibt lokal in data/knowledge/.
"""
from __future__ import annotations

import io
import json
import logging
import math
import queue
import re
import shutil
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import extract, imgtools
from .paths import CACHE_DIR, DATA_DIR, MODELS_DIR

log = logging.getLogger("knowledge")

KDIR = DATA_DIR / "knowledge"
CHUNK = 1000        # Zeichen pro Abschnitt (ca. 250 Tokens)
OVERLAP = 150       # Überlappung zwischen Abschnitten
MAX_FILE = 200 * 1024 * 1024
MAX_PAGES_OCR = 500

# Suchmodell nach Bedeutung (mehrsprachig, gut für Deutsch). Nur die nötigen Dateien.
EMBED_REPO = "OpenVINO/bge-m3-int8-ov"
EMBED_FILES = {"openvino_model.xml": 1208825, "openvino_model.bin": 569173583, "openvino_tokenizer.xml": 32160,
               "openvino_tokenizer.bin": 5319045, "openvino_detokenizer.xml": 11350,
               "openvino_detokenizer.bin": 4272179, "config.json": 657, "tokenizer_config.json": 1259,
               "special_tokens_map.json": 1015}
EMBED_LABEL = "Suche nach Bedeutung (BGE-M3)"
EMBED_DIR = MODELS_DIR / "tools" / EMBED_REPO.replace("/", "--")

IMAGE_EXT = {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff", "gif"}

_lock = threading.RLock()


# --------------------------------------------------------------------------- Ablage
def _now() -> float:
    return round(time.time(), 3)


def _read(p: Path, default: Any) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(p: Path, data: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


ID_RE = re.compile(r"^[a-z0-9]{6,32}$")


def _cdir(cid: str) -> Path:
    if not ID_RE.match(cid or ""):
        raise ValueError("Ungültige Sammlung.")
    return KDIR / cid


def collections() -> list[dict[str, Any]]:
    with _lock:
        cols = _read(KDIR / "collections.json", [])
        out = []
        for c in cols:
            docs = _docs(c["id"])
            out.append({**c, "docs": len(docs), "chunks": sum(d.get("chunks") or 0 for d in docs),
                        "size": sum(d.get("size") or 0 for d in docs),
                        "busy": any(d.get("state") in ("queued", "indexing") for d in docs)})
        return out


def _save_cols(cols: list[dict[str, Any]]) -> None:
    _write(KDIR / "collections.json", cols)


def create(name: str) -> dict[str, Any]:
    name = (name or "").strip()[:80] or "Neue Sammlung"
    with _lock:
        cols = _read(KDIR / "collections.json", [])
        c = {"id": uuid.uuid4().hex[:12], "name": name, "created": _now()}
        cols.append(c)
        _save_cols(cols)
        (KDIR / c["id"] / "files").mkdir(parents=True, exist_ok=True)
        return c


def rename(cid: str, name: str) -> None:
    with _lock:
        cols = _read(KDIR / "collections.json", [])
        for c in cols:
            if c["id"] == cid:
                c["name"] = (name or "").strip()[:80] or c["name"]
        _save_cols(cols)


def remove(cid: str) -> None:
    d = _cdir(cid)
    with _lock:
        cols = [c for c in _read(KDIR / "collections.json", []) if c["id"] != cid]
        _save_cols(cols)
        _CACHE.pop(cid, None)
    shutil.rmtree(d, ignore_errors=True)


def name_of(cid: str) -> str:
    for c in _read(KDIR / "collections.json", []):
        if c["id"] == cid:
            return c["name"]
    return ""


def _docs(cid: str) -> list[dict[str, Any]]:
    return _read(_cdir(cid) / "docs.json", [])


def docs(cid: str) -> list[dict[str, Any]]:
    with _lock:
        return _docs(cid)


def _update_doc(cid: str, did: str, **kw: Any) -> dict[str, Any] | None:
    with _lock:
        ds = _docs(cid)
        hit = None
        for d in ds:
            if d["id"] == did:
                d.update(kw)
                hit = d
        if hit is not None:
            _write(_cdir(cid) / "docs.json", ds)
        return hit


def file_path(cid: str, did: str) -> Path | None:
    for d in docs(cid):
        if d["id"] == did:
            return _cdir(cid) / "files" / f"{did}.{d['ext']}"
    return None


def add_file(cid: str, name: str, raw: bytes) -> dict[str, Any]:
    if not any(c["id"] == cid for c in _read(KDIR / "collections.json", [])):
        raise ValueError("Sammlung nicht gefunden.")
    if len(raw) > MAX_FILE:
        raise ValueError("Die Datei ist zu gross (höchstens 200 MB).")
    if not raw:
        raise ValueError("Die Datei ist leer.")
    name = Path(name or "datei.txt").name[:160]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else "txt"
    if not re.match(r"^[a-z0-9]{1,10}$", ext):
        ext = "bin"
    did = uuid.uuid4().hex[:12]
    p = _cdir(cid) / "files" / f"{did}.{ext}"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    d = {"id": did, "name": name, "ext": ext, "size": len(raw), "added": _now(), "state": "queued",
         "progress": 0, "stage": "Wartet …", "pages": None, "chunks": 0, "chars": 0, "ocr_pages": 0,
         "ocr_missing": 0, "embedded": False, "error": None}
    with _lock:
        ds = _docs(cid)
        ds.append(d)
        _write(_cdir(cid) / "docs.json", ds)
    _enqueue(cid, did)
    return d


def remove_doc(cid: str, did: str) -> None:
    with _lock:
        ds = _docs(cid)
        d = next((x for x in ds if x["id"] == did), None)
        if not d:
            return
        _write(_cdir(cid) / "docs.json", [x for x in ds if x["id"] != did])
        _CACHE.pop(cid, None)
    base = _cdir(cid)
    for p in (base / "files" / f"{did}.{d['ext']}", base / f"{did}.chunks.json", base / f"{did}.vec.npy"):
        p.unlink(missing_ok=True)


def reindex(cid: str, did: str) -> None:
    if _update_doc(cid, did, state="queued", progress=0, stage="Wartet …", error=None):
        _enqueue(cid, did)


def chunks_of(cid: str, did: str) -> list[dict[str, Any]]:
    return _read(_cdir(cid) / f"{did}.chunks.json", [])


# --------------------------------------------------------------------------- Text lesen
def _pdf_pages(raw: bytes, progress: Callable[[float, str], None],
               cancel: threading.Event) -> tuple[list[tuple[int, str]], int, int, int]:
    """Text je Seite. Seiten ohne Text (Scan) werden mit OCR gelesen, falls installiert.
    Ergebnis: ([(seite, text)], seiten, ocr_seiten, seiten_ohne_text)."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            reader.decrypt("")
        n = len(reader.pages)
    except Exception as exc:  # noqa: BLE001
        raise extract.ExtractError(f"PDF konnte nicht gelesen werden: {exc}") from exc
    pages: list[tuple[int, str]] = []
    empty: list[int] = []
    for i, page in enumerate(reader.pages, 1):
        if cancel.is_set():
            raise imgtools.Cancelled()
        try:
            t = (page.extract_text() or "").strip()
        except Exception:  # noqa: BLE001
            t = ""
        if len(re.sub(r"\s", "", t)) < 25:
            empty.append(i)
        if t:
            pages.append((i, t))
        if i % 10 == 0:
            progress(0.3 * i / n, f"Seite {i} von {n} gelesen")
    ocr_done = 0
    if empty and ocr_ready():
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(raw)
        try:
            for k, i in enumerate(empty[:MAX_PAGES_OCR], 1):
                if cancel.is_set():
                    raise imgtools.Cancelled()
                progress(0.3 + 0.5 * k / len(empty), f"Texterkennung Seite {i} ({k} von {len(empty)})")
                pg = pdf[i - 1]
                w, h = pg.get_size()
                scale = min(3.0, 2200 / max(w, h, 1))
                img = pg.render(scale=scale).to_pil().convert("RGB")
                t = imgtools.ocr(img, cancel=cancel)["text"].strip()
                if t:
                    pages = [p for p in pages if p[0] != i] + [(i, t)]
                    ocr_done += 1
        finally:
            pdf.close()
        pages.sort()
    missing = 0 if ocr_ready() else len(empty)
    return pages, n, ocr_done, missing


def ocr_ready() -> bool:
    return imgtools.tool_status()["ocr"]["ready"]


def _read_doc(path: Path, name: str, progress: Callable[[float, str], None],
              cancel: threading.Event) -> dict[str, Any]:
    raw = path.read_bytes()
    ext = path.suffix.lower().lstrip(".")
    if ext == "pdf" or raw[:5] == b"%PDF-":
        pages, n, ocr_n, missing = _pdf_pages(raw, progress, cancel)
        return {"pages": pages, "count": n, "ocr": ocr_n, "missing": missing}
    if ext in IMAGE_EXT:
        if not ocr_ready():
            return {"pages": [], "count": 1, "ocr": 0, "missing": 1}
        from PIL import Image, ImageOps

        img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
        progress(0.2, "Texterkennung")
        t = imgtools.ocr(img, cancel=cancel)["text"].strip()
        return {"pages": [(1, t)] if t else [], "count": 1, "ocr": 1, "missing": 0}
    res = extract.extract(name, raw)
    text = res["text"]
    # Folien: "--- Folie N ---" als Seitenangabe übernehmen
    parts = re.split(r"^--- Folie (\d+) ---$", text, flags=re.M)
    if len(parts) > 2:
        pages = [(int(parts[k]), parts[k + 1].strip()) for k in range(1, len(parts) - 1, 2) if parts[k + 1].strip()]
        return {"pages": pages, "count": len(pages), "ocr": 0, "missing": 0, "unit": "Folie"}
    return {"pages": [(0, text)], "count": None, "ocr": 0, "missing": 0}


_SENT = re.compile(r"(?<=[.!?:;])\s+(?=[A-ZÄÖÜ0-9\"„(])")


def split_text(text: str, size: int = CHUNK, overlap: int = OVERLAP) -> list[str]:
    """Text in Abschnitte von ca. `size` Zeichen teilen - möglichst an Absatz- und Satzgrenzen."""
    text = re.sub(r"[ \t]+", " ", text.replace("\r", ""))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) <= size:
        return [text] if text else []
    units: list[tuple[str, bool]] = []  # (Text, beginnt neuen Absatz)
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= size:
            units.append((para, True))
            continue
        first = True
        for sent in _SENT.split(para):
            while len(sent) > size:  # sehr lange "Sätze" (Tabellen, Listen) hart teilen
                cut = sent.rfind("\n", 0, size)
                cut = cut if cut > size // 2 else sent.rfind(" ", 0, size)
                cut = cut if cut > size // 2 else size
                units.append((sent[:cut].strip(), first))
                first = False
                sent = sent[cut:].strip()
            if sent:
                units.append((sent, first))
                first = False
    out: list[str] = []
    cur = ""
    for u, new_para in units:
        if cur and len(cur) + len(u) + 2 > size:
            out.append(cur)
            tail = cur[-overlap:]
            sp = tail.find(" ")
            tail = tail[sp + 1:].strip() if sp >= 0 else ""
            cur = (tail + " " + u) if tail else u
        elif cur:
            cur += ("\n\n" if new_para else " ") + u
        else:
            cur = u
    if cur.strip():
        out.append(cur)
    return [c.strip() for c in out if c.strip()]


# --------------------------------------------------------------------------- Suchmodell (Bedeutung)
_EMB: dict[str, Any] = {"pipe": None, "used": 0.0, "dev": None}
_emb_lock = threading.Lock()


def embed_ready() -> bool:
    for n, size in EMBED_FILES.items():
        p = EMBED_DIR / n
        try:
            if not p.is_file() or p.stat().st_size < size * 0.98:
                return False
        except OSError:
            return False
    return True


def embed_missing() -> tuple[list[str], int]:
    miss = [n for n, s in EMBED_FILES.items() if not ((EMBED_DIR / n).is_file()
                                                       and (EMBED_DIR / n).stat().st_size >= s * 0.98)]
    return miss, sum(EMBED_FILES[n] for n in miss)


def _pipe() -> Any:
    with _emb_lock:
        dev = imgtools._device()  # gleiches Gerät wie die Bildwerkzeuge (AUTO -> Grafikchip, sonst CPU)
        if _EMB["pipe"] is not None and _EMB["dev"] == dev:
            _EMB["used"] = time.time()
            return _EMB["pipe"]
        import openvino_genai as og

        cfg = og.TextEmbeddingPipeline.Config()
        cfg.pooling_type = og.TextEmbeddingPipeline.PoolingType.CLS
        cfg.normalize = True
        cfg.max_length = 512
        kw: dict[str, Any] = {}
        try:
            (CACHE_DIR / "openvino" / "embed").mkdir(parents=True, exist_ok=True)
            kw["CACHE_DIR"] = str(CACHE_DIR / "openvino" / "embed")
        except OSError:
            pass
        try:
            pipe = og.TextEmbeddingPipeline(str(EMBED_DIR), dev, cfg, **kw)
        except Exception as exc:  # noqa: BLE001
            if dev == "CPU":
                raise
            log.warning("Suchmodell auf %s nicht möglich (%s) - nehme CPU", dev, exc)
            dev = "CPU"
            pipe = og.TextEmbeddingPipeline(str(EMBED_DIR), dev, cfg, **kw)
        _EMB.update(pipe=pipe, used=time.time(), dev=dev)
        log.info("Suchmodell geladen (%s)", dev)
        return pipe


def unload_idle(max_idle: float = 300) -> None:
    with _emb_lock:
        if _EMB["pipe"] is not None and time.time() - _EMB["used"] > max_idle:
            _EMB.update(pipe=None, dev=None)
            log.info("Suchmodell entladen")


def embed(texts: list[str], query: bool = False) -> np.ndarray:
    pipe = _pipe()
    with _emb_lock:
        if query:
            v = [pipe.embed_query(texts[0])]
        else:
            v = pipe.embed_documents(texts)
        _EMB["used"] = time.time()
    return np.asarray(v, dtype=np.float32)


# --------------------------------------------------------------------------- Einlesen (Hintergrund)
_Q: "queue.Queue[tuple[str, str]]" = queue.Queue()
_queued: set[tuple[str, str]] = set()
_cancel = threading.Event()
_worker: threading.Thread | None = None


def _enqueue(cid: str, did: str) -> None:
    global _worker
    with _lock:
        if (cid, did) in _queued:
            return
        _queued.add((cid, did))
    _Q.put((cid, did))
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_loop, name="knowledge", daemon=True)
        _worker.start()


def _loop() -> None:
    while True:
        try:
            cid, did = _Q.get(timeout=60)
        except queue.Empty:
            unload_idle()
            continue
        with _lock:
            _queued.discard((cid, did))
        try:
            _index(cid, did)
        except Exception as exc:  # noqa: BLE001
            log.exception("Einlesen fehlgeschlagen")
            _update_doc(cid, did, state="error", error=str(exc)[:300], stage="")
        unload_idle()


def _index(cid: str, did: str) -> None:
    d = next((x for x in docs(cid) if x["id"] == did), None) if (KDIR / cid).is_dir() else None
    if not d:
        return
    path = _cdir(cid) / "files" / f"{did}.{d['ext']}"
    if not path.is_file():
        _update_doc(cid, did, state="error", error="Datei fehlt.")
        return
    _update_doc(cid, did, state="indexing", progress=0.02, stage="Wird gelesen …", error=None)
    last = [0.0]

    def prog(p: float, s: str) -> None:
        if time.time() - last[0] > 0.4:
            last[0] = time.time()
            _update_doc(cid, did, progress=round(min(0.99, p), 3), stage=s)

    try:
        res = _read_doc(path, d["name"], prog, _cancel)
    except extract.ExtractError as exc:
        _update_doc(cid, did, state="error", error=str(exc), stage="")
        return
    chunks: list[dict[str, Any]] = []
    for page, text in res["pages"]:
        for t in split_text(text):
            chunks.append({"p": page or None, "t": t})
    chars = sum(len(t) for _p, t in res["pages"])
    _write(_cdir(cid) / f"{did}.chunks.json", chunks)
    (_cdir(cid) / f"{did}.vec.npy").unlink(missing_ok=True)
    with _lock:
        _CACHE.pop(cid, None)
    embedded = False
    if chunks and embed_ready():
        embedded = _embed_doc(cid, did, chunks, prog)
    if not chunks:
        msg = ("Kein Text gefunden - eingescannt? Für Scans und Fotos zuerst die Texterkennung herunterladen "
               "(Einstellungen → Bilder & LoRA oder hier oben), dann „Neu einlesen“."
               if res.get("missing") else "Kein Text gefunden.")
        _update_doc(cid, did, state="error", error=msg, stage="", pages=res.get("count"), chunks=0, chars=0,
                    ocr_pages=res.get("ocr", 0), ocr_missing=res.get("missing", 0), embedded=False)
        return
    _update_doc(cid, did, state="ready", progress=1, stage="", pages=res.get("count"), unit=res.get("unit") or "Seite",
                chunks=len(chunks), chars=chars, ocr_pages=res.get("ocr", 0), ocr_missing=res.get("missing", 0),
                embedded=embedded, indexed=_now())


def _embed_doc(cid: str, did: str, chunks: list[dict[str, Any]], prog: Callable[[float, str], None]) -> bool:
    try:
        vecs = []
        B = 8
        for k in range(0, len(chunks), B):
            if _cancel.is_set():
                return False
            prog(0.8 + 0.2 * k / len(chunks), f"Bedeutung erfassen ({k} von {len(chunks)} Abschnitten)")
            vecs.append(embed([c["t"] for c in chunks[k:k + B]]))
        arr = np.concatenate(vecs).astype(np.float16)
        np.save(_cdir(cid) / f"{did}.vec.npy", arr)
        with _lock:
            _CACHE.pop(cid, None)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Suchmodell: Abschnitte konnten nicht verarbeitet werden")
        return False


def embed_pending() -> int:
    """Nach dem Herunterladen des Suchmodells: bereits eingelesene Dateien nachträglich verarbeiten."""
    if not embed_ready():
        return 0
    n = 0
    for c in _read(KDIR / "collections.json", []):
        for d in docs(c["id"]):
            if d.get("state") == "ready" and not d.get("embedded") and d.get("chunks"):
                _update_doc(c["id"], d["id"], state="queued", stage="Wartet …", progress=0)
                _enqueue(c["id"], d["id"])
                n += 1
    return n


# --------------------------------------------------------------------------- Suche
_STOP = set("""der die das den dem des ein eine einer eines einem einen und oder aber auch als am an auf aus bei bin bis
bist da dann darum dass daß dein deine dem den denn der des dich dir doch du durch er es euch für hab habe haben hat
hatte ich ihr ihm ihn im in ist ja jetzt kann kein keine mal man mein mich mir mit nach nicht noch nun nur ob oder
sich sie sind so über um uns unser vom von vor war waren was weil welche welcher wenn wer wie wir wird wo zu zum zur
wurde wurden werden sein seine soll sollte gibt etwas welches dieser diese dieses darf dürfen muss müssen
kann können will wollen möchte möchten mag bitte gerne einfach viel viele genau the a an and or of to in is are was
were be been for on at by with from that this it as what which who how when where why do does did can could
""".split())


def _norm(tok: str) -> str:
    tok = tok.replace("ä", "a").replace("ö", "o").replace("ü", "u").replace("ß", "ss")
    if len(tok) >= 5:
        for suf in ("ungen", "ung", "heit", "keit", "lich", "isch", "en", "er", "es", "em", "e", "n", "s"):
            if tok.endswith(suf) and len(tok) - len(suf) >= 4:
                return tok[: -len(suf)]
    return tok


def tokens(text: str) -> list[str]:
    return [_norm(t) for t in re.findall(r"\w+", text.casefold()) if len(t) > 1 and t not in _STOP]


class _Index:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.items: list[dict[str, Any]] = []   # {did, name, p, t, unit}
        self.tf: list[Counter] = []
        self.df: Counter = Counter()
        self.lens: list[int] = []
        vecs: list[np.ndarray | None] = []
        for d in docs(cid):
            ch = chunks_of(cid, d["id"])
            if not ch:
                continue
            v = None
            vp = _cdir(cid) / f"{d['id']}.vec.npy"
            if vp.is_file():
                try:
                    v = np.load(vp).astype(np.float32)
                    if len(v) != len(ch):
                        v = None
                except (OSError, ValueError):
                    v = None
            for k, c in enumerate(ch):
                toks = tokens(d["name"].rsplit(".", 1)[0] + " " + c["t"])
                tf = Counter(toks)
                self.items.append({"did": d["id"], "name": d["name"], "p": c.get("p"), "t": c["t"],
                                   "unit": d.get("unit") or "Seite", "k": k})
                self.tf.append(tf)
                self.lens.append(len(toks))
                self.df.update(tf.keys())
                vecs.append(v[k] if v is not None else None)
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 1.0
        dim = next((x.shape[0] for x in vecs if x is not None), 0)
        self.vec = np.zeros((len(vecs), dim), dtype=np.float32) if dim else None
        self.has_vec = np.zeros(len(vecs), dtype=bool)
        if self.vec is not None:
            for i, x in enumerate(vecs):
                if x is not None:
                    self.vec[i] = x
                    self.has_vec[i] = True

    def bm25(self, q: list[str], k1: float = 1.4, b: float = 0.75) -> tuple[np.ndarray, np.ndarray]:
        """BM25-Punkte und Anteil der Suchwörter, die im Abschnitt vorkommen."""
        n = len(self.items)
        s = np.zeros(n, dtype=np.float32)
        hits = np.zeros(n, dtype=np.float32)
        terms = set(q)
        for t in terms:
            df = self.df.get(t, 0)
            if not df:
                continue
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            for i, tf in enumerate(self.tf):
                f = tf.get(t)
                if f:
                    s[i] += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * self.lens[i] / self.avg))
                    hits[i] += 1
        return s, hits / max(1, len(terms))


_CACHE: dict[str, tuple[float, _Index]] = {}


def _index_for(cid: str) -> _Index:
    stamp = 0.0
    try:
        stamp = (_cdir(cid) / "docs.json").stat().st_mtime
    except OSError:
        pass
    with _lock:
        hit = _CACHE.get(cid)
        if hit and hit[0] == stamp:
            return hit[1]
    idx = _Index(cid)
    with _lock:
        _CACHE[cid] = (stamp, idx)
    return idx


def search(cids: list[str], query: str, k: int = 6) -> list[dict[str, Any]]:
    """Die passendsten Abschnitte aus den Sammlungen. Ergebnis: [{cid, collection, did, name, page, unit, text, score}]"""
    query = (query or "").strip()
    if not query:
        return []
    q = tokens(query)
    qv = None
    pool: list[tuple[float, str, int, _Index]] = []
    for cid in dict.fromkeys(c for c in cids if isinstance(c, str) and ID_RE.match(c)):
        if not (KDIR / cid).is_dir():
            continue
        idx = _index_for(cid)
        if not idx.items:
            continue
        s, cover = idx.bm25(q)
        top = float(s.max()) if len(s) else 0.0
        bm = s / top if top > 0 else s
        use_vec = idx.vec is not None and bool(idx.has_vec.any()) and embed_ready()
        score: dict[int, float] = {}
        if use_vec:
            try:
                if qv is None:
                    qv = embed([query], query=True)[0]
                if qv.shape[0] == idx.vec.shape[1]:
                    sim = idx.vec @ qv
                    sim[~idx.has_vec] = 0
                    # Bedeutung zählt am meisten; Stichwörter geben einen Zuschlag (je mehr Suchwörter, desto mehr)
                    total = sim + 0.25 * bm * cover * cover  # Teiltreffer (ein allgemeines Wort) zählen wenig
                    for i in np.argsort(-total)[:40]:
                        if sim[i] > 0.25 or bm[i] > 0.5:
                            score[int(i)] = float(total[i])
                else:
                    use_vec = False
            except Exception:
                log.exception("Suche nach Bedeutung fehlgeschlagen - nur Stichwörter")
                use_vec = False
        if not use_vec:
            total = bm * (0.5 + 0.5 * cover)
            for i in np.argsort(-total)[:40]:
                if s[i] > 0 and bm[i] >= 0.2:
                    score[int(i)] = float(total[i])
        for i, sc in score.items():
            pool.append((sc, cid, i, idx))
    pool.sort(key=lambda x: -x[0])
    out = []
    seen: set[tuple[str, str, int]] = set()
    picked: list[set[str]] = []
    for sc, cid, i, idx in pool:
        it = idx.items[i]
        key = (cid, it["did"], it["k"])
        if key in seen:
            continue
        seen.add(key)
        words = set(idx.tf[i])
        # (fast) gleicher Abschnitt aus einer anderen Datei (Kopie, Scan desselben Dokuments): nur einmal
        if any(len(words & w) / max(1, len(words | w)) > 0.75 for w in picked):
            continue
        picked.append(words)
        out.append({"cid": cid, "collection": name_of(cid), "did": it["did"], "name": it["name"], "page": it["p"],
                    "unit": it["unit"], "text": it["t"], "score": round(sc, 3)})
        if len(out) >= k:
            break
    return out


def status() -> dict[str, Any]:
    miss, size = embed_missing()
    return {"embed": {"ready": not miss, "label": EMBED_LABEL, "missing_bytes": size, "license": "MIT"},
            "ocr": {"ready": ocr_ready(), "missing_bytes": imgtools.tool_status()["ocr"]["missing_bytes"]}}
