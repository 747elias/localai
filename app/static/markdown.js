/* Kleiner, sicherer Markdown-Renderer (ohne externe Bibliotheken).
   Unterstuetzt: Codebloecke (```), Inline-Code, Ueberschriften, fett/kursiv/durchgestrichen,
   Links, Listen (auch verschachtelt, einfach), Zitate, Tabellen, Trennlinien,
   Formeln ($...$, $$...$$, \(...\), \[...\] - mit KaTeX) und Diagramme (```mermaid - mit Mermaid).
   KaTeX und Mermaid liegen in vendor/ und werden erst geladen, wenn sie gebraucht werden. */
(function () {
  "use strict";

  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function mathHtml(tex, display) {
    return `<span class="math${display ? " display" : ""}" data-tex="${esc(tex.trim())}">${esc(tex.trim())}</span>`;
  }

  function inline(text) {
    // Inline-Code und Formeln zuerst herausloesen
    const codes = [], maths = [];
    text = text.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
    const keep = (tex, d) => { maths.push(mathHtml(tex, d)); return "\u0001" + (maths.length - 1) + "\u0001"; };
    text = text.replace(/\$\$([^$]+?)\$\$/g, (_, t) => keep(t, true));
    text = text.replace(/\\\[([\s\S]+?)\\\]/g, (_, t) => keep(t, true));
    text = text.replace(/\\\(([\s\S]+?)\\\)/g, (_, t) => keep(t, false));
    text = text.replace(/(^|[^\\$\w])\$(?![\s$])([^$\n]+?)(?<![\s\\])\$(?![\w$])/g, (_, p, t) => p + keep(t, false));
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
    text = text.replace(/\u0001(\d+)\u0001/g, (_, i) => maths[+i]);
    return text;
  }

  function codeBlock(lang, code, open) {
    const id = "cb" + Math.random().toString(36).slice(2, 9);
    if (/^mermaid$/i.test(lang || "") && !open) {
      return `<div class="mermaid-box" data-src="${esc(code)}">` + codeBlock("mermaid (Diagramm)", code, true).replace(" …", "") + "</div>";
    }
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
      // Formel-Block über mehrere Zeilen: $$ ... $$  bzw.  \[ ... \]
      const mb = line.match(/^\s*(\$\$|\\\[)(.*)$/);
      if (mb && !/^\s*\$\$[^$]+\$\$\s*$/.test(line) && !/^\s*\\\[.*\\\]\s*$/.test(line)) {
        const close = mb[1] === "$$" ? "$$" : "\\]";
        const buf = [mb[2]];
        let j = i + 1, found = false;
        while (j < lines.length) {
          const k = lines[j].indexOf(close);
          if (k >= 0) { buf.push(lines[j].slice(0, k)); found = true; break; }
          buf.push(lines[j]); j++;
        }
        if (found) { flush(); out.push(mathHtml(buf.join("\n"), true)); i = j + 1; continue; }
      }
      if (/^\s*(\$\$[^$]+\$\$|\\\[.*\\\])\s*$/.test(line)) {
        flush(); const t = line.trim(); out.push(mathHtml(t.startsWith("$$") ? t.slice(2, -2) : t.slice(2, -2), true)); i++; continue;
      }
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

  // ---- Formeln und Diagramme nachträglich darstellen (lädt KaTeX/Mermaid beim ersten Bedarf)
  const VENDOR = { katex: "vendor/katex-0.19.1/", mermaid: "vendor/mermaid-11.17.2/" };
  const loading = {};
  function loadScript(src, css) {
    if (loading[src]) return loading[src];
    if (css) { const l = document.createElement("link"); l.rel = "stylesheet"; l.href = css; document.head.appendChild(l); }
    loading[src] = new Promise((res, rej) => {
      const s = document.createElement("script"); s.src = src; s.onload = res; s.onerror = () => { delete loading[src]; rej(new Error(src)); };
      document.head.appendChild(s);
    });
    return loading[src];
  }
  const mermaidCache = new Map();
  let mermaidN = 0;
  async function enhance(root, opts) {
    if (!root) return;
    const maths = root.querySelectorAll(".math:not(.done)");
    if (maths.length) {
      try {
        if (!window.katex) await loadScript(VENDOR.katex + "katex.min.js", VENDOR.katex + "katex.min.css");
        maths.forEach(el => {
          if (el.classList.contains("done") || !el.isConnected) return;
          try {
            el.innerHTML = window.katex.renderToString(el.dataset.tex, { displayMode: el.classList.contains("display"), throwOnError: false, strict: "ignore", output: "htmlAndMathml" });
          } catch (e) { /* Formel bleibt als Text stehen */ }
          el.classList.add("done");
        });
      } catch (e) { /* KaTeX nicht ladbar -> Formeln bleiben als Text */ }
    }
    const boxes = (opts && opts.diagrams === false) ? [] : root.querySelectorAll(".mermaid-box:not(.done)");
    if (boxes.length) {
      try {
        if (!window.mermaid) {
          await loadScript(VENDOR.mermaid + "mermaid.min.js");
          window.mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: "default", fontFamily: "inherit" });
        }
        for (const box of boxes) {
          if (box.classList.contains("done") || !box.isConnected) continue;
          box.classList.add("done");
          const src = box.dataset.src;
          let svg = mermaidCache.get(src);
          if (!svg) {
            try { svg = (await window.mermaid.render("mmd" + (++mermaidN), src)).svg; mermaidCache.set(src, svg); }
            catch (e) { svg = null; document.querySelectorAll('[id^="dmmd"]').forEach(n => n.remove()); }
          }
          if (svg && box.isConnected) {
            const d = document.createElement("div"); d.className = "mermaid"; d.innerHTML = svg;
            box.insertBefore(d, box.firstChild);
            const cb = box.querySelector(".codeblock"); if (cb) cb.classList.add("hidden");
            const t = document.createElement("button"); t.className = "mermaid-toggle"; t.type = "button"; t.textContent = "Quelltext anzeigen";
            t.addEventListener("click", () => { cb.classList.toggle("hidden"); t.textContent = cb.classList.contains("hidden") ? "Quelltext anzeigen" : "Quelltext ausblenden"; });
            box.appendChild(t);
          }
        }
      } catch (e) { /* Mermaid nicht ladbar -> Quelltext bleibt sichtbar */ }
    }
  }
  window.enhanceRich = enhance;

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
