"""Werkzeuge, die ein Sprachmodell im Chat selbst aufrufen kann (Function Calling).

Gruppen (im Chat einzeln ein-/ausschaltbar):
  basic   Rechner, Datum & Zeit, Einheiten umrechnen          (rein lokal)
  files   Datei erstellen: Word, Excel, CSV, Markdown, Text    (rein lokal)
  python  Python-Code ausführen: eigener Prozess, Zeitlimit    (lokal, opt-in)
  web     Websuche (DuckDuckGo) und Webseite lesen             (Internet, opt-in)
  docs    eigene Dokumente durchsuchen (Wissen)                (rein lokal)
  memory  sich etwas über den Nutzer merken                    (nur mit Gedächtnis)

Erzeugte Dateien liegen unter data/outputs/<id>/<name> und werden über /api/outputs/... ausgeliefert.
"""
from __future__ import annotations

import ast
import asyncio
import csv
import datetime as dt
import html
import io
import ipaddress
import json
import logging
import math
import operator
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from . import export
from .paths import CACHE_DIR, DATA_DIR, IS_WINDOWS

log = logging.getLogger("tools")

OUT_DIR = DATA_DIR / "outputs"
RUN_DIR = CACHE_DIR / "python-runs"
OUT_ID_RE = re.compile(r"^[a-f0-9]{12}$")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
PY_TIMEOUT = 30          # Sekunden
PY_MAX_OUTPUT = 20000    # Zeichen
MAX_PAGE_BYTES = 4_000_000
WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember"]

GROUPS = ("basic", "files", "python", "web", "docs", "memory")


def _fn(name: str, desc: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props,
                                                            "required": required}}}


SPECS: dict[str, dict[str, Any]] = {
    "calculator": _fn(
        "calculator",
        "Evaluate a math expression exactly. Use it for every non-trivial calculation. Supports + - * / ** % "
        "(percent, e.g. 15% * 80), parentheses and functions sqrt, sin, cos, tan, asin, acos, atan, log (natural), "
        "log10, log2, exp, abs, round, floor, ceil, factorial, min, max and constants pi, e.",
        {"expression": {"type": "string", "description": "e.g. (1250*0.077)+sqrt(16)"}}, ["expression"]),
    "datetime": _fn(
        "datetime",
        "Current local date and time, or date arithmetic. action=now: today's date/time. action=add: date plus "
        "days/weeks/months/years (negative to subtract). action=diff: days between date and date2. "
        "action=weekday: weekday of a date. Dates as YYYY-MM-DD.",
        {"action": {"type": "string", "enum": ["now", "add", "diff", "weekday"]},
         "date": {"type": "string", "description": "YYYY-MM-DD (default: today)"},
         "date2": {"type": "string", "description": "second date for diff, YYYY-MM-DD"},
         "days": {"type": "integer"}, "weeks": {"type": "integer"}, "months": {"type": "integer"},
         "years": {"type": "integer"}}, ["action"]),
    "convert_units": _fn(
        "convert_units",
        "Convert a value between units: length, mass, volume, area, speed, time, data size, energy, power, "
        "pressure, temperature, angle. Examples: km->mi, kg->lb, l->gal, C->F, kWh->kcal, GB->GiB, km/h->mph.",
        {"value": {"type": "number"}, "from_unit": {"type": "string"}, "to_unit": {"type": "string"}},
        ["value", "from_unit", "to_unit"]),
    "create_file": _fn(
        "create_file",
        "Create a file the user can download: Word (docx), Excel (xlsx), CSV, Markdown (md) or text (txt). "
        "For docx/md/txt put the text (Markdown allowed: headings, lists, tables, bold) in content. "
        "For xlsx/csv put the table in rows (first row = header).",
        {"filename": {"type": "string", "description": "file name without extension"},
         "format": {"type": "string", "enum": ["docx", "xlsx", "csv", "md", "txt"]},
         "title": {"type": "string", "description": "document title (docx) or sheet name (xlsx)"},
         "content": {"type": "string", "description": "text/Markdown for docx, md, txt"},
         "rows": {"type": "array", "items": {"type": "array", "items": {"type": ["string", "number", "null"]}},
                  "description": "table rows for xlsx and csv"}},
        ["filename", "format"]),
    "run_python": _fn(
        "run_python",
        "Run Python 3 code in a separate process (time limit 30 s, no input). Use print() to show results. "
        "Available: standard library, numpy, PIL. Files written to the current folder are offered to the user "
        "as downloads (e.g. charts as PNG, data as CSV).",
        {"code": {"type": "string"}}, ["code"]),
    "web_search": _fn(
        "web_search",
        "Search the internet (DuckDuckGo) for current information, news, facts you are not sure about. "
        "Returns titles, links and short snippets. Cite results as [n].",
        {"query": {"type": "string"}, "max_results": {"type": "integer", "description": "1-8, default 5"}},
        ["query"]),
    "fetch_page": _fn(
        "fetch_page",
        "Read the text of a web page (http/https URL), e.g. a result of web_search, to get details.",
        {"url": {"type": "string"}}, ["url"]),
    "search_documents": _fn(
        "search_documents",
        "Search the user's own documents (knowledge collections) and return relevant excerpts with file name "
        "and page. Cite them as [n].",
        {"query": {"type": "string"}}, ["query"]),
    "remember": _fn(
        "remember",
        "Save a lasting personal fact about the user (name, home town, job, preferences, family, projects) "
        "when the user tells you something worth remembering or asks you to remember it.",
        {"fact": {"type": "string", "description": "short fact in third person, e.g. 'Heisst Anna'"}}, ["fact"]),
}
GROUP_TOOLS: dict[str, list[str]] = {
    "basic": ["calculator", "datetime", "convert_units"],
    "files": ["create_file"],
    "python": ["run_python"],
    "web": ["web_search", "fetch_page"],
    "docs": ["search_documents"],
    "memory": ["remember"],
}


def specs_for(groups: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for g in GROUPS:
        if g in groups:
            out.extend(SPECS[n] for n in GROUP_TOOLS[g])
    return out


def system_hint(groups: list[str]) -> str:
    parts = ["Du hast Werkzeuge. Nutze ein Werkzeug nur, wenn es wirklich hilft (genau rechnen, heutiges Datum, "
             "Einheiten umrechnen" + (", Dateien erstellen" if "files" in groups else "")
             + (", Python-Code ausführen" if "python" in groups else "")
             + (", aktuelle Informationen aus dem Internet" if "web" in groups else "")
             + (", eigene Dokumente durchsuchen" if "docs" in groups else "") + "). "
             "Für normale Fragen antwortest du direkt ohne Werkzeug. Erfinde keine Werkzeug-Ergebnisse."]
    if "web" in groups or "docs" in groups:
        parts.append("Wenn du Ergebnisse aus der Suche verwendest, nenne die Quelle mit ihrer Nummer, z. B. [1].")
    if "files" in groups:
        parts.append("Erstellt ein Werkzeug eine Datei, sag kurz, dass sie unten zum Herunterladen bereitliegt; "
                     "schreib keinen Link.")
    return " ".join(parts)


class Ctx:
    """Was ein Werkzeug über den laufenden Chat wissen darf."""

    def __init__(self, *, sources: list[dict[str, Any]] | None = None, knowledge: list[str] | None = None,
                 profile: str = "", cancelled: Callable[[], bool] = lambda: False, max_chars: int = 6000) -> None:
        self.sources = sources if sources is not None else []
        self.knowledge = knowledge or []
        self.profile = profile
        self.cancelled = cancelled
        self.max_chars = max_chars
        self.files: list[dict[str, Any]] = []      # neu erstellte Dateien (für den Browser)
        self.sources_changed = False


class ToolError(Exception):
    pass


async def run(name: str, args: Any, ctx: Ctx) -> str:
    """Werkzeug ausführen. Gibt den Text fürs Modell zurück; wirft ToolError mit verständlicher Meldung."""
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            raise ToolError("Die Argumente sind kein gültiges JSON.") from None
    if not isinstance(args, dict):
        raise ToolError("Die Argumente müssen ein JSON-Objekt sein.")
    if name == "calculator":
        return calculator(str(args.get("expression") or args.get("expr") or ""))
    if name == "datetime":
        return date_tool(args)
    if name == "convert_units":
        return convert_units(args.get("value"), str(args.get("from_unit") or args.get("from") or ""),
                             str(args.get("to_unit") or args.get("to") or ""))
    if name == "create_file":
        return create_file(args, ctx)
    if name == "run_python":
        return await asyncio.to_thread(run_python, str(args.get("code") or ""), ctx)
    if name == "web_search":
        return await web_search(str(args.get("query") or ""), args.get("max_results"), ctx)
    if name == "fetch_page":
        return await fetch_page(str(args.get("url") or ""), ctx)
    if name == "search_documents":
        return await asyncio.to_thread(search_documents, str(args.get("query") or ""), ctx)
    if name == "remember":
        return remember(str(args.get("fact") or ""), ctx)
    raise ToolError(f"Unbekanntes Werkzeug: {name}")


# --------------------------------------------------------------------------- Rechner
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _factorial(x: float) -> int:
    if x != int(x) or x < 0 or x > 1000:
        raise ToolError("factorial geht nur für ganze Zahlen von 0 bis 1000.")
    return math.factorial(int(x))


_FUNCS: dict[str, Callable[..., Any]] = {
    "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos,
    "atan": math.atan, "atan2": math.atan2, "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
    "log": lambda x, b=None: math.log(x) if b is None else math.log(x, b), "ln": math.log,
    "log10": math.log10, "log2": math.log2, "exp": math.exp, "abs": abs, "round": round,
    "floor": math.floor, "ceil": math.ceil, "factorial": _factorial, "min": min, "max": max,
    "pow": pow, "hypot": math.hypot, "degrees": math.degrees, "radians": math.radians, "gcd": math.gcd,
    "lcm": math.lcm,
}
_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}


def _ev(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _ev(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        a, b = _ev(node.left), _ev(node.right)
        if isinstance(node.op, ast.Pow) and (abs(b) > 10000 or (abs(a) > 1 and abs(b) * math.log10(abs(a)) > 4000)):
            raise ToolError("Die Zahl wird zu gross.")
        return _BIN[type(node.op)](a, b)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_ev(node.operand))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_ev(a) for a in node.args])
    raise ToolError("Nicht erlaubter Ausdruck. Erlaubt sind Zahlen, + - * / ** %, Klammern und Mathe-Funktionen.")


def _fmt_num(v: Any) -> str:
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return str(v)
        if v == int(v) and abs(v) < 1e15:
            return str(int(v))
        return f"{v:.12g}"
    return str(v)


def calculator(expr: str) -> str:
    e = expr.strip()
    if not e:
        raise ToolError("Kein Ausdruck angegeben.")
    if len(e) > 500:
        raise ToolError("Der Ausdruck ist zu lang.")
    e = e.replace("×", "*").replace("÷", "/").replace("−", "-").replace("^", "**").replace("√", "sqrt")
    e = re.sub(r"(?<=\d)\s*'\s*(?=\d{3})", "", e)  # 1'000 (Schweizer Tausendertrennung)
    e = re.sub(r"(\d+(?:\.\d+)?)\s*%(?!\s*[\d(])", r"(\1/100)", e)  # 15% -> 0.15 (aber 10 % 3 = Rest)
    e = re.sub(r"\bmod\b", "%", e)
    try:
        tree = ast.parse(e, mode="eval")
    except SyntaxError:
        raise ToolError("Der Ausdruck ist nicht lesbar (Dezimalpunkt statt Komma verwenden).") from None
    try:
        v = _ev(tree)
    except ToolError:
        raise
    except ZeroDivisionError:
        raise ToolError("Division durch null.") from None
    except (ValueError, OverflowError, TypeError) as exc:
        raise ToolError(f"Rechenfehler: {exc}") from None
    return f"{expr.strip()} = {_fmt_num(v)}"


# --------------------------------------------------------------------------- Datum & Zeit
def _parse_date(s: Any, default: dt.date | None = None) -> dt.date:
    if not s:
        if default is None:
            raise ToolError("Datum fehlt.")
        return default
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(s[:10] if fmt == "%Y-%m-%d" else s, fmt).date()
        except ValueError:
            continue
    raise ToolError(f"Datum nicht lesbar: {s} (bitte JJJJ-MM-TT)")


def _de_date(d: dt.date) -> str:
    return f"{WEEKDAYS[d.weekday()]}, {d.day}. {MONTHS[d.month - 1]} {d.year}"


def _add_months(d: dt.date, months: int) -> dt.date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    import calendar

    day = min(d.day, calendar.monthrange(y, m)[1])
    return dt.date(y, m, day)


def date_tool(args: dict[str, Any]) -> str:
    action = str(args.get("action") or "now").lower()
    now = dt.datetime.now().astimezone()
    today = now.date()
    if action == "now":
        week = today.isocalendar()[1]
        tz = now.tzname() or ""
        return (f"Heute ist {_de_date(today)} ({today.isoformat()}), Kalenderwoche {week}. "
                f"Aktuelle Uhrzeit: {now:%H:%M} Uhr{f' ({tz})' if tz else ''}.")
    d = _parse_date(args.get("date"), today)
    if action == "weekday":
        return f"{d.isoformat()} ist ein {WEEKDAYS[d.weekday()]} ({_de_date(d)}), Kalenderwoche {d.isocalendar()[1]}."
    if action == "diff":
        d2 = _parse_date(args.get("date2"), today)
        n = (d2 - d).days
        weeks, rest = divmod(abs(n), 7)
        return (f"Von {_de_date(d)} bis {_de_date(d2)} sind es {n} Tage"
                f" ({weeks} Wochen und {rest} Tage).")
    if action == "add":
        def num(k: str) -> int:
            try:
                return int(args.get(k) or 0)
            except (TypeError, ValueError):
                raise ToolError(f"{k} muss eine ganze Zahl sein.") from None
        r = _add_months(d, num("months") + 12 * num("years"))
        try:
            r = r + dt.timedelta(days=num("days") + 7 * num("weeks"))
        except OverflowError:
            raise ToolError("Datum ausserhalb des möglichen Bereichs.") from None
        return f"{_de_date(d)} plus Angaben ergibt: {_de_date(r)} ({r.isoformat()})."
    raise ToolError("action muss now, add, diff oder weekday sein.")


# --------------------------------------------------------------------------- Einheiten
_U: dict[str, tuple[str, float]] = {}


def _reg(kind: str, factor: float, *names: str) -> None:
    for n in names:
        _U[n] = (kind, factor)


for _k, _f, _n in [
    ("length", 1, "m meter metre meters metres"), ("length", 1000, "km kilometer kilometre kilometers"),
    ("length", 0.01, "cm zentimeter centimeter"), ("length", 0.001, "mm millimeter"), ("length", 0.1, "dm dezimeter"),
    ("length", 1e-6, "µm um mikrometer micrometer"), ("length", 1e-9, "nm nanometer"),
    ("length", 1609.344, "mi mile miles meile meilen"), ("length", 0.9144, "yd yard yards"),
    ("length", 0.3048, "ft foot feet fuss fuß"), ("length", 0.0254, "in inch inches zoll"),
    ("length", 1852, "nmi seemeile seemeilen nauticalmile"), ("length", 9.4607304725808e15, "ly lichtjahr lightyear"),
    ("length", 149597870700, "au ae"),
    ("mass", 1, "kg kilogramm kilogram kilo kilos"), ("mass", 0.001, "g gramm gram grams"),
    ("mass", 1e-6, "mg milligramm milligram"), ("mass", 1e-9, "µg ug mikrogramm"), ("mass", 1000, "t tonne tonnen ton"),
    ("mass", 0.45359237, "lb lbs pound pounds"), ("mass", 0.028349523125, "oz ounce ounces unze unzen"),
    ("mass", 6.35029318, "st stone"), ("mass", 0.0002, "ct karat carat"), ("mass", 0.5, "pfund"),
    ("mass", 100, "dz doppelzentner"),
    ("volume", 1, "m3 kubikmeter"), ("volume", 0.001, "l liter litre liters dm3"), ("volume", 1e-4, "dl deziliter"),
    ("volume", 1e-5, "cl zentiliter"), ("volume", 1e-6, "ml milliliter cm3 ccm"),
    ("volume", 0.003785411784, "gal gallon gallons usgal"), ("volume", 0.00454609, "impgal imperialgallon ukgal"),
    ("volume", 0.000946352946, "qt quart"), ("volume", 0.000473176473, "pt pint"),
    ("volume", 0.0002365882365, "cup cups tasse"), ("volume", 2.95735295625e-5, "floz flounce"),
    ("volume", 1.5e-5, "tbsp el esslöffel"), ("volume", 5e-6, "tsp tl teelöffel"),
    ("volume", 0.028316846592, "ft3 cuft"), ("volume", 1.6387064e-5, "in3 cuin"), ("volume", 0.158987294928, "bbl barrel"),
    ("area", 1, "m2 quadratmeter sqm"), ("area", 1e6, "km2 quadratkilometer"), ("area", 1e-4, "cm2"),
    ("area", 1e-6, "mm2"), ("area", 10000, "ha hektar hectare"), ("area", 100, "a are ar"),
    ("area", 0.09290304, "ft2 sqft"), ("area", 0.00064516, "in2 sqin"), ("area", 0.83612736, "yd2"),
    ("area", 2589988.110336, "mi2 sqmi"), ("area", 4046.8564224, "acre acres"),
    ("speed", 1, "m/s mps"), ("speed", 1 / 3.6, "km/h kmh kph"), ("speed", 0.44704, "mph mi/h"),
    ("speed", 1852 / 3600, "kn knot knots knoten"), ("speed", 0.3048, "ft/s fps"), ("speed", 343, "mach"),
    ("time", 1, "s sec sek sekunde sekunden second seconds"), ("time", 0.001, "ms millisekunde"),
    ("time", 60, "min minute minuten minutes"), ("time", 3600, "h std stunde stunden hour hours"),
    ("time", 86400, "d tag tage day days"), ("time", 604800, "woche wochen week weeks wk"),
    ("time", 2629746, "monat monate month months"), ("time", 31556952, "jahr jahre year years yr"),
    ("data", 0.125, "bit bits"), ("data", 1, "b byte bytes"), ("data", 1e3, "kb kilobyte"), ("data", 1e6, "mb megabyte"),
    ("data", 1e9, "gb gigabyte"), ("data", 1e12, "tb terabyte"), ("data", 1e15, "pb petabyte"),
    ("data", 1024, "kib kibibyte"), ("data", 1024 ** 2, "mib mebibyte"), ("data", 1024 ** 3, "gib gibibyte"),
    ("data", 1024 ** 4, "tib tebibyte"), ("data", 1e3 / 8, "kbit"), ("data", 1e6 / 8, "mbit"), ("data", 1e9 / 8, "gbit"),
    ("energy", 1, "j joule"), ("energy", 1e3, "kj kilojoule"), ("energy", 1e6, "mj megajoule"),
    ("energy", 4.184, "cal kalorie calorie"), ("energy", 4184, "kcal kilokalorie kilocalorie"),
    ("energy", 3600, "wh wattstunde"), ("energy", 3.6e6, "kwh kilowattstunde"), ("energy", 3.6e9, "mwh"),
    ("energy", 1.602176634e-19, "ev"), ("energy", 1055.05585262, "btu"),
    ("power", 1, "w watt"), ("power", 1e3, "kw kilowatt"), ("power", 1e6, "mw megawatt"),
    ("power", 735.49875, "ps pferdestärke"), ("power", 745.699872, "hp horsepower"),
    ("pressure", 1, "pa pascal"), ("pressure", 100, "hpa hektopascal"), ("pressure", 1000, "kpa"),
    ("pressure", 1e6, "mpa"), ("pressure", 1e5, "bar"), ("pressure", 100, "mbar millibar"),
    ("pressure", 101325, "atm atmosphäre atmosphere"), ("pressure", 6894.757293168, "psi"),
    ("pressure", 133.322387415, "mmhg torr"),
    ("angle", 1, "rad radiant radian"), ("angle", math.pi / 180, "deg grad degree degrees °"),
    ("angle", math.pi / 200, "gon"),
]:
    _reg(_k, _f, *_n.split())
_TEMPS = {"c": "°C", "celsius": "°C", "°c": "°C", "f": "°F", "fahrenheit": "°F", "°f": "°F", "k": "K", "kelvin": "K"}
# Gross-/Kleinschreibung zählt nur hier: mb = Megabyte, Mb/mbit = Megabit, MB = Megabyte
_CASE = {"Mb": "mbit", "Gb": "gbit", "kb": "kb", "Kb": "kbit", "MB": "mb", "GB": "gb", "KB": "kb", "TB": "tb",
         "mL": "ml", "L": "l", "B": "b", "Pa": "pa", "W": "w"}


def _unit(u: str) -> tuple[str, str]:
    raw = u.strip().replace("²", "2").replace("³", "3").replace(" pro ", "/").replace(" per ", "/")
    raw = re.sub(r"\s+", "", raw)
    if raw in _CASE:
        key = _CASE[raw]
    else:
        key = raw.lower().rstrip(".")
    key = {"quadratmeter": "m2", "sq.m": "m2", "kubikzentimeter": "cm3", "l/100km": "l/100km"}.get(key, key)
    if key in _TEMPS:
        return "temp", _TEMPS[key]
    if key in _U:
        return key, raw
    if key.endswith("s") and key[:-1] in _U:
        return key[:-1], raw
    raise ToolError(f"Unbekannte Einheit: {u}")


def convert_units(value: Any, frm: str, to: str) -> str:
    try:
        v = float(str(value).replace("'", "").replace(",", "."))
    except (TypeError, ValueError):
        raise ToolError("value muss eine Zahl sein.") from None
    a, a_name = _unit(frm)
    b, b_name = _unit(to)
    if a == "temp" or b == "temp":
        if a != "temp" or b != "temp":
            raise ToolError("Temperatur lässt sich nur in Temperatur umrechnen.")
        c = {"°C": v, "°F": (v - 32) * 5 / 9, "K": v - 273.15}[a_name]
        r = {"°C": c, "°F": c * 9 / 5 + 32, "K": c + 273.15}[b_name]
        return f"{_fmt_num(v)} {a_name} = {_fmt_num(round(r, 10))} {b_name}"
    ka, fa = _U[a]
    kb, fb = _U[b]
    if ka != kb:
        raise ToolError(f"{frm} ({ka}) lässt sich nicht in {to} ({kb}) umrechnen.")
    r = v * fa / fb
    return f"{_fmt_num(v)} {frm.strip()} = {_fmt_num(float(f'{r:.10g}'))} {to.strip()}"


# --------------------------------------------------------------------------- Dateien
def _new_out(name: str) -> tuple[Path, str]:
    oid = uuid.uuid4().hex[:12]
    d = OUT_DIR / oid
    d.mkdir(parents=True, exist_ok=True)
    return d / name, oid


def out_path(oid: str, name: str) -> Path | None:
    if not OUT_ID_RE.match(oid) or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = OUT_DIR / oid / name
    return p if p.is_file() else None


def _register(path: Path, oid: str, ctx: Ctx) -> dict[str, Any]:
    from urllib.parse import quote

    info = {"name": path.name, "url": f"/api/outputs/{oid}/{quote(path.name)}", "size": path.stat().st_size}
    ctx.files.append(info)
    return info


def _rows_from_text(text: str) -> list[list[str]]:
    """Tabelle aus Markdown-Tabelle oder CSV-Text (kleine Modelle schicken oft Text statt rows)."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if lines and all(ln.startswith("|") for ln in lines):
        rows = []
        for ln in lines:
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            rows.append(cells)
        return rows
    sample = "\n".join(lines[:5])
    delim = ";" if sample.count(";") > sample.count(",") else ("\t" if "\t" in sample else ",")
    return [list(r) for r in csv.reader(io.StringIO("\n".join(lines)), delimiter=delim)]


def create_file(args: dict[str, Any], ctx: Ctx) -> str:
    fmt = str(args.get("format") or "").lower().lstrip(".")
    name = str(args.get("filename") or args.get("title") or "Dokument")
    if "." in name and name.rsplit(".", 1)[1].lower() in ("docx", "xlsx", "csv", "md", "txt"):
        name, ext = name.rsplit(".", 1)
        fmt = fmt or ext.lower()
    fmt = {"word": "docx", "doc": "docx", "excel": "xlsx", "xls": "xlsx", "markdown": "md", "text": "txt"}.get(fmt, fmt)
    if fmt not in ("docx", "xlsx", "csv", "md", "txt"):
        raise ToolError("format muss docx, xlsx, csv, md oder txt sein.")
    title = str(args.get("title") or "").strip()
    content = args.get("content")
    content = content if isinstance(content, str) else ("" if content is None else json.dumps(content, ensure_ascii=False))
    rows = args.get("rows")
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except ValueError:
            rows = _rows_from_text(rows)
    if fmt in ("xlsx", "csv"):
        if not rows and content:
            rows = _rows_from_text(content)
        if not isinstance(rows, list) or not rows:
            raise ToolError("Für xlsx/csv fehlen die Tabellenzeilen (rows).")
        rows = [r if isinstance(r, list) else [r] for r in rows][:100000]
    elif not content.strip():
        raise ToolError("Der Inhalt (content) fehlt.")
    fname = export.safe_filename(name, fmt)
    path, oid = _new_out(fname)
    if fmt == "docx":
        path.write_bytes(export.docx(title, [{"markdown": content}]))
    elif fmt == "xlsx":
        path.write_bytes(export.xlsx([{"name": title or "Tabelle1", "rows": rows, "header": True}]))
    elif fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";", lineterminator="\r\n")  # Semikolon: Excel (de-CH) öffnet es direkt
        for r in rows:
            w.writerow(["" if c is None else c for c in r])
        path.write_bytes(b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"))
    else:
        text = (f"# {title}\n\n" if title and fmt == "md" and not content.lstrip().startswith("#") else "") + content
        path.write_text(text, encoding="utf-8")
    info = _register(path, oid, ctx)
    what = {"docx": "Word-Dokument", "xlsx": "Excel-Tabelle", "csv": "CSV-Datei", "md": "Markdown-Datei",
            "txt": "Textdatei"}[fmt]
    extra = f", {len(rows)} Zeilen" if fmt in ("xlsx", "csv") else ""
    return f"{what} '{info['name']}' erstellt ({info['size']} Bytes{extra}). Der Nutzer sieht unten einen Download-Knopf."


# --------------------------------------------------------------------------- Python
def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        import psutil

        p = psutil.Process(proc.pid)
        for c in p.children(recursive=True):
            try:
                c.kill()
            except psutil.Error:
                pass
        p.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except OSError:
            pass


def _limits() -> None:  # nur Linux/macOS: Speicher begrenzen (Windows: Zeitlimit genügt)
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (4 << 30, 4 << 30))
    except Exception:  # noqa: BLE001
        pass


def run_python(code: str, ctx: Ctx) -> str:
    code = code.strip()
    if code.startswith("```"):
        code = re.sub(r"^```[a-zA-Z0-9]*\n?|```\s*$", "", code).strip()
    if not code:
        raise ToolError("Kein Code angegeben.")
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=RUN_DIR))
    try:
        (work / "main.py").write_text(code, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k.upper() in (
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG", "LC_ALL", "COMSPEC",
            "PATHEXT", "LOCALAPPDATA", "APPDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")}
        env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "MPLBACKEND": "Agg", "PYTHONDONTWRITEBYTECODE": "1"})
        kw: dict[str, Any] = {"creationflags": 0x08000000} if IS_WINDOWS else {"preexec_fn": _limits}
        t0 = time.time()
        proc = subprocess.Popen([sys.executable, "-I", "main.py"], cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        chunks: list[bytes] = []
        size = [0]

        def reader() -> None:
            assert proc.stdout is not None
            for block in iter(lambda: proc.stdout.read(4096), b""):
                if size[0] < PY_MAX_OUTPUT * 4:
                    chunks.append(block)
                size[0] += len(block)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        why = ""
        while proc.poll() is None:
            if time.time() - t0 > PY_TIMEOUT:
                why = f"Abgebrochen: Zeitlimit von {PY_TIMEOUT} Sekunden überschritten."
            elif ctx.cancelled():
                why = "Abgebrochen."
            if why:
                _kill_tree(proc)
                break
            time.sleep(0.1)
        proc.wait(timeout=10)
        th.join(timeout=3)
        out = b"".join(chunks).decode("utf-8", "replace")
        if len(out) > PY_MAX_OUTPUT:
            out = out[:PY_MAX_OUTPUT] + "\n… (Ausgabe gekürzt)"
        # neue Dateien als Download anbieten
        made: list[str] = []
        for p in sorted(work.rglob("*")):
            if len(made) >= 10:
                break
            if p.is_file() and p.name != "main.py" and "__pycache__" not in p.parts and p.stat().st_size <= 50 << 20:
                dest, oid = _new_out(export.safe_filename(p.stem, p.suffix.lstrip(".") or "bin")
                                     if p.suffix else export.safe_filename(p.name, "bin"))
                shutil.copyfile(p, dest)
                made.append(_register(dest, oid, ctx)["name"])
        res = []
        if why:
            res.append(why)
        res.append(f"Exit-Code: {proc.returncode}" if proc.returncode else "Erfolgreich ausgeführt.")
        res.append("Ausgabe:\n" + (out.strip() or "(keine Ausgabe - print() verwenden)"))
        if made:
            res.append("Erstellte Dateien (für den Nutzer zum Herunterladen): " + ", ".join(made))
        return "\n".join(res)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- Web
def _public_host(host: str) -> bool:
    """Nur öffentliche Adressen (kein localhost/Heimnetz: schützt die lokalen Engines und Geräte)."""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return True  # nicht auflösbar (z. B. Proxy löst auf) -> der Abruf scheitert ggf. selbst
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast \
                or ip.is_unspecified:
            return False
    return True


def _check_url(url: str) -> str:
    u = urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ToolError("Nur http(s)-Adressen sind erlaubt.")
    host = u.hostname.lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".localhost"):
        raise ToolError("Adressen im eigenen Computer/Heimnetz sind gesperrt.")
    if not _public_host(host):
        raise ToolError("Adressen im eigenen Computer/Heimnetz sind gesperrt.")
    return u.geturl()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(20, connect=8), follow_redirects=False,
                             headers={"User-Agent": UA, "Accept-Language": "de-CH,de;q=0.9,en;q=0.6"})


def _strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _unwrap_url(url: str) -> str:
    """DuckDuckGo-Weiterleitung (//duckduckgo.com/l/?uddg=...) und //-Adressen in eine echte URL umwandeln."""
    from urllib.parse import unquote

    url = html.unescape(url.strip())
    q = re.search(r"[?&]uddg=([^&]+)", url)
    if q:
        return unquote(q.group(1))
    if url.startswith("//"):
        return "https:" + url
    return url


def _ddg_lite(page: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for m in re.finditer(r"<a\b(?=[^>]*class=['\"]result-link['\"])[^>]*?href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>(.*?)(?=<a\b[^>]*class=['\"]result-link|$)",
                         page, re.S):
        url, title, rest = _unwrap_url(m.group(1)), _strip_tags(m.group(2)), m.group(3)
        sn = re.search(r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>", rest, re.S)
        out.append({"url": url, "title": title, "snippet": _strip_tags(sn.group(1)) if sn else ""})
    return out


def _ddg_html(page: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for m in re.finditer(r'<a\b(?=[^>]*class="result__a")[^>]*?href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a\b[^>]*class="result__a"|$)', page, re.S):
        url = _unwrap_url(m.group(1))
        sn = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', m.group(3), re.S)
        out.append({"url": url, "title": _strip_tags(m.group(2)), "snippet": _strip_tags(sn.group(1)) if sn else ""})
    return out


def _bing(page: str) -> list[dict[str, str]]:
    import base64
    from urllib.parse import unquote

    out: list[dict[str, str]] = []
    for blk in re.findall(r'<li[^>]+class="b_algo[^"]*"[^>]*>(.*?)</li>', page, re.S):
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        url = html.unescape(m.group(1))
        if "bing.com/ck/a" in url:  # Weiterleitung: Ziel steckt base64-kodiert in u=a1...
            u = parse_qs(urlparse(url).query).get("u", [""])[0]
            if u.startswith("a1"):
                try:
                    url = base64.urlsafe_b64decode(u[2:] + "=" * (-len(u[2:]) % 4)).decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    continue
        sn = re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        out.append({"url": unquote(url) if url.startswith("http%3A") or url.startswith("https%3A") else url,
                    "title": _strip_tags(m.group(2)), "snippet": _strip_tags(sn.group(1)) if sn else ""})
    return out


def _mojeek(page: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for blk in re.findall(r'<li[^>]*>(.*?)</li>', page, re.S):
        m = re.search(r'<a[^>]+class="title"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S) or \
            re.search(r'<a[^>]+href="([^"]+)"[^>]+class="title"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        sn = re.search(r'<p class="s"[^>]*>(.*?)</p>', blk, re.S)
        out.append({"url": html.unescape(m.group(1)), "title": _strip_tags(m.group(2)),
                    "snippet": _strip_tags(sn.group(1)) if sn else ""})
    return out


def _fallback_search(page: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in re.finditer(r"<a\b[^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", page, re.S | re.I):
        url = html.unescape(m.group(1))
        if url.startswith("/url?"):
            url = parse_qs(urlparse(url).query).get("q", [""])[0]
        title = _strip_tags(m.group(2))
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or \
                parsed.hostname.endswith(("google.com", "google.ch", "gstatic.com")) or \
                url in seen or len(title) < 3:
            continue
        seen.add(url)
        out.append({"url": url, "title": title, "snippet": ""})
    return out


async def search_web(query: str, n: int = 5) -> list[dict[str, str]]:
    """Suchmaschinen der Reihe nach probieren (DuckDuckGo Lite/HTML, Bing, Mojeek, Google), bis eine Treffer liefert."""
    results: list[dict[str, str]] = []
    errors: list[str] = []
    backends: list[tuple[str, str, Any, Any]] = [
        ("POST", "https://lite.duckduckgo.com/lite/", {"q": query, "kl": "ch-de"}, _ddg_lite),
        ("POST", "https://html.duckduckgo.com/html/", {"q": query, "kl": "ch-de"}, _ddg_html),
        ("GET", "https://www.bing.com/search", {"q": query, "setlang": "de", "cc": "CH"}, _bing),
        ("GET", "https://www.mojeek.com/search", {"q": query}, _mojeek),
        ("GET", "https://www.google.com/search", {"q": query, "udm": "14", "hl": "de"}, _fallback_search),
    ]
    async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=8), follow_redirects=True, trust_env=False,
                                 headers={"User-Agent": UA, "Accept-Language": "de-CH,de;q=0.9,en;q=0.6",
                                          "Accept": "text/html,application/xhtml+xml"}) as c:
        for method, url, params, parse in backends:
            host = urlparse(url).hostname or url
            for attempt in range(2):
                try:
                    r = await (c.post(url, data=params) if method == "POST" else c.get(url, params=params))
                except httpx.HTTPError as exc:
                    errors.append(f"{host}: {type(exc).__name__}")
                else:
                    if r.status_code == 200:
                        try:
                            results = parse(r.text)
                        except Exception:  # noqa: BLE001
                            results = []
                        if results:
                            break
                        errors.append(f"{host}: keine lesbaren Treffer")
                        break  # Seite kam an, aber ohne Treffer/gesperrt: nicht nochmal dasselbe fragen
                    errors.append(f"{host}: HTTP {r.status_code}" + (" (Anfrage als Bot erkannt)" if r.status_code in (202, 403, 429) else ""))
                    if r.status_code in (202, 403, 429):
                        break  # Sperre: Wiederholen bringt nichts, gleich die nächste Suchmaschine
                await asyncio.sleep(0.3)
            if results:
                break
    clean: list[dict[str, str]] = []
    seen: set[str] = set()
    for r in results:
        u = r["url"]
        if not u.startswith("http") or "duckduckgo.com/y.js" in u or u in seen:
            continue  # Werbung / Doppelte
        seen.add(u)
        clean.append(r)
        if len(clean) >= n:
            break
    if not clean and errors:
        raise ToolError("Die Websuche ist gerade nicht erreichbar (" + "; ".join(errors) + "). Internet verbunden?")
    return clean


def _add_source(ctx: Ctx, src: dict[str, Any]) -> int:
    for i, s in enumerate(ctx.sources):
        if s.get("url") and s.get("url") == src.get("url"):
            return i + 1
    ctx.sources.append(src)
    ctx.sources_changed = True
    return len(ctx.sources)


async def web_search(query: str, n: Any, ctx: Ctx) -> str:
    query = query.strip()
    if not query:
        raise ToolError("Kein Suchbegriff angegeben.")
    try:
        k = max(1, min(8, int(n or 5)))
    except (TypeError, ValueError):
        k = 5
    res = await search_web(query[:300], k)
    if not res:
        return f"Keine Treffer für: {query}"
    lines = [f"Suchergebnisse für \"{query}\":"]
    for r in res:
        i = _add_source(ctx, {"url": r["url"], "title": r["title"] or urlparse(r["url"]).hostname,
                              "snippet": r["snippet"], "web": True})
        lines.append(f"[{i}] {r['title']}\n{r['url']}\n{r['snippet']}")
    lines.append("Für Details eine Seite mit fetch_page lesen. Quellen als [n] angeben.")
    return "\n\n".join(lines)


class _TextHTML(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "canvas", "nav", "footer", "form", "button",
            "select", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table",
             "ul", "ol", "header", "main", "blockquote", "pre", "dd", "dt", "figcaption"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
            if tag in ("h1", "h2", "h3"):
                self.parts.append("## ")
            elif tag == "li":
                self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title and not self.title:
            self.title = data.strip()
        if not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        t = "".join(self.parts)
        t = re.sub(r"[ \t\r\f\v]+", " ", t)
        t = re.sub(r" *\n *", "\n", t)
        lines = [ln for ln in t.split("\n")]
        t = "\n".join(ln for ln in lines if ln.strip() not in ("-", "##"))
        return re.sub(r"\n{3,}", "\n\n", t).strip()


def html_text(raw: str) -> tuple[str, str]:
    p = _TextHTML()
    try:
        p.feed(raw)
        p.close()
    except Exception:  # noqa: BLE001
        pass
    return p.title, p.text()


async def fetch_page(url: str, ctx: Ctx) -> str:
    if not url.strip():
        raise ToolError("Keine Adresse angegeben.")
    if not re.match(r"^https?://", url.strip(), re.I):
        url = "https://" + url.strip()
    cur = _check_url(url)
    async with _client() as c:
        for _ in range(6):
            try:
                async with c.stream("GET", cur) as r:
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        cur = _check_url(urljoin(cur, r.headers["location"]))
                        continue
                    if r.status_code != 200:
                        raise ToolError(f"Die Seite antwortet mit HTTP {r.status_code}.")
                    ctype = r.headers.get("content-type", "").lower()
                    buf = bytearray()
                    async for block in r.aiter_bytes():
                        buf.extend(block)
                        if len(buf) > MAX_PAGE_BYTES:
                            break
                    enc = r.encoding or "utf-8"
                break
            except httpx.HTTPError as exc:
                raise ToolError(f"Seite nicht erreichbar ({type(exc).__name__}).") from None
        else:
            raise ToolError("Zu viele Weiterleitungen.")
    if "pdf" in ctype or bytes(buf[:5]) == b"%PDF-":
        try:
            from pypdf import PdfReader

            rd = PdfReader(io.BytesIO(bytes(buf)))
            title = (rd.metadata.title if rd.metadata and rd.metadata.title else "") or urlparse(cur).path.rsplit("/", 1)[-1]
            text = "\n\n".join((pg.extract_text() or "") for pg in rd.pages[:40])
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"PDF nicht lesbar: {exc}") from None
    elif "html" in ctype or "xml" in ctype or not ctype:
        raw = bytes(buf).decode(enc, "replace")
        title, text = html_text(raw)
    elif ctype.startswith("text/") or "json" in ctype:
        title, text = "", bytes(buf).decode(enc, "replace")
    else:
        raise ToolError(f"Diese Art Inhalt kann ich nicht lesen ({ctype.split(';')[0]}).")
    text = text.strip()
    if not text:
        raise ToolError("Auf der Seite wurde kein Text gefunden (evtl. nur mit JavaScript sichtbar).")
    title = title or urlparse(cur).hostname or cur
    i = _add_source(ctx, {"url": cur, "title": title, "snippet": text[:300], "web": True})
    lim = ctx.max_chars
    cut = text[:lim] + ("\n… (gekürzt)" if len(text) > lim else "")
    return f"[{i}] {title}\n{cur}\n\n{cut}"


# --------------------------------------------------------------------------- Wissen / Gedächtnis
def search_documents(query: str, ctx: Ctx) -> str:
    from . import knowledge

    if not query.strip():
        raise ToolError("Kein Suchbegriff angegeben.")
    cids = ctx.knowledge or [c["id"] for c in knowledge.collections()]
    if not cids:
        return "Es gibt noch keine eigenen Dokumente (Wissen ist leer)."
    hits = knowledge.search(cids, query, 5)
    if not hits:
        return f"In den eigenen Dokumenten nichts gefunden zu: {query}"
    lines = []
    for h in hits:
        src = {"file": h["name"], "title": h["name"], "page": h.get("page"), "unit": h.get("unit"), "cid": h["cid"],
               "did": h["did"], "collection": h.get("collection"), "snippet": h["text"][:600]}
        key = (h["did"], h.get("page"), h["text"][:80])
        idx = next((k + 1 for k, s in enumerate(ctx.sources) if (s.get("did"), s.get("page"), (s.get("snippet") or "")[:80]) == key), 0)
        if not idx:
            ctx.sources.append(src)
            ctx.sources_changed = True
            idx = len(ctx.sources)
        where = f", {h.get('unit') or 'Seite'} {h['page']}" if h.get("page") else ""
        lines.append(f"[{idx}] {h['name']}{where}:\n{h['text']}")
    return "\n\n---\n\n".join(lines)


def remember(fact: str, ctx: Ctx) -> str:
    from . import store

    fact = fact.strip().strip("-• ").strip()
    if not fact:
        raise ToolError("Kein Fakt angegeben.")
    added = store.memory_add([fact[:300]], source="tool", profile=ctx.profile)
    return "Gemerkt." if added else "War schon bekannt."


# --------------------------------------------------------------------------- Aufräumen
def cleanup_runs() -> None:
    """Reste abgebrochener Python-Läufe entfernen (beim Start)."""
    if RUN_DIR.exists():
        for p in RUN_DIR.iterdir():
            shutil.rmtree(p, ignore_errors=True)
