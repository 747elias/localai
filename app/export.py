"""Dateien erzeugen ohne zusätzliche Bibliotheken: Word (.docx) aus Markdown, Excel (.xlsx) aus Tabellen.

Wird für den Chat-Export (Word) und für das Werkzeug „Datei erstellen“ verwendet.
"""
from __future__ import annotations

import datetime as _dt
import io
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape as _xesc


def _x(s: str) -> str:
    # nur in XML erlaubte Zeichen
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return _xesc(s, {'"': "&quot;"})


# --------------------------------------------------------------------------- Word
_W_NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')

_STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles {_W_NS}>
<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Calibri" w:cs="Calibri"/>
<w:sz w:val="22"/><w:szCs w:val="22"/><w:lang w:val="de-CH"/></w:rPr></w:rPrDefault>
<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="276" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="240"/></w:pPr>
<w:rPr><w:b/><w:sz w:val="40"/><w:color w:val="1F2937"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="240" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr>
<w:rPr><w:b/><w:sz w:val="32"/><w:color w:val="4B3FE0"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="200" w:after="100"/><w:outlineLvl w:val="1"/></w:pPr>
<w:rPr><w:b/><w:sz w:val="28"/><w:color w:val="1F2937"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="160" w:after="80"/><w:outlineLvl w:val="2"/></w:pPr>
<w:rPr><w:b/><w:sz w:val="24"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Code"><w:name w:val="Code"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/>
<w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/><w:ind w:left="120" w:right="120"/></w:pPr>
<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/><w:sz w:val="19"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Quote"><w:name w:val="Quote"/><w:basedOn w:val="Normal"/><w:pPr><w:ind w:left="567"/>
<w:pBdr><w:left w:val="single" w:sz="12" w:space="8" w:color="C7C9D1"/></w:pBdr></w:pPr><w:rPr><w:i/><w:color w:val="555B6E"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Role"><w:name w:val="Role"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="280" w:after="60"/></w:pPr>
<w:rPr><w:b/><w:caps/><w:sz w:val="18"/><w:color w:val="6B7280"/></w:rPr></w:style>
<w:style w:type="table" w:styleId="Table"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>
<w:top w:val="single" w:sz="4" w:color="D1D5DB"/><w:left w:val="single" w:sz="4" w:color="D1D5DB"/><w:bottom w:val="single" w:sz="4" w:color="D1D5DB"/>
<w:right w:val="single" w:sz="4" w:color="D1D5DB"/><w:insideH w:val="single" w:sz="4" w:color="D1D5DB"/><w:insideV w:val="single" w:sz="4" w:color="D1D5DB"/>
</w:tblBorders><w:tblCellMar><w:left w:w="100" w:type="dxa"/><w:right w:w="100" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>
</w:styles>"""


def _runs(text: str) -> str:
    """Markdown-Inline (fett, kursiv, Code, Links) -> Word-Runs."""
    out = []
    pat = re.compile(r"(`[^`]+`|\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|__[^_]+__|(?<![\w*])\*[^*\s][^*]*?\*(?!\w)|"
                     r"(?<![\w_])_[^_\s][^_]*?_(?!\w)|~~[^~]+~~|\[[^\]]+\]\([^)]+\))")
    pos = 0
    for m in pat.finditer(text):
        if m.start() > pos:
            out.append(_run(text[pos:m.start()]))
        tok = m.group(0)
        if tok.startswith("`"):
            out.append(_run(tok[1:-1], code=True))
        elif tok.startswith("***"):
            out.append(_run(tok[3:-3], b=True, i=True))
        elif tok.startswith("**") or tok.startswith("__"):
            out.append(_run(tok[2:-2], b=True))
        elif tok.startswith("~~"):
            out.append(_run(tok[2:-2], strike=True))
        elif tok.startswith("["):
            lm = re.match(r"\[([^\]]+)\]\(([^)]+)\)", tok)
            out.append(_run(f"{lm.group(1)} ({lm.group(2)})" if lm else tok, u=True))
        else:
            out.append(_run(tok[1:-1], i=True))
        pos = m.end()
    if pos < len(text):
        out.append(_run(text[pos:]))
    return "".join(out)


def _run(t: str, b: bool = False, i: bool = False, code: bool = False, strike: bool = False, u: bool = False) -> str:
    if not t:
        return ""
    rpr = ""
    if b:
        rpr += "<w:b/>"
    if i:
        rpr += "<w:i/>"
    if strike:
        rpr += "<w:strike/>"
    if u:
        rpr += '<w:u w:val="single"/><w:color w:val="4B3FE0"/>'
    if code:
        rpr += '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/><w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/>'
    parts = t.split("\n")
    xml = []
    for k, p in enumerate(parts):
        if k:
            xml.append("<w:br/>")
        xml.append(f'<w:t xml:space="preserve">{_x(p)}</w:t>')
    return f"<w:r>{'<w:rPr>' + rpr + '</w:rPr>' if rpr else ''}{''.join(xml)}</w:r>"


def _p(inner: str, style: str = "", ind: int = 0, keep: bool = False) -> str:
    ppr = ""
    if style:
        ppr += f'<w:pStyle w:val="{style}"/>'
    if keep:
        ppr += "<w:keepNext/>"
    if ind:
        ppr += f'<w:ind w:left="{ind}" w:hanging="283"/>'
    return f"<w:p>{'<w:pPr>' + ppr + '</w:pPr>' if ppr else ''}{inner}</w:p>"


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _table(rows: list[list[str]]) -> str:
    n = max(len(r) for r in rows)
    w = int(9000 / max(n, 1))
    xml = [f'<w:tbl><w:tblPr><w:tblStyle w:val="Table"/><w:tblW w:w="5000" w:type="pct"/></w:tblPr><w:tblGrid>'
           + "".join(f'<w:gridCol w:w="{w}"/>' for _ in range(n)) + "</w:tblGrid>"]
    for ri, r in enumerate(rows):
        xml.append("<w:tr>")
        for ci in range(n):
            cell = r[ci] if ci < len(r) else ""
            shd = '<w:shd w:val="clear" w:color="auto" w:fill="EEF0F5"/>' if ri == 0 else ""
            inner = _runs(cell) if ri else _run(re.sub(r"[*_`]", "", cell), b=True)
            xml.append(f'<w:tc><w:tcPr><w:tcW w:w="{w}" w:type="dxa"/>{shd}</w:tcPr><w:p>{inner}</w:p></w:tc>')
        xml.append("</w:tr>")
    xml.append("</w:tbl>")
    return "".join(xml) + "<w:p/>"


def md_to_body(md: str) -> list[str]:
    """Markdown -> Liste von Word-Absätzen (XML)."""
    lines = (md or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    para: list[str] = []
    i = 0

    def flush() -> None:
        if para:
            out.append(_p(_runs("\n".join(para))))
            para.clear()

    while i < len(lines):
        line = lines[i]
        fence = re.match(r"^\s*(```|~~~)", line)
        if fence:
            flush()
            i += 1
            buf = []
            while i < len(lines) and not lines[i].strip().startswith(fence.group(1)):
                buf.append(lines[i])
                i += 1
            i += 1
            for b in buf or [""]:
                out.append(_p(_run(b) if b else "", "Code"))
            out.append("<w:p/>")
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        h = re.match(r"^(#{1,6})\s+(.*)$", line)
        if h:
            flush()
            out.append(_p(_runs(h.group(2).strip()), f"Heading{min(len(h.group(1)), 3)}"))
            i += 1
            continue
        if re.match(r"^\s*([-*_])(\s*\1){2,}\s*$", line):
            flush()
            out.append('<w:p><w:pPr><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="D1D5DB"/></w:pBdr></w:pPr></w:p>')
            i += 1
            continue
        if line.lstrip().startswith(">"):
            flush()
            buf = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                buf.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append(_p(_runs("\n".join(buf)), "Quote"))
            continue
        if "|" in line and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$", lines[i + 1]):
            flush()
            rows = [_split_row(line)]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_split_row(lines[i]))
                i += 1
            out.append(_table(rows))
            continue
        li = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", line)
        if li:
            flush()
            level = min(len(li.group(1).replace("\t", "    ")) // 2, 4)
            mark = "•" if not li.group(2)[0].isdigit() else li.group(2).rstrip(")").rstrip(".") + "."
            out.append(_p(_run(mark + "\t") + _runs(li.group(3)), ind=567 + level * 425))
            i += 1
            continue
        para.append(line)
        i += 1
    flush()
    return out


def docx(title: str, sections: list[dict[str, Any]]) -> bytes:
    """sections: [{"role": "user"|"assistant"|"", "label": "...", "markdown": "..."}]"""
    body: list[str] = []
    if title:
        body.append(_p(_run(title), "Title"))
    for s in sections:
        if s.get("label"):
            body.append(_p(_run(str(s["label"])), "Role"))
        body.extend(md_to_body(str(s.get("markdown") or "")))
    body.append('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" '
                'w:left="1134" w:header="567" w:footer="567" w:gutter="0"/></w:sectPr>')
    document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document {_W_NS}><w:body>'
                + "".join(body) + "</w:body></w:document>")
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        "</Types>",
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        "</Relationships>",
        "word/_rels/document.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>",
        "word/document.xml": document,
        "word/styles.xml": _STYLES,
        "docProps/core.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{_x(title)}</dc:title><dc:creator>LocalAI</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created></cp:coreProperties>',
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


# --------------------------------------------------------------------------- Excel
def _col(n: int) -> str:
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref: str, v: Any, style: int = 0) -> str:
    st = f' s="{style}"' if style else ""
    if isinstance(v, bool):
        return f'<c r="{ref}" t="b"{st}><v>{int(v)}</v></c>'
    if isinstance(v, (int, float)) and v == v and abs(v) != float("inf"):
        return f'<c r="{ref}"{st}><v>{v}</v></c>'
    s = "" if v is None else str(v)
    if s.startswith("=") and len(s) > 1:
        return f'<c r="{ref}"{st}><f>{_x(s[1:])}</f></c>'
    num = re.fullmatch(r"-?\d+(?:[.,]\d+)?", s.strip())
    if num and not (len(s.strip()) > 1 and s.strip().startswith("0") and not s.strip().startswith("0.") and not s.strip().startswith("0,")):
        return f'<c r="{ref}"{st}><v>{s.strip().replace(",", ".")}</v></c>'
    return f'<c r="{ref}" t="inlineStr"{st}><is><t xml:space="preserve">{_x(s)}</t></is></c>'


def xlsx(sheets: list[dict[str, Any]]) -> bytes:
    """sheets: [{"name": "Tabelle1", "rows": [[...], ...], "header": True}]"""
    if not sheets:
        sheets = [{"name": "Tabelle1", "rows": []}]
    names: list[str] = []
    for i, s in enumerate(sheets):
        n = re.sub(r"[\[\]:*?/\\]", "", str(s.get("name") or f"Tabelle{i + 1}"))[:31] or f"Tabelle{i + 1}"
        while n in names:
            n = (n[:28] + f"_{i + 1}")[:31]
        names.append(n)
    files: dict[str, str] = {}
    for i, s in enumerate(sheets):
        rows = [r if isinstance(r, list) else [r] for r in (s.get("rows") or [])]
        header = s.get("header", True)
        ncol = max((len(r) for r in rows), default=1)
        widths = []
        for c in range(ncol):
            w = max((len(str(r[c])) for r in rows if c < len(r) and r[c] is not None), default=8)
            widths.append(min(max(w + 2, 8), 60))
        cols = "".join(f'<col min="{c + 1}" max="{c + 1}" width="{w}" customWidth="1"/>' for c, w in enumerate(widths))
        data = []
        for ri, r in enumerate(rows):
            cells = "".join(_cell(f"{_col(ci)}{ri + 1}", v, 1 if header and ri == 0 else 0) for ci, v in enumerate(r))
            data.append(f'<row r="{ri + 1}">{cells}</row>')
        pane = ('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                "</sheetView></sheetViews>") if header and len(rows) > 1 else ""
        files[f"xl/worksheets/sheet{i + 1}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{pane}<cols>{cols}</cols><sheetData>{''.join(data)}</sheetData></worksheet>")
    wb_sheets = "".join(f'<sheet name="{_x(n)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(names))
    files["xl/workbook.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                                f"<sheets>{wb_sheets}</sheets></workbook>")
    rels = "".join(f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                   f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(names)))
    rels += (f'<Relationship Id="rId{len(names) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
             'Target="styles.xml"/>')
    files["xl/_rels/workbook.xml.rels"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                           '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                           f"{rels}</Relationships>")
    files["xl/styles.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                              '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                              '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                              '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
                              '<fill><patternFill patternType="solid"><fgColor rgb="FFEEF0F5"/></patternFill></fill></fills>'
                              '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs>'
                              '<cellXfs count="2"><xf/><xf fontId="1" fillId="2" applyFont="1" applyFill="1"/></cellXfs>'
                              '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    ov = "".join(f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
                 'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(len(names)))
    files["[Content_Types].xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                                    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                                    '<Default Extension="xml" ContentType="application/xml"/>'
                                    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                                    '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                                    f"{ov}</Types>")
    files["_rels/.rels"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                            "</Relationships>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def safe_filename(name: str, ext: str) -> str:
    base = re.sub(r"[^\w äöüÄÖÜéèàç.-]+", "", str(name or "")).strip(" .")[:80] or "LocalAI"
    return f"{base}.{ext}"
