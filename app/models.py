"""Lokale Modelle finden und beschreiben (GGUF + OpenVINO IR)."""
from __future__ import annotations

import json
import logging
import re
import shutil
import struct
from pathlib import Path
from typing import Any

from . import config, sdcpp
from .paths import GGUF_DIR, MODELS_DIR, OV_DIR

log = logging.getLogger("localai.models")

DOWNLOAD_MARKER = ".localai-download"
META_FILE = "localai.json"

PART_RE = re.compile(r"^(?P<base>.+)-(?P<idx>\d{5})-of-(?P<cnt>\d{5})\.gguf$", re.I)
QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])(UD-)?(I?Q\d(?:_[A-Z0-9]+)*|TQ\d_\d|MXFP4(?:_MOE)?|F16|F32|BF16|FP16|FP8)(?![A-Za-z0-9])",
    re.I)

GB = 1024 ** 3


def quant_from_name(name: str) -> str:
    m = None
    for m in QUANT_RE.finditer(name):
        pass  # letzter Treffer im Namen ist meist die Quantisierung
    if not m:
        return "?"
    return (m.group(1) or "").upper() + m.group(2).upper()


def is_mmproj(name: str) -> bool:
    return "mmproj" in name.lower()


def is_aux(path: str) -> bool:
    """Zusatzdateien, die kein eigenstaendiges Chatmodell sind (z. B. MTP-/Draft-Koepfe)."""
    p = path.replace("\\", "/").lower()
    name = p.rsplit("/", 1)[-1]
    return name.startswith(("mtp-", "mtp_")) or "/mtp/" in "/" + p or name.startswith(("draft-", "eagle-"))


# --------------------------------------------------------------------------- GGUF-Metadaten
_GGUF_SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
_meta_cache: dict[tuple[str, float], dict[str, Any]] = {}


_NUMBERED = ("transformer_blocks", "blocks", "layers", "double_blocks", "single_blocks", "joint_blocks",
             "noise_refiner", "context_refiner")


def gguf_metadata(path: Path) -> dict[str, Any]:
    """Wichtige Metadaten aus dem GGUF-Header lesen (Architektur, Layer, Kontext, Parameterzahl)."""
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return {}
    if key in _meta_cache:
        return _meta_cache[key]
    wanted_suffix = (".block_count", ".context_length", "general.architecture", "general.name",
                     "general.size_label", ".expert_count", ".expert_used_count", "general.type")
    out: dict[str, Any] = {}
    n_params = n_expert = 0
    tensors_ok = False
    has_tok = False
    prefixes: set[str] = set()
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            version = struct.unpack("<I", f.read(4))[0]
            if version < 2:
                return {}
            n_tensors, kv_count = struct.unpack("<QQ", f.read(16))

            def read_str() -> str:
                (n,) = struct.unpack("<Q", f.read(8))
                return f.read(n).decode("utf-8", "replace")

            def read_val(t: int) -> Any:
                if t in _GGUF_SCALARS:
                    fmt = _GGUF_SCALARS[t]
                    return struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
                if t == 8:
                    return read_str()
                if t == 9:
                    at, n = struct.unpack("<IQ", f.read(12))
                    if at in _GGUF_SCALARS:
                        f.seek(struct.calcsize(_GGUF_SCALARS[at]) * n, 1)
                    elif at == 8:
                        for _ in range(n):
                            (ln,) = struct.unpack("<Q", f.read(8))
                            f.seek(ln, 1)
                    else:
                        for _ in range(n):
                            read_val(at)
                    return None
                raise ValueError(f"GGUF-Typ {t}")

            for _ in range(min(kv_count, 100000)):
                k = read_str()
                (t,) = struct.unpack("<I", f.read(4))
                v = read_val(t)
                if k.endswith(wanted_suffix):
                    out[k] = v
                if k.startswith("tokenizer.ggml."):
                    has_tok = True
            # Tensor-Liste: Parameter zählen (Experten-Tensoren getrennt, für "aktive Parameter" bei MoE)
            for _ in range(min(n_tensors, 1_000_000)):
                name = read_str()
                (nd,) = struct.unpack("<I", f.read(4))
                dims = struct.unpack(f"<{nd}Q", f.read(8 * nd)) if nd else ()
                f.seek(12, 1)  # Typ (u32) + Offset (u64)
                cnt = 1
                for d in dims:
                    cnt *= d
                n_params += cnt
                if "_exps" in name:
                    n_expert += cnt
                if len(prefixes) < 400:  # Bild-/Videomodelle erkennen (z. B. "model.diffusion_model")
                    parts = name.split(".")
                    for pp in ([parts, parts[2:]] if name.startswith("model.diffusion_model.") else [parts]):
                        if not pp:
                            continue
                        prefixes.add(pp[0])  # auch ohne "model.diffusion_model." (gleiche Erkennung)
                        if len(pp) > 2 and not (pp[1].isdigit() and pp[0] in _NUMBERED):
                            prefixes.add(pp[0] + "." + pp[1])
            tensors_ok = True
    except Exception as exc:  # noqa: BLE001
        log.debug("GGUF-Metadaten nicht lesbar (%s): %s", path, exc)
    arch = out.get("general.architecture", "")
    res = {
        "architecture": arch,
        "name": out.get("general.name", ""),
        "type": out.get("general.type", ""),
        "size_label": out.get("general.size_label", ""),
        "block_count": out.get(f"{arch}.block_count"),
        "context_length": out.get(f"{arch}.context_length"),
        "expert_count": out.get(f"{arch}.expert_count"),
        "expert_used_count": out.get(f"{arch}.expert_used_count"),
        "n_params": n_params if tensors_ok else None,
        "n_expert_params": n_expert if tensors_ok else None,
        "has_tokenizer": has_tok,
        "tensor_prefixes": sorted(prefixes),
    }
    _meta_cache[key] = res
    return res


# --------------------------------------------------------------------------- Parameterzahl
_P_MOE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)B[-_.]?A(\d+(?:\.\d+)?)B(?![A-Za-z0-9])", re.I)
_P_MIX = re.compile(r"(?<![A-Za-z0-9.])(\d+)x(\d+(?:\.\d+)?)B(?![A-Za-z0-9])", re.I)
_P_ONE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)([BM])(?![A-Za-z0-9])", re.I)


# Bekannte Modelle ohne Grösse im Namen
_KNOWN_PARAMS = ((re.compile(r"phi-?3(\.5)?-mini|phi-?4-mini", re.I), 3.8), (re.compile(r"phi-?3(\.5)?-medium", re.I), 14.0),
                 (re.compile(r"phi-?4(?![\w.-]*mini)(?!\d)", re.I), 14.7), (re.compile(r"phi-?3(\.5)?-small", re.I), 7.4))
_P_EFF = re.compile(r"(?<![A-Za-z0-9.])E(\d+(?:\.\d+)?)B(?![A-Za-z0-9])")  # Gemma 3n/4 "E2B" (effektiv)


def params_from_name(name: str) -> dict[str, Any] | None:
    """Parameterzahl (in Milliarden) aus dem Namen lesen, z. B. 'Qwen3-30B-A3B' -> 30 / aktiv 3."""
    name = name or ""
    m = _P_MOE.search(name)
    if m:
        return {"total": float(m.group(1)), "active": float(m.group(2)), "moe": True, "approx": False}
    m = _P_MIX.search(name)
    if m:
        n, e = int(m.group(1)), float(m.group(2))
        # z. B. Mixtral 8x7B: geteilte Attention -> real ca. 47B gesamt, 13B aktiv
        return {"total": round(n * e * 0.83, 1), "active": round(2 * e * 0.93, 1), "moe": True, "approx": True}
    for m in _P_ONE.finditer(name):
        v = float(m.group(1)) / (1000 if m.group(2).upper() == "M" else 1)
        if 0.01 <= v <= 3000:
            return {"total": v, "active": None, "moe": False, "approx": False}
    m = _P_EFF.search(name)
    if m:
        return {"total": float(m.group(1)), "active": None, "moe": False, "approx": True}
    for rx, v in _KNOWN_PARAMS:
        if rx.search(name):
            return {"total": v, "active": None, "moe": False, "approx": True}
    return None


def params_from_config(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Parameterzahl grob aus der config.json eines Transformers-Modells schätzen (OpenVINO)."""
    c = cfg.get("text_config") or cfg
    try:
        h = int(c["hidden_size"])
        layers = int(c["num_hidden_layers"])
        vocab = int(c.get("vocab_size") or cfg.get("vocab_size") or 32000)
        heads = int(c.get("num_attention_heads") or max(1, h // 128))
        kv = int(c.get("num_key_value_heads") or heads)
        hd = int(c.get("head_dim") or h // heads)
        inter = int(c.get("intermediate_size") or 4 * h)
    except (KeyError, TypeError, ValueError):
        return None
    attn = h * heads * hd * 2 + h * kv * hd * 2
    n_exp = int(c.get("num_experts") or c.get("num_local_experts") or c.get("n_routed_experts") or 0)
    used = int(c.get("num_experts_per_tok") or c.get("num_experts_per_token") or 0)
    if n_exp and used:
        mi = int(c.get("moe_intermediate_size") or inter)
        shared = 3 * h * int(c.get("shared_expert_intermediate_size") or 0)
        mlp_total = n_exp * 3 * h * mi + shared
        mlp_active = used * 3 * h * mi + shared
    else:
        mlp_total = mlp_active = 3 * h * inter
    emb = vocab * h * (1 if cfg.get("tie_word_embeddings", c.get("tie_word_embeddings", False)) else 2)
    total = (layers * (attn + mlp_total) + emb) / 1e9
    active = (layers * (attn + mlp_active) + emb) / 1e9
    return {"total": round(total, 2), "active": round(active, 2) if n_exp and used else None,
            "moe": bool(n_exp and used), "approx": True}


# --------------------------------------------------------------------------- OpenVINO-Metadaten
def ov_quant_info(model_dir: Path) -> dict[str, Any]:
    """Quantisierung aus rt_info der openvino_model.xml lesen (steht am Dateiende)."""
    return ov_quant_info_file(model_dir / "openvino_model.xml")


def ov_quant_info_file(xml: Path) -> dict[str, Any]:
    model_dir = xml.parent
    info: dict[str, Any] = {"mode": "", "group_size": None, "label": "?", "npu": "unknown"}
    text = ""
    try:
        size = xml.stat().st_size
        with open(xml, "rb") as f:
            f.seek(max(0, size - 400_000))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        pass
    m = re.search(r"<weight_compression>.*?</weight_compression>", text, re.S)
    if m:
        block = m.group(0)
        mm = re.search(r'<mode value="([^"]+)"', block)
        gm = re.search(r'<group_size value="(-?\d+)"', block)
        info["mode"] = mm.group(1) if mm else ""
        info["group_size"] = int(gm.group(1)) if gm else None
    name = model_dir.name.lower()
    mode = info["mode"].lower()
    if mode:
        label = mode.replace("_", " ").upper()
        if info["group_size"] == -1:
            label += " (kanalweise)"
        elif info["group_size"]:
            label += f" (Gruppe {info['group_size']})"
        info["label"] = label
    else:
        for q in ("int4", "int8", "fp16", "fp32", "nf4"):
            if q in name:
                info["label"] = q.upper() + (" (cw)" if "-cw" in name else "")
                break
    info["npu"] = npu_rating(info["mode"], info["group_size"], name)
    return info


def npu_rating(mode: str, group_size: int | None, name: str) -> str:
    """'good' = INT4 symmetrisch kanalweise, 'ok' = INT4 symmetrisch gruppiert / fp16, 'bad' = asymmetrisch."""
    mode = (mode or "").lower()
    name = name.lower()
    if mode:
        if mode == "int4_sym" and group_size == -1:
            return "good"
        if mode in ("int4_sym", "int8_sym") or "fp16" in mode:
            return "ok"
        return "bad"
    if "int4-cw" in name or "int4_cw" in name:
        return "good"
    if "int4" in name or "nf4" in name:
        return "bad"
    if "int8" in name or "fp16" in name:
        return "ok"
    return "unknown"


NPU_TEXT = {
    "good": "NPU-tauglich (INT4 symmetrisch, kanalweise)",
    "ok": "NPU möglich, aber nicht optimal (empfohlen: INT4 symmetrisch kanalweise, z. B. \"int4-cw\")",
    "bad": "Für die NPU ungeeignet (asymmetrische Quantisierung) - besser CPU oder GPU",
    "unknown": "NPU-Tauglichkeit unbekannt",
}


# --------------------------------------------------------------------------- Scan
def _dir_size(p: Path) -> int:
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file() and ".cache" not in f.parts:
                total += f.stat().st_size
        except OSError:
            pass
    return total


def _repo_label(folder: Path, base: Path) -> str:
    meta = folder / META_FILE
    if meta.exists():
        try:
            return json.loads(meta.read_text(encoding="utf-8")).get("repo") or folder.name
        except (OSError, ValueError):
            pass
    rel = folder.relative_to(base).parts
    return rel[0].replace("--", "/", 1) if rel else folder.name


IMAGE_CLASS_LABELS = {
    "LatentConsistencyModelPipeline": "LCM (Stable Diffusion, sehr schnell)",
    "StableDiffusionPipeline": "Stable Diffusion",
    "StableDiffusionXLPipeline": "Stable Diffusion XL",
    "StableDiffusion3Pipeline": "Stable Diffusion 3",
    "FluxPipeline": "FLUX",
    "LTXPipeline": "LTX-Video (Text → Video)",
    "LTXImageToVideoPipeline": "LTX-Video (Bild → Video)",
}


def _ov_name_quant(name: str) -> str:
    n = name.lower()
    for q in ("int4", "int8", "fp16", "fp32", "nf4"):
        if q in n:
            return q.upper()
    return "?"


def scan() -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    GGUF_DIR.mkdir(parents=True, exist_ok=True)
    OV_DIR.mkdir(parents=True, exist_ok=True)

    # ---- GGUF
    for top in sorted(p for p in GGUF_DIR.iterdir() if p.is_dir()):
        if (top / DOWNLOAD_MARKER).exists():
            continue
        files = [f for f in top.rglob("*.gguf") if ".cache" not in f.parts]
        mmprojs = [f for f in files if is_mmproj(f.name)]
        groups: dict[str, list[Path]] = {}
        for f in files:
            if is_mmproj(f.name) or is_aux(f.relative_to(top).as_posix()):
                continue
            m = PART_RE.match(f.name)
            key = str(f.parent / m.group("base")) if m else str(f)
            groups.setdefault(key, []).append(f)
        repo = _repo_label(top, GGUF_DIR)
        for key, parts in sorted(groups.items()):
            parts.sort()
            first = parts[0]
            m = PART_RE.match(first.name)
            complete = True
            if m:
                complete = len(parts) == int(m.group("cnt"))
            size = sum(p.stat().st_size for p in parts)
            meta = gguf_metadata(first)
            name = m.group("base") if m else first.stem
            # Parameter über alle Teildateien zählen (jede Teildatei hat ihre eigene Tensor-Liste)
            metas = [meta] + [gguf_metadata(x) for x in parts[1:]]
            pinfo = None
            if all(x.get("n_params") for x in metas):
                total = sum(x["n_params"] for x in metas)
                exp = sum(x.get("n_expert_params") or 0 for x in metas)
                ec, eu = meta.get("expert_count"), meta.get("expert_used_count")
                active = (total - exp + exp * eu / ec) if exp and ec and eu else None
                pinfo = {"total": round(total / 1e9, 2), "active": round(active / 1e9, 2) if active else None,
                         "moe": bool(active), "approx": False}
            pinfo = pinfo or params_from_name(name) or params_from_name(repo)
            diff = sdcpp.classify(meta, first.name, repo)
            if diff:
                fam = diff["family"]
                comps = sdcpp.components_for(fam)
                extra = sum(c["size"] for c in comps)
                missing = sum(c["size"] for c in comps if not c["present"])
                models.append({
                    "id": "gguf:" + first.relative_to(GGUF_DIR).as_posix(),
                    "format": "gguf",
                    "kind": diff["mode"],
                    "sd_family": fam,
                    "sd_supported": fam is not None,
                    "sd_unsupported_text": "" if fam else sdcpp.UNSUPPORTED_TEXT,
                    "image_class": sdcpp.FAMILIES[fam]["label"] if fam else "",
                    "components": comps,
                    "components_missing": missing,
                    "name": name,
                    "repo": repo,
                    "path": str(first),
                    "folder": str(top),
                    "files": [str(p) for p in parts],
                    "parts": len(parts),
                    "complete": complete,
                    "quant": quant_from_name(first.name),
                    "size": size + extra,
                    "model_size": size,
                    "mmproj": None,
                    "mmproj_size": 0,
                    "layers": None,
                    "context_max": None,
                    "architecture": sdcpp.FAMILIES[fam]["label"] if fam else (meta.get("architecture") or "Bildmodell"),
                    "experts": None,
                    "experts_used": None,
                    "devices": ["CPU", "GPU"],
                    "params": params_from_name(name) or params_from_name(repo),
                    "disk": size,
                    "added": max(p.stat().st_mtime for p in parts),
                })
                continue
            # mmproj im selben Ordner (oder im Repo-Ordner) bevorzugen
            mp = [x for x in mmprojs if x.parent == first.parent] or mmprojs
            mp.sort(key=lambda x: (0 if "f16" in x.name.lower() else 1, x.name))
            models.append({
                "id": "gguf:" + first.relative_to(GGUF_DIR).as_posix(),
                "format": "gguf",
                "name": name,
                "repo": repo,
                "path": str(first),
                "folder": str(top),
                "files": [str(p) for p in parts],
                "parts": len(parts),
                "complete": complete,
                "quant": quant_from_name(first.name),
                "size": size,
                "mmproj": str(mp[0]) if mp else None,
                "mmproj_size": mp[0].stat().st_size if mp else 0,
                "layers": meta.get("block_count"),
                "context_max": meta.get("context_length"),
                "architecture": meta.get("architecture") or "",
                "experts": meta.get("expert_count"),
                "experts_used": meta.get("expert_used_count"),
                "devices": ["CPU", "GPU"],
                "params": pinfo,
                "disk": size + (mp[0].stat().st_size if mp else 0),
                "added": max(p.stat().st_mtime for p in parts),
            })

    # ---- Bildmodelle (OpenVINO, diffusers-Ordner mit model_index.json: text_encoder/, unet/ bzw.
    #      transformer/, vae_decoder/ ...) - ein Eintrag pro Modell, laufen mit image_server.py
    image_dirs: list[Path] = []
    for idx in sorted(OV_DIR.rglob("model_index.json")):
        folder = idx.parent
        if ".cache" in folder.parts:
            continue
        top = OV_DIR / folder.relative_to(OV_DIR).parts[0]
        if (top / DOWNLOAD_MARKER).exists() or not any(folder.glob("*/openvino_model.xml")):
            continue
        image_dirs.append(folder)
        try:
            cls = str(json.loads(idx.read_text(encoding="utf-8")).get("_class_name") or "")
        except (OSError, ValueError):
            cls = ""
        core = next((folder / s for s in ("transformer", "unet") if (folder / s / "openvino_model.xml").exists()),
                    None)
        q = ov_quant_info(core) if core else {"label": "?", "mode": None, "group_size": None, "npu": "unknown"}
        if q["label"] in ("?", "") or q["label"].lower().startswith("unbekannt"):
            q = dict(q, label=_ov_name_quant(folder.name))
        name = _repo_label(top, OV_DIR).split("/")[-1] if folder == top else folder.name
        size = _dir_size(folder)
        video = "ltx" in cls.lower() or "video" in cls.lower() or cls.lower().startswith("wan")
        models.append({
            "id": "openvino:" + folder.relative_to(OV_DIR).as_posix(),
            "format": "openvino",
            "kind": "video" if video else "image",
            "image_class": cls,
            "name": name,
            "repo": _repo_label(top, OV_DIR),
            "path": str(folder),
            "folder": str(top),
            "files": [],
            "parts": 1,
            "complete": True,
            "quant": q["label"],
            "quant_mode": q.get("mode"),
            "group_size": q.get("group_size"),
            "npu": "unknown",
            "npu_text": "",
            "size": size,
            "disk": size,
            "added": idx.stat().st_mtime,
            "params": params_from_name(name),
            "mmproj": None,
            "layers": None,
            "context_max": None,
            "architecture": IMAGE_CLASS_LABELS.get(cls, cls),
            "devices": ["CPU", "GPU"],
        })

    # ---- OpenVINO (jeder Ordner mit openvino_model.xml)
    for xml in sorted(OV_DIR.rglob("openvino_model.xml")):
        folder = xml.parent
        if ".cache" in folder.parts:
            continue
        if any(d == folder or d in folder.parents for d in image_dirs):
            continue  # Teil eines Bildmodells (text_encoder, unet, vae ...)
        top = OV_DIR / folder.relative_to(OV_DIR).parts[0]
        if (top / DOWNLOAD_MARKER).exists():
            continue
        q = ov_quant_info(folder)
        ctx_max = None
        try:
            cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
            ctx_max = cfg.get("max_position_embeddings") or (cfg.get("text_config") or {}).get(
                "max_position_embeddings")
            arch = (cfg.get("architectures") or [""])[0]
        except (OSError, ValueError):
            arch, cfg = "", {}
        name = _repo_label(top, OV_DIR).split("/")[-1] if folder == top else folder.name
        size = _dir_size(folder)
        models.append({
            "id": "openvino:" + folder.relative_to(OV_DIR).as_posix(),
            "format": "openvino",
            "name": name,
            "repo": _repo_label(top, OV_DIR),
            "path": str(folder),
            "folder": str(top),
            "files": [],
            "parts": 1,
            "complete": True,
            "quant": q["label"],
            "quant_mode": q["mode"],
            "group_size": q["group_size"],
            "npu": q["npu"],
            "npu_text": NPU_TEXT[q["npu"]],
            "size": size,
            "disk": size,
            "added": xml.stat().st_mtime,
            "params": params_from_name(name) or params_from_name(_repo_label(top, OV_DIR))
                      or params_from_config(cfg if isinstance(cfg, dict) else {}),
            "mmproj": None,
            "layers": None,
            "context_max": ctx_max,
            "architecture": arch,
            "devices": ["CPU", "GPU", "NPU"],
        })
    # ---- OpenVINO mit Bildverständnis (VLM: openvino_language_model.xml + vision_embeddings)
    for xml in sorted(OV_DIR.rglob("openvino_language_model.xml")):
        folder = xml.parent
        if ".cache" in folder.parts or not any(folder.glob("openvino_vision_embeddings*_model.xml")):
            continue
        top = OV_DIR / folder.relative_to(OV_DIR).parts[0]
        if (top / DOWNLOAD_MARKER).exists():
            continue
        q = ov_quant_info_file(xml)
        try:
            cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        tc = cfg.get("text_config") or cfg if isinstance(cfg, dict) else {}
        name = _repo_label(top, OV_DIR).split("/")[-1] if folder == top else folder.name
        size = _dir_size(folder)
        models.append({
            "id": "openvino:" + folder.relative_to(OV_DIR).as_posix(),
            "format": "openvino",
            "vlm": True,
            "name": name,
            "repo": _repo_label(top, OV_DIR),
            "path": str(folder),
            "folder": str(top),
            "files": [],
            "parts": 1,
            "complete": True,
            "quant": q["label"],
            "quant_mode": q["mode"],
            "group_size": q["group_size"],
            "npu": "unknown",
            "npu_text": "",
            "size": size,
            "disk": size,
            "added": xml.stat().st_mtime,
            "params": params_from_name(name) or params_from_name(_repo_label(top, OV_DIR))
                      or params_from_config(cfg if isinstance(cfg, dict) else {}),
            "mmproj": None,
            "layers": None,
            "context_max": (tc or {}).get("max_position_embeddings") if isinstance(tc, dict) else None,
            "architecture": ((cfg.get("architectures") or [""])[0] if isinstance(cfg, dict) else ""),
            "devices": ["CPU", "GPU"],
        })
    return models


def disk_summary() -> dict[str, Any]:
    """Belegung des Modelle-Ordners auf der Festplatte/SSD (inkl. halb fertiger Downloads)."""
    total = partial = 0
    for f in MODELS_DIR.rglob("*"):
        try:
            if f.is_file():
                n = f.stat().st_size
                total += n
                if ".cache" in f.parts:
                    partial += n
        except OSError:
            pass
    try:
        du = shutil.disk_usage(MODELS_DIR)
        free, size = du.free, du.total
    except OSError:
        free = size = None
    return {"models_total": total, "partial": partial, "disk_free": free, "disk_total": size}


def unsupported_ov_folders() -> list[str]:
    out = []
    for top in sorted(p for p in OV_DIR.iterdir() if p.is_dir()) if OV_DIR.exists() else []:
        if (top / DOWNLOAD_MARKER).exists():
            continue
        if not any(top.rglob("openvino_model.xml")) and any(top.rglob("*.xml")):
            if any(top.rglob("openvino_encoder_model.xml")):
                continue  # Spracheingabe-Modell (Whisper) -> Einstellungen, nicht "Meine Modelle"
            if any(top.rglob("openvino_language_model.xml")) and any(top.rglob("openvino_vision_embeddings*_model.xml")):
                continue  # Modell mit Bildverständnis (VLM) -> wird unterstützt
            out.append(top.name)
    return out


def get(model_id: str) -> dict[str, Any] | None:
    for m in scan():
        if m["id"] == model_id:
            return m
    return None


def delete(model: dict[str, Any]) -> None:
    """Modell löschen. GGUF: nur die Dateien dieser Quantisierung; leere Ordner entfernen."""
    if model["format"] == "gguf":
        for f in model["files"]:
            Path(f).unlink(missing_ok=True)
        top = Path(model["folder"])
        remaining = [f for f in top.rglob("*.gguf") if not is_mmproj(f.name) and ".cache" not in f.parts]
        if not remaining:
            shutil.rmtree(top, ignore_errors=True)
        else:
            for d in sorted((p for p in top.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
                try:
                    d.rmdir()
                except OSError:
                    pass
    else:
        folder = Path(model["path"])
        top = Path(model["folder"])
        shutil.rmtree(folder if folder != top else top, ignore_errors=True)
        if top.exists() and not any(top.rglob("openvino_model.xml")):
            shutil.rmtree(top, ignore_errors=True)


# --------------------------------------------------------------------------- RAM-Ampel
def ram_need(size: int, ctx: int = 8192, fmt: str = "gguf") -> int:
    """Grobe Schätzung des RAM-Bedarfs: Gewichte + Kontext/KV-Cache + Puffer."""
    kv = int(ctx / 8192 * 0.75 * GB)
    overhead = int(0.8 * GB) if fmt == "gguf" else int(1.2 * GB)
    return int(size * 1.05) + kv + overhead


# --------------------------------------------------------------------------- SSD-Modus
# Grosse GGUF-Modelle, die nicht in den RAM passen: llama.cpp blendet die Datei per mmap ein,
# das Betriebssystem lädt fehlende Teile bei Bedarf von der SSD nach. Grobe Tempo-Schätzung:
SSD_READ = 0.8 * GB     # effektive Lesegeschwindigkeit bei Seitenfehlern (kleine Blöcke, NVMe-SSD;
                        # deutlich weniger als beim Kopieren grosser Dateien)
MEM_BW = 35.0 * GB      # effektive RAM-Bandbreite der CPU beim Rechnen (Lunar Lake, LPDDR5X)


def moe_fraction(experts: int | None = None, used: int | None = None, name: str = "") -> float | None:
    """Anteil der Gewichte, die pro Token gebraucht werden (MoE), sonst None (dichtes Modell)."""
    if experts and used and experts > used:
        return min(1.0, 0.12 + 0.88 * used / experts)  # ~12 % gemeinsame Gewichte (Attention usw.)
    m = re.search(r"(\d+(?:\.\d+)?)B[-_.]A(\d+(?:\.\d+)?)B", name, re.I)  # z. B. 30B-A3B
    if m and float(m.group(1)) > 0:
        return min(1.0, float(m.group(2)) / float(m.group(1)))
    m = re.search(r"(\d+)x(\d+(?:\.\d+)?)B", name, re.I)  # z. B. Mixtral 8x7B (2 aktiv)
    if m and int(m.group(1)) > 2:
        return min(1.0, 0.1 + 0.9 * 2 / int(m.group(1)))
    return None


def ssd_estimate(size: int, ctx: int, available: int, moe: float | None, kv_quant: bool = True) -> dict[str, Any]:
    """Schätzung für den SSD-Modus: RAM-Mindestbedarf und ungefähre Tokens/s."""
    kv = int(ctx / 8192 * 0.75 * GB * (0.53 if kv_quant else 1.0))
    reserve = kv + int(1.5 * GB) + config.ram_reserve()  # KV-Cache + Rechenpuffer + Mindest-Reserve
    cache = max(0, available - reserve)          # so viel vom Modell bleibt im RAM
    per_tok = size * (moe or 1.0)                # pro Token gelesene Gewichte
    if size <= cache:
        miss = 0.0
    elif moe:
        # häufig genutzte Experten bleiben im RAM (gemessen: 18,6-GB-MoE mit 15 GB RAM -> 6-8 Tokens/s)
        miss = per_tok * (1 - cache / size) ** 3
    else:
        # dichte Modelle lesen pro Token das ganze Modell der Reihe nach; passt es nicht komplett in den
        # RAM, verdrängt das System immer genau die Teile, die als Nächstes gebraucht werden
        # (gemessen: 19,8 GB dicht, 69 % im RAM -> praktisch das ganze Modell pro Token von der SSD)
        miss = float(size)
    t = miss / SSD_READ + per_tok / MEM_BW
    tps = 1 / t if t > 0 else 0.0
    possible = available - reserve >= 2 * GB
    if not possible:
        speed, label = "none", "nicht möglich – selbst für den SSD-Modus ist zu wenig RAM frei"
    elif miss == 0:
        speed, label = "ram", "passt komplett in den RAM – SSD-Modus nicht nötig"
    elif tps >= 5:
        speed, label = "ok", "flüssig nutzbar"
    elif tps >= 1:
        speed, label = "slow", "langsam, aber nutzbar"
    elif tps >= 0.2:
        speed, label = "veryslow", "sehr langsam (mehrere Sekunden pro Wort)"
    else:
        speed, label = "crawl", "extrem langsam (eine Antwort kann viele Minuten dauern)"
    return {"possible": possible, "tps": round(tps, 2), "speed": speed, "label": label,
            "in_ram": round(min(1.0, cache / size), 2) if size else 1.0, "moe": moe is not None,
            "ram_min": reserve + 2 * GB}


def ram_light(need: int, available: int) -> dict[str, Any]:
    """Ampel: passt das Modell in den freien RAM - abzüglich der Mindest-Reserve (Standard 500 MB)?"""
    usable = available - config.ram_reserve()
    if need <= usable * 0.8:
        return {"level": "green", "text": "passt in den RAM"}
    if need <= usable:
        return {"level": "yellow", "text": "knapp - andere Programme schliessen"}
    return {"level": "red", "text": "passt wahrscheinlich nicht in den freien RAM"}
