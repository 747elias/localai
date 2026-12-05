"""Text aus hochgeladenen Dateien lesen (für den Chat): PDF, Word, PowerPoint, Excel, OpenDocument, RTF, Text.

Das Modell bekommt den Text der Datei zusammen mit der Frage. Bilder in Dokumenten werden nicht gelesen.
"""
from __future__ import annotations

import io
import re
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

MAX_CHARS = 400_000  # ca. 100 000 Tokens - mehr passt in kaum einen Kontext

TEXT_EXT = {"txt", "md", "markdown", "csv", "tsv", "json", "jsonl", "xml", "html", "htm", "css", "js", "ts", "jsx",
            "tsx", "py", "java", "c", "h", "cpp", "hpp", "cc", "cs", "go", "rs", "rb", "php", "swift", "kt", "kts",
            "scala", "sh", "bash", "zsh", "ps1", "bat", "cmd", "sql", "yaml", "yml", "toml", "ini", "cfg", "conf",
            "log", "tex", "bib", "srt", "vtt", "lua", "r", "m", "pl", "dart", "vue", "svelte", "env", "properties",
            "gradle", "dockerfile", "makefile", "mk", "cmake", "asm", "s", "f90", "jl", "hs", "ex", "exs", "erl",
            "clj", "groovy", "ipynb", "rst", "adoc", "org"}


class ExtractError(Exception):
    pass


def _xml_texts(data: bytes, para_tags: tuple[str, ...], text_tags: tuple[str, ...]) -> str:
    """Text aus Office-XML: Absätze als Zeilen."""
    root = ET.fromstring(data)
    lines: list[str] = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag in para_tags:
            parts = []
            for t in el.iter():
                tt = t.tag.rsplit("}", 1)[-1]
                if tt in text_tags and t.text:
                    parts.append(t.text)
                elif tt == "tab":
                    parts.append("\t")
                elif tt in ("br", "line-break"):
                    parts.append("\n")
            line = "".join(parts).strip()
            if line:
                lines.append(line)
    return "\n".join(lines)


def _docx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        out = [_xml_texts(z.read("word/document.xml"), ("p",), ("t",))]
        for n in sorted(z.namelist()):
            if re.match(r"word/(footnotes|endnotes)\.xml$", n):
                out.append(_xml_texts(z.read(n), ("p",), ("t",)))
    return "\n\n".join(x for x in out if x)


def _pptx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        out = []
        for i, n in enumerate(slides, 1):
            t = _xml_texts(z.read(n), ("p",), ("t",))
            out.append(f"--- Folie {i} ---\n{t}")
    return "\n\n".join(out)


def _xlsx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        names: dict[str, str] = {}
        try:
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            target = {r.get("Id"): r.get("Target") for r in rels}
            for sh in wb.iter():
                if sh.tag.endswith("}sheet"):
                    rid = next((v for k, v in sh.attrib.items() if k.endswith("}id")), None)
                    t = target.get(rid or "")
                    if t:
                        names["xl/" + t.lstrip("/").removeprefix("xl/")] = sh.get("name") or ""
        except (KeyError, ET.ParseError):
            pass
        sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        out = []
        for n in sheets:
            root = ET.fromstring(z.read(n))
            rows = []
            for row in root.iter():
                if not row.tag.endswith("}row"):
                    continue
                cells = []
                for c in row:
                    if not c.tag.endswith("}c"):
                        continue
                    v = next((x.text for x in c if x.tag.endswith("}v")), None)
                    if c.get("t") == "s" and v is not None:
                        try:
                            v = shared[int(v)]
                        except (ValueError, IndexError):
                            pass
                    elif c.get("t") == "inlineStr":
                        v = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t"))
                    cells.append((v or "").replace("\n", " "))
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append(";".join(cells))
            out.append(f"--- Tabelle {names.get(n) or n.rsplit('/', 1)[1][:-4]} ---\n" + "\n".join(rows))
    return "\n\n".join(out)


def _odf(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return _xml_texts(z.read("content.xml"), ("p", "h"), ("p", "h", "span", "s", "a"))


def _pdf(raw: bytes) -> tuple[str, int]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise ExtractError("Das PDF ist passwortgeschützt.") from exc
        out = []
        for i, page in enumerate(reader.pages, 1):
            t = (page.extract_text() or "").strip()
            if t:
                out.append(f"--- Seite {i} ---\n{t}")
            if sum(len(x) for x in out) > MAX_CHARS:
                break
        return "\n\n".join(out), len(reader.pages)
    except ExtractError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExtractError(f"PDF konnte nicht gelesen werden: {exc}") from exc


def _rtf(raw: bytes) -> str:
    t = raw.decode("latin-1", "replace")
    t = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1252", "replace"), t)
    t = re.sub(r"\\par[d]?\b", "\n", t)
    t = re.sub(r"\\[a-zA-Z]+-?\d* ?|[{}]", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("cp1252", "replace")


def extract(name: str, raw: bytes) -> dict[str, Any]:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else name.lower()
    pages = None
    try:
        if ext == "pdf" or raw[:5] == b"%PDF-":
            text, pages = _pdf(raw)
            if not text.strip():
                raise ExtractError("Im PDF wurde kein Text gefunden (eingescanntes Dokument? Dann als Bild "
                                   "anhängen - mit einem Modell mit Bildverständnis).")
        elif ext in ("docx", "docm", "dotx"):
            text = _docx(raw)
        elif ext in ("pptx", "ppsx"):
            text = _pptx(raw)
        elif ext in ("xlsx", "xlsm"):
            text = _xlsx(raw)
        elif ext in ("odt", "ods", "odp"):
            text = _odf(raw)
        elif ext == "rtf":
            text = _rtf(raw)
        elif ext in ("doc", "xls", "ppt"):
            raise ExtractError("Alte Office-Formate (.doc/.xls/.ppt) werden nicht unterstützt - bitte als .docx/.xlsx/"
                               ".pptx oder PDF speichern.")
        else:
            if b"\x00" in raw[:4096] and not raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
                raise ExtractError("Diese Datei ist keine Textdatei und kann nicht gelesen werden.")
            text = _decode(raw)
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise ExtractError(f"Datei konnte nicht gelesen werden (beschädigt oder falsches Format): {exc}") from exc
    text = text.replace("\r\n", "\n").strip()
    truncated = len(text) > MAX_CHARS
    if truncated:
        text = text[:MAX_CHARS]
    return {"name": name, "text": text, "chars": len(text), "pages": pages, "truncated": truncated}
