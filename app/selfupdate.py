"""LocalAI selbst aktualisieren: neueste Version von GitHub (Branch main) holen, Programmdateien
ersetzen und neu starten.

Nur Programmdateien werden ersetzt (app/, Start-/Stopp-Skripte, README, pyproject.toml, uv.lock).
Modelle, Engines, Einstellungen, Chats, Downloads, Logs und die Python-Umgebung bleiben unberührt.

Neustart: Der Server beendet sich mit Code 42. start.bat / start.sh erkennen das, übernehmen ein
neues Startskript (start.bat.new - eine laufende .bat-Datei darf man nicht überschreiben), führen
"uv sync" aus (neue Pakete) und starten LocalAI ohne neues Browserfenster wieder.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

from . import config
from .paths import APP_DIR, DATA_DIR, IS_WINDOWS, LOGS_DIR, ROOT

log = logging.getLogger("localai.selfupdate")

DEFAULT_REPO = "747elias/localai"
BRANCH = "main"
RESTART_CODE = 42
INSTALLED_FILE = DATA_DIR / "installed.json"
BUILD_FILE = APP_DIR / "build.json"          # wird beim Packen (ZIP/tar.gz) mitgeliefert
WORK_DIR = ROOT / "_update"
UPDATE_LOG = LOGS_DIR / "selfupdate.log"
UA = {"User-Agent": "LocalAI-Updater"}
MAX_ZIP = 200 * 1024 * 1024

# Dateien im Hauptordner, die zum Programm gehören (pro Betriebssystem)
TOP_FILES_WIN = {"start.bat": "start.bat.new", "stop.bat": "stop.bat", "README.md": "README.md"}
TOP_FILES_LINUX = {"start.sh": "start.sh", "stop.sh": "stop.sh", "README-linux.md": "README.md"}
TOP_FILES_COMMON = ("pyproject.toml", "uv.lock", ".python-version")

EXIT: dict[str, int] = {"code": 0}
STATE: dict[str, Any] = {"running": False, "step": "", "progress": None, "error": None, "done": False}
_CHECK: dict[str, Any] = {"at": 0.0, "result": None}
_lock = threading.Lock()


def repo() -> str:
    r = str(config.load().get("update_repo") or DEFAULT_REPO).strip()
    return r if re.fullmatch(r"[\w.\-]+/[\w.\-]+", r) else DEFAULT_REPO


def _api_base() -> str:
    return os.environ.get("LOCALAI_UPDATE_API") or f"https://api.github.com/repos/{repo()}"


def _zip_urls(sha: str) -> list[str]:
    tpl = os.environ.get("LOCALAI_UPDATE_ZIP")
    if tpl:
        return [tpl.replace("{sha}", sha)]
    return [f"https://codeload.github.com/{repo()}/zip/{sha}", f"https://github.com/{repo()}/archive/{sha}.zip"]


def _ulog(msg: str) -> None:
    log.info("[Self-Update] %s", msg)
    try:
        with open(UPDATE_LOG, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- Version
def installed() -> dict[str, Any]:
    for f in (INSTALLED_FILE, BUILD_FILE):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("sha"):
                return d
        except (OSError, ValueError):
            pass
    return {}


def _latest() -> dict[str, Any]:
    """Neuesten Stand von main ermitteln (GitHub-API, sonst Git-Protokoll als Ersatz)."""
    try:
        r = httpx.get(f"{_api_base()}/commits/{BRANCH}", headers={**UA, "Accept": "application/vnd.github+json"},
                      timeout=15, follow_redirects=True)
        if r.status_code == 200:
            d = r.json()
            c = d.get("commit") or {}
            return {"sha": d["sha"], "date": ((c.get("committer") or {}).get("date") or ""),
                    "message": (c.get("message") or "").split("\n")[0][:200]}
        log.info("GitHub-API antwortet mit %s - versuche Git-Protokoll", r.status_code)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.info("GitHub-API nicht erreichbar (%s) - versuche Git-Protokoll", exc)
    if os.environ.get("LOCALAI_UPDATE_API"):
        raise UpdateError("Update-Server nicht erreichbar.")
    try:
        r = httpx.get(f"https://github.com/{repo()}.git/info/refs", params={"service": "git-upload-pack"},
                      headers=UA, timeout=15, follow_redirects=True)
        m = re.search(rb"([0-9a-f]{40}) refs/heads/" + BRANCH.encode() + rb"\b", r.content)
        if r.status_code == 200 and m:
            return {"sha": m.group(1).decode(), "date": "", "message": ""}
    except httpx.HTTPError as exc:
        raise UpdateError("GitHub ist nicht erreichbar. Internetverbindung prüfen. (" + str(exc) + ")") from exc
    raise UpdateError("Die neueste Version konnte nicht ermittelt werden (GitHub antwortet nicht wie erwartet).")


def _changes(cur: str, latest: str) -> list[dict[str, str]]:
    """Liste der Änderungen seit der installierten Version (nur Titel), höchstens 30."""
    if not cur or os.environ.get("LOCALAI_UPDATE_API"):
        return []
    try:
        r = httpx.get(f"{_api_base()}/commits", params={"sha": latest, "per_page": "30"},
                      headers={**UA, "Accept": "application/vnd.github+json"}, timeout=15)
        if r.status_code != 200:
            return []
        out = []
        for c in r.json():
            if c["sha"] == cur:
                break
            cm = c.get("commit") or {}
            out.append({"message": (cm.get("message") or "").split("\n")[0][:200],
                        "date": ((cm.get("committer") or {}).get("date") or "")})
        return out
    except (httpx.HTTPError, ValueError, KeyError):
        return []


class UpdateError(Exception):
    pass


def check(force: bool = False) -> dict[str, Any]:
    """Gibt zurück: installierte Version, neueste Version, ob ein Update verfügbar ist."""
    with _lock:
        if not force and _CHECK["result"] and time.time() - _CHECK["at"] < 600:
            res = dict(_CHECK["result"])
            res["current"] = installed()
            res["available"] = res["latest"]["sha"] != res["current"].get("sha") if res.get("latest") else None
            return res
    cur = installed()
    try:
        latest = _latest()
    except UpdateError as exc:
        return {"current": cur, "latest": None, "available": None, "error": str(exc), "repo": repo()}
    res = {"current": cur, "latest": latest, "available": latest["sha"] != cur.get("sha"),
           "changes": _changes(cur.get("sha", ""), latest["sha"]) if latest["sha"] != cur.get("sha") else [],
           "error": None, "repo": repo(), "checked_at": time.time()}
    with _lock:
        _CHECK.update({"at": time.time(), "result": res})
    return res


# --------------------------------------------------------------------------- Installieren
def _download(sha: str, dest: Path) -> None:
    last: Exception | None = None
    for url in _zip_urls(sha):
        try:
            with httpx.stream("GET", url, headers=UA, timeout=httpx.Timeout(30, read=60), follow_redirects=True) as r:
                if r.status_code != 200:
                    last = UpdateError(f"Download fehlgeschlagen (HTTP {r.status_code})")
                    continue
                total = int(r.headers.get("content-length") or 0)
                done = 0
                with open(dest, "wb") as fh:
                    for chunk in r.iter_bytes(1 << 16):
                        done += len(chunk)
                        if done > MAX_ZIP:
                            raise UpdateError("Update-Datei ist unerwartet gross - abgebrochen.")
                        fh.write(chunk)
                        STATE["progress"] = (done / total) if total else None
            return
        except httpx.HTTPError as exc:
            last = exc
    raise UpdateError(f"Die neue Version konnte nicht heruntergeladen werden: {last}")


def _extract(zpath: Path, dest: Path) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    base = dest.resolve()
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(base) + os.sep) and target != base:
                raise UpdateError("Ungültige Update-Datei (unsicherer Pfad).")
        z.extractall(dest)
    tops = [p for p in dest.iterdir() if p.is_dir()]
    src = tops[0] if len(tops) == 1 and not (dest / "app").exists() else dest
    for need in ("app/__main__.py", "app/server.py", "pyproject.toml", "start.bat" if IS_WINDOWS else "start.sh"):
        if not (src / need).is_file():
            raise UpdateError(f"Ungültige Update-Datei: {need} fehlt.")
    return src


def _copy(src: Path, dst: Path, mode: int | None = None) -> bool:
    """Datei atomar ersetzen. Gibt True zurück, wenn sich etwas geändert hat."""
    data = src.read_bytes()
    try:
        if dst.read_bytes() == data:
            if mode is not None:
                dst.chmod(mode)
            return False
    except OSError:
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp-update")
    tmp.write_bytes(data)
    if mode is not None:
        tmp.chmod(mode)
    for attempt in range(20):  # Windows: Virenscanner/Editor sperrt Dateien manchmal kurz
        try:
            os.replace(tmp, dst)
            return True
        except PermissionError:
            if attempt == 19:
                tmp.unlink(missing_ok=True)
                raise UpdateError(f"Datei ist gesperrt und kann nicht ersetzt werden: {dst.name} "
                                  "(evtl. in einem anderen Programm geöffnet).") from None
            time.sleep(0.5)
    return True


def _install(src: Path) -> int:
    changed = 0
    # ---- app/ (Programmcode + Weboberfläche)
    new_files = {p.relative_to(src / "app").as_posix() for p in (src / "app").rglob("*")
                 if p.is_file() and "__pycache__" not in p.parts}
    for rel in sorted(new_files):
        changed += _copy(src / "app" / rel, APP_DIR / rel)
    for p in sorted(APP_DIR.rglob("*"), reverse=True):  # entfernte Programmdateien löschen
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(APP_DIR).as_posix()
        if p.is_file() and rel not in new_files and rel != BUILD_FILE.name:
            p.unlink(missing_ok=True)
            changed += 1
            _ulog("entfernt: app/" + rel)
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    BUILD_FILE.unlink(missing_ok=True)  # gilt nur für die ursprünglich ausgepackte Version
    # ---- Dateien im Hauptordner
    for name in TOP_FILES_COMMON:
        if (src / name).is_file():
            changed += _copy(src / name, ROOT / name)
    for name, target in (TOP_FILES_WIN if IS_WINDOWS else TOP_FILES_LINUX).items():
        s = src / name
        if not s.is_file():
            continue
        if name == "start.bat":
            # Die laufende start.bat darf nicht überschrieben werden -> start.bat.new,
            # wird von start.bat nach dem Beenden übernommen
            if (ROOT / "start.bat").read_bytes() != s.read_bytes():
                _copy(s, ROOT / target)
                changed += 1
            continue
        changed += _copy(s, ROOT / target, 0o755 if name.endswith(".sh") else None)
    return changed


def _worker(sha: str, info: dict[str, Any], restart_cb: Any) -> None:
    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        _ulog(f"Update auf {sha[:10]} ({info.get('message', '')}) gestartet")
        STATE.update({"step": "Neue Version herunterladen", "progress": None})
        zpath = WORK_DIR / "update.zip"
        _download(sha, zpath)
        STATE.update({"step": "Auspacken und prüfen", "progress": None})
        src = _extract(zpath, WORK_DIR / "src")
        STATE["step"] = "Dateien ersetzen"
        n = _install(src)
        _ulog(f"{n} Datei(en) aktualisiert")
        INSTALLED_FILE.parent.mkdir(parents=True, exist_ok=True)
        INSTALLED_FILE.write_text(json.dumps({"sha": sha, "date": info.get("date", ""),
                                              "message": info.get("message", ""), "installed_at": time.time()},
                                             ensure_ascii=False, indent=1), encoding="utf-8")
        shutil.rmtree(WORK_DIR, ignore_errors=True)
        with _lock:
            _CHECK["result"] = None
        STATE.update({"step": "Neustart", "done": True})
        _ulog("Fertig - LocalAI startet neu")
        EXIT["code"] = RESTART_CODE
        restart_cb()
    except Exception as exc:  # noqa: BLE001
        log.exception("Self-Update fehlgeschlagen")
        _ulog(f"FEHLER: {exc}")
        STATE.update({"error": str(exc), "running": False, "step": ""})
        shutil.rmtree(WORK_DIR, ignore_errors=True)


def start(restart_cb: Any, force: bool = False) -> dict[str, Any]:
    if STATE["running"]:
        raise UpdateError("Das Update läuft bereits.")
    if (ROOT / ".git").exists() and not os.environ.get("LOCALAI_UPDATE_API"):
        raise UpdateError("Dieser Ordner ist ein Git-Arbeitsordner (Entwicklung) - bitte mit \"git pull\" aktualisieren.")
    res = check(force=True)
    if not res.get("latest"):
        raise UpdateError(res.get("error") or "Die neueste Version konnte nicht ermittelt werden.")
    if not res["available"] and not force:
        return {"ok": True, "started": False, "message": "LocalAI ist bereits auf dem neuesten Stand."}
    STATE.update({"running": True, "step": "Start", "progress": None, "error": None, "done": False})
    threading.Thread(target=_worker, args=(res["latest"]["sha"], res["latest"], restart_cb), daemon=True,
                     name="self-update").start()
    return {"ok": True, "started": True}
