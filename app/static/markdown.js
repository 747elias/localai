/* Kleiner, sicherer Markdown-Renderer (ohne externe Bibliotheken).
   Unterstuetzt: Codebloecke (```), Inline-Code, Ueberschriften, fett/kursiv/durchgestrichen,
   Links, Listen (auch verschachtelt, einfach), Zitate, Tabellen, Trennlinien. */
(function () {
  "use strict";

  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function inline(text) {
    // Inline-Code zuerst herausloesen
    const codes = [];
    text = text.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
    text = esc(text);
    text = text.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, t, u) => `<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>`);
    text = text.replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, (_, p, u) => `${p}<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`);
    text = text.replace(/\*\*\*([^*]+)\*\*\*/g, "<strong><em>$1</em></strong>");
    text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    text = text.replace(/(^|[^*\w])\*([^*\s][^*]*?)\*(?!\w)/g, "$1<em>$2</em>");
    text = text.replace(/(^|[^_\w])_([^_\s][^_]*?)_(?!\w)/g, "$1<em>$2</em>");
    text = text.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    text = text.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${esc(codes[+i])}</code>`);
    return text;
  }

  function codeBlock(lang, code, open) {
    const id = "cb" + Math.random().toString(36).slice(2, 9);
    return `<div class="codeblock"><div class="code-head"><span>${esc(lang || "code")}${open ? " …" : ""}</span>` +
      `<button class="copy" data-copy="${id}">Kopieren</button></div><pre><code id="${id}">${esc(code)}</code></pre></div>`;
  }

  function isTableSep(line) { return /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line); }
  function splitRow(line) {
    let l = line.trim();
    if (l.startsWith("|")) l = l.slice(1);
    if (l.endsWith("|")) l = l.slice(0, -1);
    return l.split("|").map(c => c.trim());
  }

  function render(src) {
    const lines = (src || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let i = 0;
    let para = [];
    const flush = () => { if (para.length) { out.push("<p>" + inline(para.join("\n")).replace(/\n/g, "<br>") + "</p>"); para = []; } };

    while (i < lines.length) {
      const line = lines[i];
      const fence = line.match(/^\s*(```|~~~)\s*([\w+#.-]*)\s*$/);
      if (fence) {
        flush();
        const buf = [];
        i++;
        let closed = false;
        while (i < lines.length) {
          if (lines[i].trim().startsWith(fence[1])) { closed = true; i++; break; }
          buf.push(lines[i]); i++;
        }
        out.push(codeBlock(fence[2], buf.join("\n"), !closed));
        continue;
      }
      if (/^\s*$/.test(line)) { flush(); i++; continue; }
      const h = line.match(/^(#{1,6})\s+(.*)$/);
      if (h) { flush(); const n = Math.min(h[1].length, 4); out.push(`<h${n}>${inline(h[2])}</h${n}>`); i++; continue; }
      if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { flush(); out.push("<hr>"); i++; continue; }
      if (/^\s*>/.test(line)) {
        flush();
        const buf = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) { buf.push(lines[i].replace(/^\s*>\s?/, "")); i++; }
        out.push("<blockquote>" + render(buf.join("\n")) + "</blockquote>");
        continue;
      }
      if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        flush();
        const head = splitRow(line);
        i += 2;
        let html = "<table><thead><tr>" + head.map(c => `<th>${inline(c)}</th>`).join("") + "</tr></thead><tbody>";
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          html += "<tr>" + splitRow(lines[i]).map(c => `<td>${inline(c)}</td>`).join("") + "</tr>";
          i++;
        }
        out.push(html + "</tbody></table>");
        continue;
      }
      const li = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
      if (li) {
        flush();
        const ordered = /\d/.test(li[2]);
        const baseIndent = li[1].length;
        const items = [];
        while (i < lines.length) {
          const m = lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
          if (m && m[1].length <= baseIndent + 1) { items.push([m[3]]); i++; continue; }
          if (items.length && /^\s+\S/.test(lines[i]) && !/^\s*```/.test(lines[i])) {
            items[items.length - 1].push(lines[i].replace(/^\s{1,4}/, "")); i++; continue;
          }
          break;
        }
        const tag = ordered ? "ol" : "ul";
        out.push(`<${tag}>` + items.map(it => {
          const first = inline(it[0]);
          const rest = it.slice(1);
          return "<li>" + first + (rest.length ? render(rest.join("\n")) : "") + "</li>";
        }).join("") + `</${tag}>`);
        continue;
      }
      para.push(line);
      i++;
    }
    flush();
    return out.join("\n");
  }

  window.renderMarkdown = render;
  window.escapeHtml = esc;

  document.addEventListener("click", (ev) => {
    const btn = ev.target.closest("button.copy[data-copy]");
    if (!btn) return;
    const el = document.getElementById(btn.dataset.copy);
    if (!el) return;
    const text = el.textContent;
    const done = () => { btn.textContent = "Kopiert ✓"; setTimeout(() => (btn.textContent = "Kopieren"), 1500); };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, () => fallback(text, done));
    } else fallback(text, done);
  });

  function fallback(text, done) {
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { /* ignorieren */ }
    ta.remove();
  }
})();
