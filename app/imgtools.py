"""Bildwerkzeuge, die direkt im Webserver laufen (OpenVINO, ohne Zusatzprogramme):

* Hochskalieren ×2 / ×4 (Real-ESRGAN für Fotos, Real-ESRGAN AnimeVideo v3 für Zeichnungen), in Kacheln
* Gesichter verbessern (YOLO-Face findet die Gesichter, GFPGAN 1.4 oder CodeFormer verbessert sie)
* Hintergrund entfernen (BiRefNet lite)
* Text erkennen / OCR (PaddleOCR: Texterkennung v3 + lateinische Schrift v5, auch Umlaute)

Die Modelle (ONNX) werden beim ersten Gebrauch über die normale Download-Warteschlange geladen und
liegen in models/tools/. Sie werden bei Bedarf kompiliert und nach einigen Minuten ohne Nutzung
wieder aus dem Speicher entfernt.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageFilter

from .paths import CACHE_DIR, MODELS_DIR

log = logging.getLogger("imgtools")

TOOLS_DIR = MODELS_DIR / "tools"

FF = "facefusion/models-3.0.0"
OCR = "monkt/paddleocr-onnx"
# Datei -> (Repository, Pfad im Repository, Grösse in Bytes, Lizenz)
FILES: dict[str, tuple[str, str, int, str]] = {
    "esrgan_x2": (FF, "real_esrgan_x2_fp16.onnx", 36146329, "BSD-3-Clause"),
    "esrgan_x4": (FF, "real_esrgan_x4_fp16.onnx", 36144084, "BSD-3-Clause"),
    "anime_x4": ("Tomoali/realesr-animevideov3-onnx", "animevideov3_nchw_256x256_fp32.onnx", 2494775,
                 "BSD-3-Clause"),
    "yoloface": (FF, "yoloface_8n.onnx", 12659761, "GPL-3.0 (YOLOv8)"),
    "gfpgan": (FF, "gfpgan_1.4.onnx", 340299087, "Apache-2.0"),
    "codeformer": (FF, "codeformer.onnx", 376951650, "S-Lab (nur privat/nicht kommerziell)"),
    "birefnet": ("onnx-community/BiRefNet_lite-ONNX", "onnx/model_fp16.onnx", 114538221, "MIT"),
    "ocr_det": (OCR, "detection/v3/det.onnx", 2429873, "Apache-2.0"),
    "ocr_rec": (OCR, "languages/latin/rec.onnx", 7862832, "Apache-2.0"),
    "ocr_dict": (OCR, "languages/latin/dict.txt", 1634, "Apache-2.0"),
}

# Werkzeug -> benötigte Dateien
TOOLS: dict[str, dict[str, Any]] = {
    "upscale": {"label": "Hochskalieren (Foto)", "files": ["esrgan_x2", "esrgan_x4"]},
    "upscale_anime": {"label": "Hochskalieren (Zeichnung/Anime)", "files": ["anime_x4"]},
    "faces": {"label": "Gesichter verbessern (GFPGAN)", "files": ["yoloface", "gfpgan"]},
    "faces_codeformer": {"label": "Gesichter verbessern (CodeFormer)", "files": ["yoloface", "codeformer"]},
    "background": {"label": "Hintergrund entfernen", "files": ["birefnet"]},
    "ocr": {"label": "Text erkennen (OCR)", "files": ["ocr_det", "ocr_rec", "ocr_dict"]},
}

MAX_INPUT_PIXELS = 4096 * 4096   # Eingabe
MAX_OUTPUT_SIDE = 8192           # Ergebnis beim Hochskalieren


class Cancelled(Exception):
    pass


def file_path(key: str) -> Path:
    repo, name, _size, _lic = FILES[key]
    return TOOLS_DIR / repo.replace("/", "--") / name


def file_present(key: str) -> bool:
    p = file_path(key)
    try:
        return p.is_file() and p.stat().st_size >= FILES[key][2] * 0.98
    except OSError:
        return False


def tool_status() -> dict[str, Any]:
    out = {}
    for tid, t in TOOLS.items():
        missing = [k for k in t["files"] if not file_present(k)]
        out[tid] = {"label": t["label"], "ready": not missing,
                    "missing_bytes": sum(FILES[k][2] for k in missing),
                    "licenses": sorted({FILES[k][3] for k in t["files"]})}
    return out


def missing_downloads(tool: str) -> list[tuple[str, list[str], int]]:
    """Fehlende Dateien eines Werkzeugs, gruppiert nach Repository: [(repo, [dateien], bytes)]."""
    by_repo: dict[str, tuple[list[str], int]] = {}
    for k in TOOLS[tool]["files"]:
        if file_present(k):
            continue
        repo, name, size, _ = FILES[k]
        files, total = by_repo.get(repo, ([], 0))
        by_repo[repo] = (files + [name], total + size)
    return [(r, f, s) for r, (f, s) in by_repo.items()]


# --------------------------------------------------------------------------- OpenVINO-Modelle
_core: Any = None
_models: dict[str, tuple[Any, float]] = {}
_lock = threading.RLock()
_DEVICE = {"name": "AUTO"}


def set_device(dev: str) -> None:
    dev = (dev or "AUTO").upper()
    if dev != _DEVICE["name"]:
        _DEVICE["name"] = dev
        unload_all()


def available_devices() -> list[str]:
    try:
        return list(_get_core().available_devices)
    except Exception:  # noqa: BLE001
        return ["CPU"]


def _get_core() -> Any:
    global _core
    if _core is None:
        import openvino as ov
        _core = ov.Core()
        try:
            (CACHE_DIR / "openvino" / "tools").mkdir(parents=True, exist_ok=True)
            _core.set_property({"CACHE_DIR": str(CACHE_DIR / "openvino" / "tools")})
        except Exception:  # noqa: BLE001
            pass
    return _core


def _device() -> str:
    want = _DEVICE["name"]
    devs = available_devices()
    if want == "AUTO":
        return "GPU" if any(d.startswith("GPU") for d in devs) else "CPU"
    if want.startswith("GPU") and not any(d.startswith("GPU") for d in devs):
        return "CPU"
    return want


def _compiled(key: str, shape: list[int] | None = None) -> Any:
    """Kompiliertes Modell (zwischengespeichert). shape: feste Eingabegrösse für dynamische Modelle."""
    tag = key + (":" + "x".join(map(str, shape)) if shape else "")
    with _lock:
        hit = _models.get(tag)
        if hit:
            _models[tag] = (hit[0], time.time())
            return hit[0]
        if not file_present(key):
            raise RuntimeError("Das Modell für dieses Werkzeug fehlt noch – bitte zuerst herunterladen.")
        core = _get_core()
        model = core.read_model(str(file_path(key)))
        if shape:
            model.reshape({model.inputs[0].any_name: shape})
        dev = _device()
        try:
            cm = core.compile_model(model, dev)
        except Exception as exc:  # noqa: BLE001
            if dev == "CPU":
                raise
            log.warning("%s auf %s nicht möglich (%s) - nehme CPU", key, dev, exc)
            cm = core.compile_model(model, "CPU")
        _models[tag] = (cm, time.time())
        log.info("Werkzeug-Modell geladen: %s (%s)", tag, dev)
        return cm


def unload_idle(max_idle: float = 300) -> None:
    now = time.time()
    with _lock:
        for k in [k for k, (_m, t) in _models.items() if now - t > max_idle]:
            _models.pop(k, None)
            log.info("Werkzeug-Modell entladen: %s", k)


def unload_all() -> None:
    with _lock:
        _models.clear()


def _run(cm: Any, *inputs: Any) -> list[np.ndarray]:
    req = cm.create_infer_request()
    res = req.infer(list(inputs))
    return [np.asarray(res[o]) for o in cm.outputs]


Progress = Callable[[float, str], None]


def _check(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def limit_input(img: Image.Image) -> Image.Image:
    if img.width * img.height > MAX_INPUT_PIXELS:
        f = math.sqrt(MAX_INPUT_PIXELS / (img.width * img.height))
        img = img.resize((max(1, int(img.width * f)), max(1, int(img.height * f))), Image.LANCZOS)
    return img


def _split_alpha(img: Image.Image) -> tuple[Image.Image, Image.Image | None]:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        alpha = rgba.getchannel("A")
        if alpha.getextrema()[0] < 255:
            return rgba.convert("RGB"), alpha
        return rgba.convert("RGB"), None
    return img.convert("RGB"), None


# --------------------------------------------------------------------------- Hochskalieren
def _sr_tiles(rgb: np.ndarray, key: str, scale: int, progress: Progress, cancel: threading.Event | None,
              p0: float = 0.0, p1: float = 1.0) -> np.ndarray:
    """Hochskalieren in Kacheln (feste Grösse 256, 16 Pixel Überlappung, damit keine Kanten entstehen)."""
    T, PAD = 256, 16
    core = T - 2 * PAD
    h, w = rgb.shape[:2]
    cm = _compiled(key, None if key == "anime_x4" else [1, 3, T, T])
    ny, nx = math.ceil(h / core), math.ceil(w / core)
    # Rand spiegeln, damit jede Kachel volle Grösse hat
    padded = np.pad(rgb, ((PAD, ny * core - h + PAD), (PAD, nx * core - w + PAD), (0, 0)), mode="reflect"
                    if min(h, w) > PAD else "edge")
    out = np.zeros((h * scale, w * scale, 3), dtype=np.uint8)
    req = cm.create_infer_request()
    total, n = ny * nx, 0
    for ty in range(ny):
        for tx in range(nx):
            _check(cancel)
            y0, x0 = ty * core, tx * core
            tile = padded[y0:y0 + T, x0:x0 + T].astype(np.float32) / 255.0
            inp = np.ascontiguousarray(tile.transpose(2, 0, 1)[None])
            res = req.infer([inp])
            o = np.asarray(res[cm.outputs[0]])[0].transpose(1, 2, 0)
            o = np.clip(o * 255.0 + 0.5, 0, 255).astype(np.uint8)
            ch, cw = min(core, h - y0), min(core, w - x0)
            out[y0 * scale:(y0 + ch) * scale, x0 * scale:(x0 + cw) * scale] = \
                o[PAD * scale:(PAD + ch) * scale, PAD * scale:(PAD + cw) * scale]
            n += 1
            progress(p0 + (p1 - p0) * n / total, f"Kachel {n} von {total}")
    return out


def upscale(img: Image.Image, scale: int = 4, style: str = "photo", progress: Progress = lambda p, s: None,
            cancel: threading.Event | None = None) -> Image.Image:
    scale = 2 if int(scale) == 2 else 4
    img = limit_input(img)
    if max(img.width, img.height) * scale > MAX_OUTPUT_SIDE:
        f = MAX_OUTPUT_SIDE / (max(img.width, img.height) * scale)
        img = img.resize((max(1, int(img.width * f)), max(1, int(img.height * f))), Image.LANCZOS)
    rgb, alpha = _split_alpha(img)
    arr = np.asarray(rgb)
    if style == "anime":
        out = _sr_tiles(arr, "anime_x4", 4, progress, cancel)
        res = Image.fromarray(out)
        if scale == 2:
            res = res.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    else:
        out = _sr_tiles(arr, "esrgan_x2" if scale == 2 else "esrgan_x4", scale, progress, cancel)
        res = Image.fromarray(out)
    if alpha is not None:
        res.putalpha(alpha.resize(res.size, Image.LANCZOS))
    return res


# --------------------------------------------------------------------------- Gesichter
FFHQ_512 = np.array([[0.37691676, 0.46864664], [0.62285697, 0.46912813], [0.50123859, 0.61331904],
                     [0.39308822, 0.72541100], [0.61150205, 0.72490465]], dtype=np.float64) * 512


def detect_faces(rgb: np.ndarray, min_score: float = 0.5) -> list[dict[str, Any]]:
    """Gesichter finden (YOLOv8-Face, 640 × 640). Ergebnis: [{box: [x1,y1,x2,y2], score, kps: 5 × 2}]."""
    h, w = rgb.shape[:2]
    f = min(640 / w, 640 / h)
    rw, rh = max(1, round(w * f)), max(1, round(h * f))
    small = np.asarray(Image.fromarray(rgb).resize((rw, rh), Image.BILINEAR))
    canvas = np.zeros((640, 640, 3), dtype=np.float32)
    canvas[:rh, :rw] = small[:, :, ::-1]  # das Modell erwartet BGR
    inp = np.ascontiguousarray((canvas / 255.0).transpose(2, 0, 1)[None])
    det = _run(_compiled("yoloface"), inp)[0][0].T  # 8400 × 20
    keep = det[:, 4] > min_score
    det = det[keep]
    if not len(det):
        return []
    rx, ry = w / rw, h / rh
    boxes = np.stack([(det[:, 0] - det[:, 2] / 2) * rx, (det[:, 1] - det[:, 3] / 2) * ry,
                      (det[:, 0] + det[:, 2] / 2) * rx, (det[:, 1] + det[:, 3] / 2) * ry], axis=1)
    kps = det[:, 5:].reshape(-1, 5, 3)[:, :, :2] * np.array([rx, ry])
    order = _nms(boxes, det[:, 4], 0.4)
    return [{"box": boxes[i].tolist(), "score": float(det[i, 4]), "kps": kps[i]} for i in order]


def _nms(boxes: np.ndarray, scores: np.ndarray, thr: float) -> list[int]:
    order = list(np.argsort(-scores))
    keep: list[int] = []
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    while order:
        i = order.pop(0)
        keep.append(int(i))
        rest = []
        for j in order:
            xx1, yy1 = max(boxes[i, 0], boxes[j, 0]), max(boxes[i, 1], boxes[j, 1])
            xx2, yy2 = min(boxes[i, 2], boxes[j, 2]), min(boxes[i, 3], boxes[j, 3])
            inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
            if inter / (area[i] + area[j] - inter + 1e-9) < thr:
                rest.append(j)
        order = rest
    return keep


def _similarity(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """Ähnlichkeitstransformation (Drehung, Grösse, Verschiebung) src -> dst, als 2 × 3-Matrix (Umeyama)."""
    n = src.shape[0]
    mu_s, mu_d = src.mean(0), dst.mean(0)
    s, d = src - mu_s, dst - mu_d
    cov = d.T @ s / n
    u, sig, vt = np.linalg.svd(cov)
    e = np.eye(2)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        e[1, 1] = -1
    r = u @ e @ vt
    var = (s ** 2).sum() / n
    c = np.trace(np.diag(sig) @ e) / var
    t = mu_d - c * r @ mu_s
    return np.hstack([c * r, t[:, None]])


def _inv(m: np.ndarray) -> np.ndarray:
    full = np.vstack([m, [0, 0, 1]])
    return np.linalg.inv(full)[:2]


def _warp(img: Image.Image, m_out_to_in: np.ndarray, size: tuple[int, int], resample: int = Image.BICUBIC) -> Image.Image:
    a = m_out_to_in
    return img.transform(size, Image.AFFINE, (a[0, 0], a[0, 1], a[0, 2], a[1, 0], a[1, 1], a[1, 2]),
                         resample=resample)


def _box_mask(size: int = 512, blur: float = 0.3, pad: tuple[float, float, float, float] = (0, 0, 0, 0)) -> Image.Image:
    """Weiche Maske für das Zurücksetzen des verbesserten Gesichts (wie bei FaceFusion)."""
    b = int(size * blur * 0.5)
    m = np.ones((size, size), dtype=np.float32)
    t, r, bo, le = (int(size * p / 100) for p in pad)
    m[:max(b, t), :] = 0
    m[-max(b, bo):, :] = 0
    m[:, :max(b, le)] = 0
    m[:, -max(b, r):] = 0
    im = Image.fromarray((m * 255).astype(np.uint8))
    if b > 0:
        im = im.filter(ImageFilter.GaussianBlur(b * 0.25))
    return im


def enhance_faces(img: Image.Image, model: str = "gfpgan", blend: float = 0.8, fidelity: float = 0.7,
                  progress: Progress = lambda p, s: None, cancel: threading.Event | None = None,
                  p0: float = 0.0, p1: float = 1.0) -> tuple[Image.Image, int]:
    """Alle Gesichter im Bild verbessern. Ergebnis: (Bild, Anzahl Gesichter)."""
    key = "codeformer" if model == "codeformer" else "gfpgan"
    img = limit_input(img)
    rgb_img, alpha = _split_alpha(img)
    rgb = np.asarray(rgb_img)
    progress(p0, "Gesichter suchen")
    faces = detect_faces(rgb)
    if not faces:
        return img, 0
    cm = _compiled(key)
    mask = _box_mask()
    out = rgb_img.copy()
    for n, fc in enumerate(faces, 1):
        _check(cancel)
        m = _similarity(np.asarray(fc["kps"], dtype=np.float64), FFHQ_512)  # Bild -> 512er-Ausschnitt
        crop = np.asarray(_warp(out, _inv(m), (512, 512))).astype(np.float32)
        x = ((crop / 255.0 - 0.5) / 0.5).transpose(2, 0, 1)[None]
        inputs = [np.ascontiguousarray(x)]
        if key == "codeformer":
            inputs.append(np.array(max(0.0, min(1.0, fidelity)), dtype=np.float64))
        y = _run(cm, *inputs)[0][0]
        y = ((np.clip(y, -1, 1) + 1) / 2).transpose(1, 2, 0) * 255.0
        face = Image.fromarray(np.clip(y + 0.5, 0, 255).astype(np.uint8))
        # nur den Bereich ums Gesicht zurückrechnen
        corners = np.array([[0, 0, 1], [512, 0, 1], [0, 512, 1], [512, 512, 1]], dtype=np.float64) @ _inv(m).T
        x1, y1 = np.floor(corners.min(0)).astype(int)
        x2, y2 = np.ceil(corners.max(0)).astype(int)
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(out.width, x2), min(out.height, y2)
        if x2 - x1 < 2 or y2 - y1 < 2:
            continue
        shift = m.copy()  # Ausschnitt-Koordinaten (x1, y1) -> 512er
        shift[:, 2] += m[:, 0] * x1 + m[:, 1] * y1
        back = _warp(face, shift, (x2 - x1, y2 - y1))
        bmask = _warp(mask, shift, (x2 - x1, y2 - y1), Image.BILINEAR)
        if blend < 1:
            bmask = bmask.point(lambda v: int(v * max(0.0, blend)))
        region = out.crop((x1, y1, x2, y2))
        region.paste(back, (0, 0), bmask)
        out.paste(region, (x1, y1))
        progress(p0 + (p1 - p0) * n / len(faces), f"Gesicht {n} von {len(faces)}")
    if alpha is not None:
        out.putalpha(alpha)
    return out, len(faces)


# --------------------------------------------------------------------------- Hintergrund
def remove_background(img: Image.Image, progress: Progress = lambda p, s: None,
                      cancel: threading.Event | None = None) -> Image.Image:
    img = limit_input(img)
    rgb, _alpha = _split_alpha(img)
    progress(0.1, "Motiv erkennen")
    x = np.asarray(rgb.resize((1024, 1024), Image.BILINEAR)).astype(np.float32) / 255.0
    x = (x - np.array([0.485, 0.456, 0.406], dtype=np.float32)) / np.array([0.229, 0.224, 0.225], dtype=np.float32)
    _check(cancel)
    y = _run(_compiled("birefnet"), np.ascontiguousarray(x.transpose(2, 0, 1)[None]))[0][0, 0]
    if y.min() < 0 or y.max() > 1:  # Logits -> Wahrscheinlichkeit
        y = 1 / (1 + np.exp(-y))
    progress(0.9, "Freistellen")
    mask = Image.fromarray(np.clip(y * 255 + 0.5, 0, 255).astype(np.uint8)).resize(rgb.size, Image.BILINEAR)
    out = rgb.convert("RGBA")
    out.putalpha(mask)
    return out


def flatten(img: Image.Image, color: str) -> Image.Image:
    """Freigestelltes Bild auf eine Farbe setzen (#rrggbb)."""
    try:
        c = tuple(int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        c = (255, 255, 255)
    bg = Image.new("RGB", img.size, c)
    bg.paste(img, (0, 0), img.getchannel("A") if img.mode == "RGBA" else None)
    return bg


# --------------------------------------------------------------------------- OCR
def _components(mask: np.ndarray, prob: np.ndarray) -> list[dict[str, Any]]:
    """Zusammenhängende Flächen einer Binärmaske (Zeilen-Läufe + Union-Find)."""
    h, w = mask.shape
    parent: list[int] = []

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    runs: list[tuple[int, int, int, int]] = []  # (y, x0, x1, label)
    prev: list[tuple[int, int, int]] = []       # (x0, x1, label) der Zeile davor
    for y in range(h):
        row = mask[y]
        if not row.any():
            prev = []
            continue
        d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
        starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
        cur: list[tuple[int, int, int]] = []
        j = 0
        for x0, x1 in zip(starts.tolist(), ends.tolist()):
            lab = -1
            while j < len(prev) and prev[j][1] < x0:  # 4er-Nachbarschaft reicht für Textflächen
                j += 1
            k = j
            while k < len(prev) and prev[k][0] < x1:
                pl = find(prev[k][2])
                if lab < 0:
                    lab = pl
                elif pl != lab:
                    parent[pl] = lab
                k += 1
            if lab < 0:
                lab = len(parent)
                parent.append(lab)
            cur.append((x0, x1, lab))
            runs.append((y, x0, x1, lab))
        prev = cur
    comps: dict[int, list[float]] = {}
    for y, x0, x1, lab in runs:
        r = find(lab)
        c = comps.get(r)
        s = float(prob[y, x0:x1].sum())
        if c is None:
            comps[r] = [x0, y, x1, y + 1, x1 - x0, s]
        else:
            c[0], c[1], c[2], c[3] = min(c[0], x0), min(c[1], y), max(c[2], x1), max(c[3], y + 1)
            c[4] += x1 - x0
            c[5] += s
    return [{"box": c[:4], "n": c[4], "score": c[5] / max(1, c[4])} for c in comps.values()]


def _text_boxes(rgb: np.ndarray, progress: Progress) -> list[list[int]]:
    h, w = rgb.shape[:2]
    f = min(1.0, 1536 / max(h, w)) if max(h, w) > 1536 else 1.0
    if min(h, w) * f < 64:
        f = 64 / min(h, w)
    nh, nw = max(32, int(round(h * f / 32)) * 32), max(32, int(round(w * f / 32)) * 32)
    im = np.asarray(Image.fromarray(rgb).resize((nw, nh), Image.BILINEAR)).astype(np.float32)[:, :, ::-1] / 255.0
    im = (im - np.array([0.485, 0.456, 0.406], dtype=np.float32)) / np.array([0.229, 0.224, 0.225], dtype=np.float32)
    prob = _run(_compiled("ocr_det"), np.ascontiguousarray(im.transpose(2, 0, 1)[None]))[0][0, 0]
    progress(0.3, "Textstellen gefunden")
    mask = prob > 0.3
    sx, sy = w / nw, h / nh
    boxes = []
    for c in _components(mask, prob):
        x0, y0, x1, y1 = c["box"]
        bw, bh = x1 - x0, y1 - y0
        if min(bw, bh) < 3 or c["score"] < 0.6:
            continue
        d = bw * bh * 1.6 / (2 * (bw + bh))  # „unclip“: Fläche wieder auf die ganze Schrift vergrössern
        boxes.append([max(0, int((x0 - d) * sx)), max(0, int((y0 - d) * sy)),
                      min(w, int(math.ceil((x1 + d) * sx))), min(h, int(math.ceil((y1 + d) * sy)))])
    return boxes


def _load_dict() -> list[str]:
    chars = file_path("ocr_dict").read_text(encoding="utf-8").splitlines()
    return [c for c in chars] + [" "]


def ocr(img: Image.Image, progress: Progress = lambda p, s: None, cancel: threading.Event | None = None) -> dict[str, Any]:
    """Text im Bild erkennen. Ergebnis: {"text", "lines": [{text, box, score}]}"""
    img = limit_input(img)
    rgb = np.asarray(_split_alpha(img)[0])
    progress(0.05, "Textstellen suchen")
    boxes = _text_boxes(rgb, progress)
    chars = _load_dict()
    cm = _compiled("ocr_rec")
    req = cm.create_infer_request()
    found = []
    for i, (x0, y0, x1, y1) in enumerate(boxes, 1):
        _check(cancel)
        crop = Image.fromarray(rgb[y0:y1, x0:x1])
        if crop.height > crop.width * 1.5:  # senkrechter Text
            crop = crop.rotate(90, expand=True)
        nw = max(16, min(3200, int(math.ceil(48 * crop.width / max(1, crop.height)))))
        x = np.asarray(crop.resize((nw, 48), Image.BILINEAR)).astype(np.float32)[:, :, ::-1] / 255.0
        x = (x - 0.5) / 0.5
        y = np.asarray(req.infer([np.ascontiguousarray(x.transpose(2, 0, 1)[None])])[cm.outputs[0]])[0]
        idx, conf = y.argmax(1), y.max(1)
        text, scores, last = [], [], 0
        for k, c in zip(idx.tolist(), conf.tolist()):
            if k != 0 and k != last and k - 1 < len(chars):
                text.append(chars[k - 1])
                scores.append(c)
            last = k
        t = "".join(text).strip()
        if t:
            found.append({"text": t, "box": [x0, y0, x1, y1], "score": round(float(np.mean(scores)), 3)})
        if i % 4 == 0:
            progress(0.3 + 0.7 * i / max(1, len(boxes)), f"Zeile {i} von {len(boxes)}")
    return {"text": _reading_order(found), "lines": found}


def _reading_order(items: list[dict[str, Any]]) -> str:
    """Erkannte Stücke zu Zeilen zusammensetzen (oben -> unten, links -> rechts)."""
    items = sorted(items, key=lambda it: (it["box"][1] + it["box"][3]) / 2)
    lines: list[list[dict[str, Any]]] = []
    for it in items:
        y0, y1 = it["box"][1], it["box"][3]
        for ln in lines:
            ly0 = sum(i["box"][1] for i in ln) / len(ln)
            ly1 = sum(i["box"][3] for i in ln) / len(ln)
            ov = min(y1, ly1) - max(y0, ly0)
            if ov > 0.5 * min(y1 - y0, ly1 - ly0):
                ln.append(it)
                break
        else:
            lines.append([it])
    out = []
    prev_bottom, prev_h = None, None
    for ln in lines:
        ln.sort(key=lambda i: i["box"][0])
        top = min(i["box"][1] for i in ln)
        hgt = max(i["box"][3] - i["box"][1] for i in ln)
        if prev_bottom is not None and top - prev_bottom > 0.9 * max(hgt, prev_h or 0):
            out.append("")  # Absatz
        parts = [ln[0]["text"]]
        for a, b in zip(ln, ln[1:]):
            gap = b["box"][0] - a["box"][2]
            parts.append(("   " if gap > 2.5 * hgt else " ") + b["text"])
        out.append("".join(parts))
        prev_bottom, prev_h = max(i["box"][3] for i in ln), hgt
    return "\n".join(out)
