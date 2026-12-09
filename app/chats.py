"""Chats auf dem Server speichern, damit alle Geräte (Laptop, Handy, Tablet) dieselben Chats sehen.

Jeder Chat liegt als eigene Datei in data/chats/<id>.json. Jede Änderung bekommt eine fortlaufende
Revisionsnummer (rev); die Browser fragen regelmässig „was hat sich seit rev N geändert?“
(GET /api/chats?since=N) und speichern geänderte Chats einzeln (PUT /api/chats/<id>).

Antworten werden im Server erzeugt (server.ChatJob). Ist eine Antwort fertig, schreibt der Server
sie selbst in den gespeicherten Chat – auch wenn der Browser, der sie gestartet hat, inzwischen
geschlossen ist (z. B. Handy gesperrt).
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .paths import DATA_DIR

log = logging.getLogger("localai.chats")

CHATS_DIR = DATA_DIR / "chats"
STATE_FILE = CHATS_DIR / "_state.json"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_lock = threading.RLock()
_chats: dict[str, dict[str, Any]] = {}
_state: dict[str, Any] = {"epoch": "", "rev": 0, "deleted": {}}
_finished: dict[str, dict[str, Any]] = {}  # job-id -> fertige Antwort (für verspätet gespeicherte Chats)
_titles: dict[str, tuple[str, str]] = {}  # chat-id -> (alter Titel, automatischer Titel)
_loaded = False


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _save_state() -> None:
    _write_json(STATE_FILE, _state)


def _save_chat(c: dict[str, Any]) -> None:
    _write_json(CHATS_DIR / f"{c['id']}.json", c)


def _bump() -> int:
    _state["rev"] = int(_state.get("rev", 0)) + 1
    return _state["rev"]


def load() -> None:
    """Beim Start: alle Chats einlesen. Antworten, die beim Beenden noch liefen, als abgebrochen markieren."""
    global _loaded
    with _lock:
        if _loaded:
            return
        CHATS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                _state.update(st)
        except (OSError, ValueError):
            pass
        if not _state.get("epoch"):
            _state["epoch"] = secrets.token_hex(6)
        if not isinstance(_state.get("deleted"), dict):
            _state["deleted"] = {}
        top = int(_state.get("rev", 0))
        for f in CHATS_DIR.glob("*.json"):
            if f.name.startswith("_"):
                continue
            try:
                c = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                log.warning("Chat %s nicht lesbar: %s", f.name, exc)
                continue
            if not isinstance(c, dict) or not ID_RE.match(str(c.get("id", ""))):
                continue
            _chats[c["id"]] = c
            top = max(top, int(c.get("rev", 0)))
        _state["rev"] = top
        # Server wurde neu gestartet -> laufende Antworten gibt es nicht mehr
        for c in _chats.values():
            changed = False
            for lst, i in _slots(c):
                m = lst[i]
                if m.get("job"):
                    m.pop("job", None)
                    m.pop("progress", None)
                    m["stopped"] = True
                    m["interrupted"] = True
                    changed = True
            if changed:
                c["rev"] = _bump()
                _save_chat(c)
        _save_state()
        _loaded = True
        log.info("%d Chat(s) geladen (data/chats)", len(_chats))


def _slots(c: dict[str, Any]) -> list[tuple[list[Any], int]]:
    """Alle Stellen, an denen eine Antwort stehen kann: die Nachrichten selbst und beim Modellvergleich
    die einzelnen Antworten (m["answers"])."""
    out: list[tuple[list[Any], int]] = []
    msgs = c.get("messages")
    if not isinstance(msgs, list):
        return out
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        out.append((msgs, i))
        ans = m.get("answers")
        if isinstance(ans, list):
            out.extend((ans, k) for k, a in enumerate(ans) if isinstance(a, dict))
    return out


def _order(c: dict[str, Any]) -> float:
    try:
        return float(c.get("created") or 0)
    except (TypeError, ValueError):
        return 0.0


def changes(since: int, epoch: str = "") -> dict[str, Any]:
    """Alles, was sich seit `since` geändert hat. Ohne passende epoch (z. B. data/ gelöscht): alles."""
    load()
    with _lock:
        full = since <= 0 or epoch != _state["epoch"] or since > int(_state["rev"])
        if full:
            chats = list(_chats.values())
            deleted: list[str] = []
        else:
            chats = [c for c in _chats.values() if int(c.get("rev", 0)) > since]
            deleted = [cid for cid, r in _state["deleted"].items() if int(r) > since]
        chats.sort(key=_order, reverse=True)
        return {"epoch": _state["epoch"], "rev": _state["rev"], "full": full, "chats": chats, "deleted": deleted}


def _apply_finished(c: dict[str, Any]) -> None:
    """Hat der Browser eine Antwort noch als „läuft“ gespeichert, die der Server schon fertig hat,
    gilt die fertige Fassung."""
    for lst, i in _slots(c):
        m = lst[i]
        if m.get("job") and m["job"] in _finished:
            lst[i] = dict(_finished[m["job"]])
    t = _titles.get(str(c.get("id")))
    if t and c.get("title") == t[0]:  # Titel wurde vom Server automatisch gesetzt
        c["title"] = t[1]


def put(cid: str, chat: dict[str, Any]) -> int:
    load()
    if not ID_RE.match(cid):
        raise ValueError("Ungültige Chat-ID.")
    if not isinstance(chat.get("messages", []), list):
        raise ValueError("Ungültiger Chat.")
    with _lock:
        c = dict(chat)
        c["id"] = cid
        c.setdefault("title", "Neuer Chat")
        c.setdefault("created", int(time.time() * 1000))
        c.setdefault("messages", [])
        _apply_finished(c)
        c["updated"] = int(time.time() * 1000)
        c["rev"] = _bump()
        _chats[cid] = c
        _state["deleted"].pop(cid, None)
        _save_chat(c)
        _save_state()
        return c["rev"]


def delete(cid: str) -> int:
    load()
    if not ID_RE.match(cid):
        raise ValueError("Ungültige Chat-ID.")
    with _lock:
        _chats.pop(cid, None)
        rev = _bump()
        _state["deleted"][cid] = rev
        try:
            (CHATS_DIR / f"{cid}.json").unlink()
        except OSError:
            pass
        _save_state()
        return rev


def import_chats(items: list[dict[str, Any]]) -> int:
    """Chats, die bisher nur im Browser gespeichert waren, einmalig übernehmen.
    Schon vorhandene oder bereits gelöschte Chats werden nicht überschrieben."""
    load()
    added = 0
    with _lock:
        for chat in items:
            if not isinstance(chat, dict):
                continue
            cid = str(chat.get("id", ""))
            if not ID_RE.match(cid) or cid in _chats or cid in _state["deleted"]:
                continue
            if not isinstance(chat.get("messages", []), list):
                continue
            c = dict(chat)
            for lst, i in _slots(c):  # alte, nicht mehr laufende Antworten
                m = lst[i]
                if m.get("job"):
                    m.pop("job", None)
                    m.pop("progress", None)
                    m["stopped"] = True
            c["rev"] = _bump()
            _chats[cid] = c
            _save_chat(c)
            added += 1
        if added:
            _save_state()
    return added


def _apply_event(m: dict[str, Any], ev: dict[str, Any]) -> None:
    t = ev.get("type")
    if t == "delta":
        m["content"] = (m.get("content") or "") + str(ev.get("text", ""))
    elif t == "think":
        m["reasoning"] = (m.get("reasoning") or "") + str(ev.get("text", ""))
    elif t == "image":
        meta = {"width": ev.get("width"), "height": ev.get("height"), "steps": ev.get("steps"),
                "seed": ev.get("seed"), "seconds": ev.get("seconds"), "i2i": ev.get("image_to_image")}
        idx = int(ev.get("index") or 0)
        if not idx:
            m["image_url"] = ev.get("url")
            m["image_meta"] = meta
        if int(ev.get("count") or 1) > 1:  # Varianten: alle Bilder der Antwort
            imgs = m.get("images") if isinstance(m.get("images"), list) else []
            while len(imgs) <= idx:
                imgs.append(None)
            imgs[idx] = {"url": ev.get("url"), "meta": meta}
            m["images"] = imgs
    elif t == "video":
        m["video_url"] = ev.get("url")
        m["video"] = True
        m["image_meta"] = {"width": ev.get("width"), "height": ev.get("height"), "steps": ev.get("steps"),
                           "seed": ev.get("seed"), "seconds": ev.get("seconds"), "i2i": ev.get("image_to_image"),
                           "frames": ev.get("frames"), "fps": ev.get("fps")}
    elif t == "done":
        m["stats"] = ev.get("stats")
        m["stopped"] = ev.get("stopped")
    elif t == "tool":
        m.setdefault("tools", []).append({k: ev.get(k) for k in ("name", "args", "result", "error") if k in ev})
    elif t == "sources":
        m["sources"] = ev.get("sources") or []
    elif t == "file":
        m.setdefault("files_out", []).append({k: ev.get(k) for k in ("name", "url", "size") if k in ev})
    elif t == "error":
        c = m.get("content") or ""
        m["error"] = True
        m["content"] = c + ("\n\n" if c else "") + "**Fehler:** " + str(ev.get("message", ""))


def finish_job(chat_id: str, jid: str, events: list[str]) -> None:
    """Eine Antwort ist im Server fertig: in den gespeicherten Chat schreiben."""
    load()
    with _lock:
        c = _chats.get(chat_id)
        msg: dict[str, Any] | None = None
        if c:
            msg = next((lst[i] for lst, i in _slots(c) if lst[i].get("job") == jid), None)
        base = dict(msg) if msg else {"role": "assistant"}
        base["content"], base["reasoning"] = "", ""
        for k in ("tools", "sources", "files_out", "error", "stats", "stopped", "images"):
            base.pop(k, None)
        for raw in events:
            try:
                ev = json.loads(raw[5:]) if raw.startswith("data:") else None
            except ValueError:
                ev = None
            if isinstance(ev, dict):
                _apply_event(base, ev)
        base.pop("job", None)
        base.pop("progress", None)
        base["jid"] = jid
        _finished[jid] = base
        while len(_finished) > 200:
            _finished.pop(next(iter(_finished)))
        if c and msg is not None:
            msg.clear()
            msg.update(base)
            c["rev"] = _bump()
            c["updated"] = int(time.time() * 1000)
            _save_chat(c)
            _save_state()


def set_title(chat_id: str, old: str, title: str) -> bool:
    """Automatischer Titel nach der ersten Antwort - nur wenn der Titel noch nicht geändert wurde."""
    load()
    with _lock:
        c = _chats.get(chat_id)
        if not c or c.get("title") != old:
            return False
        _titles[chat_id] = (old, title)
        c["title"] = title
        c["rev"] = _bump()
        c["updated"] = int(time.time() * 1000)
        _save_chat(c)
        _save_state()
        return True


def get_chat(chat_id: str) -> dict[str, Any] | None:
    load()
    with _lock:
        c = _chats.get(chat_id)
        return json.loads(json.dumps(c)) if c else None
