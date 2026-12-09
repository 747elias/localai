// LocalAI – Bilder: Galerie und Bild-/Videowerkzeuge (Hochskalieren, Gesichter, Hintergrund, Texterkennung,
// Neumalen, Erweitern, Varianten, Skizze, Pose, Animieren, Video flüssiger/hochskalieren).
(function () {
  "use strict";
  const L = window.LAI;
  const { $, $$, esc, ic, api, toast, openModal, closeModal, fmtBytes } = L;

  const TOOLS = [
    { id: "upscale", icon: "image-upscale", title: "Hochskalieren", desc: "Bilder ×2 oder ×4 vergrössern – für Fotos und Zeichnungen", needs: "upscale" },
    { id: "faces", icon: "scan-face", title: "Gesichter verbessern", desc: "Unscharfe, verwaschene oder kleine Gesichter wiederherstellen", needs: "faces" },
    { id: "background", icon: "scissors", title: "Hintergrund entfernen", desc: "Motiv freistellen – transparent oder mit neuer Farbe", needs: "background" },
    { id: "ocr", icon: "scan-text", title: "Text erkennen", desc: "Text aus Fotos, Screenshots und Scans auslesen (OCR)", needs: "ocr" },
    { id: "inpaint", icon: "paintbrush", title: "Bereich neu malen", desc: "Stelle markieren und neu beschreiben (Inpainting)", gen: "image" },
    { id: "outpaint", icon: "expand", title: "Bild erweitern", desc: "Über den Bildrand hinaus weitermalen (Outpainting)", gen: "image" },
    { id: "variation", icon: "layers-2", title: "Varianten", desc: "Ähnliche Bilder zu einem vorhandenen Bild erzeugen", gen: "image" },
    { id: "sketch", icon: "pencil", title: "Skizze → Bild", desc: "Grob zeichnen, das Modell macht ein Bild daraus", gen: "image" },
    { id: "pose", icon: "person-standing", title: "Pose → Bild", desc: "Körperhaltung mit einer Strichfigur vorgeben (ControlNet)", gen: "image" },
    { id: "animate", icon: "clapperboard", title: "Bild animieren", desc: "Aus einem Bild ein kurzes Video machen", gen: "video" },
    { id: "interpolate", icon: "film", title: "Video flüssiger", desc: "Zwischenbilder berechnen – doppelte oder dreifache Bildrate", video: true },
    { id: "video_upscale", icon: "video", title: "Video hochskalieren", desc: "Jedes Einzelbild schärfer und grösser machen", video: true, needs: "upscale" },
  ];
  const TOOL = Object.fromEntries(TOOLS.map(t => [t.id, t]));
  const KIND_FILTERS = [["", "Alles"], ["image", "Nur Bilder"], ["video", "Nur Videos"], ["generated", "Erzeugt"], ["upscale", "Hochskaliert"],
    ["faces", "Gesichter"], ["background", "Freigestellt"], ["inpaint", "Neu gemalt"], ["outpaint", "Erweitert"], ["variation", "Varianten"],
    ["sketch", "Aus Skizze"], ["pose", "Aus Pose"], ["animate", "Animiert"], ["interpolate", "Flüssiger"], ["video_upscale", "Video hochskaliert"]];

  const G = { items: [], total: 0, q: "", kind: "", loading: false, seq: 0 };
  const T = { tool: null, input: null, result: null, status: null, job: null, running: false, abort: null, opts: {} };

  // ================================================================== Galerie
  function fmtWhen(t) {
    const d = new Date(t * 1000), now = new Date();
    const same = d.toDateString() === now.toDateString();
    return same ? "heute " + d.toLocaleTimeString("de-CH", { hour: "2-digit", minute: "2-digit" }) : d.toLocaleDateString("de-CH");
  }
  function cardHtml(it, i) {
    const label = it.kind_label && it.kind !== "generated" ? `<span class="gal-badge">${esc(it.kind_label)}</span>` : "";
    return `<button type="button" class="gal-card" data-i="${i}" title="${esc(it.prompt || it.name)}">
      <img src="/api/images/thumb/${esc(it.name)}" alt="" loading="lazy" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'gal-ph',innerHTML:window.ic('${it.video ? "video" : "image-off"}')}))">
      ${it.video ? `<span class="gal-play">${ic("play", "sm")}</span>` : ""}${label}
      <span class="gal-cap">${esc(it.prompt || (it.video ? "Video" : "Bild"))}</span></button>`;
  }
  async function loadGallery(more) {
    const seq = ++G.seq;
    G.loading = true;
    const off = more ? G.items.length : 0;
    try {
      const d = await api(`/api/gallery?q=${encodeURIComponent(G.q)}&kind=${encodeURIComponent(G.kind)}&offset=${off}&limit=60`);
      if (seq !== G.seq) return;
      G.items = more ? G.items.concat(d.items) : d.items;
      G.total = d.total;
      renderGallery();
    } catch (e) { toast(e.message, "error"); }
    finally { if (seq === G.seq) G.loading = false; }
  }
  function renderGallery() {
    const grid = $("#galGrid");
    grid.innerHTML = G.items.map(cardHtml).join("");
    $("#galCount").textContent = G.total ? `${G.total} ${G.total === 1 ? "Datei" : "Dateien"}` : "";
    $("#galMore").classList.toggle("hidden", G.items.length >= G.total);
    const empty = !G.items.length;
    $("#galEmpty").classList.toggle("hidden", !empty);
    if (empty) $("#galEmpty").innerHTML = G.q || G.kind
      ? `${ic("search")}<p>Nichts gefunden.</p>`
      : `${ic("images")}<p><b>Noch keine Bilder.</b><br>Im Chat ein Bildmodell wählen und beschreiben, was du sehen möchtest – oder ein Werkzeug benutzen.</p><a class="btn primary" href="#tools">${ic("wand-sparkles", "sm")}Werkzeuge öffnen</a>`;
  }
  let searchT = 0;
  $("#galSearch").addEventListener("input", () => { clearTimeout(searchT); searchT = setTimeout(() => { G.q = $("#galSearch").value.trim(); loadGallery(); }, 250); });
  $("#galKind").innerHTML = KIND_FILTERS.map(([v, l]) => `<option value="${v}">${l}</option>`).join("");
  $("#galKind").addEventListener("change", () => { G.kind = $("#galKind").value; loadGallery(); });
  $("#galMore").addEventListener("click", () => loadGallery(true));
  $("#galGrid").addEventListener("click", (ev) => {
    const c = ev.target.closest(".gal-card"); if (!c) return;
    openDetail(G.items[+c.dataset.i]);
  });

  function metaRows(it) {
    const rows = [];
    const add = (k, v) => { if (v !== undefined && v !== null && v !== "") rows.push(`<dt>${k}</dt><dd>${v}</dd>`); };
    add("Art", esc(it.kind_label || ""));
    add("Beschreibung", it.prompt ? `<span class="sel">${esc(it.prompt)}</span>` : "");
    add("Ohne", esc(it.negative_prompt || ""));
    add("Stil", esc(it.style ? (L.styleLabel(it.style) || it.style) : ""));
    add("Grösse", it.width ? `${it.width} × ${it.height}` : "");
    add("Seed", it.seed != null ? `<span class="sel">${it.seed}</span>` : "");
    add("Schritte", it.steps || "");
    add("Guidance", it.guidance != null ? String(it.guidance).replace(".", ",") : "");
    add("Modell", esc(it.model || ""));
    add("LoRA", esc((it.loras || []).join(", ")));
    if (it.frames) add("Video", `${it.frames} Bilder${it.fps ? ` · ${String(it.fps).replace(".", ",")} Bilder/s` : ""}`);
    if (it.scale) add("Faktor", `×${it.scale}${it.style === "anime" ? " (Zeichnung)" : ""}`);
    if (it.faces) add("Gesichter", it.faces);
    add("Dauer", it.seconds != null ? `${String(it.seconds).replace(".", ",")} s` : "");
    add("Datum", new Date(it.created * 1000).toLocaleString("de-CH"));
    add("Datei", `${esc(it.name)} · ${fmtBytes(it.size)}`);
    if (it.source) add("Ausgangsbild", `<a href="#" class="gal-src" data-name="${esc(it.source)}">${esc(it.source)}</a>`);
    if (it.chat_id) add("Chat", `<a href="#chat" class="gal-chat" data-id="${esc(it.chat_id)}">${esc(it.chat_title || "öffnen")}</a>`);
    return `<dl class="kv">${rows.join("")}</dl>`;
  }
  function mediaHtml(it, cls) {
    const ext = it.name.split(".").pop();
    if (it.video && ext !== "webp") return `<video class="${cls}" src="${esc(it.url)}" controls loop autoplay muted playsinline></video>`;
    return `<img class="${cls}" src="${esc(it.url)}" alt="${esc(it.prompt || "")}">`;
  }
  function openDetail(it) {
    if (!it) return;
    const img = !it.video;
    const act = (id, icon, label, title) => `<button type="button" class="btn sm" data-act="${id}" title="${esc(title || label)}">${ic(icon, "sm")}${label}</button>`;
    openModal(it.video ? "Video" : "Bild", `<div class="gal-detail">
      <div class="gal-media">${mediaHtml(it, "gal-full")}</div>
      <div class="gal-info">${metaRows(it)}
        <div class="gal-actions">
          <a class="btn sm primary" href="${esc(it.url)}?download=1" download>${ic("download", "sm")}Herunterladen</a>
          ${it.prompt ? act("reuse", "refresh-cw", "Einstellungen übernehmen", "Beschreibung, Seed und Stil in den Chat übernehmen") : ""}
          ${img ? act("attach", "paperclip", "Im Chat anhängen", "Als Vorlage für Bild → Bild im Chat anhängen") : ""}
        </div>
        <div class="gal-actions">
          ${img ? act("t:upscale", "image-upscale", "Hochskalieren") + act("t:faces", "scan-face", "Gesichter") + act("t:background", "scissors", "Freistellen")
            + act("t:ocr", "scan-text", "Text erkennen") + act("t:inpaint", "paintbrush", "Neu malen") + act("t:outpaint", "expand", "Erweitern")
            + act("t:variation", "layers-2", "Varianten") + act("t:animate", "clapperboard", "Animieren")
            : act("t:interpolate", "film", "Flüssiger") + act("t:video_upscale", "video", "Hochskalieren")}
        </div>
        <div class="gal-actions"><button type="button" class="btn sm danger ghost" data-act="del">${ic("trash-2", "sm")}Löschen</button></div>
      </div></div>`);
    const box = $("#modalBody");
    box.querySelector(".gal-detail").addEventListener("click", async (ev) => {
      const src = ev.target.closest(".gal-src");
      if (src) { ev.preventDefault(); const d = await api(`/api/gallery?q=${encodeURIComponent(src.dataset.name)}&limit=1`).catch(() => null); if (d && d.items[0]) openDetail(d.items[0]); else toast("Ausgangsbild nicht mehr vorhanden.", "error"); return; }
      const ch = ev.target.closest(".gal-chat");
      if (ch) { closeModal(); L.openChatById(ch.dataset.id); return; }
      const b = ev.target.closest("[data-act]"); if (!b) return;
      const a = b.dataset.act;
      if (a === "del") {
        if (!confirm(`Diese Datei endgültig löschen?${it.chat_id ? "\n\nIm Chat erscheint sie danach als „nicht mehr vorhanden“." : ""}`)) return;
        await api("/api/images/delete", { body: { names: [it.name] } }).catch(e => toast(e.message, "error"));
        closeModal(); toast("Gelöscht.", "ok"); loadGallery();
      } else if (a === "reuse") { closeModal(); L.reuseImageSettings(it); }
      else if (a === "attach") { closeModal(); L.attachImageUrl(it.url, it.name); }
      else if (a.startsWith("t:")) { closeModal(); openTool(a.slice(2), { name: it.name, url: it.url, video: it.video, w: it.width, h: it.height, prompt: it.prompt }); }
    });
  }

  // Galerie-Auswahl (für Werkzeuge)
  async function pickFromGallery(video) {
    const d = await api(`/api/gallery?kind=${video ? "video" : "image"}&limit=120`).catch(e => { toast(e.message, "error"); return null; });
    if (!d) return null;
    if (!d.items.length) { toast(video ? "In der Galerie sind noch keine Videos." : "In der Galerie sind noch keine Bilder.", "error"); return null; }
    return new Promise((resolve) => {
      openModal(video ? "Video aus der Galerie" : "Bild aus der Galerie", `<div class="gallery pick">${d.items.map(cardHtml).join("")}</div>`);
      const grid = $("#modalBody .gallery");
      grid.addEventListener("click", (ev) => {
        const c = ev.target.closest(".gal-card"); if (!c) return;
        const it = d.items[+c.dataset.i]; closeModal();
        resolve({ name: it.name, url: it.url, video: it.video, w: it.width, h: it.height, prompt: it.prompt });
      });
    });
  }

  // ================================================================== Werkzeuge: Übersicht
  async function refreshStatus() {
    try { T.status = await api("/api/tools"); } catch (e) { T.status = null; }
    return T.status;
  }
  function renderToolGrid() {
    $("#toolGrid").innerHTML = TOOLS.map(t => `<button type="button" class="tool-card" data-tool="${t.id}">
      <b>${ic(t.icon)}${esc(t.title)}</b><span>${esc(t.desc)}</span></button>`).join("");
  }
  $("#toolGrid").addEventListener("click", (ev) => { const c = ev.target.closest("[data-tool]"); if (c) openTool(c.dataset.tool); });
  // „Werkzeuge“ oben anklicken, während ein Werkzeug offen ist: zurück zur Übersicht (der Hash ändert sich dabei nicht)
  $("#tab-tools .page-head").addEventListener("click", (ev) => {
    if (ev.target.closest('a[href="#tools"]') && location.hash === "#tools" && T.tool) { ev.preventDefault(); closeTool(); }
  });

  function openTool(id, input) {
    if (!TOOL[id]) return;
    if (T.running && T.tool !== id && !confirm("Ein Werkzeug arbeitet noch. Trotzdem wechseln? (Die Arbeit läuft im Hintergrund weiter.)")) return;
    T.tool = id; T.input = input || null; T.result = null; T.opts = Object.assign({}, (L.LS.get("toolOpts", {}))[id] || {});
    if (location.hash !== "#tools") { location.hash = "#tools"; } else show("tools");
    renderTool();
  }
  function closeTool() { T.tool = null; T.input = null; T.result = null; $("#toolWork").classList.add("hidden"); $("#toolHome").classList.remove("hidden"); }
  function saveOpts() { const all = L.LS.get("toolOpts", {}); all[T.tool] = T.opts; L.LS.set("toolOpts", all); }

  // ================================================================== Werkzeug-Arbeitsbereich
  function renderTool() {
    const t = TOOL[T.tool];
    $("#toolHome").classList.add("hidden");
    const w = $("#toolWork");
    w.classList.remove("hidden");
    w.innerHTML = `<div class="tool-head"><button type="button" class="btn ghost sm" id="toolBack">${ic("chevron-left", "sm")}Alle Werkzeuge</button>
      <h2>${ic(t.icon)}${esc(t.title)}</h2></div>
      <div class="tool-layout"><div class="tool-main" id="toolMain"></div><aside class="tool-side panel" id="toolSide"></aside></div>`;
    $("#toolBack").addEventListener("click", closeTool);
    renderMain(); renderSide();
    refreshStatus().then(() => { if (T.tool === t.id) renderSide(); });
  }

  // ---- Eingabe (Bild/Video) wählen
  function inputPicker(video) {
    return `<div class="dropzone" id="toolDrop">${ic(video ? "video" : "image-plus")}
      <p><b>${video ? "Video" : "Bild"} hierher ziehen</b> oder klicken zum Auswählen</p>
      <p class="small-text">${video ? "MP4, WebM, MOV oder animiertes WebP" : "PNG, JPG, WebP …"}</p>
      <input type="file" id="toolFile" accept="${video ? "video/*,image/webp" : "image/*"}" hidden></div>
      <div class="row gap center"><button type="button" class="btn" id="toolFromGal">${ic("images", "sm")}Aus der Galerie wählen</button></div>`;
  }
  function wireInput(video) {
    const dz = $("#toolDrop"); if (!dz) return;
    const file = $("#toolFile");
    dz.addEventListener("click", () => file.click());
    file.addEventListener("change", () => { if (file.files[0]) readFile(file.files[0], video); });
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => { e.preventDefault(); dz.classList.remove("dragover"); const f = e.dataTransfer.files[0]; if (f) readFile(f, video); });
    $("#toolFromGal").addEventListener("click", async () => { const it = await pickFromGallery(video); if (it) setInput(it); });
  }
  function readFile(f, video) {
    const isVid = f.type.startsWith("video/") || (video && f.type === "image/webp");
    if (video && !isVid) { toast("Bitte eine Videodatei wählen.", "error"); return; }
    if (!video && !f.type.startsWith("image/")) { toast("Bitte eine Bilddatei wählen.", "error"); return; }
    if (f.size > (video ? 400 : 60) * 1024 * 1024) { toast(`Die Datei ist zu gross (höchstens ${video ? 400 : 60} MB).`, "error"); return; }
    const r = new FileReader();
    r.onload = () => {
      const data = r.result;
      if (video) { setInput({ data, url: URL.createObjectURL(f), video: true, fileName: f.name }); return; }
      const im = new Image();
      im.onload = () => setInput({ data, url: data, w: im.naturalWidth, h: im.naturalHeight, fileName: f.name });
      im.onerror = () => toast("Das Bild kann nicht gelesen werden.", "error");
      im.src = data;
    };
    r.readAsDataURL(f);
  }
  function setInput(it) {
    T.input = it; T.result = null;
    if (!it.video && (!it.w || !it.h)) {
      const im = new Image();
      im.onload = () => { it.w = im.naturalWidth; it.h = im.naturalHeight; renderMain(); renderSide(); };
      im.src = it.url;
    }
    renderMain(); renderSide();
  }
  async function inputDataUrl() {
    if (T.input.data) return T.input.data;
    const blob = await (await fetch(T.input.url)).blob();
    return await new Promise((res) => { const r = new FileReader(); r.onload = () => res(r.result); r.readAsDataURL(blob); });
  }

  // ---- Hauptbereich je Werkzeug
  function renderMain() {
    const t = TOOL[T.tool], m = $("#toolMain");
    if (T.result) { m.innerHTML = resultHtml(); wireResult(); return; }
    if (T.tool === "sketch") { m.innerHTML = sketchHtml(); wireSketch(); return; }
    if (T.tool === "pose") { m.innerHTML = poseHtml(); wirePose(); return; }
    if (!T.input) { m.innerHTML = inputPicker(!!t.video); wireInput(!!t.video); return; }
    const change = `<button type="button" class="btn sm ghost" id="toolChange">${ic("refresh-cw", "sm")}Anderes ${t.video ? "Video" : "Bild"}</button>`;
    if (T.tool === "inpaint") { m.innerHTML = `${paintHtml()}<div class="row gap">${change}</div>`; wirePaint(); }
    else if (T.tool === "outpaint") { m.innerHTML = `<div class="out-prev" id="outPrev"></div><div class="row gap">${change}</div>`; drawOutPreview(); }
    else if (t.video) { m.innerHTML = `<video class="tool-media" src="${esc(T.input.url)}" controls loop muted playsinline></video><div class="row gap">${change}</div>`; }
    else m.innerHTML = `<img class="tool-media" src="${esc(T.input.url)}" alt=""><div class="small-text muted">${T.input.w ? `${T.input.w} × ${T.input.h} Pixel` : ""}</div><div class="row gap">${change}</div>`;
    $("#toolChange").addEventListener("click", () => { T.input = null; renderMain(); renderSide(); });
  }

  // ---- Seitenleiste: Optionen, Modelle, Start
  const seg = (name, opts, cur) => `<div class="segmented small" data-opt="${name}">${opts.map(([v, l]) => `<button type="button" data-v="${v}" class="${String(cur) === String(v) ? "active" : ""}">${l}</button>`).join("")}</div>`;
  function optVal(k, d) { return T.opts[k] !== undefined ? T.opts[k] : d; }
  function engineNote(kind) {
    const st = T.status; if (!st) return "";
    const e = kind === "video" ? st.video_engine : st.image_engine;
    if (!e) return `<div class="note warn-note">${ic("triangle-alert", "sm")} ${kind === "video" ? "Kein <b>Videomodell</b> geladen. Für Bild → Video z. B. „Wan 2.1 Bild → Video“ oder „Wan 2.2 TI2V“ laden." : "Kein <b>Bildmodell</b> geladen. Bitte unter <a href=\"#models\">Modelle</a> eines laden (z. B. SD-Turbo)."}</div>`;
    return `<div class="note">${ic(kind === "video" ? "clapperboard" : "image", "sm")} ${esc(e.name)}${e.state === "loading" ? " (lädt …)" : ""}</div>`;
  }
  function installNote(need) {
    const st = T.status; if (!st || !need) return "";
    const s = st.tools[need] || st.controlnets[need];
    if (!s || s.ready) return "";
    const dl = (st.downloads || []).find(d => (d.label || "").includes(s.label));
    const size = s.missing_bytes != null ? s.missing_bytes : s.size;
    if (dl) {
      const pct = dl.total ? Math.round(100 * dl.done / dl.total) : 0;
      return `<div class="note">${ic("cloud-download", "sm")} <b>${esc(s.label)}</b>: ${dl.state === "error" ? esc(dl.error || "Fehler") : dl.state === "paused" ? "pausiert" : `wird geladen … ${pct} %`}
        <div class="bar"><span style="width:${pct}%"></span></div></div>`;
    }
    return `<div class="note install-note"><div>${ic("package", "sm")} Für <b>${esc(s.label)}</b> wird einmalig ein Modell geladen (${fmtBytes(size)}).</div>
      ${s.licenses ? `<span class="small-text muted">Lizenz: ${esc(s.licenses.join(", "))}</span>` : ""}
      <button type="button" class="btn sm primary" data-install="${need}">${ic("cloud-download", "sm")}Jetzt herunterladen</button></div>`;
  }
  function needKeys() {
    const t = T.tool, o = T.opts;
    if (t === "upscale") { const k = [optVal("style", "photo") === "anime" ? "upscale_anime" : "upscale"]; if (optVal("faces", false)) k.push(optVal("face_model", "gfpgan") === "codeformer" ? "faces_codeformer" : "faces"); return k; }
    if (t === "faces") return [optVal("model", "gfpgan") === "codeformer" ? "faces_codeformer" : "faces"];
    if (t === "background") return ["background"];
    if (t === "ocr") return ["ocr"];
    if (t === "video_upscale") return [optVal("style", "photo") === "anime" ? "upscale_anime" : "upscale"];
    if (t === "pose") return ["openpose"];
    if (t === "sketch" && o.cn) return ["scribble"];
    return [];
  }
  function promptField(ph, optional) {
    return `<label class="field">${optional ? "Beschreibung (optional)" : "Beschreibung"}
      <textarea id="toolPrompt" rows="3" placeholder="${esc(ph)}">${esc(optVal("prompt", T.input && T.input.prompt && T.tool !== "inpaint" ? T.input.prompt : ""))}</textarea></label>
      <div class="row gap wrap"><button type="button" class="btn sm ghost" id="toolEnhance" title="Kurze Idee in eine ausführliche englische Bildbeschreibung verwandeln (braucht ein geladenes Chatmodell)">${ic("sparkles", "sm")}Beschreibung verbessern</button>
      <label class="inline">Stil <select id="toolStyle"><option value="">Kein Stil</option>${L.styleOptions(optVal("style2", ""))}</select></label></div>`;
  }
  function sideHtml() {
    const t = T.tool, o = [];
    if (t === "upscale") {
      o.push(`<label class="field">Faktor ${seg("scale", [[2, "×2"], [4, "×4"]], optVal("scale", 4))}</label>`);
      o.push(`<label class="field">Bildart ${seg("style", [["photo", "Foto"], ["anime", "Zeichnung / Anime"]], optVal("style", "photo"))}</label>`);
      o.push(`<label class="check"><input type="checkbox" id="optFaces" ${optVal("faces", false) ? "checked" : ""}> Gesichter mitverbessern</label>`);
      if (T.input && T.input.w) { const f = +optVal("scale", 4); o.push(`<div class="small-text muted">Ergebnis: ${T.input.w * f} × ${T.input.h * f} Pixel</div>`); }
    } else if (t === "faces") {
      o.push(`<label class="field">Verfahren ${seg("model", [["gfpgan", "GFPGAN"], ["codeformer", "CodeFormer"]], optVal("model", "gfpgan"))}</label>`);
      o.push(`<label class="field">Stärke <b id="vBlend">${Math.round(optVal("blend", 0.8) * 100)} %</b><input type="range" id="optBlend" min="0.2" max="1" step="0.05" value="${optVal("blend", 0.8)}"></label>`);
      if (optVal("model", "gfpgan") === "codeformer") o.push(`<label class="field" title="Wenig = schöner, aber weniger ähnlich · viel = näher am Original">Treue zum Original <b id="vFid">${Math.round(optVal("fidelity", 0.5) * 100)} %</b><input type="range" id="optFid" min="0" max="1" step="0.05" value="${optVal("fidelity", 0.5)}"></label>`);
    } else if (t === "background") {
      const bg = optVal("bg", "transparent");
      o.push(`<label class="field">Neuer Hintergrund ${seg("bgmode", [["transparent", "Transparent"], ["#ffffff", "Weiss"], ["color", "Farbe"]], bg === "transparent" || bg === "#ffffff" ? bg : "color")}</label>`);
      if (bg !== "transparent" && bg !== "#ffffff") o.push(`<label class="field">Farbe <input type="color" id="optBg" value="${esc(bg)}"></label>`);
    } else if (t === "inpaint") {
      o.push(`<div class="small-text">Mit dem Pinsel die Stelle übermalen, die neu entstehen soll. Dann beschreiben, was dort hin soll.</div>`);
      o.push(promptField("z. B. a red hot air balloon"));
      o.push(`<label class="field">Veränderung <b id="vStr">${Math.round(optVal("strength", 1) * 100)} %</b><input type="range" id="optStr" min="0.3" max="1" step="0.05" value="${optVal("strength", 1)}"></label>`);
    } else if (t === "outpaint") {
      const dirs = optVal("dirs", ["left", "right"]);
      o.push(`<label class="field">Richtung<div class="chk-row">${[["left", "Links"], ["right", "Rechts"], ["top", "Oben"], ["bottom", "Unten"]].map(([v, l]) => `<label class="check"><input type="checkbox" data-dir="${v}" ${dirs.includes(v) ? "checked" : ""}> ${l}</label>`).join("")}</div></label>`);
      o.push(`<label class="field">Wie viel ${seg("amount", [[0.25, "25 %"], [0.5, "50 %"], [1, "100 %"]], optVal("amount", 0.5))}</label>`);
      o.push(promptField("z. B. wide landscape, mountains, sunset sky", true));
    } else if (t === "variation") {
      o.push(promptField("leer = gleiche Beschreibung wie das Bild", true));
      o.push(`<label class="field">Veränderung <b id="vStr">${Math.round(optVal("strength", 0.55) * 100)} %</b><input type="range" id="optStr" min="0.1" max="0.95" step="0.05" value="${optVal("strength", 0.55)}"></label>`);
      o.push(`<label class="field">Anzahl ${seg("count", [[1, "1"], [2, "2"], [3, "3"], [4, "4"]], optVal("count", 4))}</label>`);
    } else if (t === "sketch") {
      o.push(promptField("z. B. a cozy wooden house in a forest"));
      o.push(`<label class="check" title="Genauer an der Skizze bleiben – braucht ein Stable-Diffusion-1.5-Modell (GGUF) und lädt einmalig ein ControlNet (690 MB)"><input type="checkbox" id="optCn" ${optVal("cn", false) ? "checked" : ""}> Genau an die Linien halten (ControlNet)</label>`);
      o.push(`<label class="field">${optVal("cn", false) ? "Einfluss der Skizze" : "Veränderung der Skizze"} <b id="vStr">${Math.round(optVal("strength", 0.8) * 100)} %</b><input type="range" id="optStr" min="0.3" max="1" step="0.05" value="${optVal("strength", 0.8)}"></label>`);
    } else if (t === "pose") {
      o.push(`<div class="small-text">Punkte der Figur ziehen, um die Haltung zu ändern. Braucht ein Stable-Diffusion-1.5-Modell im GGUF-Format.</div>`);
      o.push(promptField("z. B. a dancer in a red dress on a stage"));
      o.push(`<label class="field">Einfluss der Pose <b id="vStr">${Math.round(optVal("strength", 1) * 100)} %</b><input type="range" id="optStr" min="0.3" max="1.5" step="0.05" value="${optVal("strength", 1)}"></label>`);
    } else if (t === "animate") {
      o.push(promptField("Was soll sich bewegen? z. B. the woman turns her head and smiles, hair blowing in the wind"));
      o.push(`<label class="field">Länge ${seg("frames", [[17, "kurz"], [33, "mittel"], [49, "lang"]], optVal("frames", 33))}</label>`);
    } else if (t === "interpolate") {
      o.push(`<label class="field">Bildrate ${seg("factor", [[2, "×2"], [3, "×3"], [4, "×4"]], optVal("factor", 2))}</label>`);
      o.push(`<div class="small-text muted">Berechnet Zwischenbilder – Bewegungen wirken flüssiger, die Dauer bleibt gleich.</div>`);
    } else if (t === "video_upscale") {
      o.push(`<label class="field">Faktor ${seg("scale", [[2, "×2"], [4, "×4"]], optVal("scale", 2))}</label>`);
      o.push(`<label class="field">Bildart ${seg("style", [["photo", "Foto / Film"], ["anime", "Zeichentrick"]], optVal("style", "photo"))}</label>`);
      o.push(`<div class="small-text muted">Dauert pro Einzelbild einige Sekunden.</div>`);
    }
    const t0 = TOOL[t];
    const notes = (t0.gen ? engineNote(t0.gen) : "") + needKeys().map(installNote).join("");
    const can = canRun();
    const runLbl = { upscale: "Hochskalieren", faces: "Gesichter verbessern", background: "Hintergrund entfernen", ocr: "Text erkennen", inpaint: "Neu malen",
      outpaint: "Erweitern", variation: "Varianten erzeugen", sketch: "Bild erzeugen", pose: "Bild erzeugen", animate: "Animieren", interpolate: "Flüssiger machen", video_upscale: "Hochskalieren" }[t];
    const prog = T.running ? `<div class="tool-progress"><div class="row gap"><span class="spinner"></span><span id="toolStage">${esc(T.stage || "Startet …")}</span></div>
      <div class="bar"><span id="toolBar" style="width:${Math.round((T.progress || 0) * 100)}%"></span></div>
      <button type="button" class="btn sm" id="toolCancel">${ic("square", "sm")}Abbrechen</button></div>` : "";
    return `${o.join("")}${notes}${prog}
      <button type="button" class="btn primary block" id="toolRun" ${can.ok && !T.running ? "" : "disabled"} title="${esc(can.why || "")}">${ic(TOOL[t].icon, "sm")}${runLbl}</button>
      ${!can.ok && can.why ? `<div class="small-text muted">${esc(can.why)}</div>` : ""}`;
  }
  function canRun() {
    const t = T.tool, t0 = TOOL[t], st = T.status;
    if (t !== "sketch" && t !== "pose" && !T.input) return { ok: false, why: t0.video ? "Zuerst ein Video wählen." : "Zuerst ein Bild wählen." };
    if (st) {
      for (const k of needKeys()) { const s = st.tools[k] || st.controlnets[k]; if (s && !s.ready) return { ok: false, why: "Zuerst das Modell herunterladen." }; }
      if (t0.gen === "image" && !st.image_engine) return { ok: false, why: "Zuerst ein Bildmodell laden." };
      if (t0.gen === "video" && !st.video_engine) return { ok: false, why: "Zuerst ein Videomodell laden." };
      if (t0.video && !st.ffmpeg) return { ok: false, why: "ffmpeg fehlt – LocalAI neu starten." };
    }
    if (t === "outpaint" && !optVal("dirs", ["left", "right"]).length) return { ok: false, why: "Mindestens eine Richtung wählen." };
    return { ok: true };
  }
  function renderSide() {
    const s = $("#toolSide"); if (!s || !T.tool) return;
    s.innerHTML = sideHtml();
    s.querySelectorAll(".segmented[data-opt] button").forEach(b => b.addEventListener("click", () => {
      const k = b.parentElement.dataset.opt; let v = b.dataset.v; v = isNaN(+v) || v === "" ? v : +v;
      if (k === "bgmode") T.opts.bg = v === "color" ? (T.opts.bgColor || "#3a6df0") : v; else T.opts[k] = v;
      saveOpts(); renderSide(); if (T.tool === "outpaint") drawOutPreview();
    }));
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("#optFaces", "change", (e) => { T.opts.faces = e.target.checked; saveOpts(); renderSide(); });
    on("#optCn", "change", (e) => { T.opts.cn = e.target.checked; saveOpts(); renderSide(); });
    on("#optBlend", "input", (e) => { T.opts.blend = +e.target.value; $("#vBlend").textContent = Math.round(T.opts.blend * 100) + " %"; saveOpts(); });
    on("#optFid", "input", (e) => { T.opts.fidelity = +e.target.value; $("#vFid").textContent = Math.round(T.opts.fidelity * 100) + " %"; saveOpts(); });
    on("#optStr", "input", (e) => { T.opts.strength = +e.target.value; $("#vStr").textContent = Math.round(T.opts.strength * 100) + " %"; saveOpts(); });
    on("#optBg", "input", (e) => { T.opts.bg = T.opts.bgColor = e.target.value; saveOpts(); });
    on("#toolPrompt", "input", (e) => { T.opts.prompt = e.target.value; saveOpts(); });
    on("#toolStyle", "change", (e) => { T.opts.style2 = e.target.value; saveOpts(); });
    on("#toolEnhance", "click", enhancePrompt);
    s.querySelectorAll("[data-dir]").forEach(c => c.addEventListener("change", () => {
      T.opts.dirs = [...s.querySelectorAll("[data-dir]")].filter(x => x.checked).map(x => x.dataset.dir); saveOpts(); renderSide(); drawOutPreview();
    }));
    s.querySelectorAll("[data-install]").forEach(b => b.addEventListener("click", async () => {
      b.disabled = true;
      try { await api("/api/tools/install", { body: { tool: b.dataset.install } }); toast("Download gestartet – Fortschritt auch unter Modelle → Downloads.", "ok"); }
      catch (e) { toast(e.message, "error"); b.disabled = false; }
      await refreshStatus(); renderSide(); watchInstall();
    }));
    on("#toolRun", "click", run);
    on("#toolCancel", "click", cancelRun);
  }
  let installTimer = 0;
  function watchInstall() {
    clearInterval(installTimer);
    installTimer = setInterval(async () => {
      if (!T.tool || L.currentTab() !== "tools") { clearInterval(installTimer); return; }
      const st = await refreshStatus();
      if (!st) return;
      if (!T.running) renderSide();
      if (!(st.downloads || []).some(d => d.state === "queued" || d.state === "running")) clearInterval(installTimer);
    }, 1500);
  }
  async function enhancePrompt() {
    const ta = $("#toolPrompt"), b = $("#toolEnhance");
    if (!ta.value.trim()) { toast("Bitte zuerst kurz beschreiben, was du möchtest.", "error"); return; }
    b.disabled = true; b.innerHTML = `<span class="spinner"></span> verbessere …`;
    try { const d = await api("/api/images/enhance", { body: { prompt: ta.value } }); ta.value = d.prompt; T.opts.prompt = d.prompt; saveOpts(); }
    catch (e) { toast(e.message, "error"); }
    finally { b.disabled = false; b.innerHTML = `${ic("sparkles", "sm")}Beschreibung verbessern`; }
  }

  // ---- Ausführen
  function setProgress(p, stage) {
    T.progress = p; T.stage = stage;
    const bar = $("#toolBar"), st = $("#toolStage");
    if (bar) bar.style.width = Math.round(p * 100) + "%";
    if (st) st.textContent = stage;
  }
  async function run() {
    const t = T.tool;
    T.running = true; T.progress = 0; T.stage = "Startet …"; renderSide();
    try {
      if (TOOL[t].gen) await runGenerate();
      else await runJob();
    } catch (e) { if (e.name !== "AbortError") toast(e.message, "error"); }
    finally { T.running = false; T.job = null; T.abort = null; if (T.tool === t) { renderSide(); } }
  }
  async function runJob() {
    const t = T.tool, o = T.opts;
    const body = { tool: t, opts: {} };
    if (T.input.name) body.name = T.input.name;
    else if (TOOL[t].video) body.video = T.input.data;
    else body.image = T.input.data;
    if (t === "upscale") body.opts = { scale: optVal("scale", 4), style: optVal("style", "photo"), faces: !!o.faces, face_model: optVal("face_model", "gfpgan") };
    if (t === "faces") body.opts = { model: optVal("model", "gfpgan"), blend: optVal("blend", 0.8), fidelity: optVal("fidelity", 0.5) };
    if (t === "background") body.opts = { bg: optVal("bg", "transparent") };
    if (t === "interpolate") body.opts = { factor: optVal("factor", 2) };
    if (t === "video_upscale") body.opts = { scale: optVal("scale", 2), style: optVal("style", "photo") };
    const j = await api("/api/tools/run", { body });
    T.job = j.id;
    const tool = t;
    while (true) {
      await new Promise(r => setTimeout(r, 600));
      const s = await api(`/api/tools/jobs/${j.id}`);
      if (s.state === "queued") setProgress(0, s.queue_pos > 1 ? `Wartet (Platz ${s.queue_pos}) …` : "Wartet …");
      else setProgress(s.progress, s.stage);
      if (s.state === "done") {
        if (T.tool !== tool) { toast(`${TOOL[tool].title}: fertig – siehe Galerie.`, "ok"); return; }
        T.result = { ...s.result, before: T.input.url, seconds: s.seconds, video: !!TOOL[tool].video };
        renderMain(); toast(`Fertig in ${String(s.seconds).replace(".", ",")} s.`, "ok"); return;
      }
      if (s.state === "error") throw new Error(s.error || "Fehler");
      if (s.state === "cancelled") { toast("Abgebrochen.", "ok"); return; }
    }
  }
  async function cancelRun() {
    if (T.job && !TOOL[T.tool].gen) await api(`/api/tools/jobs/${T.job}/cancel`, { body: {} }).catch(() => {});
    if (T.job && TOOL[T.tool].gen) await api("/api/chat/stop", { body: { job_id: T.job } }).catch(() => {});
    setProgress(T.progress || 0, "Wird abgebrochen …");
  }
  async function genPayload() {
    const t = T.tool, prompt = optVal("prompt", "").trim(), style = optVal("style2", "");
    const p = { kind: t === "variation" ? "variation" : t, prompt, image_opts: { style } };
    if (T.input && T.input.name) p.source = T.input.name;
    if (t === "inpaint") {
      if (!prompt) throw new Error("Bitte beschreiben, was an der markierten Stelle entstehen soll.");
      const mask = paintMask(); if (!mask) throw new Error("Bitte zuerst die Stelle mit dem Pinsel übermalen.");
      const { w, h } = fitSize(T.input.w, T.input.h, 1024);
      Object.assign(p, { image: await inputDataUrl(), mask });
      Object.assign(p.image_opts, { width: w, height: h, strength: optVal("strength", 1) });
    } else if (t === "outpaint") {
      const o = await buildOutpaint();
      Object.assign(p, { image: o.image, mask: o.mask, prompt: prompt || T.input.prompt || "" });
      Object.assign(p.image_opts, { width: o.w, height: o.h, strength: 1 });
      if (!p.prompt) throw new Error("Bitte kurz beschreiben, was auf dem Bild zu sehen ist (für die neuen Ränder).");
    } else if (t === "variation") {
      const { w, h } = fitSize(T.input.w, T.input.h, 1024);
      Object.assign(p, { image: await inputDataUrl(), prompt: prompt || T.input.prompt || "" });
      Object.assign(p.image_opts, { width: w, height: h, strength: optVal("strength", 0.55), count: optVal("count", 4) });
      if (!p.prompt) throw new Error("Bitte beschreiben, was auf dem Bild zu sehen ist.");
    } else if (t === "sketch") {
      if (!prompt) throw new Error("Bitte beschreiben, was aus der Skizze werden soll.");
      const cn = !!T.opts.cn;
      Object.assign(p.image_opts, { width: 512, height: 512 });
      if (cn) { p.control = sketchData(true); p.control_type = "scribble"; p.image_opts.control_strength = optVal("strength", 0.8); }
      else { p.image = sketchData(false); p.image_opts.strength = optVal("strength", 0.8); }
    } else if (t === "pose") {
      if (!prompt) throw new Error("Bitte beschreiben, wer oder was in dieser Pose zu sehen sein soll.");
      p.control = poseData(); p.control_type = "openpose";
      Object.assign(p.image_opts, { width: POSE.w, height: POSE.h, control_strength: optVal("strength", 1) });
    } else if (t === "animate") {
      p.image = await inputDataUrl(); p.prompt = prompt || T.input.prompt || "gentle natural motion";
      p.image_opts.frames = optVal("frames", 33);
    }
    return p;
  }
  async function runGenerate() {
    const tool = T.tool, before = T.input ? T.input.url : (tool === "sketch" ? sketchData(false) : tool === "pose" ? poseData() : null);
    const p = await genPayload();
    p.job_id = "t" + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
    T.job = p.job_id;
    const ctrl = new AbortController(); T.abort = ctrl;
    const r = await fetch("/api/images/generate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(p), signal: ctrl.signal });
    if (!r.ok) { let m = "Fehler " + r.status; try { const d = await r.json(); m = d.detail || m; } catch { /* */ } throw new Error(m); }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "", outs = [], err = null, stopped = false;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let k;
      while ((k = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, k); buf = buf.slice(k + 2);
        const line = chunk.split("\n").find(l => l.startsWith("data:")); if (!line) continue;
        let ev; try { ev = JSON.parse(line.slice(5)); } catch { continue; }
        if (ev.type === "progress") setProgress(ev.total ? ev.step / ev.total : 0, ev.stage || (ev.total ? `Schritt ${ev.step} von ${ev.total}` : "Arbeitet …"));
        else if (ev.type === "image" || ev.type === "video") { outs.push({ url: ev.url, name: ev.url.split("/").pop(), video: ev.type === "video", width: ev.width, height: ev.height, seed: ev.seed }); setProgress(1, `${outs.length} fertig`); }
        else if (ev.type === "error") err = ev.message;
        else if (ev.type === "done") stopped = !!ev.stopped;
      }
    }
    if (err) throw new Error(err);
    if (!outs.length) { if (stopped) toast("Abgebrochen.", "ok"); return; }
    if (T.tool !== tool) { toast(`${TOOL[tool].title}: fertig – siehe Galerie.`, "ok"); return; }
    T.result = { ...outs[0], all: outs, before, video: outs[0].video };
    renderMain();
  }

  // ---- Ergebnis
  function resultHtml() {
    const r = T.result, t = T.tool;
    const again = `<button type="button" class="btn sm" id="resAgain">${ic("rotate-ccw", "sm")}Nochmals</button>`;
    const newIn = `<button type="button" class="btn sm ghost" id="resNew">${ic("image-plus", "sm")}Neues ${TOOL[t].video ? "Video" : "Bild"}</button>`;
    if (r.text != null) {
      return `<div class="ocr-text sel" id="ocrText">${esc(r.text)}</div>
        <div class="row gap wrap"><button type="button" class="btn sm primary" id="ocrCopy">${ic("copy", "sm")}Kopieren</button>
        <button type="button" class="btn sm" id="ocrSave">${ic("download", "sm")}Als Textdatei</button>
        <button type="button" class="btn sm" id="ocrChat">${ic("message-square", "sm")}Im Chat verwenden</button>${newIn}</div>
        <div class="small-text muted">${r.lines} Textstellen · ${String(r.seconds).replace(".", ",")} s</div>`;
    }
    const acts = (x) => `<a class="btn sm primary" href="${esc(x.url)}?download=1" download>${ic("download", "sm")}Herunterladen</a>
      ${x.video ? "" : `<button type="button" class="btn sm" data-next="${esc(x.name)}">${ic("wand-sparkles", "sm")}Weiterbearbeiten</button>`}`;
    if (r.all && r.all.length > 1) {
      return `<div class="var-grid">${r.all.map(x => `<figure>${x.video ? `<video src="${esc(x.url)}" controls loop autoplay muted playsinline></video>` : `<img src="${esc(x.url)}" alt="">`}
        <figcaption>${x.seed != null ? `Seed ${x.seed}` : ""}<span class="row gap">${acts(x)}</span></figcaption></figure>`).join("")}</div>
        <div class="row gap wrap">${again}${newIn}<a class="btn sm ghost" href="#images">${ic("images", "sm")}Galerie</a></div>`;
    }
    const media = r.video ? `<video class="tool-media" src="${esc(r.url)}" controls loop autoplay muted playsinline></video>`
      : r.before && !["sketch", "pose", "outpaint"].includes(t) ? compareHtml(r.before, r.url)
      : `<img class="tool-media" src="${esc(r.url)}" alt="">`;
    const info = [r.width ? `${r.width} × ${r.height}` : "", r.faces ? `${r.faces} Gesicht${r.faces > 1 ? "er" : ""}` : "", r.fps ? `${String(r.fps).replace(".", ",")} Bilder/s` : "",
      r.seconds != null ? `${String(r.seconds).replace(".", ",")} s` : ""].filter(Boolean).join(" · ");
    return `${media}<div class="small-text muted">${info}</div>
      <div class="row gap wrap">${acts(r)}${again}${newIn}<a class="btn sm ghost" href="#images">${ic("images", "sm")}Galerie</a></div>`;
  }
  function compareHtml(before, after) {
    return `<div class="compare-view" id="cmpView"><img src="${esc(after)}" alt="nachher" id="cmpAfter">
      <div class="cv-before" id="cmpBefore" style="width:50%"><img src="${esc(before)}" alt="vorher"></div>
      <div class="cv-line" id="cmpLine" style="left:50%"></div><span class="cv-label" style="left:8px">Vorher</span><span class="cv-label" style="right:8px">Nachher</span></div>
      <div class="small-text muted">Schieberegler ziehen: links vorher, rechts nachher.</div>`;
  }
  function wireCompare() {
    const v = $("#cmpView"); if (!v) return;
    const after = $("#cmpAfter"), bef = $("#cmpBefore"), line = $("#cmpLine");
    const fit = () => { const bi = bef.querySelector("img"); bi.style.width = after.clientWidth + "px"; bi.style.height = after.clientHeight + "px"; };
    after.addEventListener("load", fit); window.addEventListener("resize", fit); fit();
    const set = (x) => { const r = v.getBoundingClientRect(); const p = Math.max(0, Math.min(1, (x - r.left) / r.width)); bef.style.width = p * 100 + "%"; line.style.left = p * 100 + "%"; };
    let drag = false;
    v.addEventListener("pointerdown", (e) => { drag = true; v.setPointerCapture(e.pointerId); set(e.clientX); });
    v.addEventListener("pointermove", (e) => { if (drag) set(e.clientX); });
    v.addEventListener("pointerup", () => { drag = false; });
  }
  function wireResult() {
    wireCompare();
    const r = T.result, on = (id, fn) => { const el = $(id); if (el) el.addEventListener("click", fn); };
    on("#resAgain", () => { T.result = null; renderMain(); renderSide(); });
    on("#resNew", () => { T.result = null; T.input = null; renderMain(); renderSide(); });
    on("#ocrCopy", () => { navigator.clipboard.writeText(r.text).then(() => toast("Kopiert.", "ok"), () => toast("Kopieren nicht möglich – Text markieren und Strg+C.", "error")); });
    on("#ocrSave", () => L.download(new Blob([r.text], { type: "text/plain;charset=utf-8" }), "text-erkannt.txt"));
    on("#ocrChat", () => L.insertIntoChat(r.text));
    $$("#toolMain [data-next]").forEach(b => b.addEventListener("click", () => {
      const x = (r.all || [r]).find(y => y.name === b.dataset.next) || r;
      chooseNext({ name: x.name, url: x.url, w: x.width, h: x.height, prompt: optVal("prompt", "") || (T.input && T.input.prompt) || "" }, b);
    }));
  }
  function chooseNext(it, anchor) {
    L.openMenu(anchor, TOOLS.filter(t => !t.video && t.id !== "sketch" && t.id !== "pose").map(t => ({ icon: t.icon, label: t.title, run: () => openTool(t.id, it) })));
  }

  // ---- Maske malen (Bereich neu malen)
  const PAINT = { size: 40, erase: false, hist: [] };
  function paintHtml() {
    return `<div class="paint-tools row gap wrap">
        <label class="inline">Pinsel <input type="range" id="brushSize" min="5" max="150" value="${PAINT.size}"></label>
        <button type="button" class="btn sm ${PAINT.erase ? "" : "active"}" id="brushPaint">${ic("brush", "sm")}Malen</button>
        <button type="button" class="btn sm ${PAINT.erase ? "active" : ""}" id="brushErase">${ic("eraser", "sm")}Radieren</button>
        <button type="button" class="btn sm ghost" id="brushUndo">${ic("undo-2", "sm")}Zurück</button>
        <button type="button" class="btn sm ghost" id="brushClear">${ic("trash-2", "sm")}Alles löschen</button></div>
      <div class="paint-wrap" id="paintWrap"><img src="${esc(T.input.url)}" alt="" id="paintImg"><canvas id="paintCv"></canvas></div>`;
  }
  function wirePaint() {
    const img = $("#paintImg"), cv = $("#paintCv");
    PAINT.hist = [];
    const setup = () => { cv.width = img.naturalWidth; cv.height = img.naturalHeight; };
    if (img.complete && img.naturalWidth) setup(); else img.addEventListener("load", setup);
    const ctx = cv.getContext("2d");
    let drawing = false, last = null;
    const pos = (e) => { const r = cv.getBoundingClientRect(); return [(e.clientX - r.left) * cv.width / r.width, (e.clientY - r.top) * cv.height / r.height]; };
    const stroke = (a, b) => {
      const sc = cv.width / cv.getBoundingClientRect().width;
      ctx.globalCompositeOperation = PAINT.erase ? "destination-out" : "source-over";
      ctx.strokeStyle = "rgba(255,60,90,1)"; ctx.lineWidth = PAINT.size * sc; ctx.lineCap = ctx.lineJoin = "round";
      ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
    };
    cv.addEventListener("pointerdown", (e) => { e.preventDefault(); cv.setPointerCapture(e.pointerId); PAINT.hist.push(ctx.getImageData(0, 0, cv.width, cv.height)); if (PAINT.hist.length > 20) PAINT.hist.shift(); drawing = true; last = pos(e); stroke(last, last); });
    cv.addEventListener("pointermove", (e) => { if (!drawing) return; const p = pos(e); stroke(last, p); last = p; });
    cv.addEventListener("pointerup", () => { drawing = false; });
    $("#brushSize").addEventListener("input", (e) => { PAINT.size = +e.target.value; });
    $("#brushPaint").addEventListener("click", () => { PAINT.erase = false; $("#brushPaint").classList.add("active"); $("#brushErase").classList.remove("active"); });
    $("#brushErase").addEventListener("click", () => { PAINT.erase = true; $("#brushErase").classList.add("active"); $("#brushPaint").classList.remove("active"); });
    $("#brushUndo").addEventListener("click", () => { const h = PAINT.hist.pop(); if (h) ctx.putImageData(h, 0, 0); });
    $("#brushClear").addEventListener("click", () => { PAINT.hist.push(ctx.getImageData(0, 0, cv.width, cv.height)); ctx.clearRect(0, 0, cv.width, cv.height); });
  }
  function paintMask() {
    const cv = $("#paintCv"); if (!cv || !cv.width) return null;
    const d = cv.getContext("2d").getImageData(0, 0, cv.width, cv.height).data;
    let any = false; for (let i = 3; i < d.length; i += 4 * 7) if (d[i] > 20) { any = true; break; }
    if (!any) return null;
    const out = document.createElement("canvas"); out.width = cv.width; out.height = cv.height;
    const o = out.getContext("2d"); o.fillStyle = "#000"; o.fillRect(0, 0, out.width, out.height);
    o.filter = `blur(${Math.max(2, Math.round(cv.width / 200))}px)`;  // weicher Übergang
    const tmp = document.createElement("canvas"); tmp.width = cv.width; tmp.height = cv.height;
    const t = tmp.getContext("2d"); t.drawImage(cv, 0, 0); t.globalCompositeOperation = "source-in"; t.fillStyle = "#fff"; t.fillRect(0, 0, tmp.width, tmp.height);
    o.drawImage(tmp, 0, 0);
    return out.toDataURL("image/png");
  }
  function fitSize(w, h, max) {
    const f = Math.min(1, max / Math.max(w, h));
    const r = (v) => Math.max(64, Math.round(v * f / 64) * 64);
    return { w: r(w), h: r(h) };
  }

  // ---- Erweitern (Outpainting)
  function outGeometry() {
    const dirs = optVal("dirs", ["left", "right"]), a = +optVal("amount", 0.5);
    const w = T.input.w, h = T.input.h;
    const dx = Math.round(w * a), dy = Math.round(h * a);
    const l = dirs.includes("left") ? dx : 0, r = dirs.includes("right") ? dx : 0, t = dirs.includes("top") ? dy : 0, b = dirs.includes("bottom") ? dy : 0;
    return { l, r, t, b, W: w + l + r, H: h + t + b };
  }
  function drawOutPreview() {
    const box = $("#outPrev"); if (!box || !T.input || !T.input.w) return;
    const g = outGeometry();
    box.innerHTML = `<div class="out-canvas" style="aspect-ratio:${g.W}/${g.H}"><img src="${esc(T.input.url)}" alt="" style="left:${100 * g.l / g.W}%;top:${100 * g.t / g.H}%;width:${100 * T.input.w / g.W}%;height:${100 * T.input.h / g.H}%"></div>
      <div class="small-text muted">Neue Grösse: ca. ${g.W} × ${g.H} Pixel (schraffiert = wird neu gemalt)</div>`;
  }
  async function buildOutpaint() {
    const g = outGeometry();
    const fit = fitSize(g.W, g.H, 1152);
    const sx = fit.w / g.W, sy = fit.h / g.H;
    const img = await new Promise((res, rej) => { const i = new Image(); i.onload = () => res(i); i.onerror = rej; i.src = T.input.url; });
    const c = document.createElement("canvas"); c.width = fit.w; c.height = fit.h;
    const x = c.getContext("2d");
    const ix = Math.round(g.l * sx), iy = Math.round(g.t * sy), iw = Math.round(T.input.w * sx), ih = Math.round(T.input.h * sy);
    // neue Ränder mit verwischtem, gestrecktem Bild vorfüllen (gibt dem Modell Farben vor)
    x.filter = "blur(24px)"; x.drawImage(img, 0, 0, c.width, c.height); x.filter = "none";
    x.drawImage(img, ix, iy, iw, ih);
    const m = document.createElement("canvas"); m.width = fit.w; m.height = fit.h;
    const mx = m.getContext("2d"); mx.fillStyle = "#fff"; mx.fillRect(0, 0, m.width, m.height);
    const ov = Math.round(Math.min(iw, ih) * 0.04);  // etwas überlappen, damit die Naht verschwindet
    mx.fillStyle = "#000";
    mx.fillRect(ix + (g.l ? ov : 0), iy + (g.t ? ov : 0), iw - (g.l ? ov : 0) - (g.r ? ov : 0), ih - (g.t ? ov : 0) - (g.b ? ov : 0));
    return { image: c.toDataURL("image/png"), mask: m.toDataURL("image/png"), w: fit.w, h: fit.h };
  }

  // ---- Skizze
  const SK = { size: 6, erase: false, hist: [] };
  function sketchHtml() {
    return `<div class="paint-tools row gap wrap">
        <label class="inline">Stift <input type="range" id="skSize" min="2" max="40" value="${SK.size}"></label>
        <button type="button" class="btn sm ${SK.erase ? "" : "active"}" id="skPen">${ic("pencil", "sm")}Zeichnen</button>
        <button type="button" class="btn sm ${SK.erase ? "active" : ""}" id="skErase">${ic("eraser", "sm")}Radieren</button>
        <button type="button" class="btn sm ghost" id="skUndo">${ic("undo-2", "sm")}Zurück</button>
        <button type="button" class="btn sm ghost" id="skClear">${ic("trash-2", "sm")}Leeren</button>
        <label class="btn sm ghost">${ic("upload", "sm")}Vorlage<input type="file" id="skFile" accept="image/*" hidden></label></div>
      <div class="sketch-wrap"><canvas id="skCv" width="512" height="512"></canvas></div>`;
  }
  function wireSketch() {
    const cv = $("#skCv"), ctx = cv.getContext("2d");
    if (SK.saved) ctx.putImageData(SK.saved, 0, 0); else { ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, 512, 512); }
    let drawing = false, last = null;
    const pos = (e) => { const r = cv.getBoundingClientRect(); return [(e.clientX - r.left) * 512 / r.width, (e.clientY - r.top) * 512 / r.height]; };
    const line = (a, b) => { ctx.strokeStyle = SK.erase ? "#fff" : "#111"; ctx.lineWidth = SK.erase ? SK.size * 4 : SK.size; ctx.lineCap = ctx.lineJoin = "round"; ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke(); };
    cv.addEventListener("pointerdown", (e) => { e.preventDefault(); cv.setPointerCapture(e.pointerId); SK.hist.push(ctx.getImageData(0, 0, 512, 512)); if (SK.hist.length > 30) SK.hist.shift(); drawing = true; last = pos(e); line(last, last); });
    cv.addEventListener("pointermove", (e) => { if (!drawing) return; const p = pos(e); line(last, p); last = p; });
    cv.addEventListener("pointerup", () => { drawing = false; SK.saved = ctx.getImageData(0, 0, 512, 512); });
    $("#skSize").addEventListener("input", (e) => { SK.size = +e.target.value; });
    $("#skPen").addEventListener("click", () => { SK.erase = false; $("#skPen").classList.add("active"); $("#skErase").classList.remove("active"); });
    $("#skErase").addEventListener("click", () => { SK.erase = true; $("#skErase").classList.add("active"); $("#skPen").classList.remove("active"); });
    $("#skUndo").addEventListener("click", () => { const h = SK.hist.pop(); if (h) { ctx.putImageData(h, 0, 0); SK.saved = h; } });
    $("#skClear").addEventListener("click", () => { SK.hist.push(ctx.getImageData(0, 0, 512, 512)); ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, 512, 512); SK.saved = null; });
    $("#skFile").addEventListener("change", (e) => {
      const f = e.target.files[0]; if (!f) return;
      const r = new FileReader(); r.onload = () => { const im = new Image(); im.onload = () => {
        SK.hist.push(ctx.getImageData(0, 0, 512, 512));
        ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, 512, 512);
        const s = Math.min(512 / im.width, 512 / im.height); ctx.drawImage(im, (512 - im.width * s) / 2, (512 - im.height * s) / 2, im.width * s, im.height * s);
        SK.saved = ctx.getImageData(0, 0, 512, 512);
      }; im.src = r.result; }; r.readAsDataURL(f);
    });
  }
  function sketchData(forControl) {
    const cv = $("#skCv"); if (!cv) return null;
    if (!forControl) return cv.toDataURL("image/png");
    // ControlNet „Scribble“ erwartet weisse Linien auf Schwarz
    const o = document.createElement("canvas"); o.width = 512; o.height = 512;
    const x = o.getContext("2d"); x.filter = "invert(1)"; x.drawImage(cv, 0, 0);
    return o.toDataURL("image/png");
  }

  // ---- Pose (OpenPose-Strichfigur, 18 Punkte)
  const POSE = { w: 512, h: 768, pts: null, drag: -1 };
  const KP_NAMES = ["Nase", "Hals", "r. Schulter", "r. Ellbogen", "r. Hand", "l. Schulter", "l. Ellbogen", "l. Hand", "r. Hüfte", "r. Knie", "r. Fuss", "l. Hüfte", "l. Knie", "l. Fuss", "r. Auge", "l. Auge", "r. Ohr", "l. Ohr"];
  const LIMBS = [[1, 2], [1, 5], [2, 3], [3, 4], [5, 6], [6, 7], [1, 8], [8, 9], [9, 10], [1, 11], [11, 12], [12, 13], [1, 0], [0, 14], [14, 16], [0, 15], [15, 17]];
  const KP_COL = [[255, 0, 0], [255, 85, 0], [255, 170, 0], [255, 255, 0], [170, 255, 0], [85, 255, 0], [0, 255, 0], [0, 255, 85], [0, 255, 170], [0, 255, 255], [0, 170, 255], [0, 85, 255], [0, 0, 255], [85, 0, 255], [170, 0, 255], [255, 0, 255], [255, 0, 170], [255, 0, 85]];
  const POSES = {
    stand: [[.5, .14], [.5, .21], [.41, .21], [.38, .33], [.36, .44], [.59, .21], [.62, .33], [.64, .44], [.44, .45], [.435, .62], [.43, .79], [.56, .45], [.565, .62], [.57, .79], [.485, .125], [.515, .125], [.465, .135], [.535, .135]],
    armsup: [[.5, .14], [.5, .21], [.41, .21], [.36, .12], [.34, .03], [.59, .21], [.64, .12], [.66, .03], [.44, .45], [.435, .62], [.43, .79], [.56, .45], [.565, .62], [.57, .79], [.485, .125], [.515, .125], [.465, .135], [.535, .135]],
    wave: [[.5, .14], [.5, .21], [.41, .21], [.38, .33], [.36, .44], [.59, .21], [.68, .17], [.7, .07], [.44, .45], [.435, .62], [.43, .79], [.56, .45], [.565, .62], [.57, .79], [.485, .125], [.515, .125], [.465, .135], [.535, .135]],
    walk: [[.5, .14], [.5, .21], [.42, .21], [.4, .33], [.43, .44], [.58, .21], [.6, .33], [.57, .43], [.45, .45], [.4, .61], [.36, .77], [.55, .45], [.58, .61], [.63, .76], [.485, .125], [.515, .125], [.465, .135], [.535, .135]],
    sit: [[.5, .24], [.5, .31], [.41, .31], [.39, .43], [.42, .53], [.59, .31], [.61, .43], [.58, .53], [.45, .55], [.33, .57], [.34, .78], [.55, .55], [.67, .57], [.66, .78], [.485, .225], [.515, .225], [.465, .235], [.535, .235]],
  };
  function poseHtml() {
    if (!POSE.pts) POSE.pts = POSES.stand.map(p => p.slice());
    return `<div class="paint-tools row gap wrap">
        <label class="inline">Vorlage <select id="poseSel"><option value="">wählen …</option><option value="stand">Stehend</option><option value="armsup">Arme hoch</option><option value="wave">Winkend</option><option value="walk">Gehend</option><option value="sit">Sitzend</option></select></label>
        <label class="inline">Format <select id="poseFmt"><option value="512x768">Hochformat</option><option value="512x512">Quadratisch</option><option value="768x512">Querformat</option></select></label>
        <button type="button" class="btn sm ghost" id="poseMirror">${ic("columns-2", "sm")}Spiegeln</button></div>
      <div class="sketch-wrap"><canvas id="poseCv"></canvas></div>
      <div class="small-text muted" id="poseHint">Punkt anfassen und ziehen.</div>`;
  }
  function drawPose(ctx, w, h, editing) {
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, w, h);
    const P = POSE.pts.map(([x, y]) => [x * w, y * h]);
    const sw = Math.max(3, Math.round(w / 128));
    LIMBS.forEach(([a, b], i) => {
      const c = KP_COL[i]; ctx.strokeStyle = `rgba(${c[0]},${c[1]},${c[2]},0.6)`; ctx.lineWidth = sw * 2; ctx.lineCap = "round";
      ctx.beginPath(); ctx.moveTo(P[a][0], P[a][1]); ctx.lineTo(P[b][0], P[b][1]); ctx.stroke();
    });
    P.forEach(([x, y], i) => { const c = KP_COL[i]; ctx.fillStyle = `rgb(${c[0]},${c[1]},${c[2]})`; ctx.beginPath(); ctx.arc(x, y, editing ? sw * 2 : sw, 0, 7); ctx.fill(); });
  }
  function wirePose() {
    const cv = $("#poseCv");
    const fmt = `${POSE.w}x${POSE.h}`; $("#poseFmt").value = fmt;
    const redraw = () => { cv.width = POSE.w; cv.height = POSE.h; drawPose(cv.getContext("2d"), POSE.w, POSE.h, true); };
    redraw();
    const pos = (e) => { const r = cv.getBoundingClientRect(); return [(e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height]; };
    cv.addEventListener("pointerdown", (e) => {
      const [x, y] = pos(e); let best = -1, bd = 1e9;
      POSE.pts.forEach(([px, py], i) => { const d = Math.hypot((px - x) * POSE.w, (py - y) * POSE.h); if (d < bd) { bd = d; best = i; } });
      if (bd < 30) { POSE.drag = best; cv.setPointerCapture(e.pointerId); $("#poseHint").textContent = KP_NAMES[best]; }
    });
    cv.addEventListener("pointermove", (e) => { if (POSE.drag < 0) return; const [x, y] = pos(e); POSE.pts[POSE.drag] = [Math.max(0, Math.min(1, x)), Math.max(0, Math.min(1, y))]; redraw(); });
    cv.addEventListener("pointerup", () => { POSE.drag = -1; });
    $("#poseSel").addEventListener("change", (e) => { if (POSES[e.target.value]) { POSE.pts = POSES[e.target.value].map(p => p.slice()); redraw(); } });
    $("#poseFmt").addEventListener("change", (e) => { const [w, h] = e.target.value.split("x").map(Number); POSE.w = w; POSE.h = h; redraw(); });
    $("#poseMirror").addEventListener("click", () => {
      const sw = [0, 1, 5, 6, 7, 2, 3, 4, 11, 12, 13, 8, 9, 10, 15, 14, 17, 16];
      POSE.pts = sw.map(i => [1 - POSE.pts[i][0], POSE.pts[i][1]]); redraw();
    });
  }
  function poseData() {
    const c = document.createElement("canvas"); c.width = POSE.w; c.height = POSE.h;
    drawPose(c.getContext("2d"), POSE.w, POSE.h, false);
    return c.toDataURL("image/png");
  }

  // ================================================================== Seitenwechsel
  function show(tab) {
    if (tab === "images") loadGallery();
    if (tab === "tools") {
      if (!$("#toolGrid").children.length) renderToolGrid();
      if (T.tool) { if ($("#toolWork").classList.contains("hidden")) renderTool(); }
      else { $("#toolHome").classList.remove("hidden"); $("#toolWork").classList.add("hidden"); }
      refreshStatus().then(st => { if (st && (st.downloads || []).some(d => d.state === "running" || d.state === "queued")) watchInstall(); if (T.tool && !T.running) renderSide(); });
    }
  }
  window.LAI_images = { show, openTool, refresh: () => loadGallery() };
  const cur = L.currentTab();
  if (cur === "images" || cur === "tools") show(cur);
})();
