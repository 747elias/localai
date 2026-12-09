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

from . import config, models, proc, sdcpp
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
    {"repo": "OpenVINO/LCM_Dreamshaper_v7-int8-ov", "kind": "openvino", "device": "GPU",
     "title": "🎨 LCM Dreamshaper v7 (Bilder, schnell)", "size_hint": "1,1 GB",
     "why": "Erzeugt im Chat Bilder aus einer Beschreibung - nur 4 Schritte, 512 × 512. Gemessen: ca. 12 s pro Bild "
            "auf der CPU, auf der GPU schneller."},
    {"repo": "OpenVINO/stable-diffusion-xl-base-1.0-int8-ov", "kind": "openvino", "device": "GPU",
     "title": "🎨 Stable Diffusion XL (Bilder, Qualität)", "size_hint": "3,5 GB",
     "why": "Detailliertere Bilder in 1024 × 1024, aber deutlich langsamer (25 Schritte) - am besten auf der GPU."},
    {"repo": "OpenVINO/Qwen3-VL-4B-Instruct-int4-ov", "kind": "openvino", "device": "GPU",
     "title": "👁 Qwen3-VL 4B (OpenVINO, versteht Bilder)", "size_hint": "3,1 GB",
     "why": "Im Chat Fotos, Screenshots oder Dokumente als Bild anhängen und Fragen dazu stellen."},
    {"repo": "leejet/Z-Image-Turbo-GGUF", "kind": "gguf", "device": "GPU", "quant": "Q4_K",
     "title": "🎨 Z-Image Turbo (GGUF, Bilder, sehr gut)", "size_hint": "3,9 GB + 2,8 GB Zusatzdateien",
     "why": "Sehr gute, fotorealistische Bilder in 9 Schritten (stable-diffusion.cpp). Textencoder und VAE werden "
            "beim ersten Laden automatisch geladen."},
    {"repo": "QuantStack/Wan2.2-TI2V-5B-GGUF", "kind": "gguf", "device": "GPU", "quant": "Q4_K_M",
     "title": "🎬 Wan 2.2 TI2V 5B (GGUF, Videos)", "size_hint": "3,4 GB + 5,1 GB Zusatzdateien",
     "why": "Erzeugt kurze Videos aus Text oder einem Startbild. Rechenintensiv: auf der GPU einige Minuten pro "
            "Video."},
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


# --------------------------------------------------------------------------- Suche + Filter
# Typen (Hugging-Face-"pipeline_tag"). Viele GGUF-Repos haben keinen Typ -> zählen als Text.
TYPES: dict[str, dict[str, Any]] = {
    "chat":   {"label": "Chat (Text + Bild → Text)", "pipes": None},
    "text":   {"label": "Text → Text", "pipes": None},
    "vision": {"label": "Bild + Text → Text", "pipes": ["image-text-to-text"]},
    "t2i":    {"label": "Text → Bild", "pipes": ["text-to-image"]},
    "i2i":    {"label": "Bild → Bild", "pipes": ["image-to-image"]},
    "video":  {"label": "Video", "pipes": ["text-to-video", "image-to-video"]},
    "asr":    {"label": "Sprache → Text", "pipes": ["automatic-speech-recognition"]},
    "tts":    {"label": "Text → Sprache", "pipes": ["text-to-speech", "text-to-audio"]},
    "embed":  {"label": "Einbettungen / Suche", "pipes": ["feature-extraction", "sentence-similarity", "text-ranking"]},
    "all":    {"label": "Alle Typen", "pipes": None},
}
PIPE_LABEL = {
    "text-generation": "Text → Text", "image-text-to-text": "Bild + Text → Text", "text-to-image": "Text → Bild",
    "image-to-image": "Bild → Bild", "text-to-video": "Text → Video", "image-to-video": "Bild → Video",
    "automatic-speech-recognition": "Sprache → Text", "text-to-speech": "Text → Sprache",
    "text-to-audio": "Text → Audio", "feature-extraction": "Einbettungen", "sentence-similarity": "Einbettungen",
    "text-ranking": "Reranker", "image-to-text": "Bild → Text", "any-to-any": "Multimodal",
    "audio-text-to-text": "Audio + Text → Text", "text-classification": "Klassifikation",
}
SORTS_SERVER = ("downloads", "likes", "lastModified", "trendingScore", "createdAt")
SORTS_LOCAL = ("params_desc", "params_asc", "name")
# Architekturen, die keine Chatmodelle sind (Einbettungen, Bild, Sprache)
NON_CHAT_ARCH = ("bert", "nomic-bert", "nomic-bert-moe", "jina-bert-v2", "jina-bert-v3", "t5encoder", "clip",
                 "flux", "sd", "sdxl", "sd3", "wan", "whisper", "wavtokenizer-dec", "outetts", "neo-bert",
                 "modern-bert", "eurobert", "embeddinggemma")
MOE_ARCH = ("deepseek2", "deepseek", "gpt-oss", "llama4", "dbrx", "arctic", "jamba", "grok", "qwen3next",
            "dots1", "minimax-m2", "smallthinker", "mixtral", "glm4moe", "afmoe")
FREE_LICENSES = ("apache-2.0", "mit", "bsd", "bsd-2-clause", "bsd-3-clause", "cc-by-4.0", "cc0-1.0",
                 "openrail", "bigscience-openrail-m", "creativeml-openrail-m", "artistic-2.0", "unlicense",
                 "openmdw-1.0")
# Bytes pro Parameter einer typischen Quantisierung (Q4_K_M ~4,85 Bit, INT4 ~4,5 Bit, ...)
BYTES_PER_PARAM = {"q4": 0.61, "int4": 0.57, "int8": 1.07, "fp16": 2.0}


def _license(tags: list[str]) -> str:
    for t in tags:
        if t.startswith("license:"):
            return t[8:]
    return ""


def _license_ok(lic: str, want: str) -> bool:
    if not want:
        return True
    if want == "free":
        return lic in FREE_LICENSES
    if want == "llama":
        return lic.startswith("llama")
    if want == "gemma":
        return lic.startswith("gemma")
    if want == "other":
        return bool(lic) and lic not in FREE_LICENSES and not lic.startswith(("llama", "gemma"))
    return lic == want


_NOT_CHAT_NAME = re.compile(r"(embed|rerank|whisper|tts|stable-diffusion|flux|sdxl|clip|bge-|-e5-|minilm|"
                            r"bert|detr|yolo|parakeet|kokoro|wav2vec|vits|musicgen|t5-|controlnet|z-image|"
                            r"qwen-image|wan[._-]?2|ltx-?video|hunyuan-?video|[-_]t2v|[-_]i2v|ti2v)")
# Bild-/Audio-Modelle, die OpenVINO GenAI nicht als VLM (Bild + Text -> Text) lädt
_NOT_VLM_NAME = re.compile(r"(omni|audio|speech|-asr|whisper|video-?llava)")
_VLM_NAME = re.compile(r"(-vl-|-vl$|vl-|llava|minicpm-v|multimodal|-vision|pixtral|internvl|smolvlm|florence|"
                       r"phi-4-mm|qwen2-audio|-omni)")


def _is_ov_vlm(pipe: str, repo: str, cfg_arch: str = "") -> bool:
    """OpenVINO-Modell mit Bildverständnis (VLMPipeline)?"""
    low = repo.lower()
    if _NOT_VLM_NAME.search(low):
        return False
    return pipe == "image-text-to-text" or bool(_VLM_NAME.search(low)) or (
        cfg_arch.endswith("ForConditionalGeneration") and not cfg_arch.startswith(("Whisper", "T5", "Bart", "Mbart")))


def _is_chat(kind: str, pipe: str, arch: str, repo: str, cfg_arch: str = "") -> bool:
    low = repo.lower()
    if _NOT_CHAT_NAME.search(low):
        return False
    if kind == "openvino":
        # Textmodelle (LLMPipeline) und Bild + Text -> Text (VLMPipeline); keine Audio-/Omni-Modelle
        if _is_ov_vlm(pipe, repo, cfg_arch):
            return True
        if pipe not in ("", "text-generation", "conversational"):
            return False
        if cfg_arch:
            return cfg_arch.endswith(("ForCausalLM", "LMHeadModel")) and not _VLM_NAME.search(low)
        return not _VLM_NAME.search(low)
    if pipe not in ("", "text-generation", "image-text-to-text", "any-to-any", "conversational",
                    "text2text-generation"):
        return False
    if arch and arch.lower() in NON_CHAT_ARCH:
        return False
    return True


_IMAGE_NAME = re.compile(r"(stable-diffusion|sdxl|sd-?turbo|sd3|lcm|dreamshaper|flux\.1|flux-1|z-image|qwen-image)")
_NOT_IMAGE_NAME = re.compile(r"(controlnet|inpaint|video|vae|clip|upscal|lora|flux\.2|flux2|kontext|edit)")


_VIDEO_NAME = re.compile(r"(ltx-?video|ltxv|wan[._-]?2)")


def _media(kind: str, pipe: str, repo: str) -> str:
    """'image' / 'video', wenn LocalAI das Modell im Chat nutzen kann (OpenVINO GenAI bzw. stable-diffusion.cpp)."""
    low = repo.lower()
    if kind == "gguf":
        h = sdcpp.hub_family(repo, pipe)
        return h["mode"] if h and h["supported"] else ""
    if kind != "openvino":
        return ""
    if pipe in ("text-to-video", "image-to-video") or _VIDEO_NAME.search(low):
        return "video" if re.search(r"ltx", low) and not re.search(r"lora|upscal|vae", low) else ""
    if _NOT_IMAGE_NAME.search(low):
        return ""
    return "image" if pipe in ("text-to-image", "image-to-image") or _IMAGE_NAME.search(low) else ""


def _is_image(kind: str, pipe: str, repo: str) -> bool:
    return _media(kind, pipe, repo) == "image"


def _type_ok(typ: str, pipe: str, chat_ok: bool, image_ok: bool = False, video_ok: bool = False) -> bool:
    if typ == "chat":
        return chat_ok
    if typ == "text":
        return chat_ok and pipe in ("", "text-generation", "text2text-generation", "conversational")
    if typ == "all":
        return True
    if typ == "t2i" and image_ok and pipe in ("", "text-to-image"):
        return True  # viele OpenVINO-Bildmodelle (z. B. LCM, SD 1.5) haben keinen Typ auf Hugging Face
    if typ == "video" and video_ok:
        return True
    return pipe in (TYPES.get(typ) or {}).get("pipes", [])


def _fmt_params(v: float) -> str:
    return f"{int(round(v * 1000))}M" if v < 1 else f"{v:g}B"


def _quant_kind(repo: str, kind: str) -> str:
    low = repo.lower()
    if kind == "gguf":
        return "q4"
    for q in ("int8", "fp16"):
        if q in low:
            return q
    return "int4"


def _enrich(m: dict[str, Any], kind: str, avail: int) -> dict[str, Any]:
    repo = m["id"]
    tags = m.get("tags") or []
    g = m.get("gguf") or {}
    pipe = m.get("pipeline_tag") or ""
    arch = g.get("architecture") or ((m.get("config") or {}).get("model_type") or "")
    pinfo = models.params_from_name(repo.split("/")[-1])
    # Der Name ("35B-A3B", "8B") ist meist zuverlässiger als gguf.total von Hugging Face - das stammt
    # aus irgendeiner GGUF-Datei des Repos (manchmal mmproj oder MTP-Kopf -> viel zu klein).
    if g.get("total") and (not pinfo or pinfo.get("approx")):
        pinfo = {"total": round(g["total"] / 1e9, 2), "active": (pinfo or {}).get("active"),
                 "moe": bool((pinfo or {}).get("moe")), "approx": False}
    elif kind == "openvino" and m.get("safetensors", {}).get("total"):
        pinfo = pinfo or {"total": round(m["safetensors"]["total"] / 1e9, 2), "active": None, "moe": False,
                          "approx": False}
    moe = bool(pinfo and pinfo.get("moe")) or ("moe" in arch.lower()) or arch.lower() in MOE_ARCH \
        or bool(re.search(r"(?<![a-z])moe(?![a-z])", repo.lower()))
    if pinfo:
        pinfo["moe"] = moe
    cfg_arch = ((m.get("config") or {}).get("architectures") or [""])[0] or ""
    chat_ok = _is_chat(kind, pipe, arch, repo, cfg_arch)
    speech_ok = kind == "openvino" and ("whisper" in repo.lower() or cfg_arch == "WhisperForConditionalGeneration")
    media = _media(kind, pipe, repo)
    image_ok, video_ok = media == "image", media == "video"
    vision_ok = kind == "openvino" and chat_ok and _is_ov_vlm(pipe, repo, cfg_arch)
    out: dict[str, Any] = {
        "id": repo, "author": repo.split("/")[0],
        "downloads": m.get("downloads", 0), "likes": m.get("likes", 0),
        "lastModified": m.get("lastModified"), "createdAt": m.get("createdAt"),
        "gated": bool(m.get("gated")), "pipeline": pipe,
        "type_label": PIPE_LABEL.get(pipe, pipe) if pipe else ("Text → Text" if chat_ok and not vision_ok else "Text → Bild" if image_ok else "Text → Video" if video_ok else (
            "Bild + Text → Text" if _VLM_NAME.search(repo.lower()) else "unbekannt")),
        "chat_ok": chat_ok, "speech_ok": speech_ok, "image_ok": image_ok, "video_ok": video_ok, "vision_ok": vision_ok, "params": pinfo, "moe": moe, "arch": arch,
        "ctx": g.get("context_length"), "license": _license(tags),
        "trusted": repo.split("/")[0] in TRUSTED,
        "npu_hint": kind == "openvino" and ("int4-cw" in repo.lower() or "int4_cw" in repo.lower()),
        "tags": [t for t in tags if not t.startswith(("base_model:", "license:", "region:", "arxiv:", "dataset:"))][:8],
    }
    # Grösse und RAM-Bedarf grob schätzen (typische Quantisierung: GGUF Q4_K_M, OpenVINO laut Name)
    if pinfo and pinfo.get("total") and chat_ok:
        qk = _quant_kind(repo, kind)
        est = int(pinfo["total"] * 1e9 * BYTES_PER_PARAM[qk])
        need = models.ram_need(est, 8192 if kind == "gguf" else 4096, kind)
        out["est_size"] = est
        out["est_quant"] = {"q4": "Q4_K_M", "int4": "INT4", "int8": "INT8", "fp16": "FP16"}[qk]
        out["fit"] = models.ram_light(need, avail)
        if kind == "gguf" and out["fit"]["level"] == "red":
            frac = None
            if moe:
                frac = (pinfo["active"] / pinfo["total"]) if pinfo.get("active") else 0.15
                frac = min(1.0, 0.12 + 0.88 * frac) if pinfo.get("active") else frac
            ssd = models.ssd_estimate(est, 4096, avail, frac)
            out["ssd"] = {"tps": ssd["tps"], "speed": ssd["speed"], "label": ssd["label"]}
    return out


def _passes(r: dict[str, Any], f: dict[str, Any], kind: str) -> bool:
    if f.get("hide_tests", True) and re.search(r"(tiny[-_]?random|random[-_]tiny|-random$|testing-|^hf-internal-testing/)",
                                               r["id"].lower()):
        return False  # Testmodelle mit Zufallsgewichten
    if not _type_ok(f.get("type") or "chat", r["pipeline"], r["chat_ok"], r.get("image_ok", False), r.get("video_ok", False)):
        return False
    p = r["params"] or {}
    if f.get("pmin") is not None or f.get("pmax") is not None:
        if not p.get("total"):
            return False
        if f.get("pmin") is not None and p["total"] < f["pmin"] * 0.97:
            return False
        if f.get("pmax") is not None and p["total"] > f["pmax"] * 1.03:
            return False
    if f.get("arch") == "moe" and not r["moe"]:
        return False
    if f.get("arch") == "dense" and r["moe"]:
        return False
    fit = f.get("fit")
    if fit:
        lvl = (r.get("fit") or {}).get("level")
        if fit == "ram" and lvl not in ("green", "yellow"):
            return False
        if fit == "ram_good" and lvl != "green":
            return False
        if fit == "ssd" and not (lvl in ("green", "yellow") or (r.get("ssd") or {}).get("speed") in ("ok", "slow")):
            return False
    if f.get("trusted") and not r["trusted"]:
        return False
    if not _license_ok(r["license"], f.get("license") or ""):
        return False
    if f.get("ungated") and r["gated"]:
        return False
    if f.get("days"):
        try:
            ts = time.mktime(time.strptime((r["lastModified"] or "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            return False
        if time.time() - ts > f["days"] * 86400:
            return False
    if f.get("min_dl") and (r["downloads"] or 0) < f["min_dl"]:
        return False
    if f.get("min_ctx") and kind == "gguf" and (r["ctx"] or 0) < f["min_ctx"]:
        return False
    if f.get("npu") and not r["npu_hint"]:
        return False
    return True


def _page(url: str, params: Any) -> tuple[list[dict[str, Any]], str | None]:
    r = _get(url, params=params, timeout=30)
    nxt = r.links.get("next", {}).get("url") if r.links else None
    return r.json(), nxt


def search(q: str, kind: str, sort: str = "downloads", filters: dict[str, Any] | None = None,
           cursor: str | None = None, avail: int = 0, want: int = 40) -> dict[str, Any]:
    """Modelle auf Hugging Face suchen. Was die HF-API selbst filtern kann (Format, Typ, Parameterzahl,
    Anbieter), filtert sie; der Rest wird hier geprüft - dazu werden bei Bedarf mehrere Seiten gelesen."""
    f = dict(filters or {})
    typ = f.get("type") if f.get("type") in TYPES else "chat"
    f["type"] = typ
    local_sort = sort if sort in SORTS_LOCAL else None
    server_sort = sort if sort in SORTS_SERVER else "downloads"
    base: list[tuple[str, Any]] = [("filter", "gguf" if kind == "gguf" else "openvino"), ("sort", server_sort),
                                   ("direction", "-1"), ("limit", "100")]
    if q.strip():
        base.append(("search", q.strip()))
    elif f.get("npu") and kind == "openvino":
        base.append(("search", "int4-cw"))  # NPU-taugliche Modelle heissen meist "...-int4-cw-ov"
    author = (f.get("author") or "").strip()
    if author and re.fullmatch(r"[\w.\-]+", author):
        base.append(("author", author))
    if kind == "gguf" and (f.get("pmin") is not None or f.get("pmax") is not None):
        rng = []
        if f.get("pmin") is not None:
            rng.append("min:" + _fmt_params(f["pmin"] * 0.97))
        if f.get("pmax") is not None:
            rng.append("max:" + _fmt_params(f["pmax"] * 1.03))
        base.append(("num_parameters", ",".join(rng)))
    for e in ("downloads", "likes", "lastModified", "createdAt", "gated", "pipeline_tag", "tags",
              "gguf" if kind == "gguf" else "config"):
        base.append(("expand[]", e))
    pipes = TYPES[typ]["pipes"]
    url = f"{HF}/api/models"
    streams: list[tuple[str, Any]] = []
    if cursor:
        if not cursor.startswith(url + "?"):
            raise HFError("Ungültige Fortsetzung der Suche.", 400)
        streams = [(cursor, None)]
    elif typ in ("t2i", "video"):
        # Viele Bild-/Videomodelle (LCM, SD 1.5, GGUF-Varianten ...) haben auf Hugging Face keinen Typ ->
        # zusätzlich nach bekannten Namen suchen (bzw. mit Suchbegriff ohne Typ-Filter) und hier aussortieren
        if q.strip():
            streams = [(url, base)]
        else:
            names = {("openvino", "t2i"): ("stable-diffusion", "LCM", "dreamshaper"),
                     ("gguf", "t2i"): ("stable-diffusion", "z-image", "flux", "sdxl"),
                     ("openvino", "video"): ("ltx",), ("gguf", "video"): ("wan2",)}[(kind, typ)]
            streams = [(url, base + [("pipeline_tag", pp)]) for pp in pipes] + \
                [(url, base + [("search", s)]) for s in names]
    elif pipes and len(pipes) > 1:
        streams = [(url, base + [("pipeline_tag", pp)]) for pp in pipes]
    else:
        streams = [(url, base + ([("pipeline_tag", pipes[0])] if pipes else []))]

    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    scanned = 0
    nxt: str | None = None
    if len(streams) > 1:  # mehrere Typen: je eine Anfrage, danach zusammenführen
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(len(streams)) as ex:
            pages = list(ex.map(lambda st: _page(*st), streams))
        raw = [m for items, _ in pages for m in items]
        key = {"downloads": "downloads", "likes": "likes", "trendingScore": "trendingScore"}.get(server_sort)
        if key:
            raw.sort(key=lambda m: -(m.get(key) or 0))
        else:
            raw.sort(key=lambda m: m.get(server_sort) or "", reverse=True)
        for m in raw:
            scanned += 1
            if m["id"] in seen:
                continue
            seen.add(m["id"])
            r = _enrich(m, kind, avail)
            if _passes(r, f, kind):
                results.append(r)
    else:
        u, params = streams[0]
        for _ in range(5):  # höchstens 5 Seiten à 100 Modelle durchsuchen
            items, nxt = _page(u, params)
            for m in items:
                scanned += 1
                if m["id"] in seen:
                    continue
                seen.add(m["id"])
                r = _enrich(m, kind, avail)
                if _passes(r, f, kind):
                    results.append(r)
            if len(results) >= want or not nxt:
                break
            u, params = nxt, None
    if local_sort == "params_desc":
        results.sort(key=lambda r: -((r["params"] or {}).get("total") or -1))
    elif local_sort == "params_asc":
        results.sort(key=lambda r: ((r["params"] or {}).get("total") or 1e9))
    elif local_sort == "name":
        results.sort(key=lambda r: r["id"].split("/")[-1].lower())
    return {"results": results, "next": nxt, "scanned": scanned}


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
                                                     ("expand[]", "lastModified"), ("expand[]", "likes"),
                                                     ("expand[]", "pipeline_tag")]).json()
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
        h = sdcpp.hub_family(repo, info.get("pipeline_tag") or "")
        if h:
            have = {k for k in sdcpp.COMPONENTS if sdcpp.component_path(k).is_file()}
            fam = sdcpp.FAMILIES.get(h["family"] or "") or {}
            missing = [k for k in fam.get("components", {}).values() if k not in have]
            res["media"] = {"mode": h["mode"], "supported": h["supported"], "label": h["label"],
                            "needs_image": bool(fam.get("needs_image")),
                            "extra_size": sum(sdcpp.COMPONENTS[k]["size"] for k in missing),
                            "extra_total": sum(sdcpp.COMPONENTS[k]["size"] for k in fam.get("components", {}).values()),
                            "extra": [sdcpp.COMPONENTS[k]["label"] for k in missing],
                            "text": "" if h["supported"] else sdcpp.UNSUPPORTED_TEXT}
            res["mmproj"] = []
    else:
        total = sum(int((f.get("lfs") or {}).get("size") or f.get("size") or 0) for f in files)
        names = [f["path"] for f in files]
        has_xml = any(n.endswith("openvino_model.xml") for n in names)
        is_vlm = any("openvino_language_model.xml" in n for n in names) and any("vision_embeddings" in n for n in names)
        vlm_bad = is_vlm and bool(_NOT_VLM_NAME.search(repo.lower()))
        is_speech = any(n.endswith("openvino_encoder_model.xml") for n in names) and \
            any(n.endswith("openvino_decoder_model.xml") for n in names)
        is_image = "model_index.json" in names and any(n.endswith(".xml") for n in names)
        is_video = is_image and bool(re.search(r"ltx|video|wan", repo.lower()))
        if is_image:  # der safety_checker wird nicht heruntergeladen (von OpenVINO GenAI nicht benutzt)
            total -= sum(int((f.get("lfs") or {}).get("size") or f.get("size") or 0) for f in files
                         if f["path"].startswith("safety_checker/"))
        rating = models.npu_rating("", None, repo)
        ok = (has_xml and not is_vlm) or (is_vlm and not vlm_bad) or is_speech or is_image
        res["entries"] = [{"id": "__all__", "name": repo.split("/")[-1], "files": [], "size": total,
                           "quant": _ov_quant_from_name(repo), "parts": len(files), "complete": True,
                           "npu": "unknown" if is_image or is_vlm else rating,
                           "npu_text": ("Videomodelle laufen auf CPU oder GPU" if is_video else "Bildmodelle laufen auf CPU oder GPU")
                           if is_image else "Modelle mit Bildverständnis laufen auf CPU oder GPU" if is_vlm
                           else models.NPU_TEXT[rating],
                           "supported": ok, "speech": is_speech, "image": is_image and not is_video, "video": is_video,
                           "vision": is_vlm and not vlm_bad,
                           "unsupported_reason": "" if ok else (
                               "Audio-/Omni-Modell - wird vom Chat nicht unterstützt" if vlm_bad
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
EXTRA_DIRS = {"tool": "tools", "lora": "loras", "controlnet": "controlnet"}  # unter models/


def repo_folder(kind: str, repo: str) -> Path:
    if kind in EXTRA_DIRS:
        return GGUF_DIR.parent / EXTRA_DIRS[kind] / repo.replace("/", "--")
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
