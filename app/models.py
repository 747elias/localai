"""Lokale Modelle finden und beschreiben (GGUF + OpenVINO IR)."""
from __future__ import annotations

import json
import logging
import re
import shutil
import struct
from pathlib import Path
from typing import Any

from .paths import GGUF_DIR, OV_DIR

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


def gguf_metadata(path: Path) -> dict[str, Any]:
    """Wichtige Metadaten aus dem GGUF-Header lesen (Architektur, Layer, Kontext)."""
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return {}
    if key in _meta_cache:
        return _meta_cache[key]
    wanted_suffix = (".block_count", ".context_length", "general.architecture", "general.name",
                     "general.size_label", ".expert_count", ".expert_used_count")
    out: dict[str, Any] = {}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            version = struct.unpack("<I", f.read(4))[0]
            if version < 2:
                return {}
            _tensors, kv_count = struct.unpack("<QQ", f.read(16))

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
    except Exception as exc:  # noqa: BLE001
        log.debug("GGUF-Metadaten nicht lesbar (%s): %s", path, exc)
    arch = out.get("general.architecture", "")
    res = {
        "architecture": arch,
        "name": out.get("general.name", ""),
        "size_label": out.get("general.size_label", ""),
        "block_count": out.get(f"{arch}.block_count"),
        "context_length": out.get(f"{arch}.context_length"),
        "expert_count": out.get(f"{arch}.expert_count"),
        "expert_used_count": out.get(f"{arch}.expert_used_count"),
    }
    _meta_cache[key] = res
    return res


# --------------------------------------------------------------------------- OpenVINO-Metadaten
def ov_quant_info(model_dir: Path) -> dict[str, Any]:
    """Quantisierung aus rt_info der openvino_model.xml lesen (steht am Dateiende)."""
    xml = model_dir / "openvino_model.xml"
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
            })

    # ---- OpenVINO (jeder Ordner mit openvino_model.xml)
    for xml in sorted(OV_DIR.rglob("openvino_model.xml")):
        folder = xml.parent
        if ".cache" in folder.parts:
            continue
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
            arch = ""
        models.append({
            "id": "openvino:" + folder.relative_to(OV_DIR).as_posix(),
            "format": "openvino",
            "name": _repo_label(top, OV_DIR).split("/")[-1] if folder == top else folder.name,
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
            "size": _dir_size(folder),
            "mmproj": None,
            "layers": None,
            "context_max": ctx_max,
            "architecture": arch,
            "devices": ["CPU", "GPU", "NPU"],
        })
    # Ordner mit Modellen, die nicht als LLM erkennbar sind (z. B. VLM), als Hinweis
    return models


def unsupported_ov_folders() -> list[str]:
    out = []
    for top in sorted(p for p in OV_DIR.iterdir() if p.is_dir()) if OV_DIR.exists() else []:
        if (top / DOWNLOAD_MARKER).exists():
            continue
        if not any(top.rglob("openvino_model.xml")) and any(top.rglob("*.xml")):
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
    reserve = kv + int(1.5 * GB)                 # KV-Cache + Rechenpuffer + Reserve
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
    if need <= available * 0.8:
        return {"level": "green", "text": "passt in den RAM"}
    if need <= available:
        return {"level": "yellow", "text": "knapp - andere Programme schliessen"}
    return {"level": "red", "text": "passt wahrscheinlich nicht in den freien RAM"}
