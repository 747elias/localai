"""llama.cpp-Engines: neueste Version von GitHub ermitteln, herunterladen, entpacken.

Asset-Namen werden per Muster gesucht (nicht hart codiert):
  Windows CPU:    ...-bin-win-cpu-x64.zip
  Windows Vulkan: ...-bin-win-vulkan-x64.zip
  Linux (nur für Tests): ...-bin-ubuntu-x64.(zip|tar.gz) / ...-bin-ubuntu-vulkan-x64...
"""
from __future__ import annotations

import json
import platform
import logging
import os
import re
import shutil
import sys
import tarfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx

from .paths import ENGINES_DIR, EXE_SUFFIX, IS_WINDOWS

_ARCH = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "x64"

log = logging.getLogger("localai.engines")

GITHUB_REPO = "ggml-org/llama.cpp"
UA = {"User-Agent": "LocalAI-Launcher"}

ENGINE_KINDS: dict[str, dict[str, Any]] = {
    "cpu": {
        "dir": ENGINES_DIR / "llamacpp-cpu",
        "label": "llama.cpp CPU",
        "pattern_win": r"bin-win-cpu-x64\.zip$",
        "pattern_linux": rf"bin-ubuntu-{_ARCH}\.(zip|tar\.gz)$",
    },
    "vulkan": {
        "dir": ENGINES_DIR / "llamacpp-vulkan",
        "label": "llama.cpp Vulkan (GPU)",
        "pattern_win": r"bin-win-vulkan-x64\.zip$",
        "pattern_linux": rf"bin-ubuntu-vulkan-{_ARCH}\.(zip|tar\.gz)$",
    },
    # stable-diffusion.cpp (GGUF-Bild- und Videomodelle) - wird erst beim ersten Bildmodell geladen
    "sd-cpu": {
        "dir": ENGINES_DIR / "sdcpp-cpu",
        "label": "stable-diffusion.cpp CPU",
        "repo": "leejet/stable-diffusion.cpp",
        "exe": "sd-server",
        "pattern_win": r"bin-win-cpu-x64\.zip$",
        "pattern_linux": r"bin-Linux-Ubuntu-[\d.]+-x86_64\.zip$",
    },
    "sd-vulkan": {
        "dir": ENGINES_DIR / "sdcpp-vulkan",
        "label": "stable-diffusion.cpp Vulkan (GPU)",
        "repo": "leejet/stable-diffusion.cpp",
        "exe": "sd-server",
        "pattern_win": r"bin-win-vulkan-x64\.zip$",
        "pattern_linux": r"bin-Linux-Ubuntu-[\d.]+-x86_64-vulkan\.zip$",
    },
}
LLAMA_KINDS = ("cpu", "vulkan")
SD_KINDS = ("sd-cpu", "sd-vulkan")

VC_DLLS = ["msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "msvcp140_atomic_wait.dll",
           "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll", "vcomp140.dll"]

ProgressCB = Callable[[int, int], None]


class EngineError(Exception):
    pass


def server_exe_name(kind: str = "cpu") -> str:
    return f"{ENGINE_KINDS[kind].get('exe', 'llama-server')}{EXE_SUFFIX}"


def engine_dir(kind: str) -> Path:
    return ENGINE_KINDS[kind]["dir"]


def engine_info(kind: str) -> dict[str, Any] | None:
    """Installierte Engine (version.json) oder None."""
    d = engine_dir(kind)
    vf = d / "version.json"
    info: dict[str, Any] = {}
    if vf.exists():
        try:
            info = json.loads(vf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
    exe = None
    if info.get("exe"):
        cand = d / info["exe"]
        if cand.exists():
            exe = cand
    if exe is None and d.exists():
        found = sorted(d.rglob(server_exe_name(kind)))
        if found:
            exe = found[0]
    if exe is None:
        return None
    info["exe_path"] = str(exe)
    info.setdefault("tag", "unbekannt")
    return info


def engine_exe(kind: str) -> Path | None:
    info = engine_info(kind)
    return Path(info["exe_path"]) if info else None


# --------------------------------------------------------------------------- GitHub
def _asset_pattern(kind: str) -> str:
    return ENGINE_KINDS[kind]["pattern_win" if IS_WINDOWS else "pattern_linux"]


API = f"https://api.github.com/repos/{GITHUB_REPO}"
WEB = f"https://github.com/{GITHUB_REPO}"
API_HEADERS = {"Accept": "application/vnd.github+json", **UA}


def _short(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return f"{type(exc).__name__}: {str(exc)[:80]}"


def has_assets(release: dict[str, Any], kinds: tuple[str, ...] = LLAMA_KINDS) -> bool:
    return all(any(re.search(_asset_pattern(k), a["name"]) and not a["name"].startswith("cudart")
                   for a in release.get("assets", [])) for k in kinds)


def _api_rel(d: dict[str, Any]) -> dict[str, Any]:
    return {"tag": d["tag_name"], "body": d.get("body") or "", "prerelease": bool(d.get("prerelease")),
            "assets": [{"name": a["name"], "url": a["browser_download_url"], "size": a.get("size", 0)}
                       for a in d.get("assets", [])]}


def _web_rel(client: httpx.Client, tag: str) -> dict[str, Any]:
    r = client.get(f"{WEB}/releases/expanded_assets/{tag}")
    r.raise_for_status()
    names = list(dict.fromkeys(re.findall(rf'href="(/{re.escape(GITHUB_REPO)}/releases/download/[^"]+)"', r.text)))
    return {"tag": tag, "body": "", "prerelease": False,
            "assets": [{"name": n.rsplit("/", 1)[-1], "url": "https://github.com" + n, "size": 0} for n in names]}


def _linked_build_tag(client: httpx.Client, rel: dict[str, Any]) -> str | None:
    """Offizielle Version (z. B. v1.1.1) -> zugehoeriger Build (b1234) ueber nightly-tag.txt bzw. Beschreibung."""
    for a in rel.get("assets", []):
        if a["name"] == "nightly-tag.txt":
            try:
                r = client.get(a["url"])
                r.raise_for_status()
                tag = r.text.strip()
                if re.fullmatch(r"[\w.\-]+", tag):
                    return tag
            except httpx.HTTPError as exc:
                log.warning("nightly-tag.txt nicht lesbar: %s", exc)
    m = re.search(r"/releases/(?:tag|download)/(b\d+)", rel.get("body") or "")
    return m.group(1) if m else None


def latest_release(client: httpx.Client | None = None, kinds: tuple[str, ...] = ("cpu", "vulkan")) -> dict[str, Any]:
    """Neuester llama.cpp-Build, der die benoetigten Pakete enthaelt.

    llama.cpp veroeffentlicht seit 2026 zwei Arten von Releases:
      - Builds "b1234" (als Vorabversion markiert) mit allen Programmpaketen,
      - offizielle Versionen "v1.2.3" (= releases/latest), die nur auf einen Build verweisen
        (Datei nightly-tag.txt) und selbst keine Programmpakete enthalten.
    Wir nehmen den neuesten Build mit passenden Paketen (wichtig fuer brandneue Modellarchitekturen).
    Reihenfolge: GitHub-API Release-Liste -> API releases/latest (+Verweis) -> Webseite (ohne API-Limit).
    """
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=True, headers=UA)
    errors: list[str] = []
    try:
        # 1) API: Liste der neuesten Releases (inkl. Vorabversionen), erstes mit passenden Paketen
        try:
            r = client.get(f"{API}/releases", params={"per_page": 30}, headers=API_HEADERS)
            r.raise_for_status()
            for d in r.json():
                rel = _api_rel(d)
                if not d.get("draft") and has_assets(rel, kinds):
                    return rel
            errors.append("API-Liste: kein Release mit passenden Paketen")
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            errors.append(f"API-Liste: {_short(exc)}")
        # 2) API: releases/latest, ggf. Verweis auf den Build folgen
        try:
            r = client.get(f"{API}/releases/latest", headers=API_HEADERS)
            r.raise_for_status()
            rel = _api_rel(r.json())
            if has_assets(rel, kinds):
                return rel
            tag = _linked_build_tag(client, rel)
            if tag:
                r = client.get(f"{API}/releases/tags/{tag}", headers=API_HEADERS)
                r.raise_for_status()
                rel = _api_rel(r.json())
                if has_assets(rel, kinds):
                    return rel
            errors.append("API latest: keine passenden Pakete")
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            errors.append(f"API latest: {_short(exc)}")
        # 3) Webseite (kein API-Limit): Release-Liste nach Build-Tags durchsuchen
        try:
            r = client.get(f"{WEB}/releases")
            r.raise_for_status()
            tags = list(dict.fromkeys(re.findall(rf"/{re.escape(GITHUB_REPO)}/releases/tag/(b\d+)", r.text)))
            tags.sort(key=lambda t: -int(t[1:]))
            for tag in tags[:5]:
                rel = _web_rel(client, tag)
                if has_assets(rel, kinds):
                    return rel
            errors.append("Webseite: kein Build mit passenden Paketen")
        except httpx.HTTPError as exc:
            errors.append(f"Webseite: {_short(exc)}")
        # 4) Webseite: Weiterleitung von releases/latest + nightly-tag.txt
        try:
            r = client.get(f"{WEB}/releases/latest", follow_redirects=False)
            m = re.search(r"/releases/tag/([^/?#]+)", r.headers.get("location", ""))
            if m:
                rel = _web_rel(client, m.group(1))
                if has_assets(rel, kinds):
                    return rel
                tag = _linked_build_tag(client, rel)
                if tag:
                    rel = _web_rel(client, tag)
                    if has_assets(rel, kinds):
                        return rel
            errors.append(f"Webseite latest: keine passenden Pakete (HTTP {r.status_code})")
        except httpx.HTTPError as exc:
            errors.append(f"Webseite latest: {_short(exc)}")
        log.error("llama.cpp-Release nicht gefunden: %s", " | ".join(errors))
        raise EngineError(f"Keine llama.cpp-Version mit passenden {'Windows' if IS_WINDOWS else 'Linux'}-Paketen gefunden. Internet/GitHub "
                          "erreichbar? Details im Log. (" + "; ".join(errors)[:400] + ")")
    finally:
        if own:
            client.close()


SD_REPO = "leejet/stable-diffusion.cpp"


def latest_sd_release(client: httpx.Client | None = None) -> dict[str, Any]:
    """Neueste stable-diffusion.cpp-Version mit Programmpaketen (Tags "master-123-abc1234").
    Reihenfolge: GitHub-API -> Webseite (ohne API-Limit)."""
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=True, headers=UA)
    errors: list[str] = []
    kinds = SD_KINDS

    def ok(rel: dict[str, Any]) -> bool:
        return all(any(re.search(_asset_pattern(k), a["name"]) for a in rel.get("assets", [])) for k in kinds)
    try:
        try:
            r = client.get(f"https://api.github.com/repos/{SD_REPO}/releases", params={"per_page": 20},
                           headers=API_HEADERS)
            r.raise_for_status()
            for d in r.json():
                rel = _api_rel(d)
                if not d.get("draft") and ok(rel):
                    return rel
            errors.append("API: kein Release mit passenden Paketen")
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            errors.append(f"API: {_short(exc)}")
        try:
            r = client.get(f"https://github.com/{SD_REPO}/releases")
            r.raise_for_status()
            tags = list(dict.fromkeys(re.findall(rf"/{re.escape(SD_REPO)}/releases/tag/([\w.\-]+)", r.text)))
            for tag in tags[:6]:
                rr = client.get(f"https://github.com/{SD_REPO}/releases/expanded_assets/{tag}")
                rr.raise_for_status()
                names = list(dict.fromkeys(re.findall(
                    rf'href="(/{re.escape(SD_REPO)}/releases/download/[^"]+)"', rr.text)))
                rel = {"tag": tag, "body": "", "prerelease": False,
                       "assets": [{"name": n.rsplit("/", 1)[-1], "url": "https://github.com" + n, "size": 0}
                                  for n in names]}
                if ok(rel):
                    return rel
            errors.append("Webseite: kein Release mit passenden Paketen")
        except httpx.HTTPError as exc:
            errors.append(f"Webseite: {_short(exc)}")
        log.error("stable-diffusion.cpp-Release nicht gefunden: %s", " | ".join(errors))
        raise EngineError("Keine stable-diffusion.cpp-Version mit passenden Paketen gefunden. Internet/GitHub "
                          "erreichbar? (" + "; ".join(errors)[:400] + ")")
    finally:
        if own:
            client.close()


def find_asset(release: dict[str, Any], kind: str) -> dict[str, Any]:
    pat = re.compile(_asset_pattern(kind))
    matches = [a for a in release["assets"] if pat.search(a["name"]) and not a["name"].startswith("cudart")]
    if not matches:
        raise EngineError(f"Kein passendes Download-Paket für {ENGINE_KINDS[kind]['label']} "
                          f"in Version {release['tag']} gefunden.")
    return matches[0]


# --------------------------------------------------------------------------- Installation
def _download(url: str, dest: Path, progress: ProgressCB | None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=httpx.Timeout(60, read=120), follow_redirects=True, headers=UA) as c:
        with c.stream("GET", url) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done = 0
            with open(dest, "wb") as fh:
                for chunk in r.iter_bytes(1 << 20):
                    fh.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)


def _extract(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for m in z.infolist():
                p = (target / m.filename).resolve()
                if not str(p).startswith(str(target.resolve())):
                    raise EngineError("Ungültiger Pfad im Archiv")
            z.extractall(target)
    else:
        with tarfile.open(archive) as t:
            t.extractall(target, filter="data")
    if not IS_WINDOWS:
        for f in target.rglob("*"):
            if f.is_file() and (f.name.startswith(("llama-", "sd-", "sd_")) or f.suffix == ".so" or ".so." in f.name):
                f.chmod(0o755)


def lib_env(exe_dir: Path, base: dict[str, str] | None = None) -> dict[str, str]:
    """Linux: Bibliotheken (libllama.so, libggml*.so) neben llama-server finden."""
    env = dict(os.environ if base is None else base)
    if not IS_WINDOWS:
        old = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = str(exe_dir) + (os.pathsep + old if old else "")
    return env


def _copy_vc_runtime(exe_dir: Path) -> None:
    """Visual-C++-Laufzeit-DLLs (aus Paket msvc-runtime / Python) neben llama-server.exe legen."""
    if not IS_WINDOWS:
        return
    sources = [Path(sys.prefix), Path(sys.prefix) / "Scripts", Path(sys.base_prefix), Path(sys.executable).parent]
    for name in VC_DLLS:
        if (exe_dir / name).exists():
            continue
        for s in sources:
            f = s / name
            if f.exists():
                try:
                    shutil.copy2(f, exe_dir / name)
                except OSError as exc:
                    log.warning("Kopieren von %s fehlgeschlagen: %s", name, exc)
                break


def install(kind: str, release: dict[str, Any] | None = None, progress: ProgressCB | None = None) -> dict[str, Any]:
    """Engine herunterladen und atomar ersetzen. Wirft EngineError mit deutscher Meldung."""
    try:
        release = release or (latest_sd_release() if kind in SD_KINDS else latest_release())
    except httpx.HTTPError as exc:
        raise EngineError(f"GitHub nicht erreichbar: {exc}") from exc
    asset = find_asset(release, kind)
    final = engine_dir(kind)
    exe_name = server_exe_name(kind)
    tmp_root = ENGINES_DIR / "_tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    archive = tmp_root / asset["name"]
    staging = tmp_root / f"{final.name}.new"
    shutil.rmtree(staging, ignore_errors=True)
    log.info("Lade %s (%s)", asset["name"], asset["url"])
    try:
        _download(asset["url"], archive, progress)
    except httpx.HTTPError as exc:
        raise EngineError(f"Download von {asset['name']} fehlgeschlagen: {exc}") from exc
    try:
        _extract(archive, staging)
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
        raise EngineError(f"Entpacken von {asset['name']} fehlgeschlagen: {exc}") from exc
    exes = sorted(staging.rglob(exe_name), key=lambda p: len(p.parts))
    if not exes:
        raise EngineError(f"{exe_name} nicht im Paket {asset['name']} gefunden.")
    exe = exes[0]
    _copy_vc_runtime(exe.parent)
    info = {"tag": release["tag"], "asset": asset["name"], "exe": str(exe.relative_to(staging)).replace("\\", "/"),
            "installed": datetime.now().isoformat(timespec="seconds")}
    (staging / "version.json").write_text(json.dumps(info, indent=2), encoding="utf-8")

    old = tmp_root / f"{final.name}.old"
    shutil.rmtree(old, ignore_errors=True)
    try:
        if final.exists():
            final.rename(old)
    except OSError as exc:
        raise EngineError("Die alte Engine ist noch in Benutzung. Bitte zuerst das Modell entladen.") from exc
    staging.rename(final)
    shutil.rmtree(old, ignore_errors=True)
    try:
        archive.unlink()
        tmp_root.rmdir()
    except OSError:
        pass
    log.info("%s installiert: %s", ENGINE_KINDS[kind]["label"], release["tag"])
    return info


# --------------------------------------------------------------------------- Geräte (Vulkan)
_HELP_CACHE: dict[tuple[str, float], str] = {}


def help_text(exe: Path) -> str:
    """Ausgabe von `llama-server --help` (zwischengespeichert), um unterstützte Optionen zu erkennen."""
    import subprocess

    try:
        key = (str(exe), exe.stat().st_mtime)
    except OSError:
        return ""
    if key in _HELP_CACHE:
        return _HELP_CACHE[key]
    kw: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {"env": lib_env(exe.parent)}
    try:
        r = subprocess.run([str(exe), "--help"], capture_output=True, text=True, timeout=30,
                           cwd=str(exe.parent), errors="replace", **kw)
        text = (r.stdout or "") + "\n" + (r.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("llama-server --help fehlgeschlagen: %s", exc)
        text = ""
    _HELP_CACHE[key] = text
    return text


def list_vulkan_devices(timeout: float = 40.0) -> dict[str, Any]:
    """`llama-server --list-devices` der Vulkan-Engine ausführen."""
    import subprocess

    exe = engine_exe("vulkan")
    if not exe:
        return {"ok": False, "devices": [], "reason": "Vulkan-Engine nicht installiert"}
    try:
        kw: dict[str, Any] = {}
        if IS_WINDOWS:
            kw["creationflags"] = 0x08000000
        else:
            kw["env"] = lib_env(exe.parent)
        r = subprocess.run([str(exe), "--list-devices"], capture_output=True, text=True, timeout=timeout,
                           cwd=str(exe.parent), errors="replace", **kw)
        out = (r.stdout or "") + "\n" + (r.stderr or "")
        devs = []
        for line in out.splitlines():
            m = re.match(r"\s*(Vulkan\d+):\s*(.+)$", line)
            if m:
                devs.append({"id": m.group(1), "name": m.group(2).strip()})
        if devs:
            return {"ok": True, "devices": devs, "reason": ""}
        if IS_WINDOWS:
            reason = "Keine Vulkan-GPU gefunden (Grafiktreiber aktuell?)"
        elif "libvulkan" in out:
            reason = "Vulkan-Bibliothek fehlt: einmalig 'sudo apt install libvulkan1 mesa-vulkan-drivers' ausführen"
        else:
            reason = ("Keine Vulkan-GPU gefunden (Mesa-Treiber fehlt? 'sudo apt install mesa-vulkan-drivers'; "
                      "Benutzer braucht Zugriff auf /dev/dri - Gruppe 'render')")
        return {"ok": False, "devices": [], "reason": reason, "output": out[-2000:]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "devices": [], "reason": f"Vulkan-Prüfung fehlgeschlagen: {exc}"}


def progress_printer(label: str) -> ProgressCB:
    """Fortschrittsanzeige für die Konsole (nur ASCII)."""
    state = {"t0": time.time(), "last": 0.0}

    def cb(done: int, total: int) -> None:
        now = time.time()
        if now - state["last"] < 0.25 and done != total:
            return
        state["last"] = now
        mb = done / 1e6
        speed = mb / max(now - state["t0"], 0.01)
        if total:
            pct = done * 100 / total
            bar = "#" * int(pct / 4)
            sys.stdout.write(f"\r  {label}: [{bar:<25}] {pct:5.1f}%  {mb:7.1f}/{total/1e6:.1f} MB  {speed:5.1f} MB/s ")
        else:
            sys.stdout.write(f"\r  {label}: {mb:7.1f} MB  {speed:5.1f} MB/s ")
        sys.stdout.flush()

    return cb
