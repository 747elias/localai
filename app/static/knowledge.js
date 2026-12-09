// Wissen: Sammlungen eigener Dokumente – einlesen, durchsuchen, im Chat mit Quellenangabe verwenden,
// lange Dokumente zusammenfassen. Nutzt window.LAI aus app.js.
(function () {
  "use strict";
  const L = window.LAI;
  if (!L) return;
  const { $, esc, ic, api, toast, openModal, closeModal, fmtBytes, LS, openMenu } = L;

  const K = { cols: [], status: null, cur: LS.get("knCur", null), docs: [], timer: 0, statTimer: 0, uploading: 0, hits: null };
  const FILE_ICONS = { pdf: "file-text", docx: "file-text", doc: "file-text", odt: "file-text", rtf: "file-text", txt: "file-text", md: "file-text",
    xlsx: "file-spreadsheet", xlsm: "file-spreadsheet", ods: "file-spreadsheet", csv: "file-spreadsheet",
    pptx: "layers", odp: "layers", png: "image", jpg: "image", jpeg: "image", webp: "image", tif: "image", tiff: "image", bmp: "image", gif: "image" };
  const ACCEPT = ".pdf,.docx,.docm,.pptx,.xlsx,.xlsm,.odt,.ods,.odp,.rtf,.txt,.md,.csv,.tsv,.json,.html,.htm,.xml,.log,.py,.js,.ts,.java,.c,.cpp,.cs,.go,.rs,.php,.sql,.yaml,.yml,.ini,.png,.jpg,.jpeg,.webp,.tif,.tiff,.bmp";
  const fmtNum = (n) => Number(n || 0).toLocaleString("de-CH");

  // ------------------------------------------------------------------ Daten
  async function loadAll() {
    try {
      const d = await api("/api/knowledge");
      K.cols = d.collections || []; K.status = d;
      if (K.cur && !K.cols.some(c => c.id === K.cur)) K.cur = null;
      if (!K.cur && K.cols.length) K.cur = K.cols[0].id;
      LS.set("knCur", K.cur);
    } catch (e) { toast(e.message, "error"); }
  }
  async function loadDocs() {
    if (!K.cur) { K.docs = []; return; }
    try { K.docs = (await api(`/api/knowledge/collections/${K.cur}`)).docs || []; }
    catch (e) { K.docs = []; }
  }
  const busy = () => K.docs.some(d => d.state === "queued" || d.state === "indexing") || K.uploading > 0;
  const dlActive = () => (K.status && K.status.downloads || []).some(d => d.state === "queued" || d.state === "running");

  function schedule() {
    clearTimeout(K.timer);
    if (L.currentTab() !== "knowledge") return;
    if (busy() || dlActive()) K.timer = setTimeout(async () => {
      const before = JSON.stringify(K.docs.map(d => [d.state, d.progress, d.stage]));
      await loadDocs();
      if (dlActive() || Date.now() - (K.lastAll || 0) > 4000) { await loadAll(); K.lastAll = Date.now(); renderCols(); renderModelBox(); }
      if (JSON.stringify(K.docs.map(d => [d.state, d.progress, d.stage])) !== before) renderDocs();
      if (!busy() && !dlActive()) { await loadAll(); renderCols(); renderModelBox(); }  // fertig: Liste aktualisieren
      schedule();
    }, 1000);
  }

  // ------------------------------------------------------------------ Seite
  async function show() {
    await loadAll(); await loadDocs();
    renderCols(); renderMain(); renderModelBox(); schedule();
  }
  function renderCols() {
    const el = $("#knColList"); if (!el) return;
    el.innerHTML = K.cols.length ? K.cols.map(c => `<button type="button" class="kn-col ${c.id === K.cur ? "active" : ""}" data-cid="${c.id}">
        ${ic(c.busy ? "refresh-cw" : "library-big", "sm")}<span class="kn-col-name">${esc(c.name)}</span><span class="kn-col-n">${c.docs}</span></button>`).join("")
      : `<p class="small-text muted">Noch keine Sammlung.</p>`;
  }
  function renderModelBox() {
    const el = $("#knModelBox"), st = K.status; if (!el || !st) return;
    const dl = (repoPart) => (st.downloads || []).find(d => (d.repo || "").includes(repoPart));
    const line = (ready, okTxt, missTxt, what, size, job) => {
      if (ready) return `<div class="kn-mrow ok">${ic("circle-check", "sm")}<span>${okTxt}</span></div>`;
      if (job) { const pct = job.total ? Math.round(100 * job.done / job.total) : 0;
        return `<div class="kn-mrow">${ic("cloud-download", "sm")}<span>${missTxt}: ${job.state === "error" ? esc(job.error || "Fehler") : job.state === "paused" ? "pausiert" : `lädt … ${pct} %`}</span></div><div class="bar"><span style="width:${pct}%"></span></div>`; }
      return `<div class="kn-mrow">${ic("info", "sm")}<span>${missTxt}</span></div><button type="button" class="btn sm" data-install="${what}">${ic("cloud-download", "sm")}Laden (${fmtBytes(size)})</button>`;
    };
    el.innerHTML = `<div class="small-text"><b>Suche</b></div>
      ${line(st.embed.ready, "Stichwörter + Bedeutung", "Nur Stichwörter – mit dem Suchmodell findet LocalAI auch Stellen mit anderen Worten", "embed", st.embed.missing_bytes, dl("bge-m3"))}
      <div class="small-text" style="margin-top:8px"><b>Scans & Fotos</b></div>
      ${line(st.ocr.ready, "Texterkennung bereit", "Für eingescannte PDFs und Fotos braucht es die Texterkennung", "ocr", st.ocr.missing_bytes, dl("paddleocr"))}`;
    el.querySelectorAll("[data-install]").forEach(b => b.addEventListener("click", async () => {
      b.disabled = true;
      try { await api("/api/knowledge/install", { body: { what: b.dataset.install } }); toast("Download gestartet.", "ok"); await loadAll(); renderModelBox(); schedule(); }
      catch (e) { toast(e.message, "error"); b.disabled = false; }
    }));
  }
  function curCol() { return K.cols.find(c => c.id === K.cur) || null; }

  function renderMain() {
    const el = $("#knMain"); if (!el) return;
    const c = curCol();
    if (!c) {
      el.innerHTML = `<div class="empty-state kn-intro">${ic("library-big")}<h3>Eigene Dokumente als Wissen</h3>
        <p>Lege eine Sammlung an (z. B. „Wohnung“, „Steuern 2025“, „Anleitungen“) und füge Dateien hinzu: PDF, Word, Excel, PowerPoint, Text – auch eingescannte Seiten und Fotos von Dokumenten.</p>
        <p>Im Chat beantwortet das Modell dann Fragen dazu und zeigt bei jeder Aussage, aus welcher Datei und von welcher Seite sie stammt. Alles bleibt auf diesem Computer.</p>
        <button type="button" class="btn primary" id="knNew2">${ic("folder-plus", "sm")}Erste Sammlung anlegen</button></div>`;
      $("#knNew2").addEventListener("click", createCol);
      return;
    }
    el.innerHTML = `<div class="kn-head">
        <div><h2>${ic("library-big")} ${esc(c.name)}</h2><div class="small-text muted" id="knSummary"></div></div>
        <div class="row gap wrap">
          <button type="button" class="btn primary" id="knAsk">${ic("message-square", "sm")}Im Chat fragen</button>
          <button type="button" class="btn icon ghost" id="knMore" title="Umbenennen, löschen">${ic("ellipsis")}</button>
        </div></div>
      <label class="dropzone kn-drop" id="knDrop">${ic("upload")}<div><b>Dateien hinzufügen</b><br><span class="small-text muted">Hierher ziehen oder klicken – PDF, Word, Excel, PowerPoint, Text, Scans, Fotos · mehrere auf einmal</span></div>
        <input type="file" id="knFile" multiple accept="${ACCEPT}" hidden></label>
      <div id="knDocs" class="kn-docs"></div>
      <div class="kn-search panel">
        <div class="row gap"><div class="search-box grow">${ic("search", "sm")}<input type="search" id="knQ" placeholder="Ausprobieren: in dieser Sammlung suchen …"></div>
          <button type="button" class="btn" id="knGo">Suchen</button></div>
        <div id="knHits"></div>
      </div>`;
    $("#knAsk").addEventListener("click", () => L.askKnowledge(c.id));
    $("#knMore").addEventListener("click", (ev) => openMenu(ev.currentTarget, [
      { label: "Umbenennen", icon: "pencil", run: renameCol },
      { label: "Sammlung löschen", icon: "trash-2", danger: true, run: deleteCol }]));
    const drop = $("#knDrop");
    $("#knFile").addEventListener("change", (e) => { upload([...e.target.files]); e.target.value = ""; });
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("over"));
    drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); upload([...e.dataTransfer.files]); });
    const go = () => search($("#knQ").value);
    $("#knGo").addEventListener("click", go);
    $("#knQ").addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
    renderDocs(); renderHits();
  }

  function docMeta(d) {
    const out = [];
    if (d.pages) out.push(`${fmtNum(d.pages)} ${d.unit === "Folie" ? (d.pages === 1 ? "Folie" : "Folien") : d.pages === 1 ? "Seite" : "Seiten"}`);
    if (d.chunks) out.push(`${fmtNum(d.chunks)} Abschnitte`);
    out.push(fmtBytes(d.size));
    if (d.ocr_pages) out.push(`${d.ocr_pages} per Texterkennung`);
    return out.join(" · ");
  }
  function docState(d) {
    if (d.state === "ready") {
      const warn = d.ocr_missing ? `<span class="chip warn" title="Diese Seiten sind eingescannt. Texterkennung laden (links), dann werden sie automatisch gelesen.">${ic("triangle-alert", "sm")}${d.ocr_missing} Seiten ohne Text</span>` : "";
      return `${warn}<span class="chip ok" title="${d.embedded ? "Stichwort- und Bedeutungssuche" : "Stichwortsuche"}">${ic("circle-check", "sm")}bereit</span>`;
    }
    if (d.state === "error") return `<span class="chip err" title="${esc(d.error || "")}">${ic("circle-x", "sm")}Fehler</span>`;
    const pct = Math.round((d.progress || 0) * 100);
    return `<div class="kn-prog"><span class="small-text">${esc(d.stage || (d.state === "queued" ? "Wartet …" : "Wird gelesen …"))}</span><div class="bar"><span style="width:${pct}%"></span></div></div>`;
  }
  function renderDocs() {
    const el = $("#knDocs"); if (!el) return;
    const sum = $("#knSummary");
    const ready = K.docs.filter(d => d.state === "ready");
    if (sum) sum.textContent = K.docs.length ? `${K.docs.length} ${K.docs.length === 1 ? "Datei" : "Dateien"} · ${fmtNum(ready.reduce((a, d) => a + (d.chunks || 0), 0))} Abschnitte · ${fmtBytes(K.docs.reduce((a, d) => a + (d.size || 0), 0))}` : "Noch leer – Dateien hinzufügen.";
    el.innerHTML = K.docs.slice().reverse().map(d => `<div class="kn-doc ${d.state}" data-did="${d.id}">
        <div class="kn-doc-ic">${ic(FILE_ICONS[d.ext] || "file-text")}</div>
        <div class="kn-doc-main"><div class="kn-doc-name" title="${esc(d.name)}">${esc(d.name)}</div>
          <div class="small-text muted">${d.state === "error" ? `<span class="err-text">${esc(d.error || "Fehler")}</span>` : docMeta(d)}</div></div>
        <div class="kn-doc-state">${docState(d)}</div>
        <div class="kn-doc-act">
          ${d.state === "ready" ? `<button type="button" class="btn sm" data-act="sum" title="Zusammenfassung im Chat erstellen">${ic("notebook-pen", "sm")}Zusammenfassen</button>` : ""}
          <button type="button" class="btn icon ghost sm" data-act="more" title="Mehr">${ic("ellipsis-vertical", "sm")}</button></div>
      </div>`).join("");
    el.querySelectorAll(".kn-doc").forEach(row => {
      const d = K.docs.find(x => x.id === row.dataset.did);
      const sumBtn = row.querySelector('[data-act="sum"]');
      if (sumBtn) sumBtn.addEventListener("click", (ev) => sumMenu(ev.currentTarget, d));
      row.querySelector('[data-act="more"]').addEventListener("click", (ev) => openMenu(ev.currentTarget, [
        ...(d.state === "ready" ? [{ label: "Gelesenen Text ansehen", icon: "eye", run: () => showText(d) }] : []),
        { label: "Öffnen", icon: "external-link", run: () => window.open(`/api/knowledge/file/${K.cur}/${d.id}`, "_blank", "noopener") },
        { label: "Herunterladen", icon: "download", run: () => { location.href = `/api/knowledge/file/${K.cur}/${d.id}?download=1`; } },
        { label: "Neu einlesen", icon: "refresh-cw", run: () => reindex(d) },
        "-",
        { label: "Aus der Sammlung entfernen", icon: "trash-2", danger: true, run: () => removeDoc(d) }]));
    });
  }
  function sumMenu(anchor, d) {
    const go = (detail) => L.startDocSummary({ cid: K.cur, did: d.id, name: d.name, chars: d.chars, detail });
    openMenu(anchor, [
      { label: "Kurz (ein paar Sätze)", icon: "zap", run: () => go("kurz") },
      { label: "Übersicht mit den wichtigsten Punkten", icon: "list-checks", run: () => go("normal") },
      { label: "Ausführlich", icon: "file-text", run: () => go("lang") }]);
  }

  async function createCol() {
    const name = prompt("Name der neuen Sammlung (z. B. Wohnung, Steuern 2025, Anleitungen):", "");
    if (name == null) return;
    try { const c = await api("/api/knowledge/collections", { body: { name } }); K.cur = c.id; LS.set("knCur", c.id); await show(); }
    catch (e) { toast(e.message, "error"); }
  }
  async function renameCol() {
    const c = curCol(); if (!c) return;
    const name = prompt("Neuer Name:", c.name); if (!name) return;
    try { await api(`/api/knowledge/collections/${c.id}/rename`, { body: { name } }); await show(); } catch (e) { toast(e.message, "error"); }
  }
  async function deleteCol() {
    const c = curCol(); if (!c) return;
    if (!confirm(`Sammlung „${c.name}“ mit ${c.docs} Dateien löschen? Die Dateien werden aus LocalAI entfernt (deine Originale bleiben, wo sie sind).`)) return;
    try { await api(`/api/knowledge/collections/${c.id}`, { method: "DELETE" }); K.cur = null; await show(); toast("Sammlung gelöscht.", "ok"); } catch (e) { toast(e.message, "error"); }
  }
  async function removeDoc(d) {
    if (!confirm(`„${d.name}“ aus der Sammlung entfernen?`)) return;
    try { await api(`/api/knowledge/collections/${K.cur}/docs/${d.id}/delete`, { body: {} }); await loadDocs(); renderDocs(); await loadAll(); renderCols(); } catch (e) { toast(e.message, "error"); }
  }
  async function reindex(d) {
    try { await api(`/api/knowledge/collections/${K.cur}/docs/${d.id}/reindex`, { body: {} }); await loadDocs(); renderDocs(); schedule(); } catch (e) { toast(e.message, "error"); }
  }
  async function upload(files) {
    if (!files.length || !K.cur) return;
    const cid = K.cur;
    K.uploading += files.length; schedule();
    let ok = 0;
    for (const f of files) {
      try {
        const r = await fetch(`/api/knowledge/collections/${cid}/upload?name=${encodeURIComponent(f.name)}`, { method: "POST", body: f });
        if (!r.ok) { let m = "Fehler " + r.status; try { m = (await r.json()).detail || m; } catch { /* */ } throw new Error(m); }
        ok++;
      } catch (e) { toast(`${f.name}: ${e.message}`, "error"); }
      finally { K.uploading--; }
      if (K.cur === cid) { await loadDocs(); renderDocs(); }
    }
    if (ok) toast(ok === 1 ? "Datei wird eingelesen …" : `${ok} Dateien werden eingelesen …`, "ok");
    await loadAll(); renderCols(); schedule();
  }
  async function showText(d) {
    try {
      const r = await api(`/api/knowledge/text/${K.cur}/${d.id}`);
      let last = null;
      const html = r.chunks.map(ch => { const head = ch.p && ch.p !== last ? `<div class="kn-page">${d.unit === "Folie" ? "Folie" : "Seite"} ${ch.p}</div>` : ""; last = ch.p; return head + `<div class="kn-chunk">${esc(ch.t)}</div>`; }).join("");
      openModal(d.name, `<p class="small-text muted">So hat LocalAI die Datei gelesen (${fmtNum(r.chunks.length)} Abschnitte). Bei Scans: Fehler der Texterkennung sind möglich.</p><div class="kn-text">${html}</div>`);
    } catch (e) { toast(e.message, "error"); }
  }
  async function search(q) {
    q = (q || "").trim(); if (!q || !K.cur) return;
    K.hits = { q, loading: true }; renderHits();
    try { const r = await api("/api/knowledge/search", { body: { collections: [K.cur], q, k: 6 } }); K.hits = { q, list: r.hits, seconds: r.seconds }; }
    catch (e) { K.hits = { q, error: e.message }; }
    renderHits();
  }
  function hl(text, q) {
    const words = [...new Set(q.toLowerCase().match(/[\p{L}\p{N}]{4,}/gu) || [])].map(w => w.slice(0, Math.max(4, w.length - 2)));
    let h = esc(text);
    for (const w of words) h = h.replace(new RegExp(`(${w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}[\\p{L}]*)`, "giu"), "<mark>$1</mark>");
    return h;
  }
  function renderHits() {
    const el = $("#knHits"); if (!el) return;
    const h = K.hits;
    if (!h) { el.innerHTML = ""; return; }
    if (h.loading) { el.innerHTML = `<div class="small-text muted"><span class="spinner"></span> sucht …</div>`; return; }
    if (h.error) { el.innerHTML = `<div class="err-text small-text">${esc(h.error)}</div>`; return; }
    if (!h.list.length) { el.innerHTML = `<div class="small-text muted">Nichts gefunden.</div>`; return; }
    el.innerHTML = `<div class="small-text muted">${h.list.length} Treffer · ${String(h.seconds).replace(".", ",")} s – so viel bekommt das Modell im Chat zu sehen:</div>` + h.list.map((x, k) => `<div class="kn-hit">
        <div class="kn-hit-head"><b>${k + 1}</b> ${ic(FILE_ICONS[(x.name.split(".").pop() || "").toLowerCase()] || "file-text", "sm")} ${esc(x.name)}${x.page ? `<span class="muted">, ${x.unit === "Folie" ? "Folie" : "Seite"} ${x.page}</span>` : ""}</div>
        <div class="kn-hit-text">${hl(x.text.length > 600 ? x.text.slice(0, 600) + " …" : x.text, h.q)}</div></div>`).join("");
  }

  // ------------------------------------------------------------------ Chat: Wissen wählen, Quellen anzeigen
  async function ensureCols() {
    if (!K.cols.length || Date.now() - (K.lastAll || 0) > 15000) { await loadAll(); K.lastAll = Date.now(); }
    return K.cols;
  }
  function renderBar(c) {
    const bar = $("#knBar"), btn = $("#knBtn"); if (!bar || !btn) return;
    const imageMode = !$("#imgOpts").classList.contains("hidden");
    btn.classList.toggle("hidden", imageMode);
    const ids = (c && c.knowledge) || [];
    btn.classList.toggle("on", ids.length > 0);
    if (!ids.length || imageMode) { bar.classList.add("hidden"); bar.innerHTML = ""; return; }
    const name = (id) => (K.cols.find(x => x.id === id) || {}).name;
    if (ids.some(id => !name(id)) && !K.loadingBar) { K.loadingBar = true; ensureCols().then(() => { K.loadingBar = false; if (K.cols.length) renderBar(L.currentChat()); }); }
    bar.innerHTML = `<span class="small-text muted">${ic("library-big", "sm")} Antwortet mit Wissen aus</span>` + ids.map(id => `<span class="kn-chip">${esc(name(id) || "…")}<button type="button" data-off="${id}" title="Nicht mehr verwenden">${ic("x", "sm")}</button></span>`).join("");
    bar.classList.remove("hidden");
    bar.querySelectorAll("[data-off]").forEach(b => b.addEventListener("click", () => toggle(b.dataset.off)));
  }
  function toggle(id) {
    const c = L.currentChat(); if (!c) return;
    const ids = new Set(c.knowledge || []);
    if (ids.has(id)) ids.delete(id); else ids.add(id);
    c.knowledge = [...ids];
    if (!c.knowledge.length) delete c.knowledge;
    L.saveChat(c); renderBar(c);
  }
  async function pickMenu(anchor) {
    await ensureCols();
    const c = L.currentChat() || null;
    const ids = new Set((c && c.knowledge) || []);
    const items = K.cols.map(x => ({ label: `${ids.has(x.id) ? "✓ " : ""}${x.name} (${x.docs})`, icon: "library-big", run: () => { if (!L.currentChat()) return; toggle(x.id); } }));
    if (items.length) items.push("-");
    items.push({ label: K.cols.length ? "Wissen verwalten …" : "Wissen anlegen: eigene Dokumente …", icon: "folder-plus", run: () => { location.hash = "#knowledge"; } });
    openMenu(anchor, items);
  }
  const knBtn = $("#knBtn");
  if (knBtn) knBtn.addEventListener("click", (ev) => pickMenu(ev.currentTarget));

  // Quelle anklicken (Verweis [1] im Text oder Quellenliste unter der Antwort)
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest && ev.target.closest("button.cite, button.source");
    if (!b || !b.closest("#messages")) return;
    ev.preventDefault();
    const d = b.dataset, page = d.page ? +d.page : null;
    const isPdf = /\.pdf$/i.test(d.file || "");
    const href = d.cid && d.did ? `/api/knowledge/file/${d.cid}/${d.did}${isPdf && page ? `#page=${page}` : ""}` : "";
    openModal(`${d.file || "Quelle"}${page ? ` – ${d.unit === "Folie" ? "Folie" : "Seite"} ${page}` : ""}`,
      `${d.snip ? `<p class="small-text muted">Diese Stelle hat das Modell für die Antwort bekommen:</p><div class="kn-snip">${esc(d.snip)}</div>` : ""}
       <div class="row gap wrap" style="margin-top:12px">${href ? `<a class="btn primary" href="${href}" target="_blank" rel="noopener">${ic("external-link", "sm")}Datei öffnen${isPdf && page ? ` (Seite ${page})` : ""}</a>` : ""}
       ${d.cid ? `<button type="button" class="btn" id="srcToKn">${ic("library-big", "sm")}Sammlung anzeigen</button>` : ""}</div>`, true);
    const t = $("#srcToKn"); if (t) t.addEventListener("click", () => { K.cur = d.cid; LS.set("knCur", d.cid); closeModal(); location.hash = "#knowledge"; });
  });

  const nb = $("#knNew"); if (nb) nb.addEventListener("click", createCol);
  const list = $("#knColList");
  if (list) list.addEventListener("click", async (ev) => {
    const b = ev.target.closest(".kn-col"); if (!b) return;
    K.cur = b.dataset.cid; LS.set("knCur", K.cur); K.hits = null;
    renderCols(); await loadDocs(); renderMain(); schedule();
  });

  window.LAI_knowledge = { show, renderBar };
  // Chat-Anfrage: gewählte Sammlungen mitschicken
  const prev = window.LAI_chatExtras;
  window.LAI_chatExtras = (c, e) => Object.assign({}, prev ? prev(c, e) : {}, c && c.knowledge && c.knowledge.length ? { knowledge: c.knowledge } : {});
  if (L.currentTab() === "knowledge") show();
  renderBar(L.currentChat());
})();
