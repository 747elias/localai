"""GGUF-Bild- und Videomodelle (stable-diffusion.cpp): erkennen, Zusatzdateien bestimmen und laden.

Viele GGUF-Bildmodelle bestehen nur aus dem "Diffusionsmodell". Zum Erzeugen braucht es zusätzlich
einen Textencoder (versteht die Beschreibung) und einen VAE (macht aus dem Ergebnis ein Bild). Welche
Dateien passen, hängt von der Modellfamilie ab - LocalAI kennt die gängigen Familien und lädt die
fehlenden Zusatzdateien beim ersten Laden automatisch von Hugging Face (gemeinsam genutzt, nur einmal).

Ältere Einzeldatei-Modelle (Stable Diffusion 1.x/2.x/XL, SD-Turbo als GGUF) enthalten schon alles.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .paths import MODELS_DIR

log = logging.getLogger("localai.sdcpp")

COMPONENTS_DIR = MODELS_DIR / "sd-components"
HF = "https://huggingface.co"

# Zusatzdateien (Hugging Face, frei zugänglich). Grösse in Bytes (für Anzeige / RAM-Schätzung).
COMPONENTS: dict[str, dict[str, Any]] = {
    "flux_vae": {"repo": "Comfy-Org/z_image_turbo", "file": "split_files/vae/ae.safetensors",
                 "size": 335_304_388, "label": "FLUX-VAE"},
    "flux2_vae": {"repo": "Comfy-Org/flux2-klein-4B", "file": "split_files/vae/flux2-vae.safetensors",
                  "size": 336_211_292, "label": "FLUX.2-VAE"},
    "qwen3_4b_2507": {"repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF", "file": "Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
                      "size": 2_497_281_120, "label": "Textencoder Qwen3 4B"},
    "qwen3_4b": {"repo": "unsloth/Qwen3-4B-GGUF", "file": "Qwen3-4B-Q4_K_M.gguf",
                 "size": 2_497_281_312, "label": "Textencoder Qwen3 4B"},
    "qwen3_8b": {"repo": "unsloth/Qwen3-8B-GGUF", "file": "Qwen3-8B-Q4_K_M.gguf",
                 "size": 5_027_784_512, "label": "Textencoder Qwen3 8B"},
    "clip_l": {"repo": "comfyanonymous/flux_text_encoders", "file": "clip_l.safetensors",
               "size": 246_144_152, "label": "Textencoder CLIP-L"},
    "t5xxl": {"repo": "city96/t5-v1_1-xxl-encoder-gguf", "file": "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
              "size": 2_896_123_072, "label": "Textencoder T5-XXL"},
    "umt5": {"repo": "city96/umt5-xxl-encoder-gguf", "file": "umt5-xxl-encoder-Q4_K_M.gguf",
             "size": 3_655_145_312, "label": "Textencoder UMT5-XXL"},
    "wan21_vae": {"repo": "Comfy-Org/Wan_2.1_ComfyUI_repackaged", "file": "split_files/vae/wan_2.1_vae.safetensors",
                  "size": 253_815_318, "label": "Wan-2.1-VAE"},
    "qwen3vl_8b": {"repo": "Qwen/Qwen3-VL-8B-Instruct-GGUF", "file": "Qwen3VL-8B-Instruct-Q4_K_M.gguf",
                   "size": 5_027_784_800, "label": "Textencoder Qwen3-VL 8B"},
    "qwen_image21_vae": {"repo": "Comfy-Org/Qwen-Image-2.1", "file": "vae/qwen_image_2.1_vae_bf16.safetensors",
                         "size": 675_509_688, "label": "Qwen-Image-2.1-VAE"},
    "qwen25vl_7b": {"repo": "mradermacher/Qwen2.5-VL-7B-Instruct-GGUF", "file": "Qwen2.5-VL-7B-Instruct.Q4_K_M.gguf",
                    "size": 4_683_072_512, "label": "Textencoder Qwen2.5-VL 7B"},
    "qwen_image_vae": {"repo": "Comfy-Org/Qwen-Image_ComfyUI", "file": "split_files/vae/qwen_image_vae.safetensors",
                       "size": 253_806_246, "label": "Qwen-Image-VAE"},
    "wan22_vae": {"repo": "Comfy-Org/Wan_2.2_ComfyUI_Repackaged", "file": "split_files/vae/wan2.2_vae.safetensors",
                  "size": 1_409_400_960, "label": "Wan-2.2-VAE"},
}

# Modellfamilien: Kommandozeilen-Option pro Zusatzdatei, Standardwerte (aus den Rezepten von sd.cpp,
# Grössen für einen Laptop etwas kleiner gewählt), Bild oder Video, Bild → Bild/Video möglich?
FAMILIES: dict[str, dict[str, Any]] = {
    "sd": {"label": "Stable Diffusion (Einzeldatei)", "mode": "image", "arg": "--model", "components": {},
           "defaults": {"steps": 20, "size": 512, "guidance": 7.5, "negative": True}, "i2i": True},
    "sdxl": {"label": "Stable Diffusion XL (Einzeldatei)", "mode": "image", "arg": "--model", "components": {},
             "defaults": {"steps": 20, "size": 1024, "guidance": 5.0, "negative": True}, "i2i": True},
    "sd_turbo": {"label": "SD-Turbo (Einzeldatei, sehr schnell)", "mode": "image", "arg": "--model", "components": {},
                 "defaults": {"steps": 1, "size": 512, "guidance": 1.0, "negative": False, "sampler": "euler"},
                 "i2i": True},
    "z_image_turbo": {"label": "Z-Image Turbo", "mode": "image", "arg": "--diffusion-model",
                      "components": {"--llm": "qwen3_4b_2507", "--vae": "flux_vae"},
                      "defaults": {"steps": 9, "size": 1024, "guidance": 1.0, "negative": False, "sampler": "euler"},
                      "i2i": True},
    "z_image": {"label": "Z-Image", "mode": "image", "arg": "--diffusion-model",
                "components": {"--llm": "qwen3_4b_2507", "--vae": "flux_vae"},
                "defaults": {"steps": 20, "size": 1024, "guidance": 4.0, "negative": True, "sampler": "euler"},
                "i2i": True},
    "flux1_schnell": {"label": "FLUX.1 schnell", "mode": "image", "arg": "--diffusion-model",
                      "components": {"--clip_l": "clip_l", "--t5xxl": "t5xxl", "--vae": "flux_vae"},
                      "defaults": {"steps": 4, "size": 1024, "guidance": 1.0, "negative": False, "sampler": "euler"},
                      "i2i": True},
    "flux1_dev": {"label": "FLUX.1 dev", "mode": "image", "arg": "--diffusion-model",
                  "components": {"--clip_l": "clip_l", "--t5xxl": "t5xxl", "--vae": "flux_vae"},
                  "defaults": {"steps": 20, "size": 1024, "guidance": 1.0, "distilled_guidance": 3.5,
                               "negative": False, "sampler": "euler"}, "i2i": True},
    "flux2_klein_4b": {"label": "FLUX.2 klein 4B", "mode": "image", "arg": "--diffusion-model",
                       "components": {"--llm": "qwen3_4b", "--vae": "flux2_vae"},
                       "defaults": {"steps": 4, "size": 1024, "guidance": 1.0, "negative": False, "sampler": "euler"},
                       "i2i": False, "ref": True},
    "flux2_klein_base_4b": {"label": "FLUX.2 klein Base 4B", "mode": "image", "arg": "--diffusion-model",
                            "components": {"--llm": "qwen3_4b", "--vae": "flux2_vae"},
                            "defaults": {"steps": 20, "size": 1024, "guidance": 4.0, "negative": True,
                                         "sampler": "euler"}, "i2i": False, "ref": True},
    "flux2_klein_9b": {"label": "FLUX.2 klein 9B", "mode": "image", "arg": "--diffusion-model",
                       "components": {"--llm": "qwen3_8b", "--vae": "flux2_vae"},
                       "defaults": {"steps": 4, "size": 1024, "guidance": 1.0, "negative": False, "sampler": "euler"},
                       "i2i": False, "ref": True},
    # Qwen-Image: Standardwerte aus den Rezepten von sd.cpp (examples/server/recipes)
    "qwen_image": {"label": "Qwen-Image", "mode": "image", "arg": "--diffusion-model",
                   "components": {"--llm": "qwen25vl_7b", "--vae": "qwen_image_vae"},
                   "defaults": {"steps": 20, "size": 1024, "guidance": 4.0, "negative": True, "sampler": "euler",
                                "flow_shift": 3.0}, "i2i": False},
    "qwen_image21": {"label": "Qwen-Image 2.1", "mode": "image", "arg": "--diffusion-model",
                     "components": {"--llm": "qwen3vl_8b", "--vae": "qwen_image21_vae"},
                     "defaults": {"steps": 20, "size": 1024, "guidance": 1.0, "negative": False, "sampler": "euler",
                                  "multiple": 32}, "i2i": False},
    "qwen_image21_turbo": {"label": "Qwen-Image 2.1 Turbo", "mode": "image", "arg": "--diffusion-model",
                           "components": {"--llm": "qwen3vl_8b", "--vae": "qwen_image21_vae"},
                           "defaults": {"steps": 8, "size": 1024, "guidance": 1.0, "negative": False,
                                        "sampler": "euler", "multiple": 32,
                                        "sigmas": [1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534,
                                                   0.414568, 0.0]}, "i2i": False},
    "wan21": {"label": "Wan 2.1 (Video)", "mode": "video", "arg": "--diffusion-model",
              "components": {"--t5xxl": "umt5", "--vae": "wan21_vae"},
              "defaults": {"steps": 20, "width": 832, "height": 480, "size": 832, "guidance": 6.0, "negative": True,
                           "sampler": "euler", "flow_shift": 3.0, "frames": 33, "fps": 16}, "i2i": False},
    "wan21_i2v": {"label": "Wan 2.1 Bild → Video", "mode": "video", "arg": "--diffusion-model",
                  "components": {"--t5xxl": "umt5", "--vae": "wan21_vae"},
                  "defaults": {"steps": 20, "width": 832, "height": 480, "size": 832, "guidance": 5.0,
                               "negative": True, "sampler": "euler", "flow_shift": 3.0, "frames": 33, "fps": 16},
                  "i2i": True, "needs_image": True},
    "wan22_5b": {"label": "Wan 2.2 TI2V 5B (Video)", "mode": "video", "arg": "--diffusion-model",
                 "components": {"--t5xxl": "umt5", "--vae": "wan22_vae"},
                 "defaults": {"steps": 20, "width": 832, "height": 480, "size": 832, "guidance": 5.0,
                              "negative": True, "sampler": "euler", "flow_shift": 5.0, "frames": 33, "fps": 24},
                 "i2i": True},
}

UNSUPPORTED_TEXT = ("Diese Art von GGUF-Bild-/Videomodell kennt LocalAI noch nicht (unbekannte Zusatzdateien). "
                    "Unterstützt: Stable Diffusion 1.x/2.x/XL/Turbo (Einzeldatei), Z-Image, FLUX.1 schnell/dev, "
                    "FLUX.2 klein, Qwen-Image (1 und 2.1), Wan 2.1 (1.3B/14B), Wan 2.2 TI2V 5B.")

# Sprachmodell-Architekturen, die als Zusatzdatei (Textencoder) dienen, aber auch normale Chatmodelle sind
_DIFF_ARCH = {"flux": "flux", "wan": "wan", "lumina2": "lumina2", "sd1": "sd", "sd2": "sd", "sdxl": "sdxl",
              "sd3": "sd3", "ltxv": "ltxv", "hyvid": "hyvid", "qwen_image": "qwen_image", "qwen_image21": "qwen_image",
              "hidream": "hidream",
              "cosmos": "cosmos", "aura": "aura", "chroma": "chroma"}
COMPONENT_ARCH = ("t5encoder", "t5", "clip", "umt5")
# Sprachmodell-Teile ohne Tokenizer (z. B. MTP-/Draft-Köpfe): nicht als Bildmodell anzeigen
_LLM_HINT = ("llama", "qwen2", "qwen3", "qwen3moe", "gemma3", "gemma4", "mistral3", "glm4", "deepseek2", "gpt-oss")


def classify(meta: dict[str, Any], filename: str, repo: str = "") -> dict[str, Any] | None:
    """GGUF-Metadaten -> Diffusionsmodell? Ergebnis: {"family": ... oder None, "mode": "image"/"video"}.
    None = kein Bild-/Videomodell (normales Sprachmodell oder Zusatzdatei)."""
    if not meta or meta.get("has_tokenizer"):
        return None
    arch = (meta.get("architecture") or "").lower()
    if arch in COMPONENT_ARCH:
        return None
    pre: set[str] = set(meta.get("tensor_prefixes") or [])
    roots = {p.split(".")[0] for p in pre}
    name = (filename + " " + repo).lower()
    fam: str | None = None
    diffusion = False
    if "first_stage_model.decoder" in pre and ("cond_stage_model.transformer" in pre or "conditioner.embedders" in pre
                                               or "cond_stage_model.model" in pre):
        diffusion = True  # Stable Diffusion als Einzeldatei (UNet + Textencoder + VAE)
        xl = "cond_stage_model.1" in pre or "conditioner.embedders" in pre
        turbo = "turbo" in name
        fam = "sd_turbo" if turbo else ("sdxl" if xl else "sd")
    elif arch.startswith("qwen_image") or ("transformer_blocks" in roots and "txt_in" in roots and "img_in" in roots):
        diffusion = True
        v21 = arch == "qwen_image21" or "txt_in.text_norm" in pre or "txt_in.in_layer" in pre \
            or re.search(r"image[._ -]?2[._-]?1", name)
        if re.search(r"edit|layered", name):
            fam = None  # Bearbeitungs-/Ebenen-Modelle: (noch) nicht unterstützt
        elif v21:
            fam = "qwen_image21_turbo" if "turbo" in name else "qwen_image21"
        else:
            fam = "qwen_image"
    elif arch in _DIFF_ARCH or "double_blocks" in roots or ("blocks" in roots and "patch_embedding" in roots) \
            or ("cap_embedder" in roots and "layers" in roots) or "joint_blocks" in roots:
        diffusion = True
        flux2 = re.search(r"flux[._-]?2", name)
        if "chroma" in name:
            fam = None
        elif flux2 or ("double_blocks" in roots and "double_stream_modulation_img" in roots):
            if "klein" in name:
                if "9b" in name:
                    fam = "flux2_klein_9b"
                else:
                    fam = "flux2_klein_base_4b" if "base" in name else "flux2_klein_4b"
        elif arch == "flux" or "double_blocks" in roots:
            if "kontext" in name or "fill" in name or "canny" in name or "depth" in name:
                fam = None
            else:
                fam = "flux1_dev" if "dev" in name and "schnell" not in name else "flux1_schnell"
        elif arch == "wan" or ("blocks" in roots and "patch_embedding" in roots):
            if re.search(r"2\.?2", name) and ("ti2v" in name or "5b" in name):
                fam = "wan22_5b"
            elif re.search(r"2\.?2", name) or "a14b" in name or "vace" in name or "s2v" in name \
                    or "flf2v" in name or "fun" in name or "animate" in name:
                fam = None  # Zwei-Modell-Varianten (A14B) bzw. Spezialmodelle: (noch) nicht unterstützt
            elif "i2v" in name:
                fam = "wan21_i2v"
            else:
                fam = "wan21"
        elif "cap_embedder" in roots or arch == "lumina2":
            if re.search(r"z[._-]?image", name):
                fam = "z_image_turbo" if "turbo" in name else "z_image"
    if not diffusion and ("model.diffusion_model" in pre or "first_stage_model.decoder" in pre):
        diffusion = True
    if not diffusion and pre and arch not in _LLM_HINT:
        # Ohne Tokenizer kann llama.cpp die Datei nie als Chatmodell laden -> unbekanntes Bild-/Videomodell
        diffusion = True
    if not diffusion:
        return None
    mode = FAMILIES[fam]["mode"] if fam else ("video" if arch in ("wan", "ltxv", "hyvid") or
                                              re.search(r"video|wan2|ltx|hunyuan", name) else "image")
    return {"family": fam, "mode": mode}


def component_path(key: str) -> Path:
    c = COMPONENTS[key]
    return COMPONENTS_DIR / c["repo"].replace("/", "--") / c["file"]


def components_for(family: str | None) -> list[dict[str, Any]]:
    """Zusatzdateien einer Familie mit Status (vorhanden?)."""
    if not family or family not in FAMILIES:
        return []
    out = []
    for arg, key in FAMILIES[family]["components"].items():
        p = component_path(key)
        c = COMPONENTS[key]
        out.append({"key": key, "arg": arg, "label": c["label"], "repo": c["repo"], "file": c["file"],
                    "size": c["size"], "path": str(p), "present": p.is_file()})
    return out


def hub_family(repo: str, pipe: str = "") -> dict[str, Any] | None:
    """Hub: GGUF-Repository als Bild-/Videomodell erkennen (nur nach Name/Typ, ohne Download)."""
    low = repo.lower()
    if re.search(r"(encoder|text[_-]?encoder|vae|lora|controlnet|upscal|clip[_-]?vision|mmproj)", low):
        return None
    fam: str | None = None
    if re.search(r"qwen[._-]?image", low):
        if re.search(r"edit|layered", low):
            fam = None
        elif re.search(r"qwen[._-]?image[._-]?2[._-]?1", low):
            fam = "qwen_image21_turbo" if "turbo" in low else "qwen_image21"
        elif re.search(r"qwen[._-]?image[._-]?2[._-]?[02-9]", low) and not re.search(r"2512", low):
            fam = None  # unbekannte neuere Version
        else:
            fam = "qwen_image"
        if fam is None:
            return {"family": None, "mode": "image", "supported": False, "label": "", "extra_size": 0, "extra": []}
    elif re.search(r"z[._-]?image", low):
        fam = "z_image_turbo" if "turbo" in low else "z_image"
    elif re.search(r"flux[._-]?2", low) and "klein" in low:
        fam = "flux2_klein_9b" if "9b" in low else ("flux2_klein_base_4b" if "base" in low else "flux2_klein_4b")
    elif re.search(r"flux[._-]?1", low) and not re.search(r"kontext|fill|canny|depth|redux", low):
        fam = "flux1_schnell" if "schnell" in low else ("flux1_dev" if "dev" in low else None)
    elif re.search(r"wan[._-]?2[._-]?2", low) and re.search(r"ti2v|5b", low):
        fam = "wan22_5b"
    elif re.search(r"wan[._-]?2[._-]?1", low) and not re.search(r"vace|flf2v|fun|s2v", low):
        fam = "wan21_i2v" if "i2v" in low else "wan21"
    elif re.search(r"stable-diffusion|sd-?turbo|sdxl", low) and not re.search(r"3\.5|-3-|sd3|inpaint", low):
        fam = "sd_turbo" if "turbo" in low else ("sdxl" if re.search(r"xl", low) else "sd")
    known = fam is not None
    if not known and pipe not in ("text-to-image", "image-to-image", "text-to-video", "image-to-video"):
        return None
    mode = FAMILIES[fam]["mode"] if fam else ("video" if "video" in pipe else "image")
    extra = sum(COMPONENTS[k]["size"] for k in FAMILIES[fam]["components"].values()) if fam else 0
    return {"family": fam, "mode": mode, "supported": known, "label": FAMILIES[fam]["label"] if fam else "",
            "extra_size": extra,
            "extra": [COMPONENTS[k]["label"] for k in FAMILIES[fam]["components"].values()] if fam else []}


# --------------------------------------------------------------------------- Zusatzdateien laden
def _hf_headers() -> dict[str, str]:
    h = {"User-Agent": "LocalAI"}
    try:
        from . import config
        tok = config.hf_token()
        if tok:
            h["Authorization"] = f"Bearer {tok}"
    except Exception:  # noqa: BLE001
        pass
    return h


def download_component(key: str, progress: Callable[[int, int], None] | None = None,
                       cancelled: Callable[[], bool] | None = None) -> Path:
    """Eine Zusatzdatei herunterladen (mit Fortsetzen nach Abbruch). Gibt den Pfad zurück."""
    c = COMPONENTS[key]
    dest = component_path(key)
    if dest.is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    url = f"{HF}/{c['repo']}/resolve/main/{c['file']}"
    for attempt in range(5):
        have = part.stat().st_size if part.exists() else 0
        headers = _hf_headers()
        if have:
            headers["Range"] = f"bytes={have}-"
        try:
            with httpx.Client(timeout=httpx.Timeout(30, read=120), follow_redirects=True) as cl:
                with cl.stream("GET", url, headers=headers) as r:
                    if r.status_code == 416:  # schon komplett
                        break
                    if r.status_code in (401, 403):
                        raise RuntimeError(f"Zugriff auf {c['repo']} verweigert (Hugging Face).")
                    r.raise_for_status()
                    if have and r.status_code != 206:
                        have = 0  # Server kann nicht fortsetzen -> neu
                    total = have + int(r.headers.get("content-length") or 0)
                    with open(part, "ab" if have else "wb") as fh:
                        done = have
                        for chunk in r.iter_bytes(1 << 20):
                            if cancelled and cancelled():
                                raise RuntimeError("abgebrochen")
                            fh.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, total)
            break
        except (httpx.HTTPError, OSError) as exc:
            log.warning("Download %s unterbrochen (%s), neuer Versuch ...", c["file"], exc)
            time.sleep(min(30, 2 ** attempt))
    else:
        raise RuntimeError(f"Download von {c['label']} ({c['repo']}) fehlgeschlagen.")
    part.replace(dest)
    log.info("Zusatzdatei geladen: %s", dest)
    return dest
