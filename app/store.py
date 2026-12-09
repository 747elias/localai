"""Kleine gemeinsame Datenablage (data/store/<name>.json) für Dinge, die alle Geräte sehen sollen:
Assistenten (Rollen), Gedächtnis (Fakten über den Nutzer), Profile usw.

Jedes Dokument ist ein JSON-Objekt mit einer fortlaufenden Revision (rev). Die Browser lesen es mit
GET /api/store/<name> und speichern es mit PUT /api/store/<name>.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from typing import Any

from .paths import DATA_DIR

STORE_DIR = DATA_DIR / "store"
NAMES = {"assistants", "memory", "profiles", "prompts"}
_lock = threading.RLock()

DEFAULT_ASSISTANTS = [
    {"id": "standard", "name": "Standard", "icon": "💬", "builtin": True,
     "description": "Hilfreicher Assistent für alles",
     "system": "Du bist ein hilfreicher Assistent. Antworte auf Deutsch.", "temperature": 0.7},
    {"id": "translator", "name": "Übersetzer", "icon": "🌍", "builtin": True,
     "description": "Übersetzt Texte genau und natürlich",
     "system": "Du bist ein professioneller Übersetzer. Übersetze jeden Text, den du bekommst: deutsche Texte ins "
               "Englische, alle anderen ins Deutsche (Schweizer Schreibweise, „ss“ statt „ß“), ausser der Nutzer "
               "nennt eine Zielsprache. Gib nur die Übersetzung aus, ohne Erklärungen.", "temperature": 0.2},
    {"id": "editor", "name": "Lektor", "icon": "✍️", "builtin": True,
     "description": "Korrigiert Rechtschreibung, Grammatik und Stil",
     "system": "Du bist ein sorgfältiger Lektor. Korrigiere Rechtschreibung, Grammatik und Zeichensetzung des Textes "
               "und verbessere holprige Formulierungen, ohne den Sinn oder Ton zu verändern. Gib zuerst den "
               "korrigierten Text aus und danach in Stichpunkten die wichtigsten Änderungen.", "temperature": 0.2},
    {"id": "coder", "name": "Programmierer", "icon": "🧑‍💻", "builtin": True,
     "description": "Hilft beim Programmieren und erklärt Code",
     "system": "Du bist ein erfahrener Software-Entwickler. Antworte präzise auf Deutsch, schreibe sauberen, "
               "kommentierten Code in Codeblöcken mit Sprachangabe und erkläre kurz, was er macht.", "temperature": 0.3},
    {"id": "teacher", "name": "Einfach erklärt", "icon": "🎓", "builtin": True,
     "description": "Erklärt alles so, dass man es sofort versteht",
     "system": "Du erklärst komplizierte Dinge so einfach wie möglich: kurze Sätze, Alltagsbeispiele, keine "
               "Fachwörter ohne Erklärung. Antworte auf Deutsch.", "temperature": 0.6},
    {"id": "writer", "name": "E-Mail & Briefe", "icon": "✉️", "builtin": True,
     "description": "Schreibt höfliche, klare E-Mails und Briefe",
     "system": "Du schreibst klare, höfliche und gut strukturierte E-Mails und Briefe auf Deutsch (Schweizer "
               "Schreibweise). Frage nach, wenn wichtige Angaben fehlen. Gib den fertigen Text mit Betreff aus.",
     "temperature": 0.5},
]


def _path(name: str):  # noqa: ANN202
    return STORE_DIR / f"{name}.json"


def _defaults(name: str) -> dict[str, Any]:
    if name == "assistants":
        return {"items": [dict(a) for a in DEFAULT_ASSISTANTS]}
    if name == "memory":
        return {"items": [], "enabled": True, "auto": False}
    return {"items": []}


def get(name: str) -> dict[str, Any]:
    if name not in NAMES:
        raise KeyError(name)
    with _lock:
        try:
            doc = json.loads(_path(name).read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError
        except (OSError, ValueError):
            doc = _defaults(name)
            doc["rev"] = 0
        if not isinstance(doc.get("items"), list):
            doc["items"] = []
        if name == "assistants":  # eingebaute Assistenten sind immer da (gelöschte kommen nicht zurück, wenn ausgeblendet)
            have = {a.get("id") for a in doc["items"] if isinstance(a, dict)}
            hidden = set(doc.get("hidden") or [])
            for a in DEFAULT_ASSISTANTS:
                if a["id"] not in have and a["id"] not in hidden:
                    doc["items"].append(dict(a))
        return doc


def put(name: str, doc: dict[str, Any]) -> dict[str, Any]:
    if name not in NAMES:
        raise KeyError(name)
    if not isinstance(doc, dict) or not isinstance(doc.get("items", []), list):
        raise ValueError("Ungültige Daten.")
    with _lock:
        cur = get(name)
        doc = dict(doc)
        doc["rev"] = int(cur.get("rev", 0)) + 1
        doc["updated"] = int(time.time() * 1000)
        STORE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, _path(name))
        return doc


# --------------------------------------------------------------------------- Gedächtnis
def memory_facts(profile: str = "") -> list[str]:
    doc = get("memory")
    if not doc.get("enabled", True):
        return []
    out = []
    for it in doc["items"]:
        if isinstance(it, dict) and str(it.get("text", "")).strip():
            if profile and it.get("profile") and it.get("profile") != profile:
                continue
            out.append(str(it["text"]).strip())
    return out[-60:]


def memory_add(texts: list[str], source: str = "", profile: str = "") -> list[dict[str, Any]]:
    """Fakten hinzufügen (Duplikate werden übersprungen). Gibt die neu hinzugefügten zurück."""
    added = []
    with _lock:
        doc = get("memory")
        have = {str(it.get("text", "")).strip().lower() for it in doc["items"] if isinstance(it, dict)}
        for t in texts:
            t = " ".join(str(t).split())[:300]
            if len(t) < 3 or t.lower() in have:
                continue
            it = {"id": secrets.token_hex(5), "text": t, "created": int(time.time() * 1000), "source": source}
            if profile:
                it["profile"] = profile
            doc["items"].append(it)
            have.add(t.lower())
            added.append(it)
        if added:
            put("memory", doc)
    return added
