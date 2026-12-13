/* LocalAI – Weboberfläche (ohne Build-Schritt) */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const esc = (s) => window.escapeHtml(String(s ?? ""));
  const LS = {
    get(k, d) { try { const v = localStorage.getItem("localai." + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem("localai." + k, JSON.stringify(v)); } catch (e) { toast("Speichern im Browser fehlgeschlagen: " + e.message, "error"); } },
  };

  const S = {
    status: null, models: [], availability: null, stopped: false, hubKind: "gguf",
    gen: {}, downloads: [], prevDownloadStates: {}, chats: [], activeChat: LS.get("activeChat", null),
    chatRev: 0, chatEpoch: "", chatsLoaded: false, synced: {}, dirty: new Set(),
    chatSelecting: false, selectedChats: new Set(),
    generating: false, abort: null, attachment: null, attachments: [], recommended: [],
  };

  // Startskript je nach Betriebssystem (start.bat / start.sh)
  let START_SCRIPT = LS.get("startScript", navigator.platform.startsWith("Win") ? "start.bat" : "start.sh");
  const START = () => START_SCRIPT;
  fetch("/api/health").then(r => r.json()).then(h => {
    if (h.start_script) { START_SCRIPT = h.start_script; LS.set("startScript", START_SCRIPT); }
    document.querySelectorAll(".start-script").forEach(el => (el.textContent = START_SCRIPT));
  }).catch(() => {});

  // ------------------------------------------------------------------ Hilfen
  function fmtBytes(b) {
    if (b == null || isNaN(b)) return "–";
    const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; let v = b;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return v.toFixed(v >= 100 || i === 0 ? 0 : 1).replace(".", ",") + " " + u[i];
  }
  function fmtNum(n) { return n == null ? "–" : Number(n).toLocaleString("de-DE"); }
  function fmtDur(s) {
    if (s == null || !isFinite(s)) return "–";
    s = Math.round(s);
    if (s < 60) return s + " s";
    if (s < 3600) return Math.floor(s / 60) + " min " + (s % 60) + " s";
    return Math.floor(s / 3600) + " h " + Math.floor((s % 3600) / 60) + " min";
  }
  function fmtParams(p, withActive) {
    if (!p || !p.total) return "";
    const f = (v) => v < 1 ? Math.round(v * 1000) + "M" : (v >= 10 ? Math.round(v) : (Math.round(v * 10) / 10).toString().replace(".", ",")) + "B";
    return (p.approx ? "~" : "") + f(p.total) + (withActive !== false && p.active ? " · aktiv " + f(p.active) : "");
  }
  function fmtTps(v) { return v == null ? "–" : (v >= 10 ? Math.round(v) : v.toFixed(1).replace(".", ",")); }
  function fmtDate(iso) { if (!iso) return "–"; try { return new Date(iso).toLocaleDateString("de-DE"); } catch { return iso; } }

  function toast(msg, type) {
    const el = document.createElement("div");
    el.className = "toast " + (type || "");
    el.textContent = msg;
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), type === "error" ? 9000 : 4500);
  }

  async function api(path, opts) {
    opts = opts || {};
    const init = { method: opts.method || (opts.body !== undefined ? "POST" : "GET"), headers: {} };
    if (opts.body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.body); }
    let r;
    try { r = await fetch(path, init); }
    catch (e) {
      if (S.stopped) throw e;
      throw new Error("Keine Verbindung zum LocalAI-Server. Läuft " + START() + " noch?");
    }
    let data = null;
    try { data = await r.json(); } catch { data = null; }
    if (!r.ok) {
      const d = data && data.detail;
      throw new Error(typeof d === "string" ? d : (d ? JSON.stringify(d) : "Fehler " + r.status));
    }
    return data;
  }

  function confirmBox(msg) { return window.confirm(msg); }

  // ------------------------------------------------------------------ Tabs / Navigation
  const TABS = { chat: "Chat", knowledge: "Wissen", images: "Galerie", tools: "Bildwerkzeuge", models: "Meine Modelle", hub: "Modelle finden", settings: "Einstellungen" };
  function showTab() {
    let tab = (location.hash || "#chat").slice(1);
    if (!TABS[tab]) tab = "chat";
    $$(".tab").forEach(t => t.classList.toggle("hidden", t.id !== "tab-" + tab));
    $$("#tabs a").forEach(a => a.classList.toggle("active", a.dataset.tab === tab || a.dataset.also === tab));
    $("#pageTitle").textContent = TABS[tab];
    document.title = TABS[tab] + " – LocalAI";
    if (tab === "models") loadModels();
    if (tab === "hub") { if (!S.recommendedLoaded) loadRecommended(); if (!S.searchedOnce) doSearch(); }
    if (tab === "settings") { loadSystem(); loadSettings(); loadLan(); loadLogs(); loadVoice(); renderLook(); loadAssistants(); loadMemory(); if (S.selfupdate) renderVersion(S.selfupdate); else checkUpdate(false); }
    if (tab === "chat") { updateThinkHint(); renderChatList(); renderMessages(); if (!TOUCH) setTimeout(() => $("#input").focus(), 50); }
    if ((tab === "images" || tab === "tools") && window.LAI_images) window.LAI_images.show(tab);
    if (tab === "knowledge" && window.LAI_knowledge) window.LAI_knowledge.show();
    if (tab === "settings") loadImgSettings();
    if (S.tab !== tab && S.tab) { closeModal(); closeMenu(); }  // z. B. Zurück-Taste bei offenem Fenster
    if (S.tab !== tab) { $("main").scrollTop = 0; if (tab === "settings") setTimeout(() => $("main").dispatchEvent(new Event("scroll")), 0); }
    S.tab = tab;
  }
  window.addEventListener("hashchange", showTab);

  // ------------------------------------------------------------------ Status / Kopfzeile
  const STATE_TXT = { idle: "bereit zum Laden", loading: "lädt …", ready: "bereit", error: "Fehler" };

  // Mehrere Modelle können gleichzeitig geladen sein: S.status.engines = Liste (eine Engine pro Modell)
  const engList = () => (S.status && S.status.engines) || [];
  const engOf = (id) => engList().find(e => e.model_id === id) || null;
  const readyEngines = () => engList().filter(e => e.state === "ready");

  async function pollStatus() {
    if (S.stopped) return;
    try {
      const st = await api("/api/status");
      const prev = S.status;
      S.status = st;
      renderHeader();
      if (prev) {
        const before = {}; (prev.engines || []).forEach(e => { before[e.model_id] = e.state; });
        let changed = (prev.engines || []).length !== (st.engines || []).length;
        for (const e of st.engines || []) {
          const was = before[e.model_id];
          if (was === e.state) continue;
          changed = true;
          if (e.state === "ready") toast(`Modell geladen: ${e.model_name} (${e.device})`, "ok");
          if (e.state === "error") toast((was === "ready" || e.stopped_by_watchdog ? "" : "Laden fehlgeschlagen: ") + (e.error || ""), "error");
        }
        if (changed) {
          if (S.tab === "models") loadModels();
          updateChatAvailability();
        }
      }
      else updateChatAvailability();  // erste Statusabfrage nach dem Öffnen der Seite
      renderVoiceStatus(st.voice);
      if (prev && prev.update.running && !st.update.running && S.tab === "settings") loadSystem();
      if (st.selfupdate && st.selfupdate.running && !S.updating) showUpdateOverlay();
      if (S.tab === "settings") renderUpdate(st.update);
      const b = $("#dlBadge");
      b.textContent = st.downloads_active;
      b.classList.toggle("hidden", !st.downloads_active);
      if (st.downloads_active || S.tab === "hub") pollDownloads();
    } catch (err) {
      renderOffline();
    }
  }

  function renderHeader() {
    const st = S.status; if (!st) return;
    const list = engList();
    const loading = list.filter(e => e.state === "loading"), ready = list.filter(e => e.state === "ready");
    const errs = list.filter(e => e.state === "error");
    const dot = $("#statusDot");
    dot.className = "dot " + (loading.length ? "loading" : ready.length ? "ready" : errs.length ? "error" : "");
    const one = (e) => e.state === "loading" ? `${e.model_name} · lädt ${loadText(e, true)}`
      : e.state === "error" ? `${e.model_name || "Modell"} · ${e.device || ""} · Fehler`
        : `${e.model_name} · ${e.device}${e.ssd ? " · SSD-Modus" : ""} · ${STATE_TXT[e.state] || e.state}`;
    let txt;
    if (!list.length) txt = "Kein Modell geladen";
    else if (list.length === 1) txt = one(list[0]);
    else if (loading.length) txt = one(loading[loading.length - 1]) + (ready.length ? ` · ${ready.length} weitere geladen` : "");
    else txt = `${ready.length} Modelle geladen: ${ready.map(e => e.model_name).join(", ")}`;
    $("#statusText").textContent = txt;
    $("#statusPill").title = list.length ? list.map(e => one(e) + (e.state === "error" && e.error ? "\n  " + e.error : "")).join("\n") : txt;
    const r = st.ram;
    const pct = r.used / r.total * 100;
    const f = $("#ramFill");
    f.style.width = pct.toFixed(1) + "%";
    f.className = "fill" + (pct > 90 ? " crit" : pct > 75 ? " warn" : "");
    $("#ramText").textContent = `${fmtBytes(r.used)} / ${fmtBytes(r.total)}`;
    $("#ramBox").title = `Arbeitsspeicher: ${fmtBytes(r.used)} belegt von ${fmtBytes(r.total)}, ${fmtBytes(r.available)} frei` +
      (st.ram_reserve ? `\nMindestens ${fmtBytes(st.ram_reserve)} bleiben immer frei (RAM-Reserve, Einstellungen).` : "");
    const u = st.util || {};
    const meter = (id, v, note, label) => {
      const el = $(id); if (!el) return;
      el.classList.toggle("na", v == null);
      $(".mv", el).textContent = v == null ? "–" : Math.round(v) + " %";
      const f = $(".fill", el); f.style.width = (v || 0) + "%"; f.className = "fill" + (v > 90 ? " crit" : v > 70 ? " warn" : "");
      el.title = label + (v == null ? ": " + (note || "nicht messbar") : `: ${Math.round(v)} % ausgelastet`);
    };
    meter("#mGpu", u.gpu, u.gpu_note, "Grafik (GPU)");
    meter("#mNpu", u.npu, u.npu_note, "NPU (Intel AI Boost)");
    $("#mNpu").classList.toggle("hidden", u.npu == null);  // nicht messbar -> gar nicht anzeigen
    renderLoadBox();
  }

  // ---- Laden: Fortschritt und Restzeit
  function loadText(e, short) {
    const pct = e.progress != null ? Math.round(e.progress * 100) + " %" : "";
    const eta = e.eta != null ? (e.eta < 1.5 ? "gleich fertig" : "noch ca. " + fmtDur(e.eta)) : (e.eta_note || "");
    if (short) return `${pct}${pct && eta ? " · " : ""}${eta.replace("dauert länger als erwartet", "dauert länger")}` || "…";
    return { pct, eta };
  }
  function renderLoadBox() {
    $$(".card .load-slot").forEach(slot => {
      const card = slot.closest(".card");
      const e = engOf(card.dataset.id);
      if (!e || e.state !== "loading") { slot.innerHTML = ""; return; }
      const t = loadText(e, false);
      slot.innerHTML = `<div class="load-box">
        <div class="progress"><div style="width:${((e.progress || 0) * 100).toFixed(1)}%"></div></div>
        <div class="lt"><span><b>${esc(e.stage || "Lädt")}</b></span>${t.pct ? `<span>${t.pct}</span>` : ""}
          <span><b>${esc(t.eta || "")}</b></span><span>bisher ${fmtDur(e.elapsed)}</span>
          <span title="Grundlage der Restzeit">(${esc(e.eta_source || "")})</span></div></div>`;
    });
  }

  function renderOffline() {
    if (S.stopped) return;
    $("#statusDot").className = "dot error";
    $("#statusText").textContent = "Keine Verbindung zum Server – läuft " + START() + "?";
  }

  // ------------------------------------------------------------------ Alles stoppen
  $("#stopAllBtn").addEventListener("click", async () => {
    if (!confirmBox("Wirklich ALLES stoppen?\n\nAlle Modelle, laufenden Downloads und der Webserver werden beendet.\nUnterbrochene Downloads laufen beim nächsten Start automatisch weiter.\nZum Neustarten danach " + START() + " ausführen.")) return;
    try { await api("/api/shutdown", { body: {} }); } catch (e) { /* Server evtl. schon weg */ }
    S.stopped = true;
    Object.values(S.gen).forEach(g => abortGen(g));
    $("#stoppedOverlay").classList.remove("hidden");
    $("#statusDot").className = "dot";
    $("#statusText").textContent = "Alles gestoppt";
  });

  // ------------------------------------------------------------------ Meine Modelle
  const CTX_OPTIONS = [2048, 4096, 8192, 16384, 32768, 65536, 131072];

  async function loadModels() {
    try {
      const d = await api("/api/models");
      S.models = d.models; S.availability = d.availability;
      renderModels(d);
      if (S.tab === "chat") renderModelPicker();
    } catch (e) { toast(e.message, "error"); }
  }

  function modelPrefs(id) { return LS.get("prefs", {})[id] || {}; }
  function setModelPref(id, k, v) { const p = LS.get("prefs", {}); p[id] = Object.assign(p[id] || {}, { [k]: v }); LS.set("prefs", p); }
  // SSD-Modus ist nie automatisch an: frühere automatische Vorschläge einmalig zurücksetzen
  if (!LS.get("ssdDefaultOff", false)) {
    const all = LS.get("prefs", {});
    Object.values(all).forEach(x => { if (x && x.ssd) x.ssd = false; });
    LS.set("prefs", all); LS.set("ssdDefaultOff", true);
  }

  // ---- Werkzeugleiste: Suche, Sortierung, Filter (wird im Browser gespeichert)
  const MF_DEFAULT = { q: "", sort: "name", format: "", device: "", pmin: "", pmax: "", tps: "", prop: "" };
  // Filter gelten nur bis zum Neuladen der Seite (dann wieder alles auf Standard)
  ["modelFilters", "hubFilters", "hubSort", "hubFilterOpen"].forEach(k => { try { localStorage.removeItem("localai." + k); } catch { /* */ } });
  const MF = Object.assign({}, MF_DEFAULT);
  const MF_EL = { q: "#mSearch", sort: "#mSort", format: "#mFormat", device: "#mDevice", pmin: "#mPmin", pmax: "#mPmax", tps: "#mTps", prop: "#mProp" };
  function syncModelToolbar() { for (const k in MF_EL) $(MF_EL[k]).value = MF[k]; }
  syncModelToolbar();
  for (const k in MF_EL) {
    const el = $(MF_EL[k]);
    el.addEventListener(el.tagName === "SELECT" ? "change" : "input", () => { MF[k] = el.value; if (S.lastModels) renderModels(S.lastModels, true); });
  }
  $("#mReset").addEventListener("click", () => { Object.assign(MF, MF_DEFAULT); syncModelToolbar(); if (S.lastModels) renderModels(S.lastModels, true); });

  // Ø Tokens/s eines Modells: für ein bestimmtes Gerät (auch mit SSD-Modus) oder das schnellste
  function modelTps(m, device) {
    const devs = (m.stats && m.stats.devices) || {};
    let best = null;
    for (const [k, v] of Object.entries(devs)) {
      if (device && k.split("+")[0] !== device) continue;
      if (best == null || v.tps > best) best = v.tps;
    }
    return best;
  }
  function filterModels(models, avail) {
    const q = MF.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const num = (v) => (v === "" || v == null || isNaN(+v)) ? null : +v;
    const pmin = num(MF.pmin), pmax = num(MF.pmax), tmin = num(MF.tps);
    let out = models.filter(m => {
      const hay = (m.name + " " + m.repo + " " + m.quant + " " + (m.architecture || "") + " " + (m.note || "")).toLowerCase();
      if (q.some(w => !hay.includes(w))) return false;
      if (MF.format && m.format !== MF.format) return false;
      if (MF.device && !m.devices.includes(MF.device)) return false;
      const pt = m.params && m.params.total;
      if ((pmin != null || pmax != null) && !pt) return false;
      if (pmin != null && pt < pmin * 0.97) return false;
      if (pmax != null && pt > pmax * 1.03) return false;
      if (tmin != null && tmin > 0) { const t = modelTps(m, MF.device); if (t == null || t < tmin) return false; }
      const moe = m.moe || (m.params && m.params.moe);
      if (MF.prop === "moe" && !moe) return false;
      if (MF.prop === "dense" && moe) return false;
      if (MF.prop === "vision" && !m.mmproj) return false;
      if (MF.prop === "fits" && m.ram_light.level === "red") return false;
      if (MF.prop === "used" && modelTps(m) == null) return false;
      if (MF.prop === "unused" && m.stats && m.stats.last_used) return false;
      if (MF.prop === "fav" && !m.favorite) return false;
      return true;
    });
    const by = {
      name: (a, b) => a.name.localeCompare(b.name, "de"),
      size_desc: (a, b) => b.disk - a.disk, size_asc: (a, b) => a.disk - b.disk,
      params_desc: (a, b) => ((b.params && b.params.total) || -1) - ((a.params && a.params.total) || -1),
      params_asc: (a, b) => ((a.params && a.params.total) || 1e9) - ((b.params && b.params.total) || 1e9),
      tps_desc: (a, b) => (modelTps(b, MF.device) ?? -1) - (modelTps(a, MF.device) ?? -1),
      used: (a, b) => ((b.stats && b.stats.last_used) || 0) - ((a.stats && a.stats.last_used) || 0),
      added: (a, b) => (b.added || 0) - (a.added || 0),
    };
    out.sort(by[MF.sort] || by.name);
    // Favoriten immer zuerst, darin (und danach) geladene Modelle zuerst
    const rank = (m) => (m.favorite ? 2 : 0) + (m.loaded ? 1 : 0);
    out.sort((a, b) => rank(b) - rank(a));
    return out;
  }

  function renderDisk(d, models) {
    const box = $("#diskSummary"), ds = d.disk;
    if (!ds || !models.length) { box.classList.add("hidden"); return; }
    box.classList.remove("hidden");
    const used = ds.disk_total && ds.disk_free != null ? ds.disk_total - ds.disk_free : null;
    const pctModels = ds.disk_total ? ds.models_total / ds.disk_total * 100 : 0;
    const pctOther = ds.disk_total && used != null ? Math.max(0, (used - ds.models_total) / ds.disk_total * 100) : 0;
    box.innerHTML = `<div class="disk-head"><b>Modelle auf der SSD: ${fmtBytes(ds.models_total)}</b>
        <span class="muted">${models.length} Modell(e)${ds.partial ? ` · davon ${fmtBytes(ds.partial)} unfertige Downloads` : ""}</span>
        ${ds.disk_free != null ? `<span class="muted">· Laufwerk: ${fmtBytes(ds.disk_free)} frei von ${fmtBytes(ds.disk_total)}</span>` : ""}</div>
      ${ds.disk_total ? `<div class="disk-bar" title="Blau: Modelle · Grau: andere Dateien · Rest: frei"><div class="dm" style="width:${pctModels.toFixed(2)}%"></div><div class="do" style="width:${pctOther.toFixed(2)}%"></div></div>` : ""}`;
  }

  function renderModels(d, force) {
    S.lastModels = d;
    const list = $("#modelsList");
    const all = d.models;
    $("#modelsEmpty").classList.toggle("hidden", all.length > 0);
    $("#modelsToolbar").classList.toggle("hidden", all.length < 2);
    renderDisk(d, all);
    const models = all.length < 2 ? all : filterModels(all, d.availability);
    const shown = models.length === all.length ? `${all.length} Modell(e)` : `zeige ${models.length} von ${all.length} Modellen`;
    $("#modelsSummary").textContent = all.length ? `${shown} · frei für Modelle: ~${fmtBytes(d.ram_available_for_model)} RAM` : "";
    const un = $("#unsupportedNote");
    if (d.unsupported && d.unsupported.length) {
      un.textContent = "Nicht unterstützte OpenVINO-Ordner (keine openvino_model.xml, z. B. Bildmodelle): " + d.unsupported.join(", ");
      un.classList.remove("hidden");
    } else un.classList.add("hidden");

    // Offene Eingaben nicht zerstören: nur neu rendern, wenn kein Element fokussiert ist
    if (!force && list.contains(document.activeElement) && ["SELECT", "INPUT", "TEXTAREA"].includes(document.activeElement.tagName)) return;
    list.innerHTML = "";
    for (const m of models) list.appendChild(modelCard(m, engOf(m.id) || {}, d.availability[availKey(m)] || d.availability[m.format]));
    $("#unloadAllBtn").classList.toggle("hidden", engList().length < 2);
    if (all.length && !models.length) list.innerHTML = `<div class="empty small"><p>Kein Modell passt zu Suche/Filter.</p></div>`;
  }

  function modelCard(m, st, avail) {
    const prefs = modelPrefs(m.id);
    const isCur = st.model_id === m.id;  // st = Engine dieses Modells (falls geladen)
    const state = isCur ? st.state : null;
    const card = document.createElement("div");
    card.className = "card" + (state === "ready" ? " loaded" : state === "loading" ? " loading" : "") + (m.favorite ? " fav" : "");
    card.dataset.id = m.id;
    const devices = m.devices;
    let device = prefs.device;
    if (!device || !devices.includes(device) || (avail[device] && !avail[device].available)) {
      // Standard: immer die GPU, wenn sie verfügbar ist
      device = ["GPU", ...devices].find(x => devices.includes(x) && avail[x] && avail[x].available) || "CPU";
    }
    const maxCtx = m.context_max || 131072;
    const ctxOpts = CTX_OPTIONS.filter(c => c <= Math.max(maxCtx, 2048));
    const defCtx = device === "NPU" ? 4096 : 8192;
    let ctx = prefs["ctx_" + device] || Math.min(defCtx, ctxOpts[ctxOpts.length - 1]);

    const media = m.kind === "image" || m.kind === "video";
    const npuTag = m.format === "openvino" && !media && !m.vlm ? `<span class="tag ${m.npu === "good" ? "good" : m.npu === "bad" ? "bad" : "warn"}" title="${esc(m.npu_text)}">NPU: ${m.npu === "good" ? "geeignet" : m.npu === "bad" ? "ungeeignet" : m.npu === "ok" ? "möglich" : "?"}</span>` : "";
    const compat = devices.map(x => `<span class="tag ${avail[x] && avail[x].available ? "" : "bad"}" title="${esc(avail[x] && avail[x].reason || "")}">${x}</span>`).join("");
    const loadedTag = state === "ready" ? `<span class="tag good">● geladen auf ${esc(st.device)}</span>` :
      state === "loading" ? `<span class="tag warn"><span class="spinner"></span> lädt auf ${esc(st.device)} …</span>` :
        state === "error" ? `<span class="tag bad">Fehler beim Laden</span>` : "";

    card.innerHTML = `
      <div class="card-head">
        <div class="card-name">
          <button class="fav-btn ${m.favorite ? "on" : ""}" title="${m.favorite ? "Favorit – klicken zum Entfernen" : "Als Favorit markieren (steht dann immer oben und lässt sich im Chat direkt laden)"}">${m.favorite ? "★" : "☆"}</button>
          <div>
          <div class="card-title">${esc(m.name)}</div>
          <div class="card-sub">${esc(m.repo)}${m.parts > 1 ? ` · ${m.parts} Teildateien` : ""}${m.architecture ? " · " + esc(m.architecture) : ""}</div>
          </div>
        </div>
        <div class="note-wrap">
          <textarea class="model-note" rows="2" maxlength="4000" spellcheck="true" placeholder="📝 Eigene Notizen zu diesem Modell (z. B. gut für Code, schnell auf NPU …)">${esc(m.note || "")}</textarea>
          <span class="note-state"></span>
        </div>
        <span class="light ram-light ${m.ram_light.level}" title="Geschätzter Bedarf: ${fmtBytes(m.ram_need)}">${esc(m.ram_light.text)}</span>
      </div>
      <div class="tags">
        <span class="tag fmt-${m.format}">${m.format === "gguf" ? "GGUF" : "OpenVINO"}</span>
        ${m.kind === "image" ? `<span class="tag ${m.sd_supported === false ? "bad" : "good"}" title="Erzeugt Bilder aus einer Beschreibung – im Chat nutzbar. Mit angehängtem Bild auch Bild → Bild.">🎨 Text → Bild</span>` : ""}
        ${m.kind === "video" ? `<span class="tag ${m.sd_supported === false ? "bad" : "good"}" title="Erzeugt kurze Videos aus einer Beschreibung – im Chat nutzbar. Mit angehängtem Bild auch Bild → Video (je nach Modell).">🎬 Text → Video</span>` : ""}
        ${m.vlm ? '<span class="tag good" title="Versteht Bilder: im Chat mit 📎 ein Bild anhängen">Bilder verstehen</span>' : ""}
        ${m.sd_supported === false ? '<span class="tag bad" title="' + esc(m.sd_unsupported_text || "") + '">nicht unterstützt</span>' : ""}
        <span class="tag">${esc(m.quant)}</span>
        ${m.params ? `<span class="tag" title="Parameter (B = Milliarden)${m.params.approx ? " – geschätzt" : ""}">${fmtParams(m.params)}</span>` : ""}
        <span class="tag" title="Belegt auf der SSD${m.mmproj ? " (inkl. mmproj-Datei)" : ""}${(m.components || []).length ? " (ohne Zusatzdateien)" : ""}">💾 ${fmtBytes(m.disk || m.size)}</span>
        ${m.mmproj ? '<span class="tag good" title="Bildverständnis über mmproj-Datei">Bilder (mmproj)</span>' : ""}
        ${m.moe ? '<span class="tag" title="Mixture of Experts: pro Wort wird nur ein kleiner Teil des Modells gebraucht – ideal für den SSD-Modus">MoE</span>' : ""}
        ${m.context_max ? `<span class="tag">max. Kontext ${fmtNum(m.context_max)}</span>` : ""}
        ${npuTag}
        <span class="muted small-text" style="margin-left:6px">Geräte:</span>${compat}
        ${loadedTag}
        ${m.complete ? "" : '<span class="tag bad">unvollständig</span>'}
      </div>
      <div class="controls${media ? " media" : ""}">
        <label>Gerät
          <select class="dev">${devices.map(x => `<option value="${x}" ${x === device ? "selected" : ""} ${avail[x] && avail[x].available ? "" : "disabled"}>${x}${avail[x] && avail[x].available ? "" : " (nicht verfügbar)"}</option>`).join("")}</select>
        </label>
        <label class="${media ? "hidden" : ""}">Kontextgrösse
          <select class="ctx">${ctxOpts.map(c => `<option value="${c}" ${c === ctx ? "selected" : ""}>${fmtNum(c)}</option>`).join("")}</select>
        </label>
        <div class="extra"></div>
        <div class="btns">
          <button class="btn primary load">${state === "ready" ? "Neu laden" : "Laden"}</button>
          <button class="btn unload" ${isCur && state !== "idle" ? "" : "disabled"}>Entladen</button>
          <button class="btn bench" ${isCur && state === "ready" && !media ? "" : "disabled"} title="Misst die Geschwindigkeit mit einer kurzen Aufgabe (ca. 128 Tokens)">Tempo testen</button>
          <button class="btn danger del">Löschen</button>
        </div>
        <div class="ssd-slot"></div>
      </div>
      <div class="load-slot"></div>
      <div class="mstats"></div>
      <div class="reasons"></div>
      <div class="errslot"></div>`;
    renderStats(card, m);
    setTimeout(renderLoadBox, 0);

    const devSel = $(".dev", card), ctxSel = $(".ctx", card), extra = $(".extra", card), reasons = $(".reasons", card);
    const unavailable = devices.filter(x => avail[x] && !avail[x].available).map(x => `${x}: ${avail[x].reason}`);
    reasons.innerHTML = unavailable.map(r => `<div class="reason">⚠ ${esc(r)}</div>`).join("");

    const ssdOn = () => m.format === "gguf" && !media && modelPrefs(m.id).ssd === true;
    function renderExtra() {
      const dev = devSel.value;
      let html = "";
      if (m.format === "gguf" && !media && dev === "GPU" && !(ssdOn() && m.moe && modelPrefs(m.id).ssd_cpumoe !== false)) {
        const layers = (m.layers || 32) + 1;
        let ngl = prefs.ngl == null ? (ssdOn() ? 0 : layers) : Math.min(prefs.ngl, layers);
        html += `<div class="ngl-box">GPU-Layers: <b class="nglv">${ngl >= layers ? "alle" : ngl}</b> / ${layers}
          <input type="range" class="ngl" min="0" max="${layers}" value="${ngl}">
          <div class="hint">Die iGPU kann nur einen Teil des RAMs nutzen (meist ca. die Hälfte). Ist das Modell zu gross, weniger Layers wählen – der Rest läuft auf der CPU.</div></div>`;
      }
      if (m.sd_supported === false) {
        html += `<div class="ngl-box reason">⚠ ${esc(m.sd_unsupported_text || "Dieses Modell wird nicht unterstützt.")}</div>`;
      } else if (media) {
        const what = m.kind === "video" ? "🎬 Videomodell: Nach dem Laden im <b>Chat</b> beschreiben, was im Video passieren soll. Mit 📎 ein Startbild anhängen = Bild → Video (je nach Modell)."
          : "🎨 Bildmodell: Nach dem Laden im <b>Chat</b> beschreiben, was auf dem Bild sein soll. Mit 📎 ein Bild anhängen = Bild verändern (Bild → Bild).";
        const gpu = dev === "GPU" ? (m.format === "gguf" ? " Auf der GPU (Vulkan) meist deutlich schneller." : " Auf der GPU meist deutlich schneller; das erste Laden kompiliert das Modell (danach Cache).") : (m.kind === "video" ? " Auf der CPU sehr langsam – wenn möglich GPU wählen." : "");
        const miss = (m.components || []).filter(c => !c.present);
        const comp = miss.length ? `<div class="hint">Beim ersten Laden werden automatisch Zusatzdateien heruntergeladen (einmalig, ${fmtBytes(m.components_missing)}): ${miss.map(c => esc(c.label)).join(", ")}.</div>` : "";
        const eng = m.format === "gguf" ? `<div class="hint">Läuft mit stable-diffusion.cpp (wird beim ersten Mal automatisch geladen). ${m.kind === "video" ? "Das erste Video" : "Das erste Bild"} dauert länger (Modell wird dann geladen).</div>` : "";
        html += `<div class="ngl-box media-box">${what}${gpu}${comp}${eng}</div>`;
      }
      if (m.format === "openvino" && dev === "NPU") {
        html += `<div class="ngl-box ${m.npu === "bad" ? "reason" : ""}">${esc(m.npu_text)}. Der erste NPU-Start kompiliert das Modell (kann einige Minuten dauern), danach geht es dank Cache schneller.</div>`;
      }
      if (m.mmproj) {
        const on = prefs.mmproj !== false;
        html += `<label class="row gap small-text" style="margin-top:4px"><input type="checkbox" class="mm" ${on ? "checked" : ""}> Bildverständnis (mmproj, +${fmtBytes(m.mmproj_size)}) mitladen</label>`;
      }
      extra.innerHTML = html;
      const r = $(".ngl", extra);
      if (r) r.addEventListener("input", () => {
        const layers = +r.max;
        $(".nglv", extra).textContent = +r.value >= layers ? "alle" : r.value;
        setModelPref(m.id, "ngl", +r.value >= layers ? null : +r.value);
        prefs.ngl = +r.value >= layers ? null : +r.value;
      });
      const mm = $(".mm", extra);
      if (mm) mm.addEventListener("change", () => setModelPref(m.id, "mmproj", mm.checked));
      renderSsd();
    }

    // ---- SSD-Modus: Modelle, die grösser als der freie RAM sind
    function ssdEstimate() {
      if (!m.ssd) return null;
      const want = +ctxSel.value, keys = Object.keys(m.ssd).map(Number).sort((a, b) => a - b);
      const k = keys.find(c => c >= want) || keys[keys.length - 1];
      return m.ssd[k];
    }
    function renderSsd() {
      const slot = $(".ssd-slot", card);
      const light = $(".ram-light", card);
      if (m.format !== "gguf" || media) {
        slot.innerHTML = m.ram_light.level === "red" && !media ? `<div class="ssd-box muted small-text">Der SSD-Modus für grosse Modelle geht nur mit GGUF-Modellen – OpenVINO-Modelle müssen komplett in den RAM passen.</div>` : "";
        return;
      }
      const p = modelPrefs(m.id);
      const on = ssdOn(), est = ssdEstimate(), dev = devSel.value;
      const threads = navigator.hardwareConcurrency || 8;
      const tps = est ? (est.tps >= 10 ? Math.round(est.tps) : est.tps.toFixed(est.tps < 1 ? 2 : 1).replace(".", ",")) : "?";
      const cls = !est ? "" : !est.possible ? "bad" : est.speed === "ram" || est.speed === "ok" ? "good" : est.speed === "slow" ? "warn" : "bad";
      slot.innerHTML = `<div class="ssd-box ${on ? "on" : ""}">
        <label class="row gap"><input type="checkbox" class="ssd-on" ${on ? "checked" : ""}>
          <span><b>SSD-Modus</b> – für Modelle, die nicht in den RAM passen: Was keinen Platz hat, wird bei Bedarf von der SSD gelesen (langsamer).</span></label>
        ${m.ram_light.level === "red" && !on ? `<div class="reason">Dieses Modell passt nicht in den freien RAM – SSD-Modus empfohlen.</div>` : ""}
        ${on && est ? `<div class="ssd-est"><span class="tag ${cls}">ca. ${tps} Tokens/s</span> ${esc(est.label)}
            <span class="muted">· ${Math.round(est.in_ram * 100)} % des Modells bleiben im RAM · ${m.moe ? "MoE-Modell (gut geeignet)" : "dichtes Modell (jedes Wort braucht das ganze Modell)"}</span>
            <div class="hint">Grobe Schätzung für Kontext ${fmtNum(+ctxSel.value)} und den aktuell freien RAM. Die erste Antwort nach dem Laden dauert deutlich länger (die benötigten Teile kommen erst dann von der SSD), danach wird es schneller. Andere Programme schliessen hilft; ein kleinerer Kontext auch.</div></div>
          ${!m.moe && est.speed !== "ram" ? `<div class="reason">Hinweis: Bei diesem dichten Modell wird für jedes Wort fast das ganze Modell von der SSD gelesen. Viel schneller ist meist eine kleinere Quantisierung desselben Modells, die in den RAM passt (z. B. Q3_K_M oder IQ3 statt Q4) – unter „Modelle finden“.</div>` : ""}
          ${dev === "GPU" && !m.moe ? `<div class="reason">Tipp: Im SSD-Modus läuft ein dichtes Modell am besten auf der CPU – Layers auf der GPU belegen zusätzlich RAM.</div>` : ""}
          <details class="ssd-adv"><summary>Weitere Einstellungen</summary>
            <label class="row gap"><input type="checkbox" class="s-kv" ${p.ssd_kv !== false ? "checked" : ""}> KV-Cache komprimieren (8 Bit) – halbiert den Speicher für den Kontext, kaum Qualitätsverlust</label>
            <label class="row gap"><input type="checkbox" class="s-batch" ${p.ssd_batch !== false ? "checked" : ""}> Kleine Rechenpuffer – spart RAM, lange Texte werden etwas langsamer eingelesen</label>
            <label class="row gap"><input type="checkbox" class="s-warm" ${p.ssd_warmup ? "checked" : ""}> Modell beim Laden einmal vorab durchrechnen (Warmup) – Laden dauert länger, erste Antwort kommt schneller</label>
            ${m.moe ? `<label class="row gap"><input type="checkbox" class="s-moe" ${p.ssd_cpumoe !== false ? "checked" : ""}> Bei Gerät GPU: Experten auf CPU/SSD, alles andere auf der GPU (empfohlen für MoE)</label>` : ""}
            <label class="row gap">CPU-Threads <select class="s-thr"><option value="0">Automatisch</option>${Array.from({ length: threads }, (_, i) => i + 1).map(n => `<option value="${n}" ${+p.ssd_threads === n ? "selected" : ""}>${n}</option>`).join("")}</select>
              <span class="muted small-text">Automatisch ist meist am schnellsten.</span></label>
          </details>` : ""}
      </div>`;
      if (light) {
        if (on && est) { light.className = "light ram-light " + (cls === "good" ? "green" : cls === "warn" ? "yellow" : "red"); light.textContent = "SSD-Modus: " + est.label; }
        else { light.className = "light ram-light " + m.ram_light.level; light.textContent = m.ram_light.text; }
      }
      $(".ssd-on", slot).addEventListener("change", (ev) => { setModelPref(m.id, "ssd", ev.target.checked); renderExtra(); });
      const bind = (sel, key, fn) => { const el = $(sel, slot); if (el) el.addEventListener("change", () => { setModelPref(m.id, key, fn(el)); if (key === "ssd_cpumoe" || key === "ssd_kv") renderExtra(); }); };
      bind(".s-kv", "ssd_kv", el => el.checked); bind(".s-batch", "ssd_batch", el => el.checked);
      bind(".s-warm", "ssd_warmup", el => el.checked); bind(".s-moe", "ssd_cpumoe", el => el.checked);
      bind(".s-thr", "ssd_threads", el => +el.value);
    }
    renderExtra();

    devSel.addEventListener("change", () => {
      setModelPref(m.id, "device", devSel.value);
      const want = modelPrefs(m.id)["ctx_" + devSel.value] || (devSel.value === "NPU" ? 4096 : 8192);
      const opt = ctxOpts.includes(want) ? want : ctxOpts[ctxOpts.length - 1];
      ctxSel.value = String(opt);
      renderExtra();
    });
    ctxSel.addEventListener("change", () => { setModelPref(m.id, "ctx_" + devSel.value, +ctxSel.value); renderSsd(); });

    $(".load", card).addEventListener("click", async () => {
      const dev = devSel.value;
      const p = modelPrefs(m.id), ssd = ssdOn(), est = ssd ? ssdEstimate() : null;
      const others = engList().filter(x => x.model_id !== m.id && x.state !== "error");
      if (!ssd && m.ram_light.level === "red" && !confirmBox("Das Modell passt wahrscheinlich nicht in den freien Arbeitsspeicher." + (others.length ? `\n\nTipp: Ein anderes geladenes Modell entladen (${others.map(x => x.model_name).join(", ")}).` : "") + (m.format === "gguf" ? "\n\nTipp: Den SSD-Modus einschalten." : "") + "\n\nTrotzdem laden?")) return;
      if (ssd && est && !est.possible && !confirmBox("Selbst für den SSD-Modus ist gerade sehr wenig RAM frei. Andere Programme schliessen oder einen kleineren Kontext wählen.\n\nTrotzdem versuchen?")) return;
      if (ssd && est && est.speed === "crawl" && !confirmBox(`Geschätzt nur ca. ${est.tps.toString().replace(".", ",")} Tokens/s – eine Antwort kann viele Minuten dauern.\n\nTrotzdem laden?`)) return;
      const body = { id: m.id, device: dev, ctx: +ctxSel.value, mmproj: m.mmproj ? p.mmproj !== false : false };
      if (m.format === "gguf" && !media && dev === "GPU") { const r = $(".ngl", card); if (r && +r.value < +r.max) body.ngl = +r.value; }
      if (ssd) body.ssd = { enabled: true, kv_quant: p.ssd_kv !== false, small_batch: p.ssd_batch !== false, warmup: !!p.ssd_warmup, cpu_moe: p.ssd_cpumoe !== false, threads: +p.ssd_threads || 0 };
      try {
        await api("/api/models/load", { body });
        toast(`Lade ${m.name} auf ${dev}${ssd ? " im SSD-Modus" : ""}${others.length ? " (zusätzlich zu " + others.length + " geladenen)" : ""} …`);
        await pollStatus(); loadModels();
      } catch (e) { toast(e.message, "error"); }
    });
    // ---- Persönliche Notiz: speichert automatisch (kurz nach dem Tippen und beim Verlassen des Felds)
    const noteEl = $(".model-note", card), noteState = $(".note-state", card);
    let noteTimer = null, noteSaved = m.note || "";
    const saveNote = async () => {
      clearTimeout(noteTimer);
      const text = noteEl.value;
      if (text === noteSaved) return;
      noteState.textContent = "speichert …"; noteState.className = "note-state";
      try {
        const r = await api("/api/models/note", { body: { id: m.id, text } });
        noteSaved = text; m.note = r.note;
        if (noteEl.value === text) { noteState.textContent = "✓ gespeichert"; noteState.className = "note-state ok"; }
        setTimeout(() => { if (noteState.textContent === "✓ gespeichert") noteState.textContent = ""; }, 2000);
      } catch (e) { noteState.textContent = "nicht gespeichert"; noteState.className = "note-state bad"; toast(e.message, "error"); }
    };
    noteEl.addEventListener("input", () => { m.note = noteEl.value; clearTimeout(noteTimer); noteTimer = setTimeout(saveNote, 800); });
    noteEl.addEventListener("blur", saveNote);

    $(".fav-btn", card).addEventListener("click", async () => {
      try {
        const r = await api("/api/models/favorite", { body: { id: m.id, on: !m.favorite } });
        m.favorite = r.favorite;
        toast(r.favorite ? `★ ${m.name} ist jetzt ein Favorit.` : `${m.name} ist kein Favorit mehr.`, "ok");
        loadModels();
      } catch (e) { toast(e.message, "error"); }
    });
    $(".bench", card).addEventListener("click", async (ev) => {
      const b = ev.currentTarget; b.disabled = true; const t0 = b.textContent; b.textContent = "Test läuft …";
      try {
        const r = await api("/api/models/benchmark", { body: { id: m.id } });
        toast(r.tps ? `${m.name}: ${fmtTps(r.tps)} Tokens/s auf ${r.device} · ${r.ttft.toFixed(1).replace(".", ",")} s bis 1. Token` : "Test beendet, aber zu kurz für eine Messung.", "ok");
        loadModels();
      } catch (e) { toast(e.message, "error"); b.disabled = false; b.textContent = t0; }
    });
    $(".unload", card).addEventListener("click", async () => {
      try { await api("/api/models/unload", { body: { id: m.id } }); await pollStatus(); loadModels(); } catch (e) { toast(e.message, "error"); }
    });
    $(".del", card).addEventListener("click", async () => {
      if (!confirmBox(`Modell „${m.name}“ (${fmtBytes(m.size)}) wirklich von der Festplatte löschen?`)) return;
      try { await api("/api/models/delete", { body: { id: m.id } }); toast("Modell gelöscht.", "ok"); loadModels(); } catch (e) { toast(e.message, "error"); }
    });

    if (isCur && state === "error") {
      $(".errslot", card).innerHTML = `<div class="note err err-box"><b>${esc(st.error || "Fehler")}</b>
        ${st.error_detail ? `<details open><summary>Meldung aus dem Engine-Log</summary><pre>${esc(st.error_detail)}</pre></details>` : ""}
        <div class="small-text muted" style="margin-top:6px">Vollständiges Log: Einstellungen &amp; System → Live-Log → Engine</div></div>`;
    }
    return card;
  }
  $("#refreshModelsBtn").addEventListener("click", loadModels);
  $("#unloadAllBtn").addEventListener("click", async () => {
    if (!confirmBox(`Alle ${engList().length} geladenen Modelle entladen?`)) return;
    try { await api("/api/models/unload", { body: {} }); await pollStatus(); loadModels(); } catch (e) { toast(e.message, "error"); }
  });

  // Gemessene Geschwindigkeit pro Gerät (Durchschnitt aller Antworten, wird mit jeder Antwort genauer)
  const DEV_LABEL = (k) => k.replace("+SSD", " (SSD-Modus)");
  function renderStats(card, m) {
    const box = $(".mstats", card), st = m.stats || {};
    const devs = Object.entries(st.devices || {}).sort((a, b) => b[1].tps - a[1].tps);
    const used = st.last_used ? `zuletzt benutzt: ${new Date(st.last_used * 1000).toLocaleDateString("de-DE")}` : "noch nie benutzt";
    if (!devs.length) { box.innerHTML = `<span class="muted small-text">⚡ Noch keine Messung – die Geschwindigkeit wird bei jeder Chat-Antwort gemessen · ${used}</span>`; return; }
    box.innerHTML = devs.map(([k, v]) => `<span class="tps-pill" title="Durchschnitt aus ${v.n} Antwort(en) / ${fmtNum(v.tokens)} Tokens${v.tps_last ? ` · letzte Antwort: ${fmtTps(v.tps_last)} Tokens/s` : ""}${v.ptps_last ? ` · Prompt einlesen: ${fmtTps(v.ptps_last)} Tokens/s` : ""}">⚡ Ø <b>${fmtTps(v.tps)}</b> Tokens/s auf ${esc(DEV_LABEL(k))}
        <span class="muted">· ${v.n} Antwort${v.n === 1 ? "" : "en"}${v.ttft != null ? ` · ${v.ttft.toFixed(1).replace(".", ",")} s bis 1. Token` : ""}</span></span>`).join("") +
      `<span class="muted small-text">${used}</span> <a href="#" class="small-text reset-stats">Messung zurücksetzen</a>`;
    $(".reset-stats", box).addEventListener("click", async (ev) => {
      ev.preventDefault();
      if (!confirmBox(`Gemessene Geschwindigkeit von „${m.name}“ zurücksetzen?`)) return;
      try { await api("/api/models/stats/reset", { body: { id: m.id } }); loadModels(); } catch (e) { toast(e.message, "error"); }
    });
  }

  // ------------------------------------------------------------------ Hugging Face
  $$("#hubKind .subtab").forEach(b => b.addEventListener("click", () => {
    S.hubKind = b.dataset.kind;
    $$("#hubKind .subtab").forEach(x => x.classList.toggle("active", x === b));
    renderRecommended(); syncHubFilters(); doSearch();
  }));

  async function loadRecommended() {
    try { const d = await api("/api/hf/recommended"); S.recommended = d.items; S.recommendedLoaded = true; renderRecommended(); }
    catch (e) { $("#recommended").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
  }
  function renderRecommended() {
    const box = $("#recommended");
    const items = S.recommended.slice().sort((a, b) => (a.kind === S.hubKind ? 0 : 1) - (b.kind === S.hubKind ? 0 : 1));
    box.innerHTML = items.map((r, i) => `
      <div class="rec">
        <div class="row gap wrap"><b>${esc(r.title)}</b></div>
        <div class="tags" style="margin:0">
          <span class="tag fmt-${r.kind}">${r.kind === "gguf" ? "GGUF" : "OpenVINO"}</span>
          <span class="tag ${r.device === "NPU" ? "good" : ""}">${esc(r.device)}</span>
          <span class="tag">${esc(r.size_hint)}</span>${r.quant ? `<span class="tag">${esc(r.quant)}</span>` : ""}
        </div>
        <div class="why">${esc(r.why)}</div>
        <div class="muted small-text">${esc(r.repo)}</div>
        <button class="btn small primary" data-rec="${i}">Ansehen &amp; herunterladen</button>
      </div>`).join("");
    $$("button[data-rec]", box).forEach(b => b.addEventListener("click", () => {
      const r = items[+b.dataset.rec]; openRepo(r.repo, r.kind, r.quant);
    }));
  }

  $("#searchForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = $("#searchInput").value.trim();
    if (/huggingface\.co\/|hf\.co\//i.test(q)) { openLink(q); return; }  // Link ins Suchfeld eingefuegt
    doSearch();
  });
  $("#linkForm").addEventListener("submit", (e) => { e.preventDefault(); openLink($("#linkInput").value); });
  $("#linkInput").addEventListener("paste", () => setTimeout(() => { if ($("#linkInput").value.trim()) openLink($("#linkInput").value); }, 0));

  // ---- Link einfuegen: GGUF-/OpenVINO-Repo direkt oeffnen, Originalmodell -> Varianten anbieten
  async function openLink(text) {
    text = (text || "").trim();
    if (!text) { toast("Bitte einen Hugging-Face-Link einfügen."); return; }
    openModal("Link wird geprüft …", '<span class="spinner"></span> Lese Informationen von Hugging Face …');
    let d;
    try { d = await api(`/api/hf/resolve?url=${encodeURIComponent(text)}`); }
    catch (e) { $("#modalTitle").textContent = "Link nicht nutzbar"; $("#modalBody").innerHTML = `<div class="note err">${esc(e.message)}</div>`; return; }
    if (d.kinds.length === 1) { openRepo(d.repo, d.kinds[0], null, d.file); return; }
    if (d.kinds.length > 1) {
      openModal(d.repo, `<p>Dieses Repository enthält GGUF- <b>und</b> OpenVINO-Dateien. Welche Variante?</p>
        <div class="row gap"><button class="btn primary" data-k="gguf">GGUF (CPU/GPU)</button><button class="btn primary" data-k="openvino">OpenVINO (CPU/GPU/NPU)</button></div>`);
      $$("button[data-k]", $("#modalBody")).forEach(b => b.addEventListener("click", () => openRepo(d.repo, b.dataset.k, null, d.file)));
      return;
    }
    showVariants(d);
  }

  function showVariants(d) {
    const back = () => showVariants(d);
    const list = (items, kind) => {
      if (!items.length) {
        return `<div class="muted small-text">Keine ${kind === "gguf" ? "GGUF" : "OpenVINO"}-Version gefunden${kind === "openvino" ? " – bei sehr neuen Modellen erscheint sie oft erst später." : "."}</div>`;
      }
      return `<div class="result-list">` + items.map((v, i) => `
        <div class="result" data-kind="${kind}" data-i="${i}">
          <div class="name">${esc(v.id)}</div>
          ${v.trusted ? '<span class="tag good" title="Bekannter Anbieter umgewandelter Modelle">bekannter Anbieter</span>' : '<span class="tag" title="Community-Version (z. B. verändert/feinabgestimmt)">Community</span>'}
          ${v.npu_hint ? '<span class="tag good">NPU</span>' : ""}
          ${v.gated ? '<span class="tag warn">zugangsbeschränkt</span>' : ""}
          <span class="meta">⬇ ${fmtNum(v.downloads)}</span><span class="meta">♥ ${fmtNum(v.likes)}</span>
          <span class="meta">${fmtDate(v.lastModified)}</span>
        </div>`).join("") + `</div>`;
    };
    const vision = /image|vision|multimodal/i.test(d.pipeline);
    openModal(d.repo, `
      <div class="note warn">Dieses Repository enthält das <b>Originalmodell</b> (${fmtBytes(d.size)}${d.has_safetensors ? ", safetensors" : ""}).
        Das kann LocalAI nicht direkt ausführen. Wähle unten eine <b>umgewandelte Version</b> –
        danach siehst du die einzelnen Dateien (Quantisierungen) und wählst, was genau heruntergeladen wird.</div>
      ${vision ? '<p class="muted small-text">Das Modell versteht auch Bilder: Bei GGUF dazu die mmproj-Datei mitladen.</p>' : ""}
      <p class="muted small-text">Tipp: Versionen von bekannten Anbietern (unsloth, bartowski, ggml-org …) zuerst probieren.
        Für brandneue Modelle vorher unter Einstellungen „Engines aktualisieren“.</p>
      <h3 style="margin-top:14px">GGUF-Versionen <span class="muted small-text">(CPU / GPU)</span></h3>${list(d.derived.gguf, "gguf")}
      <h3 style="margin-top:16px">OpenVINO-Versionen <span class="muted small-text">(CPU / GPU / NPU)</span></h3>${list(d.derived.openvino, "openvino")}
      <p class="small-text" style="margin-top:12px"><a href="https://huggingface.co/${esc(d.repo)}" target="_blank" rel="noopener">Original auf huggingface.co ansehen ↗</a></p>`);
    $$(".result[data-kind]", $("#modalBody")).forEach(el => el.addEventListener("click", () => {
      const v = d.derived[el.dataset.kind][+el.dataset.i];
      openRepo(v.id, el.dataset.kind, "Q4_K_M", null, back);
    }));
  }
  // ---- Suche mit Filtern (werden im Browser gespeichert, je Format GGUF/OpenVINO gleich)
  const HF_DEFAULT = { type: "chat", pmin: "", pmax: "", arch: "", fit: "", trusted: "", author: "", license: "", min_ctx: "0", days: "0", min_dl: "0", ungated: false, npu: false };
  const HF_F = Object.assign({}, HF_DEFAULT);
  const HF_EL = { pmin: "#fPmin", pmax: "#fPmax", arch: "#fArch", fit: "#fFit", trusted: "#fTrusted", author: "#fAuthor", license: "#fLicense", min_ctx: "#fCtx", days: "#fDays", min_dl: "#fDl", ungated: "#fUngated", npu: "#fNpu" };
  const TYPES = [["chat", "Chat (Text + Bild → Text)"], ["text", "Text → Text"], ["vision", "Bild + Text → Text"], ["t2i", "Text → Bild"], ["i2i", "Bild → Bild"], ["video", "Video"], ["asr", "Sprache → Text"], ["tts", "Text → Sprache"], ["embed", "Einbettungen / Suche"], ["all", "Alle Typen"]];
  const P_CHIPS = [["", "4", "bis 4B"], ["4", "9", "4–9B"], ["9", "16", "9–16B"], ["16", "40", "16–40B"], ["40", "", "über 40B"]];
  const AUTHORS = { gguf: ["unsloth", "bartowski", "ggml-org", "lmstudio-community", "mradermacher", "Qwen", "google", "microsoft", "mistralai"], openvino: ["OpenVINO", "Intel", "llmware", "FluidInference"] };
  S.sort = $("#sortSelect").value = "downloads";
  let searchTimer = null, searchSeq = 0;
  const searchSoon = (ms) => { clearTimeout(searchTimer); searchTimer = setTimeout(doSearch, ms == null ? 350 : ms); };

  function syncHubFilters() {
    for (const k in HF_EL) { const el = $(HF_EL[k]); if (el.type === "checkbox") el.checked = !!HF_F[k]; else el.value = HF_F[k]; }
    $("#typeChips").innerHTML = TYPES.map(([k, l]) => `<button type="button" class="chip ${HF_F.type === k ? "active" : ""}" data-type="${k}">${l}</button>`).join("");
    $$("#typeChips .chip").forEach(b => b.addEventListener("click", () => { HF_F.type = b.dataset.type; saveHub(); syncHubFilters(); searchSoon(0); }));
    $("#pChips").innerHTML = P_CHIPS.map(([a, b, l], i) => `<button type="button" class="chip ${HF_F.pmin === a && HF_F.pmax === b ? "active" : ""}" data-i="${i}">${l}</button>`).join("");
    $$("#pChips .chip").forEach(b => b.addEventListener("click", (ev) => {
      ev.preventDefault();
      const [a, c] = P_CHIPS[+b.dataset.i];
      if (HF_F.pmin === a && HF_F.pmax === c) { HF_F.pmin = ""; HF_F.pmax = ""; } else { HF_F.pmin = a; HF_F.pmax = c; }
      saveHub(); syncHubFilters(); searchSoon(0);
    }));
    const ov = S.hubKind === "openvino";
    $$(".gguf-only").forEach(e => e.classList.toggle("hidden", ov));
    $$(".ov-only").forEach(e => e.classList.toggle("hidden", !ov));
    $("#authorList").innerHTML = AUTHORS[S.hubKind].map(a => `<option value="${a}">`).join("");
    const n = activeHubFilters().length;
    $("#filterCount").textContent = n; $("#filterCount").classList.toggle("hidden", !n);
  }
  function activeHubFilters() {
    const ov = S.hubKind === "openvino";
    return Object.keys(HF_EL).filter(k => {
      if (k === "min_ctx" && ov) return false;
      if (k === "npu" && !ov) return false;
      const v = HF_F[k];
      return v !== HF_DEFAULT[k] && v !== "" && v !== false;
    });
  }
  function saveHub() { /* Filter werden absichtlich nicht gespeichert (Neuladen = zurücksetzen) */ }
  for (const k in HF_EL) {
    const el = $(HF_EL[k]);
    el.addEventListener(el.type === "checkbox" || el.tagName === "SELECT" ? "change" : "input", () => {
      HF_F[k] = el.type === "checkbox" ? el.checked : el.value; saveHub(); syncHubFilters();
      searchSoon(el.tagName === "INPUT" && el.type !== "checkbox" ? 700 : 0);
    });
  }
  $("#filterToggle").addEventListener("click", () => { const p = $("#filterPanel"); p.classList.toggle("hidden"); });
  $("#fReset").addEventListener("click", () => { Object.assign(HF_F, HF_DEFAULT); saveHub(); syncHubFilters(); searchSoon(0); });
  $("#sortSelect").addEventListener("change", () => { S.sort = $("#sortSelect").value; searchSoon(0); });
  syncHubFilters();

  function searchUrl(cursor) {
    const kind = S.hubKind, ov = kind === "openvino";
    const qs = new URLSearchParams({ q: $("#searchInput").value.trim(), kind, sort: S.sort, type: HF_F.type });
    for (const k of activeHubFilters()) qs.set(k, HF_F[k] === true ? "true" : HF_F[k]);
    if (ov) qs.delete("min_ctx");
    if (cursor) qs.set("cursor", cursor);
    return "/api/hf/search?" + qs.toString();
  }

  function resultHtml(r, i) {
    const p = r.params;
    const fit = r.fit ? `<span class="light ${r.fit.level}" title="Geschätzt für ${esc(r.est_quant)}: ca. ${fmtBytes(r.est_size)}">${esc(r.est_quant)} ≈ ${fmtBytes(r.est_size)} · ${esc(r.fit.text)}</span>` : "";
    const ssd = r.ssd && r.fit && r.fit.level === "red" ? `<span class="tag ${r.ssd.speed === "ok" ? "good" : r.ssd.speed === "slow" ? "warn" : "bad"}" title="Geschätzte Geschwindigkeit im SSD-Modus">SSD-Modus: ~${fmtTps(r.ssd.tps)} Tokens/s</span>` : "";
    return `<div class="result" data-i="${i}">
      <div class="name">${esc(r.id)}</div>
      ${p ? `<span class="tag strong" title="Parameter (B = Milliarden)${p.approx ? " – geschätzt" : ""}">${fmtParams(p)}</span>` : ""}
      ${r.moe ? '<span class="tag" title="Mixture of Experts: pro Wort rechnet nur ein Teil des Modells – schnell und gut für den SSD-Modus">MoE</span>' : ""}
      ${r.image_ok && !r.chat_ok ? `<span class="tag good" title="Bildmodell – nach dem Download unter „Meine Modelle“ laden und im Chat Bilder erzeugen">🎨 ${esc(r.type_label)} · im Chat nutzbar</span>`
        : r.video_ok && !r.chat_ok ? `<span class="tag good" title="Videomodell – nach dem Download unter „Meine Modelle“ laden und im Chat kurze Videos erzeugen">🎬 ${esc(r.type_label)} · im Chat nutzbar</span>`
        : r.vision_ok ? `<span class="tag good" title="Versteht Bilder: im Chat mit 📎 ein Bild anhängen">👁 Bild + Text → Text · im Chat nutzbar</span>`
        : r.speech_ok ? `<span class="tag good" title="Spracherkennung – wird in Einstellungen & System → Spracheingabe verwendet (nicht unter Meine Modelle)">🎙 Spracheingabe</span>`
        : `<span class="tag ${r.chat_ok ? "" : "bad"}" title="${r.chat_ok ? "Im Chat nutzbar" : "Kein Chatmodell – kann mit LocalAI nicht im Chat genutzt werden"}">${esc(r.type_label)}${r.chat_ok ? "" : " · nicht im Chat nutzbar"}</span>`}
      ${r.ctx ? `<span class="tag" title="Maximale Kontextlänge">${r.ctx >= 1000000 ? Math.round(r.ctx / 1048576) + "M" : Math.round(r.ctx / 1024) + "k"} Kontext</span>` : ""}
      ${r.license ? `<span class="tag" title="Lizenz">${esc(r.license)}</span>` : ""}
      ${r.trusted ? '<span class="tag good" title="Bekannter Anbieter">bekannt</span>' : ""}
      ${r.gated ? '<span class="tag warn" title="Zugang auf huggingface.co anfordern + Token eintragen">zugangsbeschränkt</span>' : ""}
      ${r.npu_hint ? '<span class="tag good">NPU</span>' : ""}
      ${fit}${ssd}
      <span class="meta">⬇ ${fmtNum(r.downloads)}</span><span class="meta">♥ ${fmtNum(r.likes)}</span>
      <span class="meta" title="Zuletzt aktualisiert">${fmtDate(r.lastModified)}</span>
    </div>`;
  }

  async function doSearch(more) {
    S.searchedOnce = true;
    const seq = ++searchSeq, kind = S.hubKind;
    const cursor = more === true ? S.searchNext : null;
    if (!cursor) { S.searchResults = []; $("#searchResults").innerHTML = ""; }
    $("#moreBtn").classList.add("hidden");
    $("#searchStatus").innerHTML = '<span class="spinner"></span> Suche …';
    try {
      const d = await api(searchUrl(cursor));
      if (seq !== searchSeq) return;  // inzwischen neue Suche gestartet
      const seen = new Set(S.searchResults.map(r => r.id));
      S.searchResults = S.searchResults.concat(d.results.filter(r => !seen.has(r.id)));
      S.searchNext = d.next;
      const n = S.searchResults.length, f = activeHubFilters().length;
      $("#searchStatus").textContent = n ? `${n} Treffer${f ? ` (${f} Filter aktiv, ${fmtNum(d.scanned)} Modelle geprüft)` : ""}${d.next ? " – weitere mit „Weitere Treffer laden“" : ""}`
        : `Keine Treffer${f ? " – Filter lockern oder „Weitere Treffer laden“" : "."}`;
      $("#searchResults").innerHTML = S.searchResults.map(resultHtml).join("");
      $$(".result", $("#searchResults")).forEach(el => el.addEventListener("click", () => {
        const r = S.searchResults[+el.dataset.i];
        if (!r.chat_ok && !r.speech_ok && !r.image_ok && !r.video_ok && !confirmBox(`„${r.id}“ ist kein Chatmodell (${r.type_label}) und kann in LocalAI nicht im Chat genutzt werden.\n\nTrotzdem die Dateien ansehen?`)) return;
        openRepo(r.id, kind);
      }));
      $("#moreBtn").classList.toggle("hidden", !d.next);
    } catch (e) { if (seq === searchSeq) { $("#searchStatus").textContent = e.message; } }
  }
  $("#moreBtn").addEventListener("click", () => doSearch(true));

  function openModal(title, html, narrow) {
    $("#modalTitle").textContent = title; $("#modalBody").innerHTML = html;
    $("#modal .modal-box").classList.toggle("narrow", !!narrow);
    $("#modal").classList.remove("hidden");
  }
  function closeModal() { $("#modal").classList.add("hidden"); }
  $("#modalClose").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });

  async function openRepo(repo, kind, suggestQuant, fileHint, back) {
    openModal(repo, '<span class="spinner"></span> Lade Dateiliste …');
    let d;
    try { d = await api(`/api/hf/files?repo=${encodeURIComponent(repo)}&kind=${kind}`); }
    catch (e) { $("#modalBody").innerHTML = `<div class="note err">${esc(e.message)}</div>`; return; }
    const link = (back ? '<a href="#" id="backLink">← zurück zur Auswahl</a>' : "") +
      `<a href="https://huggingface.co/${esc(repo)}" target="_blank" rel="noopener">Auf huggingface.co ansehen ↗</a>`;
    let html = `<div class="row gap wrap" style="margin-bottom:10px">${link}
      <span class="muted small-text">⬇ ${fmtNum(d.downloads)} · ♥ ${fmtNum(d.likes)} · freier RAM für Modelle: ~${fmtBytes(d.ram_available)} von ${fmtBytes(d.ram_total)}</span></div>`;
    if (d.gated) html += `<div class="note warn">Dieses Modell ist zugangsbeschränkt. Auf huggingface.co Zugang anfordern ${d.has_token ? "(Token ist eingetragen)" : "und unter Einstellungen ein HF-Token eintragen"}.</div>`;
    if (!d.entries.length) { $("#modalBody").innerHTML = html + '<div class="note warn">Keine passenden Modelldateien gefunden.</div>'; return; }
    const md = d.media;
    if (md) {
      html += md.supported ? `<div class="note good-note">${md.mode === "video" ? "🎬 Videomodell" : "🎨 Bildmodell"} (${esc(md.label)}, läuft mit stable-diffusion.cpp): nach dem Download unter <b>Meine Modelle</b> laden (CPU oder GPU) und im <b>Chat</b> beschreiben, was ${md.mode === "video" ? "im Video passieren" : "auf dem Bild sein"} soll.${md.needs_image ? " Dieses Modell braucht ein Startbild (mit 📎 anhängen)." : ""}
          ${md.extra.length ? `<div class="small-text">Beim ersten Laden werden zusätzlich automatisch geladen: ${md.extra.map(esc).join(", ")} (ca. ${fmtBytes(md.extra_size)}, einmalig).</div>` : ""}</div>`
        : `<div class="note warn">${esc(md.text)}</div>`;
    }
    if (kind === "gguf") {
      if (d.mmproj.length) {
        html += `<div class="note"><label class="row gap"><input type="checkbox" id="mmCheck" checked> Bildverständnis-Datei (mmproj) mitladen:</label>
          <select id="mmSelect" style="margin-top:6px">${d.mmproj.map((x, i) => `<option value="${i}">${esc(x.label)} (${fmtBytes(x.size)})</option>`).join("")}</select>
          <div class="small-text muted">Wird nur für Bilder im Chat gebraucht.</div></div>`;
      }
      html += `<table class="files"><thead><tr><th>Quantisierung</th><th>Datei</th><th>Grösse</th><th>RAM</th><th></th></tr></thead><tbody>`;
      // Vorauswahl: Datei aus dem Link > gewuenschte Quantisierung > groesste Version, die gut in den RAM passt
      let sugIdx = -1, sugLabel = "empfohlen";
      if (fileHint) { sugIdx = d.entries.findIndex(e => e.files.includes(fileHint) || e.id === fileHint); sugLabel = "aus deinem Link"; }
      if (sugIdx < 0 && suggestQuant) sugIdx = d.entries.findIndex(e => !e.aux && e.quant === suggestQuant);
      if (sugIdx < 0) {
        for (const lvl of ["green", "yellow"]) {
          d.entries.forEach((e, i) => { if (!e.aux && e.complete && e.ram_light.level === lvl && (sugIdx < 0 || e.size > d.entries[sugIdx].size)) sugIdx = i; });
          if (sugIdx >= 0) { sugLabel = "passt am besten"; break; }
        }
      }
      if (sugIdx < 0 && !fileHint) html = html.replace('<table class="files">', '<div class="note warn">Keine Version dieses Modells passt gut in den freien Arbeitsspeicher. Kleinere Modelle (z. B. 4B–14B) laufen deutlich besser.</div><table class="files">');
      d.entries.forEach((e, i) => {
        const sug = i === sugIdx;
        html += `<tr class="${sug ? "suggested" : ""} ${e.aux ? "aux" : ""}"><td><b>${esc(e.quant)}</b>${sug ? ` <span class="tag good">${sugLabel}</span>` : ""}</td>
          <td class="small-text">${esc(e.name)}${e.parts > 1 ? ` <span class="tag">${e.parts} Teile${e.complete ? "" : " – unvollständig!"}</span>` : ""}
            ${e.aux ? '<div class="muted">Zusatzdatei (MTP/Draft) – kein eigenständiges Chatmodell</div>' : ""}</td>
          <td>${fmtBytes(e.size)}</td>
          <td>${e.aux ? "" : `<span class="light ${e.ram_light.level}" title="Geschätzter Bedarf ${fmtBytes(e.ram_need)}">${esc(e.ram_light.text)}</span>`}
            ${!e.aux && !md && e.ram_light.level === "red" && e.ssd ? `<div class="small-text ${e.ssd.possible && e.ssd.tps >= 1 ? "" : "muted"}">SSD-Modus: ca. ${e.ssd.tps >= 10 ? Math.round(e.ssd.tps) : String(e.ssd.tps).replace(".", ",")} Tokens/s – ${esc(e.ssd.label)}</div>` : ""}</td>
          <td>${e.aux ? "" : `<button class="btn small primary" data-e="${i}">Herunterladen</button>`}</td></tr>`;
      });
      html += "</tbody></table>";
      html += md ? `<p class="muted small-text">Tipp: Q4_0/Q4_K oder Q8_0 sind ein guter Kompromiss aus Qualität und Grösse. Der RAM-Bedarf enthält Textencoder und VAE.</p>`
        : `<p class="muted small-text">Tipp: Q4_K_M ist ein guter Kompromiss aus Qualität und Grösse. Für die GPU (Arc 140V) passen Modelle bis ca. 12–14 GB am besten.</p>`;
    } else {
      const e = d.entries[0];
      html += `<table class="files"><thead><tr><th>Modell</th><th>Quantisierung</th><th>Grösse</th><th>RAM</th><th>NPU</th><th></th></tr></thead><tbody>
        <tr><td><b>${esc(e.name)}</b><div class="small-text muted">${e.parts} Dateien (ganzes Repository)</div></td><td>${esc(e.quant)}</td><td>${fmtBytes(e.size)}</td>
        <td><span class="light ${e.ram_light.level}">${esc(e.ram_light.text)}</span></td>
        <td><span class="tag ${e.npu === "good" ? "good" : e.npu === "bad" ? "bad" : "warn"}">${esc(e.npu_text)}</span></td>
        <td><button class="btn small primary" data-e="0" ${e.supported ? "" : "disabled"}>Herunterladen</button></td></tr></tbody></table>
        ${e.supported ? "" : `<div class="note warn">${esc(e.unsupported_reason)}</div>`}
        ${e.speech ? `<div class="note good-note">🎙 Spracherkennungs-Modell: nach dem Download unter <b>Einstellungen &amp; System → Spracheingabe</b> auswählen (erscheint nicht unter „Meine Modelle“).</div>` : ""}
        ${e.video ? `<div class="note good-note">🎬 Videomodell: nach dem Download unter <b>Meine Modelle</b> laden (am besten GPU) und im <b>Chat</b> beschreiben, was im Video passieren soll. Mit angehängtem Bild auch Bild → Video.</div>` : ""}
        ${e.vision ? `<div class="note good-note">👁 Versteht Bilder: nach dem Download unter <b>Meine Modelle</b> laden und im <b>Chat</b> mit 📎 Bilder anhängen und Fragen dazu stellen.</div>` : ""}
        ${e.image ? `<div class="note good-note">🎨 Bildmodell: nach dem Download unter <b>Meine Modelle</b> laden (CPU oder GPU) und im <b>Chat</b> beschreiben, was auf dem Bild sein soll. Mit angehängtem Bild auch Bild → Bild.</div>` : ""}
        <p class="muted small-text">Für die NPU sind Modelle mit symmetrischer INT4-Quantisierung (meist „int4-cw“ im Namen) nötig. Andere OpenVINO-Modelle laufen auf CPU und GPU.</p>`;
    }
    $("#modalBody").innerHTML = html;
    const bl = $("#backLink");
    if (bl) bl.addEventListener("click", (ev) => { ev.preventDefault(); back(); });
    const sugRow = $("tr.suggested", $("#modalBody"));
    if (sugRow) sugRow.scrollIntoView({ block: "center" });
    $$("button[data-e]", $("#modalBody")).forEach(b => b.addEventListener("click", async () => {
      const e = d.entries[+b.dataset.e];
      const body = { repo, kind, label: kind === "gguf" ? `${repo} · ${e.quant}` : repo, files: [], total: e.size };
      if (kind === "gguf") {
        body.files = e.files.slice();
        const mc = $("#mmCheck");
        if (mc && mc.checked) { const mp = d.mmproj[+$("#mmSelect").value]; body.files.push(mp.file); body.total += mp.size; body.label += " + mmproj"; }
      } else body.files = null;
      if (e.ram_light.level === "red" && !confirmBox("Dieses Modell passt nicht komplett in den RAM dieses Laptops." + (kind === "gguf" && e.ssd ? `\n\nEs läuft nur im SSD-Modus (Schalter in „Meine Modelle“): geschätzt ca. ${String(e.ssd.tps).replace(".", ",")} Tokens/s – ${e.ssd.label}.` : "") + "\n\nTrotzdem herunterladen?")) return;
      try {
        await api("/api/downloads", { body });
        toast("Download gestartet: " + body.label, "ok");
        b.disabled = true; b.textContent = "In Warteschlange";
        pollDownloads();
      } catch (err) { toast(err.message, "error"); }
    }));
  }

  async function pollDownloads() {
    try {
      const d = await api("/api/downloads");
      S.downloads = d.jobs;
      for (const j of d.jobs) {
        const prev = S.prevDownloadStates[j.id];
        if (prev && prev !== j.state) {
          if (j.state === "done") { toast("Download fertig: " + j.label, "ok"); if (S.tab === "models") loadModels(); }
          if (j.state === "error") toast("Download fehlgeschlagen: " + j.label + "\n" + (j.error || ""), "error");
        }
        S.prevDownloadStates[j.id] = j.state;
      }
      renderDownloads();
    } catch (e) { /* still */ }
  }

  const DL_STATE = { queued: "In Warteschlange", running: "Lädt …", paused: "Pausiert", done: "Fertig", error: "Fehler", cancelled: "Abgebrochen" };
  function renderDownloads() {
    const box = $("#downloadsBox"), list = $("#downloadsList");
    box.classList.toggle("hidden", !S.downloads.length);
    list.innerHTML = S.downloads.map(j => {
      const pct = j.total ? Math.min(100, j.done / j.total * 100) : 0;
      const cls = j.state === "done" ? "done" : j.state === "error" ? "error" : j.state === "paused" || j.waiting ? "paused" : "";
      const btns = [];
      if (j.state === "running" || j.state === "queued") btns.push(`<button class="btn small" data-dl="pause" data-id="${j.id}">Pause</button>`);
      if (j.state === "paused" || j.state === "error") btns.push(`<button class="btn small primary" data-dl="resume" data-id="${j.id}">▶ ${j.state === "error" ? "Erneut versuchen" : "Fortsetzen"}</button>`);
      if (["running", "queued", "paused", "error"].includes(j.state)) btns.push(`<button class="btn small danger" data-dl="cancel" data-id="${j.id}">Abbrechen</button>`);
      else btns.push(`<span class="tag ${j.state === "done" ? "good" : ""}">${DL_STATE[j.state]}</span>`);
      const stateText = j.state === "running" && j.waiting ? "Wartet auf Verbindung …" : DL_STATE[j.state];
      return `<div class="dl">
        <div class="dl-head"><span class="dl-name">${esc(j.label)}</span><span class="dl-btns">${btns.join("")}</span></div>
        <div class="progress ${cls}"><div style="width:${j.state === "done" ? 100 : pct.toFixed(1)}%"></div></div>
        <div class="dl-info"><span>${stateText}</span>
          <span>${fmtBytes(j.done)} / ${fmtBytes(j.total)}</span><span>${pct.toFixed(1).replace(".", ",")} %</span>
          ${j.state === "running" && !j.waiting ? `<span>${fmtBytes(j.speed)}/s</span><span>Restzeit: ${fmtDur(j.eta)}</span>` : ""}
          ${j.state === "running" && j.waiting ? `<span style="color:var(--yellow)">${esc(j.waiting)}</span>` : ""}
          ${j.state === "paused" ? `<span class="muted">Bereits geladene Teile bleiben erhalten.</span>` : ""}
          ${j.error ? `<span style="color:var(--red)">${esc(j.error)}</span>` : ""}</div></div>`;
    }).join("");
    $$("button[data-dl]", list).forEach(b => b.addEventListener("click", async () => {
      const act = b.dataset.dl;
      if (act === "cancel" && !confirmBox("Download abbrechen? Bereits geladene Teile werden gelöscht.\n\nTipp: Mit „Pause“ bleiben sie erhalten.")) return;
      try { await api(`/api/downloads/${b.dataset.id}/${act}`, { body: {} }); pollDownloads(); } catch (e) { toast(e.message, "error"); }
    }));
  }
  $("#clearDownloadsBtn").addEventListener("click", async () => { await api("/api/downloads/clear", { body: {} }); pollDownloads(); });

  // ------------------------------------------------------------------ Chat
  // ---- Chats werden auf dem Server gespeichert (data/chats) – alle Geräte sehen dieselben Chats.
  // Geänderte Chats werden einzeln hochgeladen; alle paar Sekunden werden Änderungen anderer Geräte geholt.
  // Läuft in einem Chat gerade eine Antwort, wird er erst danach gespeichert (die fertige Antwort
  // schreibt der Server ohnehin selbst in den Chat).
  const chatKey = (c) => JSON.stringify(c, (k, v) => (k === "rev" || k === "updated") ? undefined : v);
  let flushTimer = null, saveWarned = false;
  function saveChats(c) {
    LS.set("activeChat", S.activeChat);
    if (c) S.dirty.add(c.id); else S.chats.forEach(x => S.dirty.add(x.id));
    clearTimeout(flushTimer); flushTimer = setTimeout(flushChats, 250);
  }
  async function putChat(c) {
    const key = chatKey(c);
    const r = await fetch(`/api/chats/${encodeURIComponent(c.id)}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: key });
    if (!r.ok) throw new Error("Fehler " + r.status);
    c.rev = (await r.json()).rev;
    S.synced[c.id] = key;
  }
  async function flushChats() {
    if (S.stopped) return;
    let failed = false;
    for (const id of Array.from(S.dirty)) {
      const c = S.chats.find(x => x.id === id);
      if (!c) { S.dirty.delete(id); continue; }
      if (S.gen[id]) continue;  // läuft gerade - später speichern
      S.dirty.delete(id);
      if (chatKey(c) === S.synced[id]) continue;
      try { await putChat(c); saveWarned = false; } catch (e) { S.dirty.add(id); failed = true; }
    }
    if (failed) {
      if (!saveWarned) { toast("Chat konnte nicht auf dem Laptop gespeichert werden – neuer Versuch läuft …", "error"); saveWarned = true; }
      clearTimeout(flushTimer); flushTimer = setTimeout(flushChats, 3000);
    }
  }
  async function deleteChatRemote(id) {
    S.dirty.delete(id); delete S.synced[id];
    try { await fetch(`/api/chats/${encodeURIComponent(id)}`, { method: "DELETE" }); } catch { toast("Löschen auf dem Laptop fehlgeschlagen.", "error"); }
  }
  // Änderungen der anderen Geräte holen
  let chatPolling = false;
  async function pollChats() {
    if (chatPolling || S.stopped) return;
    chatPolling = true;
    try {
      const r = await fetch(`/api/chats?since=${S.chatRev}&epoch=${encodeURIComponent(S.chatEpoch)}`);
      if (!r.ok) return;
      const d = await r.json();
      if (!S.chatsLoaded) await migrateLocalChats(d);
      applyChatChanges(d);
    } catch { /* Server kurz weg - beim nächsten Mal */ }
    finally { chatPolling = false; }
  }
  // Einmalig: Chats, die bisher nur in diesem Browser gespeichert waren, auf den Laptop übernehmen
  async function migrateLocalChats(d) {
    if (LS.get("chatsMigrated", false)) return;
    const local = LS.get("chats", []);
    if (Array.isArray(local) && local.length) {
      const r = await fetch("/api/chats/import", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ chats: local }) });
      if (!r.ok) throw new Error("Import fehlgeschlagen");
      const res = await r.json();
      if (res.added) {
        toast(`${res.added} Chat(s) aus diesem Browser auf dem Laptop gespeichert – sie sind jetzt auf allen Geräten sichtbar.`, "ok");
        const r2 = await fetch(`/api/chats?since=0`);  // inkl. der übernommenen Chats
        if (r2.ok) Object.assign(d, await r2.json());
      }
    }
    LS.set("chatsMigrated", true);
    try { localStorage.removeItem("localai.chats"); } catch { /* */ }
  }
  function applyChatChanges(d) {
    const active = currentChat(), activeKey = active ? chatKey(active) : null;
    let listChanged = !S.chatsLoaded;
    if (d.full) {
      const ids = new Set(d.chats.map(c => c.id));
      const before = S.chats.length;
      // lokal neu angelegt und noch nicht hochgeladen -> behalten
      S.chats = S.chats.filter(c => ids.has(c.id) || S.gen[c.id] || (S.dirty.has(c.id) && S.synced[c.id] === undefined));
      if (S.chats.length !== before) listChanged = true;
    }
    for (const sc of d.chats) {
      const i = S.chats.findIndex(c => c.id === sc.id);
      const lc = i >= 0 ? S.chats[i] : null;
      if (S.gen[sc.id]) continue;  // Antwort läuft hier gerade
      if (lc && S.dirty.has(sc.id) && chatKey(lc) !== S.synced[sc.id]) continue;  // eigene Änderung wird gleich gespeichert
      const key = chatKey(sc);
      S.synced[sc.id] = key;
      if (lc && chatKey(lc) === key) { lc.rev = sc.rev; continue; }
      if (i >= 0) S.chats[i] = sc; else S.chats.push(sc);
      listChanged = true;
    }
    for (const id of d.deleted || []) {
      const i = S.chats.findIndex(c => c.id === id);
      S.selectedChats.delete(id);
      if (i < 0) continue;
      if (S.gen[id]) abortGen(S.gen[id]);
      S.chats.splice(i, 1); delete S.synced[id]; S.dirty.delete(id);
      listChanged = true;
    }
    S.chatRev = d.rev; S.chatEpoch = d.epoch;
    if (listChanged) S.chats.sort((a, b) => (b.created || 0) - (a.created || 0));
    if (S.activeChat && !S.chats.some(c => c.id === S.activeChat)) S.activeChat = S.chats[0] ? S.chats[0].id : null;
    if (!S.activeChat && S.chats[0]) S.activeChat = S.chats[0].id;
    S.chatsLoaded = true;
    if (listChanged) renderChatList();
    const now = currentChat();
    if (listChanged && (now !== active || (now && chatKey(now) !== activeKey))) renderMessages();
    followRunningJobs();
  }
  const TOUCH = window.matchMedia("(pointer: coarse)").matches && !window.matchMedia("(pointer: fine)").matches;
  function currentChat() { return S.chats.find(c => c.id === S.activeChat) || null; }
  const visibleChats = () => S.chats.filter(c => !window.LAI_profileFilter || window.LAI_profileFilter(c));
  function newChat(opts) {
    const c = { id: "c" + Date.now().toString(36), title: "Neuer Chat", created: Date.now(), messages: [] };
    const cur = currentChat();
    c.assistant = (opts && opts.assistant) || LS.get("lastAssistant", "standard");
    if (opts && opts.folder) c.folder = opts.folder;
    if (window.LAI_profileId) c.profile = window.LAI_profileId();
    if (cur && cur.compare && !cur.messages.length) c.compare = cur.compare;
    S.chats.unshift(c); S.activeChat = c.id; saveChats(c); renderChatList(); renderMessages();
    if (!TOUCH) $("#input").focus();
    return c;
  }
  $("#newChatBtn").addEventListener("click", () => {
    if (S.chatSelecting) setChatSelection(false);
    const cur = currentChat();
    if (cur && !cur.messages.length) { closeChatList(); if (!TOUCH) $("#input").focus(); return; }  // schon ein leerer Chat offen
    newChat(); closeChatList();
  });
  // Handy: Chat-Liste ist eingeklappt und wird über den Knopf oben links geöffnet
  function closeChatList() { $(".chat-layout").classList.remove("list-open"); }
  $("#chatListBtn").addEventListener("click", () => $(".chat-layout").classList.toggle("list-open"));

  // ---- Kleines Menü (… an Chats und Nachrichten)
  function openMenu(anchor, items) {
    closeMenu();
    const m = document.createElement("div");
    m.className = "menu"; m.id = "popMenu";
    m.innerHTML = items.map((it, i) => it === "-" ? "<hr>" : `<button type="button" data-i="${i}" class="${it.danger ? "danger" : ""}">${it.icon ? ic(it.icon, "sm") : ""}<span>${esc(it.label)}</span></button>`).join("");
    document.body.appendChild(m);
    const r = anchor.getBoundingClientRect(), mw = m.offsetWidth, mh = m.offsetHeight;
    m.style.left = Math.max(8, Math.min(r.right - mw, innerWidth - mw - 8)) + "px";
    m.style.top = (r.bottom + 4 + mh > innerHeight ? Math.max(8, r.top - mh - 4) : r.bottom + 4) + "px";
    m.addEventListener("click", (ev) => {
      const b = ev.target.closest("button[data-i]"); if (!b) return;
      closeMenu(); items[+b.dataset.i].run();
    });
    setTimeout(() => document.addEventListener("click", closeMenuOutside, true), 0);
  }
  function closeMenuOutside(ev) { if (!ev.target.closest("#popMenu")) closeMenu(); }
  function closeMenu() { const m = $("#popMenu"); if (m) m.remove(); document.removeEventListener("click", closeMenuOutside, true); }
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeMenu(); });

  // ---- Chat-Liste: angeheftet, Ordner, übrige Chats; Suche über alle Chats
  const folderOpen = LS.get("folderOpen", {});
  function folders() {
    const set = new Set(LS.get("folders", []));
    visibleChats().forEach(c => { if (c.folder) set.add(c.folder); });
    return [...set].sort((a, b) => a.localeCompare(b, "de"));
  }
  function matchingChats() {
    const q = ($("#chatSearch").value || "").trim().toLowerCase();
    return visibleChats().filter(c => !q || c.title.toLowerCase().includes(q) ||
      c.messages.some(m => searchText(m).toLowerCase().includes(q)));
  }
  function updateChatSelection() {
    const visible = new Set(S.chats.map(c => c.id));
    for (const id of S.selectedChats) if (!visible.has(id)) S.selectedChats.delete(id);
    const matches = matchingChats(), chosen = matches.filter(c => S.selectedChats.has(c.id));
    $("#selectAllChats").checked = !!matches.length && chosen.length === matches.length;
    $("#selectAllChats").indeterminate = chosen.length > 0 && chosen.length < matches.length;
    $("#selectAllChats").disabled = !matches.length;
    $("#selectAllChatsLabel").textContent = ($("#chatSearch").value || "").trim() ? "Treffer auswählen" : "Alle auswählen";
    $("#selectedChatCount").textContent = `${S.selectedChats.size} ausgewählt`;
    $("#moveSelectedChats").disabled = !S.selectedChats.size;
    $("#deleteSelectedChats").disabled = !S.selectedChats.size;
  }
  function setChatSelection(on) {
    S.chatSelecting = on && S.chatsLoaded;
    if (!on) S.selectedChats.clear();
    closeMenu();
    renderChatList();
  }
  function toggleChatSelection(id) {
    if (S.selectedChats.has(id)) S.selectedChats.delete(id); else S.selectedChats.add(id);
    renderChatList();
  }
  function chatItemHtml(c, extra) {
    const selected = S.chatSelecting && S.selectedChats.has(c.id);
    return `<div class="chat-item ${c.id === S.activeChat && !S.chatSelecting ? "active" : ""} ${selected ? "selected" : ""}" data-id="${c.id}" ${S.chatSelecting ? `role="checkbox" aria-checked="${selected}" tabindex="0"` : ""}>
        ${S.chatSelecting ? `<input class="chat-check" type="checkbox" tabindex="-1" aria-label="Chat „${esc(c.title)}“ auswählen" ${selected ? "checked" : ""}>` : ""}
        ${c.pinned ? `<span class="pin">${ic("pin", "sm")}</span>` : ""}
        <span class="t" title="${esc(c.title)}">${S.gen[c.id] ? '<span class="spinner" title="Antwort läuft"></span> ' : ""}${esc(c.title)}</span>
        <button data-act="menu" title="Mehr …" aria-label="Aktionen für ${esc(c.title)}">${ic("ellipsis", "sm")}</button>
      </div>${extra || ""}`;
  }
  function searchText(m) {
    if (m.kind === "compare") return (m.answers || []).map(a => a.content || "").join(" ");
    return [m.content || "", m.prompt || ""].join(" ");
  }
  function renderChatList() {
    const box = $("#chatList");
    if (S.chatSelecting && S.chatsLoaded && !S.chats.length) S.chatSelecting = false;
    box.classList.toggle("selecting", S.chatSelecting);
    $("#selectChatsBtn").classList.toggle("hidden", S.chatSelecting || !S.chats.length);
    $("#chatSelectionBar").classList.toggle("hidden", !S.chatSelecting);
    if (!S.chatsLoaded) { box.innerHTML = '<div class="muted small-text" style="padding:6px"><span class="spinner"></span> Chats werden geladen …</div>'; return; }
    const q = ($("#chatSearch").value || "").trim().toLowerCase();
    const list = visibleChats();
    updateChatSelection();
    if (q) {
      const hits = [];
      for (const c of list) {
        let snip = "";
        if (!c.title.toLowerCase().includes(q)) {
          const m = c.messages.find(x => searchText(x).toLowerCase().includes(q));
          if (!m) continue;
          const t = searchText(m), k = t.toLowerCase().indexOf(q);
          snip = (k > 30 ? "…" : "") + t.slice(Math.max(0, k - 30), k + q.length + 50).replace(/\s+/g, " ");
        }
        hits.push(chatItemHtml(c, snip ? `<div class="chat-hit" data-id="${c.id}">${hl(snip, q)}</div>` : ""));
      }
      box.innerHTML = hits.length ? `<div class="chat-group">${hits.length} Treffer</div>` + hits.join("") : '<div class="muted small-text" style="padding:8px">Nichts gefunden.</div>';
      return;
    }
    const pinned = list.filter(c => c.pinned);
    const fl = folders();
    let html = "";
    if (pinned.length) html += `<div class="chat-group">${ic("pin", "sm")} Angeheftet</div>` + pinned.map(c => chatItemHtml(c)).join("");
    for (const f of fl) {
      const items = list.filter(c => c.folder === f && !c.pinned);
      const open = folderOpen[f] !== false;
      html += `<div class="chat-group folder" data-folder="${esc(f)}">${ic(open ? "folder-open" : "folder", "sm")} <span class="fname">${esc(f)}</span> <span class="muted">${items.length}</span>
        <button type="button" data-fact="menu" title="Ordner …">${ic("ellipsis", "sm")}</button></div>`;
      if (open) html += items.map(c => chatItemHtml(c)).join("") || '<div class="muted small-text" style="padding:2px 10px 6px">leer – Chats über „…“ oder die Mehrfachauswahl hierher verschieben</div>';
    }
    const rest = list.filter(c => !c.pinned && !c.folder);
    if (rest.length) html += (pinned.length || fl.length ? `<div class="chat-group">${ic("message-square", "sm")} Chats</div>` : "") + rest.map(c => chatItemHtml(c)).join("");
    box.innerHTML = html || '<div class="muted small-text" style="padding:6px">Noch keine Chats.</div>';
  }
  function hl(text, q) {
    const t = esc(text), k = text.toLowerCase().indexOf(q);
    if (k < 0) return t;
    return esc(text.slice(0, k)) + "<mark>" + esc(text.slice(k, k + q.length)) + "</mark>" + esc(text.slice(k + q.length));
  }
  $("#chatSearch").addEventListener("input", renderChatList);
  $("#chatSearch").addEventListener("keydown", (ev) => { if (ev.key === "Escape") { $("#chatSearch").value = ""; renderChatList(); } });
  $("#selectChatsBtn").addEventListener("click", () => setChatSelection(true));
  $("#cancelChatSelection").addEventListener("click", () => setChatSelection(false));
  $("#selectAllChats").addEventListener("change", (ev) => {
    const on = ev.target.checked;
    matchingChats().forEach(c => { if (on) S.selectedChats.add(c.id); else S.selectedChats.delete(c.id); });
    renderChatList();
  });
  $("#moveSelectedChats").addEventListener("click", () => {
    const selected = S.chats.filter(c => S.selectedChats.has(c.id));
    if (selected.length) moveChatsToFolder(selected);
  });
  $("#deleteSelectedChats").addEventListener("click", () => {
    const selected = S.chats.filter(c => S.selectedChats.has(c.id));
    if (selected.length) deleteChats(selected);
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && S.chatSelecting && $("#modal").classList.contains("hidden")) setChatSelection(false);
  });

  function openChat(id, query) {
    S.activeChat = id; LS.set("activeChat", id); renderChatList(); renderMessages(); closeChatList();
    if (query) {  // Suchtreffer anzeigen
      const q = query.toLowerCase();
      const el = $$("#messages .msg").find(n => n.textContent.toLowerCase().includes(q));
      if (el) { el.scrollIntoView({ block: "center" }); el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 2200); }
    }
  }
  $("#chatList").addEventListener("click", (ev) => {
    const fh = ev.target.closest(".chat-group.folder");
    if (fh) {
      const f = fh.dataset.folder;
      if (ev.target.closest("[data-fact]")) { folderMenu(ev.target.closest("[data-fact]"), f); return; }
      folderOpen[f] = folderOpen[f] === false; LS.set("folderOpen", folderOpen); renderChatList(); return;
    }
    const hit = ev.target.closest(".chat-hit");
    const el = hit ? $(`.chat-item[data-id="${hit.dataset.id}"]`, $("#chatList")) : ev.target.closest(".chat-item");
    if (!el) return;
    const id = el.dataset.id, c = S.chats.find(x => x.id === id);
    if (!c) return;
    if (S.chatSelecting) { toggleChatSelection(id); return; }
    const btn = ev.target.closest("button[data-act]");
    if (btn) { chatMenu(btn, c); return; }
    openChat(id, ($("#chatSearch").value || "").trim());
  });
  $("#chatList").addEventListener("keydown", (ev) => {
    if (!S.chatSelecting || (ev.key !== " " && ev.key !== "Enter")) return;
    const el = ev.target.closest(".chat-item");
    if (el && S.chats.some(c => c.id === el.dataset.id)) { ev.preventDefault(); toggleChatSelection(el.dataset.id); }
  });

  function renameChat(c) {
    const t = window.prompt("Neuer Name für den Chat:", c.title);
    if (t && t.trim()) { c.title = t.trim().slice(0, 80); saveChats(c); renderChatList(); renderMessages(); }
  }
  function deleteChat(c) {
    deleteChats([c]);
  }
  function chatMedia(chats) {
    const media = new Set();
    const walk = (msgs) => (msgs || []).forEach(m => {
      if (m.image_url || m.video_url) media.add(m.image_url || m.video_url);
      (m.images || []).forEach(x => { if (x && x.url) media.add(x.url); });
      (m.vers || []).forEach(v => { if (v) { if (v.m && (v.m.image_url || v.m.video_url)) media.add(v.m.image_url || v.m.video_url); walk(v.tail); } });
    });
    chats.forEach(c => walk(c.messages));
    return [...media];
  }
  function deleteChats(chats) {
    const question = chats.length === 1 ? `Chat „${chats[0].title}“ löschen?` :
      `${chats.length} Chats wirklich löschen? Das kann nicht rückgängig gemacht werden.`;
    if (!confirmBox(question)) return;
    const ids = new Set(chats.map(c => c.id));
    for (const id of ids) {
      if (S.gen[id]) { stopGeneration(id); abortGen(S.gen[id]); }
      S.selectedChats.delete(id);
      deleteChatRemote(id);
    }
    const media = chatMedia(chats);
    if (media.length) api("/api/images/delete", { body: { names: media } }).catch(() => {});
    S.chats = S.chats.filter(c => !ids.has(c.id));
    if (ids.has(S.activeChat)) S.activeChat = visibleChats()[0] ? visibleChats()[0].id : null;
    if (S.chatsLoaded && !S.chats.length) S.chatSelecting = false;
    LS.set("activeChat", S.activeChat); renderChatList(); renderMessages();
    if (chats.length > 1) toast(`${chats.length} Chats gelöscht.`, "ok");
  }
  function moveToFolder(c) {
    const fl = folders();
    const body = `<p class="muted small-text">Ordner wählen oder neuen Namen eingeben:</p>
      <div class="folder-pick">${fl.map(f => `<button type="button" class="chip ${c.folder === f ? "active" : ""}" data-f="${esc(f)}">${ic("folder", "sm")} ${esc(f)}</button>`).join("")}
      ${c.folder ? `<button type="button" class="chip" data-f="">${ic("x", "sm")} Aus dem Ordner nehmen</button>` : ""}</div>
      <form class="search-row" id="folderForm" style="margin-top:12px"><input id="folderName" placeholder="Neuer Ordner, z. B. Arbeit" autocomplete="off"><button class="btn primary">Verschieben</button></form>`;
    openModal(`„${c.title}“ in Ordner verschieben`, body, true);
    const set = (f) => { if (f) c.folder = f; else delete c.folder; if (f) { folderOpen[f] = true; LS.set("folderOpen", folderOpen); } saveChats(c); renderChatList(); closeModal(); };
    $$("#modalBody [data-f]").forEach(b => b.addEventListener("click", () => set(b.dataset.f)));
    $("#folderForm").addEventListener("submit", (ev) => { ev.preventDefault(); const f = $("#folderName").value.trim().slice(0, 40); if (f) set(f); });
    setTimeout(() => $("#folderName").focus(), 50);
  }
  function moveChatsToFolder(chats) {
    const fl = folders(), sameFolder = chats.every(c => c.folder === chats[0].folder);
    const body = `<p class="muted small-text">${chats.length} Chats in einen bestehenden oder neuen Ordner verschieben:</p>
      <div class="folder-pick">${fl.map(f => `<button type="button" class="chip ${sameFolder && chats[0].folder === f ? "active" : ""}" data-f="${esc(f)}">${ic("folder", "sm")} ${esc(f)}</button>`).join("")}
      <button type="button" class="chip" data-f="">${ic("x", "sm")} Ohne Ordner</button></div>
      <form class="search-row" id="folderForm" style="margin-top:12px"><input id="folderName" placeholder="Neuer Ordner, z. B. Arbeit" autocomplete="off" maxlength="40"><button class="btn primary">Verschieben</button></form>`;
    openModal(`${chats.length} Chats verschieben`, body, true);
    const set = (f) => {
      if (f) {
        const custom = LS.get("folders", []);
        if (!custom.includes(f)) custom.push(f);
        LS.set("folders", custom);
        folderOpen[f] = true; LS.set("folderOpen", folderOpen);
      }
      chats.forEach(c => { if (f) c.folder = f; else delete c.folder; saveChats(c); });
      if ($("#chatSearch").value) { $("#chatSearch").value = ""; }
      setChatSelection(false);
      closeModal();
      toast(f ? `${chats.length} Chats nach „${f}“ verschoben.` : `${chats.length} Chats aus dem Ordner genommen.`, "ok");
    };
    $$("#modalBody [data-f]").forEach(b => b.addEventListener("click", () => set(b.dataset.f)));
    $("#folderForm").addEventListener("submit", (ev) => { ev.preventDefault(); const f = $("#folderName").value.trim().slice(0, 40); if (f) set(f); });
    setTimeout(() => $("#folderName").focus(), 50);
  }
  function chatMenu(anchor, c) {
    openMenu(anchor, [
      { icon: "pencil", label: "Umbenennen", run: () => renameChat(c) },
      { icon: c.pinned ? "pin-off" : "pin", label: c.pinned ? "Lösen" : "Anheften", run: () => { c.pinned = !c.pinned; if (!c.pinned) delete c.pinned; saveChats(c); renderChatList(); } },
      { icon: "folder", label: c.folder ? "Ordner ändern …" : "In Ordner verschieben …", run: () => moveToFolder(c) },
      "-",
      { icon: "file-down", label: "Exportieren: Markdown", run: () => exportChat(c, "md") },
      { icon: "file-text", label: "Exportieren: Word", run: () => exportChat(c, "docx") },
      { icon: "file-down", label: "Exportieren: PDF (Drucken)", run: () => exportChat(c, "pdf") },
      "-",
      { icon: "trash-2", label: "Löschen", danger: true, run: () => deleteChat(c) },
    ]);
  }
  function folderMenu(anchor, f) {
    openMenu(anchor, [
      { icon: "square-pen", label: "Neuer Chat in diesem Ordner", run: () => { newChat({ folder: f }); closeChatList(); } },
      { icon: "pencil", label: "Ordner umbenennen", run: () => {
        const n = (window.prompt("Neuer Name für den Ordner:", f) || "").trim().slice(0, 40);
        if (!n || n === f) return;
        S.chats.forEach(c => { if (c.folder === f) { c.folder = n; saveChats(c); } });
        LS.set("folders", LS.get("folders", []).map(x => x === f ? n : x)); renderChatList();
      } },
      { icon: "trash-2", label: "Ordner auflösen (Chats bleiben)", danger: true, run: () => {
        S.chats.forEach(c => { if (c.folder === f) { delete c.folder; saveChats(c); } });
        LS.set("folders", LS.get("folders", []).filter(x => x !== f)); renderChatList();
      } },
    ]);
  }
  $("#newFolderBtn").addEventListener("click", () => {
    const n = (window.prompt("Name des neuen Ordners:") || "").trim().slice(0, 40);
    if (!n) return;
    const fl = LS.get("folders", []); if (!fl.includes(n)) fl.push(n); LS.set("folders", fl);
    folderOpen[n] = true; LS.set("folderOpen", folderOpen); renderChatList();
    toast(`Ordner „${n}“ angelegt – Chats über „…“ → „In Ordner verschieben“ hineinlegen.`, "ok");
  });

  function splitThink(text) {
    // Alle <think>...</think>-Blöcke aus dem Antworttext herauslösen (z. B. Qwen3 über OpenVINO).
    // Mit Werkzeugen entsteht pro Runde ein eigener Denkblock (vor und nach der Websuche), deshalb nicht nur am Anfang.
    let rest = text || "", open = false;
    const parts = [];
    // Denkblock wurde schon in der Vorlage geöffnet: erstes </think> ohne <think> davor
    const c0 = rest.indexOf("</think>");
    if (c0 >= 0 && !rest.slice(0, c0).includes("<think>")) { parts.push(rest.slice(0, c0)); rest = rest.slice(c0 + 8); }
    for (;;) {
      const i = rest.indexOf("<think>");
      if (i < 0) break;
      const j = rest.indexOf("</think>", i + 7);
      if (j < 0) { parts.push(rest.slice(i + 7)); rest = rest.slice(0, i); open = true; break; }
      parts.push(rest.slice(i + 7, j));
      rest = rest.slice(0, i) + rest.slice(j + 8);
    }
    // Ein angefangenes "<think" am Ende des Streams noch nicht als Text anzeigen
    const tail = rest.match(/<\/?t?h?i?n?k?$/);
    if (tail && open === false && /<\/?t[hink]*$|<\/?$/.test(rest)) rest = rest.slice(0, tail.index);
    const think = parts.map(x => x.trim()).filter(Boolean).join("\n\n");
    return { think, rest: rest.replace(/^\s+/, ""), open };
  }

  // ---- Schnellbefehle (/übersetzen, /zusammenfassen …)
  const CMDS = [
    { c: "übersetzen", d: "Text übersetzen – z. B. /übersetzen französisch …", arg: true, p: (t, a) => `Übersetze den folgenden Text ${langTarget(a)}. Gib nur die Übersetzung aus, ohne Erklärungen.\n\n${t}` },
    { c: "zusammenfassen", d: "Kurz zusammenfassen", p: (t) => `Fasse den folgenden Text kurz und klar zusammen. Nenne die wichtigsten Punkte.\n\n${t}` },
    { c: "korrigieren", d: "Rechtschreibung und Grammatik korrigieren", p: (t) => `Korrigiere Rechtschreibung, Grammatik und Zeichensetzung im folgenden Text (Schweizer Schreibweise, „ss“ statt „ß“). Gib nur den korrigierten Text aus.\n\n${t}` },
    { c: "erklären", d: "Einfach erklären", p: (t) => `Erkläre einfach und verständlich, mit einem Beispiel:\n\n${t}` },
    { c: "stichpunkte", d: "In Stichpunkte umwandeln", p: (t) => `Fasse den folgenden Text in prägnanten Stichpunkten zusammen.\n\n${t}` },
    { c: "kürzer", d: "Kürzer formulieren", p: (t) => `Formuliere den folgenden Text deutlich kürzer, ohne Wichtiges wegzulassen. Gib nur den neuen Text aus.\n\n${t}` },
    { c: "formell", d: "Höflich und formell umformulieren", p: (t) => `Formuliere den folgenden Text höflich und formell um. Gib nur den neuen Text aus.\n\n${t}` },
    { c: "locker", d: "Locker und freundlich umformulieren", p: (t) => `Formuliere den folgenden Text locker und freundlich um. Gib nur den neuen Text aus.\n\n${t}` },
    { c: "email", d: "Aus Stichworten eine E-Mail schreiben", p: (t) => `Schreibe aus den folgenden Stichworten eine gut formulierte E-Mail mit Betreffzeile.\n\n${t}` },
    { c: "merken", d: "Etwas im Gedächtnis speichern – z. B. /merken Ich heisse Anna", local: true },
    { c: "neu", d: "Neuen Chat beginnen", local: true },
  ];
  const LANGS = { englisch: "Englische", deutsch: "Deutsche", französisch: "Französische", franzoesisch: "Französische", italienisch: "Italienische", spanisch: "Spanische", portugiesisch: "Portugiesische", niederländisch: "Niederländische", russisch: "Russische", türkisch: "Türkische", polnisch: "Polnische", chinesisch: "Chinesische", japanisch: "Japanische", arabisch: "Arabische", ukrainisch: "Ukrainische", schweizerdeutsch: "Schweizerdeutsche", griechisch: "Griechische", schwedisch: "Schwedische", koreanisch: "Koreanische" };
  function langTarget(a) {
    if (!a) return "ins Englische (ist er schon Englisch: ins Deutsche)";
    const k = a.toLowerCase();
    return LANGS[k] ? `ins ${LANGS[k]}` : `in die Sprache „${a}“`;
  }
  function parseCmd(text) {
    const m = text.match(/^\/([\wäöüÄÖÜ]+)(?:[ \t]+([\s\S]*))?$/);
    if (!m) return null;
    const cmd = CMDS.find(x => x.c === m[1].toLowerCase());
    if (!cmd) return null;
    let rest = (m[2] || "").trim(), arg = "";
    if (cmd.arg) {
      const w = rest.match(/^([\wäöüÄÖÜ-]+)(?:[ \t:]+|\n|$)([\s\S]*)$/);
      if (w && LANGS[w[1].toLowerCase()]) { arg = w[1]; rest = w[2].trim(); }
    }
    return { cmd, arg, rest };
  }
  function cmdPrompt(m, prev) {
    const cmd = CMDS.find(x => x.c === m.cmd);
    if (!cmd || !cmd.p) return m.content;
    return cmd.p(m.content || prev || "", m.cmdArg || "");
  }

  // ---- Versionen: Nachricht bearbeiten oder Antwort neu erzeugen legt eine neue Version an; man kann blättern.
  function snapMsg(m) { const o = {}; for (const k in m) if (k !== "vers" && k !== "vi") o[k] = m[k]; return JSON.parse(JSON.stringify(o)); }
  function newVersion(c, i, fields) {
    const m = c.messages[i];
    const cur = { m: snapMsg(m), tail: c.messages.slice(i + 1) };
    if (!m.vers) { m.vers = [cur]; m.vi = 0; } else m.vers[m.vi] = cur;
    c.messages.length = i + 1;
    for (const k of Object.keys(m)) if (k !== "vers" && k !== "vi") delete m[k];
    Object.assign(m, fields);
    m.vers.push(null); m.vi = m.vers.length - 1;
    return m;
  }
  function switchVersion(c, i, k) {
    const m = c.messages[i];
    if (!m.vers || k < 0 || k >= m.vers.length || k === m.vi || !m.vers[k]) return;
    m.vers[m.vi] = { m: snapMsg(m), tail: c.messages.slice(i + 1) };
    const v = m.vers[k];
    for (const key of Object.keys(m)) if (key !== "vers" && key !== "vi") delete m[key];
    Object.assign(m, JSON.parse(JSON.stringify(v.m)));
    c.messages.length = i + 1; c.messages.push(...v.tail);
    m.vi = k;
    saveChats(c); renderMessages();
  }
  function verNav(m, i) {
    if (!m.vers || m.vers.length < 2) return "";
    return `<span class="vnav"><button type="button" data-act="vprev" data-i="${i}" title="Vorherige Version" ${m.vi ? "" : "disabled"}>${ic("chevron-left", "sm")}</button>
      <span class="ver">${m.vi + 1} / ${m.vers.length}</span>
      <button type="button" data-act="vnext" data-i="${i}" title="Nächste Version" ${m.vi < m.vers.length - 1 ? "" : "disabled"}>${ic("chevron-right", "sm")}</button></span>`;
  }

  function statsHtml(msg, noModel) {
    if (!msg.stats) return msg.stopped ? `<div class="stats"><span>${msg.interrupted ? "(unterbrochen – der Server wurde neu gestartet)" : "(gestoppt)"}</span></div>` : "";
    const s = msg.stats;
    return `<div class="stats">${s.ttft != null ? `<span title="Zeit bis zum ersten Wort">${ic("clock", "sm")} ${s.ttft.toFixed(2).replace(".", ",")} s</span>` : ""}
      ${s.tps ? `<span title="Geschwindigkeit">${ic("zap", "sm")} ${s.tps.toFixed(1).replace(".", ",")} Tokens/s</span>` : ""}<span>${fmtNum(s.tokens)} Tokens</span>
      ${msg.model && !noModel ? `<span>${esc(msg.model)}</span>` : ""}${msg.stopped ? "<span>(gestoppt)</span>" : ""}</div>`;
  }
  function toolHint(t) {
    // Kurzer Hinweis in der Kopfzeile: Suchbegriff bzw. Adresse
    let a = t.args;
    if (typeof a === "string") { try { a = JSON.parse(a); } catch (e) { a = {}; } }
    const v = a && (t.name === "web_search" ? a.query : t.name === "fetch_page" ? a.url : "");
    return v ? `: „${esc(String(v).slice(0, 80))}“` : "";
  }
  function answerBody(msg, streaming) {
    const sp = splitThink(msg.content || "");
    const think = (msg.reasoning || "") + sp.think;
    const thinkOpen = streaming && (!sp.rest || sp.open);
    const thinkHtml = think.trim() ? `<details class="think" ${thinkOpen ? "open" : ""}><summary>Gedankengang${thinkOpen ? " …" : ""}</summary><div class="think-body">${esc(think.trim())}</div></details>` : "";
    const tools = (msg.tools || []).map(t => `<details class="tool-call"><summary>${ic(TOOL_ICONS[t.name] || "wrench", "sm")} ${esc(TOOL_NAMES[t.name] || t.name)}${toolHint(t)}${t.error ? " – Fehler" : ""}</summary><pre>${esc(typeof t.args === "string" ? t.args : JSON.stringify(t.args || {}, null, 1))}\n→ ${esc(String(t.error || t.result || "").slice(0, 4000))}</pre></details>`).join("");
    const files = (msg.files_out || []).map(f => {
      const image = /\.(?:png|jpe?g|gif|webp|bmp)$/i.test(f.name || "");
      return `<a class="file-out${image ? " preview" : ""}" href="${esc(f.url)}" download="${esc(f.name)}">${image
        ? `<img class="file-preview" src="${esc(f.url)}" alt="${esc(f.name)}">` : ic("file-down")}<span>${esc(f.name)}</span><span class="muted small-text">${fmtBytes(f.size)}</span></a>`;
    }).join("");
    const srcs = msg.sources || [];
    const src = srcs.length ? `<div class="sources"><span class="sources-title">${ic("library-big", "sm")} Quellen</span>${srcs.map((x, k) => x.url
      ? `<a class="source" href="${esc(x.url)}" target="_blank" rel="noopener noreferrer" title="${esc(x.snippet || x.url)}">[${k + 1}] ${esc(x.title || x.url)}</a>`
      : `<button type="button" class="source" ${srcAttrs(x, k)}>${srcs.length > 1 ? `<b>${k + 1}</b>` : ic("file-text", "sm")}<span>${esc(x.title || x.file || "Quelle")}${x.page ? `<span class="muted">, ${esc(x.unit === "Folie" ? "Folie" : "S.")} ${x.page}</span>` : ""}</span></button>`).join("")}</div>` : "";
    let body = window.renderMarkdown(sp.rest);
    if (srcs.length && body) body = citeify(body, srcs);
    const prog = streaming && msg.progress && !sp.rest ? `<div class="img-progress small"><span class="spinner"></span> ${esc(msg.progress.stage || "Arbeitet …")}${msg.progress.total ? `<div class="bar"><span style="width:${Math.round(100 * msg.progress.step / msg.progress.total)}%"></span></div>` : ""}</div>` : "";
    return `${tools}${thinkHtml}${prog}${body || (streaming ? "" : "<i class='muted'>(leere Antwort)</i>")}${files}${src}`;
  }
  // Quellen (Wissen/Websuche): Daten für das Fenster mit dem Auszug
  function srcAttrs(x, k) {
    return `data-src="${k + 1}" data-file="${esc(x.file || x.title || "")}" data-cid="${esc(x.cid || "")}" data-did="${esc(x.did || "")}" data-page="${esc(x.page || "")}" data-unit="${esc(x.unit || "")}" data-snip="${esc(x.snippet || "")}" title="${esc((x.snippet || "").slice(0, 300))}"`;
  }
  // [1], [2][3] im Antworttext → anklickbare Verweise (nicht in Code)
  function citeify(html, srcs) {
    let inCode = 0;
    return html.split(/(<[^>]+>)/).map(part => {
      if (part.startsWith("<")) {
        if (/^<(pre|code)\b/i.test(part)) inCode++;
        else if (/^<\/(pre|code)>/i.test(part)) inCode = Math.max(0, inCode - 1);
        return part;
      }
      if (inCode) return part;
      return part.replace(/\[(\d{1,2})\]/g, (m, n) => {
        const x = srcs[+n - 1];
        if (!x) return m;
        if (x.url) return `<a class="cite cite-link" href="${esc(x.url)}" target="_blank" rel="noopener noreferrer" title="${esc(x.title || x.url)}">${n}</a>`;
        return `<button type="button" class="cite" ${srcAttrs(x, +n - 1)}>${n}</button>`;
      });
    }).join("");
  }
  const TOOL_NAMES = { calculator: "Rechner", datetime: "Datum & Zeit", convert_units: "Einheiten umrechnen", web_search: "Websuche", fetch_page: "Webseite lesen", run_python: "Python ausführen", create_file: "Datei erstellen", search_documents: "Dokumente durchsuchen", remember: "Gedächtnis" };
  const TOOL_ICONS = { calculator: "calculator", datetime: "clock", convert_units: "sliders-horizontal", web_search: "globe", fetch_page: "globe", run_python: "terminal", create_file: "file-down", search_documents: "library-big", remember: "brain" };

  function msgActions(m, i, kind) {
    const b = (act, icon, title, label) => `<button type="button" data-act="${act}" data-i="${i}" title="${title}">${ic(icon, "sm")}${label ? `<span>${label}</span>` : ""}</button>`;
    if (kind === "user") return `<div class="msg-actions">${verNav(m, i)}${b("copy", "copy", "Kopieren")}${b("edit", "pencil", "Bearbeiten und neu senden")}</div>`;
    if (kind === "image") return `<div class="msg-actions">${verNav(m, i)}${b("regen", "refresh-cw", "Neues Bild mit derselben Beschreibung")}</div>`;
    return `<div class="msg-actions">${verNav(m, i)}${b("copy", "copy", "Antwort kopieren")}${b("regen", "refresh-cw", "Antwort neu erzeugen")}${b("speak", "volume-2", "Vorlesen")}${b("amenu", "ellipsis", "Mehr: exportieren …")}</div>`;
  }

  function msgHtml(msg, streaming, i) {
    const attrs = i != null ? ` data-i="${i}"` : "";
    const live = streaming || !!msg.job;
    if (msg.role === "user") {
      const imgs = msgImages(msg);
      const img = imgs.length ? `<div class="msg-imgs">${imgs.map(u => `<img src="${u}" alt="Bild">`).join("")}</div>` : "";
      const files = (msg.files || []).length ? `<div class="msg-files">${msg.files.map(f => `<span class="msg-file" title="${esc(fmtNum(f.chars || (f.text || "").length))} Zeichen${f.truncated ? " (gekürzt)" : ""}">${ic("file-text", "sm")} ${esc(f.name)}</span>`).join("")}</div>` : "";
      const cmd = msg.cmd ? `<span class="cmd-chip">/${esc(msg.cmd)}${msg.cmdArg ? " " + esc(msg.cmdArg) : ""}</span>${msg.content ? " " : `<span class="muted"> (auf die vorherige Antwort)</span>`}` : "";
      return `<div class="msg user has-actions"${attrs}><div class="ubody">${img}${files}${cmd}${esc(msg.content)}</div>${i != null ? msgActions(msg, i, "user") : ""}</div>`;
    }
    if (msg.kind === "image") return imageMsgHtml(msg, live, attrs, i != null && !live ? msgActions(msg, i, "image") : "");
    if (msg.kind === "compare") {
      const cols = (msg.answers || []).map((a, k) => {
        const on = (msg.pick || 0) === k, alive = !!a.job;
        return `<div class="cmp-col ${on ? "picked" : ""}"><div class="compare-head">${ic("cpu", "sm")} ${esc(a.model || "Modell")}
          ${!alive && msg.answers.length > 1 ? `<button type="button" class="pick-btn" data-act="pick" data-i="${i}" data-k="${k}" title="Diese Antwort für den weiteren Chat verwenden">${on ? ic("circle-check", "sm") + " gewählt" : "übernehmen"}</button>` : ""}</div>
          <div class="msg assistant ${a.error ? "error" : ""}"><div class="body md ${alive ? "cursor" : ""}">${answerBody(a, alive)}</div>${statsHtml(a, true)}</div></div>`;
      }).join("");
      return `<div class="msg compare-row"${attrs}>${cols}</div>`;
    }
    const sum = msg.summary ? `<div class="sum-head">${ic("archive", "sm")} Zusammenfassung des bisherigen Chats – ab hier arbeitet das Modell mit dieser Zusammenfassung statt mit den Nachrichten darüber.</div>` : "";
    return `<div class="msg assistant ${msg.error ? "error" : ""} ${msg.summary ? "summary" : ""}"${attrs}>${sum}<div class="body md ${live ? "cursor" : ""}">${answerBody(msg, live)}</div>${statsHtml(msg)}${i != null && !live ? msgActions(msg, i, "answer") : ""}</div>`;
  }

  function imageMsgHtml(msg, streaming, attrs, actions) {
    let inner = "";
    if (msg.video_url) {
      const mt = msg.image_meta || {};
      const ext = msg.video_url.split(".").pop();
      const fname = "localai-" + (msg.prompt || "video").toLowerCase().replace(/[^a-z0-9äöü]+/g, "-").replace(/^-|-$/g, "").slice(0, 40) + (mt.seed != null ? "-" + mt.seed : "") + "." + ext;
      const media = ext === "webp" ? `<img class="gen-img" src="${esc(msg.video_url)}" alt="${esc(msg.prompt || "Video")}">`
        : `<video class="gen-video" src="${esc(msg.video_url)}" controls loop autoplay muted playsinline></video>`;
      inner = `${media}<div class="gen-img-actions"><a href="${esc(msg.video_url)}" download="${esc(fname)}">${ic("download", "sm")} Speichern</a><a href="#" class="img-tools" data-video="1" data-url="${esc(msg.video_url)}" title="Flüssiger machen oder hochskalieren">${ic("wand-sparkles", "sm")} Bearbeiten</a>${mt.seed != null ? `<a href="#" class="reuse-seed" data-seed="${mt.seed}" title="Seed übernehmen: gleiche Beschreibung ergibt wieder dieses Video">${ic("refresh-cw", "sm")} Seed ${mt.seed} übernehmen</a>` : ""}</div>`;
    } else if (msg.image_url) {
      const list = msg.images && msg.images.filter(Boolean).length > 1 ? msg.images.filter(Boolean) : [{ url: msg.image_url, meta: msg.image_meta || {} }];
      const one = (x) => {
        const mt = x.meta || {};
        const fname = "localai-" + (msg.prompt || "bild").toLowerCase().replace(/[^a-z0-9äöü]+/g, "-").replace(/^-|-$/g, "").slice(0, 40) + (mt.seed != null ? "-" + mt.seed : "") + ".png";
        return `<figure class="gen-fig"><a href="${esc(x.url)}" target="_blank" rel="noopener" title="In voller Grösse öffnen"><img class="gen-img" src="${esc(x.url)}" alt="${esc(msg.prompt || "Bild")}" loading="lazy" onerror="this.replaceWith(Object.assign(document.createElement('i'),{className:'muted',textContent:'(Bild nicht mehr vorhanden)'}))"></a>
        <div class="gen-img-actions"><a href="${esc(x.url)}" download="${esc(fname)}">${ic("download", "sm")} Speichern</a><a href="#" class="img-tools" data-url="${esc(x.url)}" title="Hochskalieren, Gesichter, Freistellen, Neu malen, Erweitern, Animieren …">${ic("wand-sparkles", "sm")} Bearbeiten</a>${mt.seed != null ? `<a href="#" class="reuse-seed" data-seed="${mt.seed}" title="Seed übernehmen: gleiche Beschreibung ergibt wieder dieses Bild – kleine Änderungen an der Beschreibung ergeben ähnliche Bilder">${ic("refresh-cw", "sm")} Seed ${mt.seed}</a>` : ""}</div></figure>`;
      };
      const pending = streaming && msg.progress ? `<div class="img-progress small"><span class="spinner"></span> ${esc(msg.progress.stage || "weitere Bilder …")}</div>` : "";
      inner = list.length > 1 ? `<div class="gen-grid">${list.map(one).join("")}</div>${pending}` : one(list[0]) + pending;
    } else if (msg.error) {
      inner = window.renderMarkdown(msg.content || "**Fehler**");
    } else if (streaming || msg.job) {
      const p = msg.progress;
      const pct = p && p.total ? Math.round(100 * p.step / p.total) : 0;
      const txt = p && p.stage ? p.stage : p && p.total ? `Schritt ${p.step} von ${p.total}` : "Beschreibung wird verarbeitet …";
      inner = `<div class="img-progress"><div class="img-placeholder"></div><div><span class="spinner"></span> ${msg.video ? "Video" : "Bild"} wird erzeugt … ${esc(txt)}</div><div class="bar"><span style="width:${pct}%"></span></div></div>`;
    } else {
      inner = `<i class="muted">${msg.stopped ? `(gestoppt – ${msg.video ? "kein Video" : "kein Bild"} erzeugt)` : msg.video ? "(kein Video)" : "(kein Bild)"}</i>`;
    }
    const mt = msg.image_meta || {};
    const parts = [];
    const done = msg.image_url || msg.video_url;
    if (done && mt.width) parts.push(`${mt.width} × ${mt.height}`);
    if (msg.video_url && mt.frames) parts.push(`${mt.frames} Bilder${mt.fps ? ` · ${String((mt.frames / mt.fps).toFixed(1)).replace(".", ",")} s Video` : ""}`);
    if (done && mt.steps) parts.push(`${mt.steps} Schritte`);
    if (done && mt.seconds != null) parts.push(`⏱ ${String(mt.seconds).replace(".", ",")} s`);
    if (mt.i2i) parts.push(msg.video ? "Bild → Video" : "Bild → Bild");
    if (msg.model) parts.push(esc(msg.model));
    const stats = parts.length && !streaming ? `<div class="stats">${parts.map(x => `<span>${x}</span>`).join("")}</div>` : "";
    return `<div class="msg assistant ${msg.error ? "error" : ""}"${attrs || ""}><div class="body">${inner}</div>${stats}${actions || ""}</div>`;
  }
  // „Bearbeiten“ unter einem erzeugten Bild: Bildwerkzeuge mit diesem Bild öffnen
  $("#messages").addEventListener("click", (ev) => {
    const a = ev.target.closest && ev.target.closest(".img-tools");
    if (!a) return;
    ev.preventDefault();
    const name = a.dataset.url.split("/").pop(), it = { name, url: a.dataset.url, video: !!a.dataset.video };
    const tools = a.dataset.video ? [["interpolate", "film", "Flüssiger machen (Zwischenbilder)"], ["video_upscale", "video", "Video hochskalieren"]] : [["upscale", "image-upscale", "Hochskalieren"], ["faces", "scan-face", "Gesichter verbessern"], ["background", "scissors", "Hintergrund entfernen"],
      ["ocr", "scan-text", "Text erkennen"], ["inpaint", "paintbrush", "Bereich neu malen"], ["outpaint", "expand", "Bild erweitern"], ["variation", "layers-2", "Varianten"], ["animate", "clapperboard", "Animieren"]];
    openMenu(a, tools.map(([id, icon, label]) => ({ icon, label, run: () => window.LAI_images && window.LAI_images.openTool(id, it) })));
  });
  // „Seed übernehmen“ unter einem erzeugten Bild
  $("#messages").addEventListener("click", (ev) => {
    const a = ev.target.closest && ev.target.closest(".reuse-seed");
    if (!a) return;
    ev.preventDefault();
    $("#imgSeed").value = a.dataset.seed;
    toast(`Seed ${a.dataset.seed} übernommen – gleiche Beschreibung ergibt das gleiche Bild. Feld leeren für neue Bilder.`, "ok");
  });

  function renderMessages() {
    const c = currentChat();
    $("#chatTitle").textContent = c ? c.title : "Chat";
    if (window.LAI_knowledge) window.LAI_knowledge.renderBar(c);
    const box = $("#messages");
    if (!c || !c.messages.length) {
      const list = S.assistants.length ? S.assistants : [];
      const cur = c ? c.assistant || "standard" : LS.get("lastAssistant", "standard");
      box.innerHTML = `<div class="empty chat-empty">${ic("sparkles", "hero")}<h3>Worüber möchtest du sprechen?</h3>
        <p>Wähle einen Assistenten oder schreibe einfach los. Tipp: <code>/</code> zeigt Schnellbefehle.</p>
        <div class="asst-cards">${list.map(a => `<button type="button" class="asst-card ${a.id === cur ? "active" : ""}" data-asst="${esc(a.id)}"><span class="ai">${esc(a.icon || "💬")}</span><b>${esc(a.name)}</b><span>${esc(a.description || "")}</span></button>`).join("")}</div></div>`;
    } else {
      let sumAt = -1;
      c.messages.forEach((m, k) => { if (m.summary && !m.error && !m.job) sumAt = k; });
      box.innerHTML = c.messages.map((m, k) => (k < sumAt ? msgHtml(m, false, k).replace('class="msg ', 'class="msg dim ') : msgHtml(m, false, k))).join("");
    }
    box.scrollTop = box.scrollHeight;
    window.enhanceRich(box);
    updateChatAvailability();
    renderAssistantPicker();
    renderCompareBar();
  }

  // ---- Aktionen an Nachrichten (Kopieren, Bearbeiten, Neu erzeugen, Versionen, Export …)
  function copyText(text) {
    const ok = () => toast("Kopiert.", "ok");
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(ok, () => fallbackCopy(text, ok));
    else fallbackCopy(text, ok);
  }
  function fallbackCopy(text, done) {
    const ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { toast("Kopieren nicht möglich.", "error"); }
    ta.remove();
  }
  $("#messages").addEventListener("click", (ev) => {
    const card = ev.target.closest(".asst-card");
    if (card) { setChatAssistant(card.dataset.asst); return; }
    const b = ev.target.closest("button[data-act]");
    if (!b) return;
    const c = currentChat(); if (!c) return;
    const i = +b.dataset.i, m = c.messages[i]; if (!m) return;
    const act = b.dataset.act;
    if (act === "copy") return copyText(m.role === "user" ? m.content : splitThink(m.content || "").rest);
    if (S.gen[c.id] && act !== "speak" && act !== "amenu") { toast("Bitte warten, bis die Antwort fertig ist (oder stoppen).", "error"); return; }
    if (act === "vprev") return switchVersion(c, i, m.vi - 1);
    if (act === "vnext") return switchVersion(c, i, m.vi + 1);
    if (act === "edit") return editMessage(c, i, b.closest(".msg"));
    if (act === "regen") return regenerate(c, i);
    if (act === "pick") { m.pick = +b.dataset.k; saveChats(c); renderMessages(); return; }
    if (act === "speak") { if (window.LAI_speak) window.LAI_speak(splitThink(m.content || "").rest, b); else toast("Vorlesen ist noch nicht eingerichtet.", "error"); return; }
    if (act === "amenu") {
      const q = c.messages.slice(0, i).reverse().find(x => x.role === "user");
      const pair = q ? [q, m] : [m];
      openMenu(b, [
        { icon: "copy", label: "Als Markdown kopieren", run: () => copyText(splitThink(m.content || "").rest) },
        { icon: "file-down", label: "Exportieren: Markdown", run: () => exportChat(c, "md", pair) },
        { icon: "file-text", label: "Exportieren: Word", run: () => exportChat(c, "docx", pair) },
        { icon: "file-down", label: "Exportieren: PDF (Drucken)", run: () => exportChat(c, "pdf", pair) },
        "-",
        { icon: "brain", label: "Etwas daraus merken …", run: () => rememberDialog(splitThink(m.content || "").rest.slice(0, 200)) },
      ]);
    }
  });

  function editMessage(c, i, node) {
    const m = c.messages[i];
    const ta = document.createElement("div");
    ta.className = "msg user msg-edit";
    ta.innerHTML = `<textarea rows="3"></textarea><div class="row gap"><button type="button" class="btn small" data-x="cancel">Abbrechen</button>
      <button type="button" class="btn small primary" data-x="save">${ic("send-horizontal", "sm")} Senden</button></div>`;
    const area = $("textarea", ta);
    area.value = m.cmd ? `/${m.cmd}${m.cmdArg ? " " + m.cmdArg : ""}${m.content ? " " + m.content : ""}` : m.content;
    node.replaceWith(ta);
    area.style.height = Math.min(320, area.scrollHeight + 4) + "px";
    area.focus();
    area.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && !ev.shiftKey && !TOUCH) { ev.preventDefault(); save(); } if (ev.key === "Escape") renderMessages(); });
    $('[data-x="cancel"]', ta).addEventListener("click", () => renderMessages());
    $('[data-x="save"]', ta).addEventListener("click", save);
    function save() {
      const text = area.value.trim();
      if (!text) return;
      const e = chatEngine();
      if (!e && !(c.compare && compareEngines(c).length >= 2)) { toast("Kein Modell geladen.", "error"); return; }
      const p = parseCmd(text);
      const fields = { role: "user", content: p ? p.rest : text };
      if (p && !p.cmd.local) { fields.cmd = p.cmd.c; if (p.arg) fields.cmdArg = p.arg; }
      if (m.images) fields.images = m.images;
      if (m.files) fields.files = m.files;
      newVersion(c, i, fields);
      if (e && e.kind === "image") return startImage(c, e, fields.content);
      return answerNow(c);
    }
  }
  function regenerate(c, i) {
    const m = c.messages[i];
    if (m.kind === "compare") return;
    if (m.kind === "image") {
      const e = chatEngine();
      if (!e || e.kind !== "image") { toast("Für ein neues Bild ein Bildmodell laden und im Chat auswählen.", "error"); return; }
      const prompt = m.prompt || "";
      newVersion(c, i, { role: "assistant" });
      return startImage(c, e, prompt, i);
    }
    const e = chatEngine();
    if (!e) { toast("Kein Modell geladen.", "error"); return; }
    if (e.kind === "image") { toast("Für Textantworten ein Sprachmodell auswählen.", "error"); return; }
    newVersion(c, i, { role: "assistant", content: "" });
    return startAnswer(c, e, { at: i });
  }

  // ---- Export: Markdown, Word, PDF (über den Druckdialog „Als PDF speichern“)
  function exportMsgs(c, msgs) {
    const out = [];
    for (const m of msgs || c.messages) {
      if (m.role === "user") out.push({ role: "user", label: "Du", markdown: (m.cmd ? `/${m.cmd}${m.cmdArg ? " " + m.cmdArg : ""} ` : "") + (m.content || "") + ((m.files || []).length ? "\n\n" + m.files.map(f => `📄 ${f.name}`).join("\n") : "") });
      else if (m.kind === "compare") (m.answers || []).forEach(a => out.push({ role: "assistant", label: a.model || "Assistent", markdown: splitThink(a.content || "").rest }));
      else if (m.kind === "image") out.push({ role: "assistant", label: m.model || "Bild", markdown: m.image_url ? `![${m.prompt || "Bild"}](${location.origin}${m.image_url})` : "(kein Bild)" });
      else out.push({ role: "assistant", label: (m.summary ? "Zusammenfassung · " : "") + (m.model || "Assistent"), markdown: splitThink(m.content || "").rest });
    }
    return out;
  }
  function download(blob, name) {
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name;
    document.body.appendChild(a); a.click(); setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 2000);
  }
  const fileBase = (t) => (t || "Chat").replace(/[\\/:*?"<>|]+/g, "").trim().slice(0, 60) || "Chat";
  async function exportChat(c, fmt, msgs) {
    const secs = exportMsgs(c, msgs);
    if (!secs.length) { toast("Dieser Chat ist leer.", "error"); return; }
    const title = c.title || "Chat";
    if (fmt === "md") {
      const md = `# ${title}\n\n` + secs.map(s => `**${s.label}:**\n\n${s.markdown}`).join("\n\n---\n\n") + "\n";
      download(new Blob([md], { type: "text/markdown;charset=utf-8" }), fileBase(title) + ".md");
    } else if (fmt === "docx") {
      try {
        const r = await fetch("/api/export/docx", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title, sections: secs }) });
        if (!r.ok) throw new Error("Fehler " + r.status);
        download(await r.blob(), fileBase(title) + ".docx");
      } catch (e) { toast("Word-Export fehlgeschlagen: " + e.message, "error"); }
    } else {
      let pa = $("#printArea");
      if (!pa) { pa = document.createElement("div"); pa.id = "printArea"; document.body.appendChild(pa); }
      pa.innerHTML = `<h1>${esc(title)}</h1><p class="pmeta">LocalAI · ${new Date().toLocaleString("de-CH")}</p>` +
        secs.map(s => `<div class="pmsg ${s.role}"><div class="plabel">${esc(s.label)}</div><div class="md">${s.role === "user" ? esc(s.markdown).replace(/\n/g, "<br>") : window.renderMarkdown(s.markdown)}</div></div>`).join("");
      await window.enhanceRich(pa);
      setTimeout(() => window.print(), 150);
    }
  }
  $("#chatMenuBtn").addEventListener("click", (ev) => {
    const c = currentChat();
    if (!c) return;
    openMenu(ev.currentTarget, [
      { icon: "pencil", label: "Umbenennen", run: () => renameChat(c) },
      { icon: c.pinned ? "pin-off" : "pin", label: c.pinned ? "Lösen" : "Anheften", run: () => { c.pinned = !c.pinned; if (!c.pinned) delete c.pinned; saveChats(c); renderChatList(); } },
      { icon: "folder", label: "In Ordner verschieben …", run: () => moveToFolder(c) },
      { icon: "archive", label: "Bisherigen Chat zusammenfassen", run: () => summarizeChat(c) },
      "-",
      { icon: "file-down", label: "Exportieren: Markdown", run: () => exportChat(c, "md") },
      { icon: "file-text", label: "Exportieren: Word", run: () => exportChat(c, "docx") },
      { icon: "file-down", label: "Exportieren: PDF (Drucken)", run: () => exportChat(c, "pdf") },
      "-",
      { icon: "trash-2", label: "Chat löschen", danger: true, run: () => deleteChat(c) },
    ]);
  });

  // Welches geladene Modell antwortet in diesem Chat? Pro Chat gemerkt (c.model_id), sonst das zuletzt
  // gewählte bzw. zuletzt benutzte geladene Modell.
  function chosenModelId() {
    // gewähltes Modell dieses Chats bzw. zuletzt gewähltes - sofern es geladen ist oder gerade lädt
    const live = engList().filter(e => e.state !== "error");
    const c = currentChat();
    const pick = [c && c.model_id, LS.get("chatModel", null)].find(id => id && live.some(e => e.model_id === id));
    if (pick) return pick;
    const ready = readyEngines().sort((a, b) => (b.last_used || 0) - (a.last_used || 0));
    return ready.length ? ready[0].model_id : (live[0] ? live[0].model_id : null);
  }
  function chatEngine() {
    const e = engOf(chosenModelId());
    return e && e.state === "ready" ? e : null;
  }
  const isFav = (id) => (S.models || []).some(m => m.id === id && m.favorite);
  function renderModelPicker() {
    const sel = $("#chatModel"), chosen = chosenModelId(), list = engList().filter(e => e.state !== "error");
    const favs = (S.models || []).filter(m => m.favorite && !list.some(e => e.model_id === m.id))
      .sort((a, b) => a.name.localeCompare(b.name, "de"));
    let html = list.map(e => `<option value="${esc(e.model_id)}">${isFav(e.model_id) ? "★ " : ""}${e.kind === "image" ? (e.image && e.image.video ? "🎬 " : "🎨 ") : e.vision ? "👁 " : ""}${esc(e.model_name)} · ${esc(e.device)}${e.state === "loading" ? " (lädt …)" : ""}</option>`).join("");
    if (!list.length) html = `<option value="">Kein Modell geladen</option>`;
    if (favs.length) html += `<optgroup label="★ Favoriten – auswählen zum Laden">${favs.map(m => `<option value="load:${esc(m.id)}">★ ${esc(m.name)} – laden</option>`).join("")}</optgroup>`;
    if (sel.dataset.html !== html) { sel.innerHTML = html; sel.dataset.html = html; }
    sel.value = chosen || "";
    sel.disabled = !list.length && !favs.length;
    const e = engOf(chosen);
    sel.title = e ? `Antwortet: ${e.model_name} auf ${e.device}` : favs.length ? "Favorit auswählen, um ihn zu laden" : "Kein Modell geladen";
  }
  function chooseChatModel(id) {
    LS.set("chatModel", id);
    const c = currentChat(); if (c) { c.model_id = id; saveChats(c); }
  }
  // Favorit direkt aus dem Chat laden - mit den Einstellungen der Modellkarte (Gerät, Kontext, SSD-Modus)
  async function quickLoad(m) {
    const p = modelPrefs(m.id), av = (S.availability || {})[availKey(m)] || (S.availability || {})[m.format] || {};
    const ok = (d) => m.devices.includes(d) && av[d] && av[d].available;
    const dev = ok(p.device) ? p.device : (["GPU", ...m.devices].find(ok) || "CPU");
    const ssd = m.format === "gguf" && !!p.ssd;
    if (!ssd && m.ram_light.level === "red") {
      const others = engList().filter(x => x.state !== "error");
      if (!confirmBox(`${m.name} passt wahrscheinlich nicht mehr in den freien Arbeitsspeicher.` + (others.length ? `\n\nTipp: Zuerst ein anderes Modell entladen (${others.map(x => x.model_name).join(", ")}).` : "") + "\n\nTrotzdem laden?")) return false;
    }
    const body = { id: m.id, device: dev, ctx: p["ctx_" + dev] || (dev === "NPU" ? 4096 : 8192), mmproj: m.mmproj ? p.mmproj !== false : false };
    if (ssd) body.ssd = { enabled: true, kv_quant: p.ssd_kv !== false, small_batch: p.ssd_batch !== false, warmup: !!p.ssd_warmup, cpu_moe: p.ssd_cpumoe !== false, threads: +p.ssd_threads || 0 };
    try {
      await api("/api/models/load", { body });
      toast(`Lade ${m.name} auf ${dev} …`);
      await pollStatus();
      return true;
    } catch (e) { toast(e.message, "error"); return false; }
  }
  $("#chatModel").addEventListener("change", async () => {
    const v = $("#chatModel").value; if (!v) return;
    if (v.startsWith("load:")) {
      const m = (S.models || []).find(x => x.id === v.slice(5));
      if (m && await quickLoad(m)) chooseChatModel(m.id);
      updateChatAvailability();
      return;
    }
    chooseChatModel(v);
    updateChatAvailability();
  });

  function updateChatAvailability() {
    renderModelPicker();
    updateComposer();
    const e = chatEngine();
    const ready = !!e;
    const anyLoading = engList().some(x => x.state === "loading");
    const cc = currentChat(), cmpReady = !!(cc && cc.compare && compareEngines(cc).length >= 2);
    $("#noModelHint").classList.toggle("hidden", !!ready || cmpReady || !S.status);
    if (!ready && anyLoading) { $("#noModelHint").classList.remove("hidden"); $("#noModelHint").innerHTML = '<span class="spinner"></span> Modell wird geladen …'; }
    else $("#noModelHint").innerHTML = 'Kein Modell geladen. Bitte zuerst unter <a href="#models">Meine Modelle</a> ein Modell laden' +
      ((S.models || []).some(m => m.favorite) ? ' – oder oben bei bei der Modellauswahl einen Favoriten (★) wählen.' : '.');
    const img = ready && e.kind === "image";
    const vid = img && !!(e.image && e.image.video);
    const i2i = img && !!(e.image && (e.image.image_to_image || e.image.needs_image));
    const canAttach = ready && (!img || i2i);
    $("#attachBtn").classList.toggle("hidden", !canAttach);
    $("#attachBtn").title = !ready ? "" : img ? (vid ? "Startbild anhängen (Bild → Video)" : "Bild anhängen und mit der Beschreibung verändern (Bild → Bild)")
      : e.vision ? "Dateien oder Bilder anhängen (Text, PDF, Word, Excel, Code … und Bilder)" : "Dateien anhängen (Text, PDF, Word, Excel, Code …) – Bilder versteht dieses Modell nicht";
    $("#attachInput").accept = img ? "image/*" : e && e.vision ? "" : attachAccept();
    if (!canAttach) { if (S.attachments.length) clearAttachment(); }
    else {
      const keep = S.attachments.filter(a => a.kind === "image" ? (img || e.vision) : !img);
      if (keep.length !== S.attachments.length) { S.attachments = keep; renderAttachments(); }
    }
    $("#thinkSel").classList.toggle("hidden", img);
    $("#thinkHint").classList.toggle("hidden", img);
    $("#imgOpts").classList.toggle("hidden", !img);
    if (window.LAI_knowledge) window.LAI_knowledge.renderBar(currentChat());
    $("#enhanceBtn").classList.toggle("hidden", !img);
    $("#imgOptsTitle").textContent = vid ? "🎬 Video erzeugen" : "🎨 Bild erzeugen";
    $("#input").placeholder = vid ? "Video beschreiben, z. B. „a cat walking through a rainy alley“ …"
      : img ? "Bild beschreiben, z. B. „lighthouse at sunset, oil painting“ …"
      : TOUCH ? "Nachricht eingeben …" : "Nachricht eingeben ... (Enter = senden, Shift+Enter = neue Zeile)";
    if (img) renderImgOpts(e);
    updateThinkHint();
    renderCtx();
    renderCompareBar();
  }

  // ---- Bilder erzeugen (Bildmodell im Chat gewählt): Grösse, Schritte, Seed, "Ohne" (negativer Prompt)
  const IMG = Object.assign({ size: "auto", steps: "", neg: "", strength: 0.6, frames: "", style: "", count: 1, lora: "", loraW: 0.8 }, LS.get("imgOpts", {}));
  S.styles = [];
  S.loras = [];
  api("/api/images/styles").then(d => { S.styles = d.styles || []; const sel = $("#imgStyle"); sel.innerHTML = `<option value="">Kein Stil</option>` + styleOptions(IMG.style); }).catch(() => {});
  function styleOptions(cur) { return S.styles.map(st => `<option value="${esc(st.id)}" ${st.id === cur ? "selected" : ""}>${esc(st.label)}</option>`).join(""); }
  function styleLabel(id) { const st = S.styles.find(x => x.id === id); return st ? st.label : ""; }
  let loraLoaded = 0;
  async function loadLoras(force) {
    if (!force && Date.now() - loraLoaded < 20000) return;
    loraLoaded = Date.now();
    try { const d = await api("/api/tools"); S.loras = d.loras || []; } catch { /* */ }
    const e = chatEngine(); if (e && e.kind === "image") renderImgOpts(e);
  }
  const IMG_SIZES = [[512, 512], [768, 768], [1024, 1024], [512, 768], [768, 512], [768, 1024], [1024, 768], [832, 1216], [1216, 832]];
  const VID_SIZES = [[480, 272], [512, 288], [640, 352], [704, 480], [832, 480], [480, 832], [512, 512], [1024, 576], [1280, 704]];
  function imgDefaults(e) { return (e && e.image && e.image.defaults) || { steps: 4, size: 512, guidance: 7.5, negative: true }; }
  function renderImgOpts(e) {
    const d = imgDefaults(e), sel = $("#imgSize"), vid = !!(e.image && e.image.video);
    const lbl = ([w, h]) => `${w} × ${h}${w === h ? "" : w < h ? " (hoch)" : " (quer)"}`;
    const dw = d.width || d.size, dh = d.height || d.size;
    const html = `<option value="auto">Standard (${dw} × ${dh})</option>` +
      (vid ? VID_SIZES : IMG_SIZES).map(s => `<option value="${s[0]}x${s[1]}">${lbl(s)}</option>`).join("");
    if (sel.dataset.html !== html) { sel.innerHTML = html; sel.dataset.html = html; }
    sel.value = [...sel.options].some(o => o.value === IMG.size) ? IMG.size : "auto";
    $("#imgSteps").placeholder = String(d.steps);
    if (document.activeElement !== $("#imgSteps")) $("#imgSteps").value = IMG.steps;
    if (document.activeElement !== $("#imgNeg")) $("#imgNeg").value = IMG.neg;
    $("#imgNegWrap").classList.toggle("hidden", !d.negative);
    $("#vidFramesWrap").classList.toggle("hidden", !vid);
    $("#vidFrames").placeholder = String(d.frames || 33);
    if (document.activeElement !== $("#vidFrames")) $("#vidFrames").value = IMG.frames;
    $("#imgStrength").value = IMG.strength;
    $("#imgStrengthVal").textContent = Math.round(IMG.strength * 100) + " %";
    $("#imgStrengthWrap").classList.toggle("hidden", !S.attachment || vid);
    $("#imgStyle").value = S.styles.some(x => x.id === IMG.style) ? IMG.style : "";
    $("#imgCount").value = String(IMG.count || 1);
    const lsel = $("#imgLora"), canLora = !vid && e.image && e.image.lora !== false && S.loras.length;
    $("#imgLoraWrap").classList.toggle("hidden", !canLora);
    if (canLora) {
      const lh = `<option value="">keine</option>` + S.loras.map(l => `<option value="${esc(l.file)}">${esc(l.name)}</option>`).join("");
      if (lsel.dataset.html !== lh) { lsel.innerHTML = lh; lsel.dataset.html = lh; }
      lsel.value = S.loras.some(l => l.file === IMG.lora) ? IMG.lora : "";
      $("#imgLoraW").value = IMG.loraW;
      $("#imgLoraW").classList.toggle("hidden", !lsel.value);
    }
    loadLoras();
  }
  const saveImg = () => LS.set("imgOpts", { size: IMG.size, steps: IMG.steps, neg: IMG.neg, strength: IMG.strength, frames: IMG.frames, style: IMG.style, count: IMG.count, lora: IMG.lora, loraW: IMG.loraW });
  $("#imgStyle").addEventListener("change", () => { IMG.style = $("#imgStyle").value; saveImg(); });
  $("#imgCount").addEventListener("change", () => { IMG.count = +$("#imgCount").value || 1; saveImg(); });
  $("#imgLora").addEventListener("change", () => { IMG.lora = $("#imgLora").value; $("#imgLoraW").classList.toggle("hidden", !IMG.lora); saveImg(); });
  $("#imgLoraW").addEventListener("input", () => { IMG.loraW = +$("#imgLoraW").value || 0.8; saveImg(); });
  $("#vidFrames").addEventListener("input", () => { IMG.frames = $("#vidFrames").value; saveImg(); });
  $("#imgSize").addEventListener("change", () => { IMG.size = $("#imgSize").value; saveImg(); });
  $("#imgSteps").addEventListener("input", () => { IMG.steps = $("#imgSteps").value; saveImg(); });
  $("#imgNeg").addEventListener("input", () => { IMG.neg = $("#imgNeg").value; saveImg(); });
  $("#imgStrength").addEventListener("input", () => { IMG.strength = +$("#imgStrength").value; $("#imgStrengthVal").textContent = Math.round(IMG.strength * 100) + " %"; saveImg(); });
  function imageOpts() {
    const o = {};
    if (IMG.size !== "auto") { const [w, h] = IMG.size.split("x").map(Number); o.width = w; o.height = h; }
    if (+IMG.steps > 0) o.steps = Math.round(+IMG.steps);
    const seed = $("#imgSeed").value.trim(); if (seed !== "" && !isNaN(+seed)) o.seed = Math.round(+seed);
    if (IMG.neg.trim()) o.negative_prompt = IMG.neg.trim();
    if (S.attachment) o.strength = IMG.strength;
    const e = chatEngine();
    if (e && e.image && e.image.video && +IMG.frames > 0) o.frames = Math.round(+IMG.frames);
    if (IMG.style) o.style = IMG.style;
    if (!(e && e.image && e.image.video) && IMG.count > 1) o.count = IMG.count;
    if (IMG.lora && S.loras.some(l => l.file === IMG.lora) && !(e && e.image && e.image.video)) o.loras = [{ file: IMG.lora, weight: IMG.loraW }];
    return o;
  }

  $("#enhanceBtn").addEventListener("click", async () => {
    const inp = $("#input"), b = $("#enhanceBtn");
    if (!inp.value.trim()) { toast("Zuerst kurz beschreiben, was auf dem Bild sein soll – dann verbessern.", "error"); return; }
    b.disabled = true; b.innerHTML = `<span class="spinner"></span>`;
    try { const d = await api("/api/images/enhance", { body: { prompt: inp.value } }); inp.value = d.prompt; inp.dispatchEvent(new Event("input")); toast("Beschreibung verbessert (mit " + d.model + ").", "ok"); }
    catch (e) { toast(e.message, "error"); }
    finally { b.disabled = false; b.innerHTML = ic("sparkles"); }
  });

  // ---- Einstellungen des Chats: Max. Tokens und Denk-Stufe gelten überall; Anweisung + Temperatur gehören zum Assistenten
  const chatSettings = LS.get("chatSettings", { system: "Du bist ein hilfreicher Assistent. Antworte auf Deutsch.", temperature: 0.7, max_tokens: 2048 });
  $("#maxTokens").value = chatSettings.max_tokens;
  $("#thinkLevel").value = chatSettings.thinking || "auto";
  $("#thinkLevel").addEventListener("change", () => { chatSettings.thinking = $("#thinkLevel").value; LS.set("chatSettings", chatSettings); updateThinkHint(); });
  function updateThinkHint() {
    const e = chatEngine(), r = e ? e.reasoning : null, lvl = $("#thinkLevel").value;
    let h = "";
    if (r && !r.thinks) h = "Dieses Modell denkt nicht nach – Einstellung ohne Wirkung.";
    else if (r && lvl === "off") h = "Antwortet direkt, ohne Nachdenken (schneller).";
    else if (r && r.levels && r.levels.length) h = `Modell kennt die Stufen: ${r.levels.join(", ")}`;
    else if (r && lvl !== "auto" && lvl !== "off") h = `Begrenzt das Nachdenken auf ca. ${{ low: "500", medium: "2 000", high: "8 000", max: "unbegrenzt viele" }[lvl]} Tokens`;
    $("#thinkHint").textContent = "";
    $("#thinkLevel").title = "Wie viel das Modell vor der Antwort nachdenkt" + (h ? " – " + h : "");
  }

  // ---- Assistenten (Rollen): auf dem Laptop gespeichert, für alle Geräte gleich
  S.assistants = [];
  let asstRev = -1;
  async function loadAssistants() {
    try {
      const d = await api("/api/store/assistants");
      S.assistants = d.items.filter(a => a && a.id);
      S.asstHidden = d.hidden || [];
      asstRev = d.rev || 0;
      // Einmalig: bisherigen eigenen Systemprompt (aus diesem Browser) in den Standard-Assistenten übernehmen
      if (!LS.get("sysMigrated", false)) {
        const std = S.assistants.find(a => a.id === "standard");
        const def = "Du bist ein hilfreicher Assistent. Antworte auf Deutsch.";
        if (std && chatSettings.system && chatSettings.system.trim() !== def && std.system === def) {
          std.system = chatSettings.system.trim(); std.temperature = chatSettings.temperature;
          await saveAssistants();
        }
        LS.set("sysMigrated", true);
      }
    } catch (e) { /* Server kurz weg */ }
    renderAssistantPicker(); if (S.tab === "settings") renderAsstList();
    const c = currentChat(); if (c && !c.messages.length) renderMessages();
  }
  async function saveAssistants() {
    try { const d = await api("/api/store/assistants", { method: "PUT", body: { items: S.assistants, hidden: S.asstHidden || [] } }); asstRev = d.rev; }
    catch (e) { toast("Assistenten konnten nicht gespeichert werden: " + e.message, "error"); }
  }
  const asstOf = (c) => S.assistants.find(a => a.id === ((c && c.assistant) || "standard")) || S.assistants.find(a => a.id === "standard") ||
    { id: "standard", name: "Standard", icon: "💬", system: chatSettings.system, temperature: chatSettings.temperature };
  function renderAssistantPicker() {
    const sel = $("#chatAssistant"), c = currentChat(), a = asstOf(c);
    const html = S.assistants.map(x => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("") || '<option value="standard">Standard</option>';
    if (sel.dataset.html !== html) { sel.innerHTML = html; sel.dataset.html = html; }
    sel.value = a.id;
    $("#asstIcon").textContent = a.icon || "💬";
    sel.title = a.description || a.name;
    $("#sysAsstName").textContent = a.name;
    if (document.activeElement !== $("#sysPrompt")) $("#sysPrompt").value = a.system || "";
    if (document.activeElement !== $("#temperature")) { $("#temperature").value = a.temperature ?? 0.7; $("#tempVal").textContent = a.temperature ?? 0.7; }
  }
  function setChatAssistant(id) {
    LS.set("lastAssistant", id);
    let c = currentChat();
    if (!c) c = newChat({ assistant: id });
    c.assistant = id; saveChats(c);
    renderAssistantPicker();
    if (!c.messages.length) renderMessages();
    if (!TOUCH) $("#input").focus();
  }
  $("#chatAssistant").addEventListener("change", () => setChatAssistant($("#chatAssistant").value));
  let asstSaveTimer = null;
  function editCurrentAssistant() {
    const a = S.assistants.find(x => x.id === asstOf(currentChat()).id);
    if (!a) return;
    a.system = $("#sysPrompt").value;
    a.temperature = +$("#temperature").value;
    $("#tempVal").textContent = a.temperature;
    clearTimeout(asstSaveTimer); asstSaveTimer = setTimeout(saveAssistants, 600);
  }
  function saveChatSettings() {
    chatSettings.max_tokens = Math.max(16, +$("#maxTokens").value || 2048);
    LS.set("chatSettings", chatSettings);
  }
  $("#sysPrompt").addEventListener("input", editCurrentAssistant);
  $("#temperature").addEventListener("input", editCurrentAssistant);
  $("#maxTokens").addEventListener("input", saveChatSettings);
  document.addEventListener("click", (ev) => {  // Links wie „Einstellungen → Assistenten“
    const a = ev.target.closest("a[data-goto]"); if (!a) return;
    ev.preventDefault(); location.hash = "#settings";
    setTimeout(() => { const el = document.getElementById(a.dataset.goto); if (el) el.scrollIntoView({ block: "start" }); }, 120);
  });

  function renderAsstList() {
    const box = $("#asstList"); if (!box) return;
    box.innerHTML = S.assistants.map(a => `<div class="list-item"><span class="avatar emoji">${esc(a.icon || "💬")}</span>
      <div class="grow"><b>${esc(a.name)}</b><span>${esc(a.description || (a.system || "").slice(0, 90))}</span></div>
      <button class="btn small icon" data-aedit="${esc(a.id)}" title="Bearbeiten">${ic("pencil", "sm")}</button>
      ${a.id !== "standard" ? `<button class="btn small icon danger" data-adel="${esc(a.id)}" title="Löschen">${ic("trash-2", "sm")}</button>` : ""}</div>`).join("");
  }
  function asstDialog(a) {
    const isNew = !a;
    a = a || { id: "a" + Date.now().toString(36), name: "", icon: "🤖", description: "", system: "", temperature: 0.7 };
    openModal(isNew ? "Neuer Assistent" : `Assistent „${a.name}“ bearbeiten`, `
      <div class="fgrid" style="grid-template-columns:90px 1fr">
        <label>Symbol <input id="aIcon" value="${esc(a.icon || "")}" maxlength="4"></label>
        <label>Name <input id="aName" value="${esc(a.name)}" maxlength="40" placeholder="z. B. Reiseplaner"></label>
      </div>
      <label>Kurzbeschreibung <input id="aDesc" value="${esc(a.description || "")}" maxlength="80" placeholder="z. B. Plant Ferien und Ausflüge"></label>
      <label style="margin-top:10px">Anweisung (Systemprompt)
        <textarea id="aSys" rows="7" placeholder="z. B.: Du bist ein erfahrener Reiseplaner. Frage nach Budget, Dauer und Vorlieben …">${esc(a.system || "")}</textarea></label>
      <label style="margin-top:10px">Temperatur: <b id="aTv">${a.temperature ?? 0.7}</b><input type="range" id="aTemp" min="0" max="2" step="0.05" value="${a.temperature ?? 0.7}"></label>
      <div class="row gap" style="justify-content:flex-end;margin-top:14px"><button class="btn" id="aCancel">Abbrechen</button><button class="btn primary" id="aSave">Speichern</button></div>`, true);
    $("#aTemp").addEventListener("input", () => { $("#aTv").textContent = $("#aTemp").value; });
    $("#aCancel").addEventListener("click", closeModal);
    $("#aSave").addEventListener("click", async () => {
      const name = $("#aName").value.trim();
      if (!name) { toast("Bitte einen Namen eingeben.", "error"); return; }
      Object.assign(a, { name, icon: $("#aIcon").value.trim() || "🤖", description: $("#aDesc").value.trim(), system: $("#aSys").value, temperature: +$("#aTemp").value });
      if (isNew) S.assistants.push(a);
      await saveAssistants(); closeModal(); renderAsstList(); renderAssistantPicker();
      toast(`Assistent „${a.name}“ gespeichert.`, "ok");
    });
  }
  $("#asstAddBtn").addEventListener("click", () => asstDialog(null));
  $("#asstList").addEventListener("click", async (ev) => {
    const ed = ev.target.closest("[data-aedit]"), del = ev.target.closest("[data-adel]");
    if (ed) asstDialog(S.assistants.find(a => a.id === ed.dataset.aedit));
    if (del) {
      const a = S.assistants.find(x => x.id === del.dataset.adel);
      if (!a || !confirmBox(`Assistent „${a.name}“ löschen? Chats mit diesem Assistenten verwenden danach den Standard.`)) return;
      S.assistants = S.assistants.filter(x => x !== a);
      if (a.builtin) { S.asstHidden = [...new Set([...(S.asstHidden || []), a.id])]; }
      await saveAssistants(); renderAsstList(); renderAssistantPicker();
    }
  });

  // ---- Gedächtnis
  S.memory = { items: [], enabled: true, auto: false };
  async function loadMemory() {
    try { S.memory = await api("/api/store/memory"); } catch (e) { return; }
    renderMemory();
  }
  function renderMemory() {
    const box = $("#memList"); if (!box) return;
    $("#memEnabled").checked = S.memory.enabled !== false;
    $("#memAuto").checked = !!S.memory.auto;
    const items = (S.memory.items || []).filter(it => !window.LAI_profileId || !it.profile || it.profile === window.LAI_profileId());
    box.innerHTML = items.length ? items.slice().reverse().map(it => `<div class="mem-item"><span class="grow">${esc(it.text)}</span>
      <span class="muted small-text">${it.source === "auto" ? "automatisch" : ""} ${fmtDate(new Date(it.created).toISOString())}</span>
      <button class="btn small icon ghost" data-mdel="${esc(it.id)}" title="Vergessen">${ic("x", "sm")}</button></div>`).join("")
      : '<div class="muted small-text" style="padding:8px 0">Noch nichts gespeichert.</div>';
  }
  async function saveMemory() {
    try { S.memory = await api("/api/store/memory", { method: "PUT", body: S.memory }); renderMemory(); }
    catch (e) { toast(e.message, "error"); }
  }
  $("#memEnabled").addEventListener("change", () => { S.memory.enabled = $("#memEnabled").checked; saveMemory(); });
  $("#memAuto").addEventListener("change", () => { S.memory.auto = $("#memAuto").checked; saveMemory(); });
  $("#memList").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-mdel]"); if (!b) return;
    S.memory.items = S.memory.items.filter(it => it.id !== b.dataset.mdel); saveMemory();
  });
  async function remember(text) {
    try {
      const d = await api("/api/memory/add", { body: { text, source: "manual", profile: window.LAI_profileId ? window.LAI_profileId() : "" } });
      S.memory = d.memory; renderMemory();
      toast(d.added.length ? `Gemerkt: „${text}“` : "Das weiss ich schon.", "ok");
    } catch (e) { toast(e.message, "error"); }
  }
  function rememberDialog(prefill) {
    const t = (window.prompt("Was soll sich das Modell dauerhaft merken? (z. B. „Ich heisse Anna und wohne in Bern“)", prefill || "") || "").trim();
    if (t) remember(t);
  }
  $("#memAddBtn").addEventListener("click", () => rememberDialog(""));

  $("#chatSettingsBtn").addEventListener("click", () => $("#chatSettings").classList.toggle("hidden"));

  // Eingabe
  const input = $("#input");
  input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(220, input.scrollHeight) + "px"; });
  // Auf dem Handy macht Enter eine neue Zeile, gesendet wird mit dem Knopf
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !TOUCH) { e.preventDefault(); $("#composer").requestSubmit(); } });
  $("#composer").addEventListener("submit", (e) => { e.preventDefault(); send(); });
  $("#stopGenBtn").addEventListener("click", stopGeneration);

  // ---- Anhänge: Dateien (Text wird ausgelesen und mitgeschickt) und Bilder (Modelle mit Bildverständnis,
  //      Bildmodelle: Vorlage für Bild → Bild bzw. Startbild für Bild → Video)
  function textExt() { return "txt md markdown csv tsv json jsonl xml html htm css js mjs cjs ts jsx tsx py java c h cpp hpp cc cs go rs rb php swift kt kts scala sh bash zsh ps1 bat cmd sql yaml yml toml ini cfg conf log tex bib srt vtt lua r m pl dart vue svelte env properties gradle cmake asm s f90 jl hs ex exs erl clj groovy ipynb rst adoc org gitignore dockerfile makefile".split(" "); }
  function docExt() { return ["pdf", "docx", "docm", "dotx", "pptx", "ppsx", "xlsx", "xlsm", "odt", "ods", "odp", "rtf"]; }
  function attachAccept() { return [...textExt(), ...docExt()].map(x => "." + x).join(",") + ",text/*"; }
  const extOf = (n) => (n.includes(".") ? n.split(".").pop() : n).toLowerCase();
  function availKey(m) { return m.format === "gguf" && (m.kind === "image" || m.kind === "video") ? "gguf_media" : m.format; }
  function msgImages(m) { return m.images || (m.image ? [m.image] : []); }
  function renderAttachments() {
    const box = $("#attachPreview"), list = S.attachments;
    S.attachment = (list.find(a => a.kind === "image" && a.data) || {}).data || null;
    $("#imgStrengthWrap").classList.toggle("hidden", !S.attachment || !!((chatEngine() || {}).image || {}).video);
    if (!list.length) { box.classList.add("hidden"); box.innerHTML = ""; return; }
    box.classList.remove("hidden");
    box.innerHTML = list.map((a, i) => a.kind === "image"
      ? `<span class="att" title="${esc(a.name)}"><img src="${a.data}" alt=""><button type="button" class="att-x" data-i="${i}" title="Entfernen">✕</button></span>`
      : `<span class="att ${a.loading ? "loading" : ""}" title="${esc(a.name)}">📄 <span class="att-name">${esc(a.name)}</span><span class="att-meta">${a.loading ? '<span class="spinner"></span> wird gelesen' : `${fmtNum(a.chars)} Zeichen${a.pages ? ` · ${a.pages} S.` : ""}${a.truncated ? " · gekürzt" : ""}`}</span><button type="button" class="att-x" data-i="${i}" title="Entfernen">✕</button></span>`).join("");
  }
  $("#attachPreview").addEventListener("click", (ev) => {
    const b = ev.target.closest(".att-x"); if (!b) return;
    S.attachments.splice(+b.dataset.i, 1); renderAttachments();
  });
  async function addFiles(files) {
    const e = chatEngine();
    if (!e) { toast("Zuerst ein Modell laden.", "error"); return; }
    const imgEngine = e.kind === "image";
    for (const f of files) {
      const isImg = /^image\//.test(f.type) || /\.(png|jpe?g|gif|webp|bmp)$/i.test(f.name);
      if (isImg) {
        if (!imgEngine && !e.vision) { toast(`${f.name}: Dieses Modell versteht keine Bilder. Ein Modell mit Bildverständnis laden (GGUF mit mmproj oder OpenVINO „Bild + Text“).`, "error"); continue; }
        if (f.size > 20 * 1024 * 1024) { toast(`${f.name}: Bild ist zu gross (max. 20 MB).`, "error"); continue; }
        const data = await new Promise((res, rej) => { const rd = new FileReader(); rd.onload = () => res(rd.result); rd.onerror = rej; rd.readAsDataURL(f); });
        if (imgEngine) S.attachments = S.attachments.filter(a => a.kind !== "image");  // Bildmodell: genau ein Bild
        S.attachments.push({ kind: "image", name: f.name, data });
        renderAttachments();
        continue;
      }
      if (imgEngine) { toast(`${f.name}: Bildmodelle können nur Bilder als Vorlage verwenden.`, "error"); continue; }
      if (f.size > 60 * 1024 * 1024) { toast(`${f.name}: Datei ist zu gross (max. 60 MB).`, "error"); continue; }
      const att = { kind: "file", name: f.name, loading: true, chars: 0 };
      S.attachments.push(att); renderAttachments();
      try {
        const ext = extOf(f.name);
        let r;
        if (textExt().includes(ext) && f.size < 8 * 1024 * 1024) {
          const text = (await f.text()).replace(/\r\n/g, "\n");
          const max = 400000;
          r = { text: text.slice(0, max), chars: Math.min(text.length, max), truncated: text.length > max };
          if (/\u0000/.test(text.slice(0, 4000))) throw new Error("Diese Datei ist keine Textdatei.");
        } else {
          const resp = await fetch("/api/files/extract?name=" + encodeURIComponent(f.name), { method: "POST", body: f });
          const d = await resp.json().catch(() => ({}));
          if (!resp.ok) throw new Error(d.detail || "Fehler " + resp.status);
          r = d;
        }
        Object.assign(att, { text: r.text, chars: r.chars, pages: r.pages, truncated: r.truncated, loading: false });
        if (!r.text || !r.text.trim()) throw new Error("Kein Text gefunden.");
        const ctx = e.ctx || 8192, tokens = Math.round(S.attachments.filter(a => a.kind === "file").reduce((n, a) => n + (a.chars || 0), 0) / 3.5);
        if (tokens > ctx * 0.8) toast(`Achtung: Die Dateien sind lang (ca. ${fmtNum(tokens)} Tokens), das Modell ist mit ${fmtNum(ctx)} Tokens Kontext geladen. Es sieht evtl. nicht alles – Modell mit grösserem Kontext laden.`, "error");
      } catch (err) {
        S.attachments = S.attachments.filter(a => a !== att);
        toast(`${f.name}: ${err.message}`, "error");
      }
      renderAttachments();
    }
  }
  $("#attachInput").addEventListener("change", async () => {
    const files = [...$("#attachInput").files];
    $("#attachInput").value = "";
    await addFiles(files);
  });
  // Dateien in das Eingabefeld ziehen bzw. Bilder einfügen (Strg+V)
  const composerEl = $("#composer");
  composerEl.addEventListener("dragover", (ev) => { if ([...(ev.dataTransfer.types || [])].includes("Files") && !$("#attachBtn").classList.contains("hidden")) { ev.preventDefault(); composerEl.classList.add("dragover"); } });
  composerEl.addEventListener("dragleave", () => composerEl.classList.remove("dragover"));
  composerEl.addEventListener("drop", (ev) => {
    composerEl.classList.remove("dragover");
    if (!ev.dataTransfer.files.length || $("#attachBtn").classList.contains("hidden")) return;
    ev.preventDefault(); addFiles([...ev.dataTransfer.files]);
  });
  $("#input").addEventListener("paste", (ev) => {
    const files = [...(ev.clipboardData && ev.clipboardData.files || [])];
    if (files.length && !$("#attachBtn").classList.contains("hidden")) { ev.preventDefault(); addFiles(files); }
  });
  function clearAttachment() { S.attachments = []; renderAttachments(); $("#attachInput").value = ""; }
  // Text der angehängten Dateien für das Modell (vor der eigentlichen Frage)
  function filesPrompt(files) {
    return (files || []).map(f => `Datei „${f.name}“${f.truncated ? " (gekürzt)" : ""}:\n\`\`\`\n${f.text}\n\`\`\``).join("\n\n");
  }

  // Jeder Chat kann gleichzeitig eine eigene Antwort schreiben lassen (z. B. Chat 1 mit dem Modell auf der
  // GPU, Chat 2 mit dem Modell auf der NPU). S.gen[chatId] = laufende Antwort(en) dieses Chats
  // ({ jobs: [Job-IDs], aborts: Set, n: Anzahl laufender Antworten } – beim Modellvergleich mehrere).
  function updateComposer() {
    const c = currentChat(), on = !!(c && S.gen[c.id]);
    $("#sendBtn").classList.toggle("hidden", on);
    $("#stopGenBtn").classList.toggle("hidden", !on);
    if (window.LAI_tools) window.LAI_tools.refresh();
  }
  function abortGen(g) { g.userStopped = true; g.aborts.forEach(a => { try { a.abort(); } catch { /* */ } }); }

  async function stopGeneration(chatId) {
    const id = typeof chatId === "string" ? chatId : (currentChat() || {}).id;
    const g = id && S.gen[id];
    if (!g) return;
    g.userStopped = true;
    await Promise.all((g.jobs.length ? g.jobs : [null]).map(j => api("/api/chat/stop", { body: j ? { job_id: j } : {} }).catch(() => {})));
    // Falls der Server nicht antwortet: nach 4 s lokal beenden
    setTimeout(() => { if (S.gen[id] === g) abortGen(g); }, 4000);
  }

  const newJobId = () => "j" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  const PROVISIONAL = (t) => t.slice(0, 48) + (t.length > 48 ? "…" : "");

  // Verlauf für das Modell: Systemanweisung (Assistent) + Nachrichten bis `upto` (ohne diese).
  // Nach einer Zusammenfassung zählt nur noch die Zusammenfassung + die Nachrichten danach.
  function buildApi(c, upto, e) {
    const msgs = c.messages.slice(0, upto);
    let start = 0, summary = "";
    for (let k = msgs.length - 1; k >= 0; k--) {
      const m = msgs[k];
      if (m.summary && !m.error && !m.job && (m.content || "").trim()) { start = k + 1; summary = splitThink(m.content).rest; break; }
    }
    const a = asstOf(c);
    let sys = (a.system || "").trim();
    if (summary) sys += (sys ? "\n\n" : "") + "Zusammenfassung des bisherigen Gesprächs:\n" + summary;
    const out = [];
    if (sys) out.push({ role: "system", content: sys });
    let lastAnswer = summary;
    const push = (role, content) => {
      const prev = out[out.length - 1];
      if (prev && prev.role === role && typeof prev.content === "string" && typeof content === "string") prev.content += "\n\n" + content;
      else out.push({ role, content });
    };
    for (const m of msgs.slice(start)) {
      if (m.error || m.job) continue;
      if (m.role === "user") {
        const mi = msgImages(m), fp = filesPrompt(m.files);
        const q = m.cmd ? cmdPrompt(m, lastAnswer) : m.content;
        const txt = [fp, q].filter(Boolean).join("\n\n") || (mi.length ? "Beschreibe das Bild." : "");
        if (mi.length && e && e.vision) push("user", [{ type: "text", text: txt }, ...mi.map(u => ({ type: "image_url", image_url: { url: u } }))]);
        else push("user", txt + (mi.length ? "\n\n(Bild angehängt – dieses Modell kann es nicht sehen.)" : ""));
      } else if (m.kind === "compare") {
        const ans = (m.answers || [])[m.pick || 0];
        if (ans && !ans.error && !ans.job) { lastAnswer = splitThink(ans.content || "").rest; push("assistant", lastAnswer); }
      } else if (m.kind === "image") {
        push("assistant", m.video_url ? `(Video erzeugt: ${m.prompt || ""})` : m.image_url ? `(Bild erzeugt: ${m.prompt || ""})` : "(nichts erzeugt)");
      } else if (m.role === "assistant") {
        lastAnswer = splitThink(m.content || "").rest;
        push("assistant", lastAnswer);
      }
    }
    return out;
  }

  // Kontext-Anzeige: wie voll ist das „Gedächtnis“ des Modells in diesem Chat?
  function ctxUsage(c, e) {
    if (!c || !e || !e.ctx || e.kind === "image") return null;
    let used = 0;
    const last = [...c.messages].reverse().find(m => m.role === "assistant" && m.stats && m.stats.prompt_tokens && !m.error);
    const lastIdx = last ? c.messages.lastIndexOf(last) : -1;
    const sumIdx = c.messages.map(m => !!(m.summary && !m.error)).lastIndexOf(true);
    if (last && lastIdx > sumIdx) used = (last.stats.prompt_tokens || 0) + (last.stats.tokens || 0);
    else used = Math.round(JSON.stringify(buildApi(c, c.messages.length, null)).length / 3.4);
    return { used, ctx: e.ctx, pct: Math.min(100, Math.round(100 * used / e.ctx)) };
  }
  function renderCtx() {
    const c = currentChat(), e = chatEngine(), u = ctxUsage(c, e), el = $("#ctxMeter"), note = $("#ctxNote");
    el.classList.toggle("hidden", !u || !c.messages.length);
    if (u) {
      const f = $(".fill", el);
      f.style.width = u.pct + "%"; f.className = "fill" + (u.pct > 90 ? " crit" : u.pct > 70 ? " warn" : "");
      $(".cv", el).textContent = u.pct + " %";
      el.title = `Kontext: ca. ${fmtNum(u.used)} von ${fmtNum(u.ctx)} Tokens belegt. Ist er voll, vergisst das Modell den Anfang des Chats.`;
    }
    const warn = u && u.pct >= 75 && !(c && S.gen[c.id]);
    note.classList.toggle("hidden", !warn);
    if (warn) note.innerHTML = `${ic("triangle-alert", "sm")} Der Chat füllt das Gedächtnis des Modells zu ${u.pct} %. Bald vergisst es den Anfang.
      <button type="button" class="btn small" id="ctxSumBtn">${ic("archive", "sm")} Jetzt zusammenfassen</button>`;
  }
  $("#ctxNote").addEventListener("click", (ev) => { if (ev.target.closest("#ctxSumBtn")) summarizeChat(currentChat()); });
  function summarizeChat(c) {
    if (!c || !c.messages.length) return;
    if (S.gen[c.id]) { toast("Bitte warten, bis die Antwort fertig ist.", "error"); return; }
    const e = chatEngine();
    if (!e || e.kind === "image") { toast("Zum Zusammenfassen ein Sprachmodell laden.", "error"); return; }
    startAnswer(c, e, {
      summary: true,
      extra: "Fasse unser bisheriges Gespräch für dich selbst zusammen, damit wir mit weniger Text weitermachen können: alle wichtigen Fakten, Entscheidungen, Zahlen, offenen Fragen und den aktuellen Stand. Schreibe kompakt in Stichpunkten, auf Deutsch. Keine Einleitung.",
    });
  }

  // ---- Modelle vergleichen
  const textEngines = () => readyEngines().filter(x => x.kind !== "image");
  function compareEngines(c) { return (c.compare || []).map(id => engOf(id)).filter(x => x && x.state === "ready" && x.kind !== "image"); }
  function renderCompareBar() {
    const c = currentChat(), bar = $("#compareBar");
    const on = !!(c && c.compare && c.compare.length);
    bar.classList.toggle("hidden", !on);
    $("#compareBtn").classList.toggle("on", on);
    if (!on) return;
    const ready = compareEngines(c);
    bar.innerHTML = `${ic("columns-2", "sm")} <b>Vergleich:</b> ${c.compare.map(id => { const x = engOf(id); return `<span class="tag ${x && x.state === "ready" ? "" : "warn"}">${esc(x ? x.model_name : id.split("/").pop())}${x && x.state === "ready" ? "" : " (nicht geladen)"}</span>`; }).join(" ")}
      ${ready.length < 2 ? '<span class="muted small-text">– mindestens 2 der Modelle müssen geladen sein</span>' : ""}
      <button type="button" class="btn small ghost" id="compareEnd">${ic("x", "sm")} Vergleich beenden</button>`;
  }
  $("#compareBar").addEventListener("click", (ev) => {
    if (!ev.target.closest("#compareEnd")) return;
    const c = currentChat(); if (c) { delete c.compare; saveChats(c); renderCompareBar(); updateChatAvailability(); }
  });
  $("#compareBtn").addEventListener("click", () => {
    const list = textEngines();
    if (list.length < 2) { toast("Zum Vergleichen mindestens zwei Sprachmodelle gleichzeitig laden (unter „Modelle“, z. B. eines auf der GPU und eines auf der NPU oder CPU).", "error"); return; }
    const c = currentChat() || newChat();
    const sel = new Set((c.compare || []).filter(id => list.some(x => x.model_id === id)));
    openModal("Modelle vergleichen", `<p class="muted small-text">Dieselbe Frage geht gleichzeitig an 2 oder 3 Modelle. Die Antworten erscheinen nebeneinander;
      mit „übernehmen“ wählst du, welche Antwort im weiteren Chat zählt.</p>
      <div class="cmp-pick">${list.map(x => `<label class="switch-row"><input type="checkbox" value="${esc(x.model_id)}" ${sel.has(x.model_id) ? "checked" : ""}> ${esc(x.model_name)} <span class="muted small-text">· ${esc(x.device)}</span></label>`).join("")}</div>
      <div class="row gap" style="justify-content:flex-end;margin-top:12px"><button class="btn" id="cmpOff">Kein Vergleich</button><button class="btn primary" id="cmpOn">Vergleichen</button></div>`, true);
    $("#cmpOff").addEventListener("click", () => { delete c.compare; saveChats(c); closeModal(); renderCompareBar(); });
    $("#cmpOn").addEventListener("click", () => {
      const ids = $$("#modalBody input:checked").map(x => x.value);
      if (ids.length < 2 || ids.length > 3) { toast("Bitte 2 oder 3 Modelle auswählen.", "error"); return; }
      c.compare = ids; saveChats(c); closeModal(); renderCompareBar(); updateChatAvailability();
      if (!TOUCH) $("#input").focus();
    });
  });

  // ---- Senden
  async function send() {
    const cur = currentChat();
    if (cur && S.gen[cur.id]) return;
    const text = input.value.trim();
    if (S.attachments.some(a => a.loading)) { toast("Die Datei wird noch gelesen – bitte kurz warten.", "error"); return; }
    if (!text && !S.attachments.length) return;
    const p = parseCmd(text);
    if (p && p.cmd.c === "neu") { input.value = ""; newChat(); return; }
    if (p && p.cmd.c === "merken") {
      if (!p.rest) { toast("Was soll ich mir merken? Beispiel: /merken Ich heisse Anna", "error"); return; }
      input.value = ""; input.style.height = "auto"; hideSlash(); remember(p.rest); return;
    }
    const cmpList = cur && cur.compare ? compareEngines(cur) : [];
    const e = chatEngine();
    if (!e && cmpList.length < 2) { toast(engList().some(x => x.state === "loading") ? "Das Modell wird noch geladen – bitte kurz warten." : "Kein Modell geladen. Bitte zuerst unter „Modelle“ ein Modell laden" + ((S.models || []).some(m => m.favorite) ? " oder oben einen Favoriten wählen." : "."), "error"); return; }
    const useCompare = cmpList.length >= 2 && !(e && e.kind === "image");
    if (!useCompare && e.kind === "image") {
      if (!text) { toast(e.image && e.image.video ? "Bitte beschreiben, was im Video passieren soll." : "Bitte beschreiben, was auf dem Bild sein soll.", "error"); return; }
      if (e.image && e.image.needs_image && !S.attachment) { toast("Dieses Modell braucht ein Startbild: bitte ein Bild anhängen.", "error"); return; }
    }
    if (p && !p.rest && !S.attachments.length) {
      const c0 = currentChat();
      if (!c0 || !c0.messages.some(m => m.role === "assistant" && !m.error)) { toast(`Bitte Text nach /${p.cmd.c} eingeben (oder zuerst eine Antwort erhalten, auf die er angewendet wird).`, "error"); return; }
    }
    const c = currentChat() || newChat();
    hideSlash();
    if (!useCompare && e.kind === "image") {
      const userMsg = { role: "user", content: text };
      if (S.attachment) userMsg.images = [S.attachment];
      c.messages.push(userMsg);
      if (c.title === "Neuer Chat") c.title = (e.image && e.image.video ? "🎬 " : "🎨 ") + text.slice(0, 44) + (text.length > 44 ? "…" : "");
      input.value = ""; input.style.height = "auto";
      return startImage(c, e, text);
    }
    const userMsg = { role: "user", content: p ? p.rest : text };
    if (p) { userMsg.cmd = p.cmd.c; if (p.arg) userMsg.cmdArg = p.arg; }
    const imgs = S.attachments.filter(a => a.kind === "image").map(a => a.data);
    const files = S.attachments.filter(a => a.kind === "file").map(a => ({ name: a.name, text: a.text, chars: a.chars, truncated: !!a.truncated }));
    if (imgs.length) userMsg.images = imgs;
    if (files.length) userMsg.files = files;
    c.messages.push(userMsg);
    const t0 = text || (files[0] ? "📄 " + files[0].name : "Bild");
    if (c.title === "Neuer Chat") { c.title = PROVISIONAL(t0); c.autoTitle = c.title; }
    input.value = ""; input.style.height = "auto";
    clearAttachment();
    return answerNow(c);
  }
  // Antwort auf die letzte Nachricht starten (normal oder als Modellvergleich)
  function answerNow(c) {
    const cmp = c.compare ? compareEngines(c) : [];
    if (cmp.length >= 2) return startCompare(c, cmp);
    const e = chatEngine();
    if (!e) { toast("Kein Modell geladen.", "error"); saveChats(c); renderMessages(); return; }
    return startAnswer(c, e);
  }

  function chatBody(c, e, apiMsgs, jobId, extra) {
    c.model_id = c.model_id || e.model_id;
    const firstAnswer = !c.messages.some(m => m.role === "assistant" && !m.job && !m.error && !(m.answers || []).some(a => a.job));
    const body = { job_id: jobId, chat_id: c.id, model_id: e.model_id, messages: apiMsgs, temperature: asstOf(c).temperature ?? 0.7,
      max_tokens: chatSettings.max_tokens, thinking: chatSettings.thinking || "auto", memory: true,
      profile: window.LAI_profileId ? window.LAI_profileId() : "" };
    if (c.autoTitle && c.title === c.autoTitle && firstAnswer) { body.auto_title = true; body.title_old = c.title; }
    if (window.LAI_chatExtras) Object.assign(body, window.LAI_chatExtras(c, e));
    return Object.assign(body, extra || {});
  }

  // Eine Textantwort starten. opts.at = vorhandene Nachricht (neue Version) wiederverwenden,
  // opts.summary/extra = Zusammenfassung mit zusätzlicher Anweisung.
  function startAnswer(c, e, opts) {
    opts = opts || {};
    const jobId = newJobId();
    const at = opts.at != null ? opts.at : c.messages.length;
    const apiMsgs = buildApi(c, at, e);
    if (opts.extra) apiMsgs.push({ role: "user", content: opts.extra });
    const asst = opts.at != null ? c.messages[at] : {};
    Object.assign(asst, { role: "assistant", content: "", reasoning: "", model: `${e.model_name} · ${e.device}`, model_id: e.model_id, job: jobId });
    if (opts.summary) asst.summary = true;
    if (opts.at == null) c.messages.push(asst);
    LS.set("activeChat", S.activeChat); putChat(c).catch(() => saveChats(c)); renderChatList(); renderMessages();
    const body = JSON.stringify(chatBody(c, e, apiMsgs, jobId, opts.summary ? { auto_title: false } : null));
    return followJob(c, asst, (signal) => fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, signal, body }));
  }

  function startCompare(c, engines) {
    const group = { role: "assistant", kind: "compare", pick: 0, answers: [] };
    const reqs = engines.slice(0, 3).map(e => {
      const jobId = newJobId();
      const a = { role: "assistant", content: "", reasoning: "", model: `${e.model_name} · ${e.device}`, model_id: e.model_id, job: jobId };
      group.answers.push(a);
      return { e, a, jobId, msgs: buildApi(c, c.messages.length, e) };
    });
    c.messages.push(group);
    LS.set("activeChat", S.activeChat); putChat(c).catch(() => saveChats(c)); renderChatList(); renderMessages();
    const g = S.gen[c.id] = newGen(false);
    return Promise.all(reqs.map((r, k) => {
      const body = JSON.stringify(chatBody(c, r.e, r.msgs, r.jobId, k ? { auto_title: false } : null));
      return followJob(c, r.a, (signal) => fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, signal, body }), { g });
    }));
  }

  // Bild erzeugen: Beschreibung (+ optional angehängtes Bild für Bild → Bild) an das Bildmodell.
  // at = vorhandene Nachricht (neue Version) wiederverwenden.
  function startImage(c, e, text, at) {
    const opts = imageOpts(), attach = S.attachment, vid = !!(e.image && e.image.video);
    clearAttachment();
    const jobId = newJobId();
    const asst = at != null ? c.messages[at] : {};
    ["images", "image_url", "video_url", "image_meta", "error", "stopped", "stats"].forEach(k => delete asst[k]);
    Object.assign(asst, { role: "assistant", kind: "image", video: vid, content: "", reasoning: "", prompt: text, model: `${e.model_name} · ${e.device}`, job: jobId });
    if (at == null) c.messages.push(asst);
    LS.set("activeChat", S.activeChat); putChat(c).catch(() => saveChats(c)); renderChatList(); renderMessages();
    const body = JSON.stringify({ job_id: jobId, chat_id: c.id, model_id: e.model_id, prompt: text, image: attach || undefined, image_opts: opts });
    return followJob(c, asst, (signal) => fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, signal, body }));
  }

  // ---- Wissen: Chat mit einer Sammlung starten / ein Dokument zusammenfassen (neuer Chat)
  function textEngine() {
    const e = chatEngine();
    if (e && e.kind !== "image") return e;
    return readyEngines().filter(x => x.kind !== "image").sort((a, b) => (b.last_used || 0) - (a.last_used || 0))[0] || null;
  }
  function askKnowledge(cid) {
    location.hash = "#chat";
    let c = currentChat();
    if (!c || c.messages.length) c = newChat();
    c.knowledge = [cid];
    const e = textEngine(); if (e) c.model_id = e.model_id;
    saveChats(c); renderChatList(); renderMessages(); renderModelPicker(); updateChatAvailability();
    if (!TOUCH) setTimeout(() => $("#input").focus(), 80);
  }
  function startDocSummary(k) {
    const e = textEngine();
    if (!e) { toast("Zum Zusammenfassen bitte zuerst unter „Meine Modelle“ ein Chatmodell laden.", "error"); return; }
    location.hash = "#chat";
    const c = newChat();
    c.knowledge = [k.cid]; c.model_id = e.model_id;
    const lbl = { kurz: "kurz", normal: "", lang: "ausführlich" }[k.detail || "normal"];
    c.title = "📄 " + k.name.slice(0, 50);
    c.messages.push({ role: "user", content: `Fasse das Dokument „${k.name}“ ${lbl ? lbl + " " : ""}zusammen.`, files: [{ name: k.name, chars: k.chars || 0 }] });
    const jobId = newJobId();
    const asst = { role: "assistant", content: "", reasoning: "", model: `${e.model_name} · ${e.device}`, model_id: e.model_id, job: jobId, progress: { step: 0, total: 0, stage: "Startet …" } };
    c.messages.push(asst);
    LS.set("activeChat", S.activeChat); putChat(c).catch(() => saveChats(c)); renderChatList(); renderMessages(); renderModelPicker(); updateChatAvailability();
    const body = JSON.stringify({ job_id: jobId, chat_id: c.id, model_id: e.model_id, cid: k.cid, did: k.did, detail: k.detail || "normal" });
    return followJob(c, asst, (signal) => fetch("/api/knowledge/summarize", { method: "POST", headers: { "Content-Type": "application/json" }, signal, body }));
  }

  const newGen = (follower) => ({ jobs: [], aborts: new Set(), userStopped: false, follower: !!follower, n: 0 });
  // Liest eine Antwort aus dem Server. Die Antwort wird im Server erzeugt – unabhängig vom Browser.
  // Bricht die Verbindung ab (WLAN, Server kurz weg) oder wird die Seite neu geladen, hängt sich
  // die Seite wieder an und holt die verpassten Teile nach (?from=Anzahl bereits erhaltener Teile).
  async function followJob(c, asst, firstRequest, opts) {
    opts = opts || {};
    const follower = !!opts.follower;
    const box = $("#messages");
    let lastRender = 0, received = 0, finished = false, warned = false, tries = 0;
    const g = opts.g || S.gen[c.id] || (S.gen[c.id] = newGen(follower));
    if (!S.gen[c.id]) S.gen[c.id] = g;
    g.n++;
    if (asst.job) g.jobs.push(asst.job);
    updateComposer(); renderChatList(); renderCtx();

    const apply = (ev) => {
      if (ev.type === "delta") asst.content += ev.text;
      else if (ev.type === "think") asst.reasoning += ev.text;
      else if (ev.type === "progress") asst.progress = { step: ev.step, total: ev.total, stage: ev.stage || "" };
      else if (ev.type === "image") {
        const meta = { width: ev.width, height: ev.height, steps: ev.steps, seed: ev.seed, seconds: ev.seconds, i2i: ev.image_to_image };
        if (!ev.index) { asst.image_url = ev.url; asst.image_meta = meta; }
        if (ev.count > 1) { asst.images = asst.images || []; asst.images[ev.index || 0] = { url: ev.url, meta }; }
        delete asst.progress;
      }
      else if (ev.type === "video") {
        asst.video_url = ev.url; asst.video = true; delete asst.progress;
        asst.image_meta = { width: ev.width, height: ev.height, steps: ev.steps, seed: ev.seed, seconds: ev.seconds, i2i: ev.image_to_image, frames: ev.frames, fps: ev.fps };
      }
      else if (ev.type === "tool") (asst.tools = asst.tools || []).push({ name: ev.name, args: ev.args, result: ev.result, error: ev.error });
      else if (ev.type === "sources") asst.sources = ev.sources || [];
      else if (ev.type === "file") (asst.files_out = asst.files_out || []).push({ name: ev.name, url: ev.url, size: ev.size });
      else if (ev.type === "title") { if (c.title === c.autoTitle) { c.title = ev.title; c.autoTitle = ev.title; renderChatList(); if (currentChat() === c) $("#chatTitle").textContent = c.title; } }
      else if (ev.type === "done") {
        asst.stats = ev.stats; asst.stopped = ev.stopped; delete asst.progress; finished = true;
        if (!ev.stopped && !asst.error && window.LAI_tts) window.LAI_tts.readOnce(asst, asst.content || "");
      }
      else if (ev.type === "error") { asst.error = true; asst.content += (asst.content ? "\n\n" : "") + "**Fehler:** " + ev.message; finished = true; }
    };
    const redraw = (final) => {
      const now = performance.now();
      if (!final && now - lastRender < 60) return;
      lastRender = now;
      if (currentChat() !== c) return;
      const top = c.messages.find(m => m === asst || (m.answers && m.answers.includes(asst)));
      const idx = c.messages.indexOf(top);
      const node = idx >= 0 ? box.querySelector(`:scope > [data-i="${idx}"]`) : null;
      if (!node) return;
      const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
      const tmp = document.createElement("div");
      tmp.innerHTML = msgHtml(top, false, idx);
      const fresh = tmp.firstElementChild;
      if (node.classList.contains("dim")) fresh.classList.add("dim");
      node.replaceWith(fresh);
      window.enhanceRich(fresh, { diagrams: final });
      if (atBottom) box.scrollTop = box.scrollHeight;
    };

    let request = firstRequest;
    const ctl = { abort: null };
    while (!finished && !S.stopped) {
      ctl.abort = new AbortController();
      g.aborts.add(ctl.abort);
      try {
        const r = await request(ctl.abort.signal);
        if (r.status === 404) {  // Server kennt die Antwort nicht mehr (neu gestartet)
          asst.stopped = true; asst.interrupted = true; finished = true; break;
        }
        if (!r.ok) {
          let msg = "Fehler " + r.status;
          try { const d = await r.json(); msg = d.detail || msg; } catch { /* */ }
          asst.error = true; asst.content += (asst.content ? "\n\n" : "") + "**Fehler:** " + msg; finished = true; break;
        }
        if (warned) { toast("Verbindung wieder da – Antwort läuft weiter.", "ok"); warned = false; }
        tries = 0;
        const reader = r.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let idx;
          while ((idx = buf.indexOf("\n\n")) >= 0) {
            const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
            if (!chunk.startsWith("data:")) continue;
            received++;
            let ev; try { ev = JSON.parse(chunk.slice(5)); } catch { continue; }
            apply(ev);
          }
          redraw(false);
        }
      } catch (err) {
        if (err.name === "AbortError" && (g.userStopped || S.stopped)) { asst.stopped = true; finished = true; break; }
      } finally { g.aborts.delete(ctl.abort); }
      if (finished || S.stopped) break;
      // Verbindung unterbrochen -> warten und neu anhängen (die Antwort läuft im Server weiter)
      tries++;
      if (!warned && tries > 1) { toast("Verbindung zum Server unterbrochen – warte und verbinde neu …"); warned = true; }
      await new Promise(res => setTimeout(res, Math.min(5000, 500 * tries)));
      request = (signal) => fetch(`/api/chat/jobs/${encodeURIComponent(asst.job)}/stream?from=${received}`, { signal });
    }
    delete asst.job;
    delete asst.progress;
    g.n--;
    redraw(true);
    if (g.n > 0) return;  // Modellvergleich: andere Antworten laufen noch
    if (S.gen[c.id] === g) delete S.gen[c.id];
    // Mitlesendes Gerät: nicht selbst speichern – der Server hat die fertige Antwort schon im Chat
    if (g.follower && !asst.interrupted) S.synced[c.id] = chatKey(c); else saveChats(c);
    if (currentChat() === c) renderMessages();
    updateComposer(); renderChatList(); renderCtx();
    if (currentChat() !== c && !asst.error && !g.follower) toast(`Antwort fertig im Chat „${c.title}“.`, "ok");
    if (!asst.error && !g.follower && window.LAI_notifyDone) window.LAI_notifyDone(c, asst);
  }

  // Laufende Antworten (nach Neuladen der Seite oder von einem anderen Gerät gestartet) live mitlesen
  function followRunningJobs() {
    for (const c of S.chats) {
      if (S.gen[c.id]) continue;
      const last = c.messages[c.messages.length - 1];
      if (!last || last.role !== "assistant") continue;
      const running = last.kind === "compare" ? (last.answers || []).filter(a => a.job) : last.job ? [last] : [];
      if (!running.length) continue;
      const g = S.gen[c.id] = newGen(true);
      for (const asst of running) {
        // alles ab Beginn neu abholen (der Server hat die komplette Antwort) - alle Chats gleichzeitig
        const backup = { content: asst.content, reasoning: asst.reasoning };
        asst.content = ""; asst.reasoning = ""; delete asst.tools; delete asst.sources; delete asst.files_out;
        let gotAny = false;
        followJob(c, asst, async (signal) => {
          const r = await fetch(`/api/chat/jobs/${encodeURIComponent(asst.job)}/stream?from=0`, { signal });
          gotAny = r.ok;
          return r;
        }, { follower: true, g }).then(() => {
          if (!gotAny && !asst.content) { asst.content = backup.content; asst.reasoning = backup.reasoning; saveChats(c); renderMessages(); }
        });
      }
    }
  }

  // ---- Schnellbefehle: Menü beim Tippen von „/“
  let slashSel = 0;
  function hideSlash() { $("#slashMenu").classList.add("hidden"); }
  function slashItems() {
    const v = input.value;
    const m = v.match(/^\/([\wäöüÄÖÜ]*)$/);
    if (!m) return [];
    const q = m[1].toLowerCase();
    return CMDS.filter(x => x.c.startsWith(q));
  }
  function renderSlash() {
    const items = slashItems(), box = $("#slashMenu");
    if (!items.length) { hideSlash(); return; }
    slashSel = Math.min(slashSel, items.length - 1);
    box.innerHTML = items.map((x, k) => `<button type="button" class="${k === slashSel ? "sel" : ""}" data-c="${esc(x.c)}"><code>/${esc(x.c)}</code><span>${esc(x.d)}</span></button>`).join("");
    box.classList.remove("hidden");
  }
  function pickSlash(cmd) { input.value = "/" + cmd + " "; hideSlash(); input.focus(); input.dispatchEvent(new Event("input")); }
  $("#slashMenu").addEventListener("mousedown", (ev) => { const b = ev.target.closest("button[data-c]"); if (b) { ev.preventDefault(); pickSlash(b.dataset.c); } });
  input.addEventListener("input", () => { slashSel = 0; renderSlash(); });
  input.addEventListener("keydown", (ev) => {
    if ($("#slashMenu").classList.contains("hidden")) return;
    const items = slashItems();
    if (ev.key === "ArrowDown") { ev.preventDefault(); slashSel = (slashSel + 1) % items.length; renderSlash(); }
    else if (ev.key === "ArrowUp") { ev.preventDefault(); slashSel = (slashSel - 1 + items.length) % items.length; renderSlash(); }
    else if (ev.key === "Tab" || (ev.key === "Enter" && !ev.shiftKey)) { ev.preventDefault(); ev.stopImmediatePropagation(); pickSlash(items[slashSel].c); }
    else if (ev.key === "Escape") hideSlash();
  }, true);
  input.addEventListener("blur", () => setTimeout(hideSlash, 150));

  // ------------------------------------------------------------------ Spracheingabe (Whisper, lokal)
  const VSTATE = { off: "aus", loading: "lädt …", ready: "bereit", error: "Fehler" };
  function renderVoiceStatus(v) {
    v = v || { state: "off" };
    S.voiceStatus = v;
    const ind = $("#voiceInd");
    ind.classList.toggle("hidden", v.state !== "ready");  // nur zeigen, wenn die Spracherkennung bereit ist
    ind.classList.toggle("rec", !!(v.recording || v.transcribing));
    ind.classList.toggle("loading", v.state === "loading");
    ind.title = v.state === "error" ? "Spracheingabe: " + (v.error || "Fehler")
      : `Spracheingabe ${VSTATE[v.state] || v.state}${v.model ? ` · ${v.model} auf ${v.device}` : ""}${v.recording ? " · nimmt auf …" : v.transcribing ? " · erkennt …" : ""}`;
    if (S.tab === "settings" && $("#voiceState")) {
      $("#voiceState").innerHTML = v.state === "error" ? `<span style="color:var(--red)">${esc(v.error || "Fehler")}</span>`
        : `${v.state === "loading" ? '<span class="spinner"></span> ' : v.state === "ready" ? "● " : ""}${esc(VSTATE[v.state] || v.state)}${v.model ? ` · ${esc(v.model)} auf ${esc(v.device)}` : ""}${v.recording ? " · 🔴 nimmt auf" : v.transcribing ? " · erkennt …" : ""}`;
      $("#voiceStartBtn").textContent = v.state === "off" || v.state === "error" ? "Starten" : "Neu starten";
      $("#voiceStopBtn").classList.toggle("hidden", v.state === "off");
      if (S.voiceInfo && v.state === "ready" && S.voiceInfoState !== "ready") loadVoice();
      S.voiceInfoState = v.state;
    }
  }

  async function loadVoice() {
    try { renderVoice(await api("/api/voice")); } catch (e) { toast(e.message, "error"); }
  }
  function renderVoice(d) {
    S.voiceInfo = d;
    const s = d.settings, win = d.os === "windows";
    $$("#voicePanel .win-only").forEach(el => el.classList.toggle("hidden", !win));
    $("#voiceIntro").innerHTML = win
      ? `Wie „Wispr Flow“, aber alles lokal: In <b>jedem Programm</b> (Word, Browser, Mail …) das Tastenkürzel <b>${esc(d.hotkeys[s.voice_hotkey] || s.voice_hotkey)}</b> ${s.voice_mode === "hold" ? "gedrückt halten, sprechen, loslassen" : "drücken, sprechen, nochmals drücken"} – der Text wird dort eingefügt, wo der Cursor steht. Im Chat gibt es zusätzlich den 🎤-Knopf. Nichts verlässt deinen Rechner.`
      : `Im Chat auf 🎤 klicken, sprechen, nochmals klicken – der Text erscheint im Eingabefeld. (Ein Tastenkürzel für alle Programme gibt es nur unter Windows.) Alles läuft lokal.`;
    // empfohlene Modelle + installierte
    const rec = d.recommended.map(r => `<div class="vr"><b>${esc(r.label)}</b><span class="muted">ca. ${r.size_mb >= 1000 ? (r.size_mb / 1000).toFixed(1).replace(".", ",") + " GB" : r.size_mb + " MB"} · ${esc(r.note)}</span><div style="margin-top:6px">${r.downloaded ? '<span class="tag good">✓ heruntergeladen</span>'
      : r.download_state && ["queued", "running", "paused"].includes(r.download_state) ? `<span class="tag warn">Download ${r.download_state === "paused" ? "pausiert" : "läuft"} – siehe Modelle finden</span>`
        : `<button class="btn small primary" data-vdl="${esc(r.repo)}" data-size="${r.size_mb}">Herunterladen</button>`}</div></div>`).join("");
    const inst = d.models.map(m => `<div class="vm"><span>🎙 <b>${esc(m.name)}</b></span><span class="muted">${fmtBytes(m.size)}${m.english_only ? " · nur Englisch" : ""}</span>
      <button class="btn small danger" data-vdel="${esc(m.id)}">Löschen</button></div>`).join("");
    $("#voiceModels").innerHTML = `<div class="small-text"><b>Spracherkennungs-Modelle</b> (Whisper, von Intel für OpenVINO umgewandelt). Sie erscheinen nicht unter „Meine Modelle“, nur hier.
      Weitere findest du unter <a href="#hub" id="vHubLink">Modelle finden → OpenVINO → Typ „Sprache → Text“</a>.</div>
      <div class="voice-rec">${rec}</div>${inst ? `<div class="voice-models">${inst}</div>` : '<div class="note warn small-text">Noch kein Modell heruntergeladen – oben eines wählen.</div>'}`;
    $$("[data-vdl]", $("#voiceModels")).forEach(b => b.addEventListener("click", async () => {
      try {
        await api("/api/downloads", { body: { repo: b.dataset.vdl, kind: "openvino", label: b.dataset.vdl.split("/")[1], total: +b.dataset.size * 1e6 } });
        toast("Download gestartet – Fortschritt unter „Modelle finden“.", "ok"); pollStatus(); setTimeout(loadVoice, 800);
      } catch (e) { toast(e.message, "error"); }
    }));
    $$("[data-vdel]", $("#voiceModels")).forEach(b => b.addEventListener("click", async () => {
      if (!confirmBox("Dieses Spracherkennungs-Modell von der Festplatte löschen?")) return;
      try { renderVoice(await api("/api/voice/models/delete", { body: { id: b.dataset.vdel } })); } catch (e) { toast(e.message, "error"); }
    }));
    $("#vHubLink").addEventListener("click", () => { setTimeout(() => { const t = $$("#typeChips .chip").find(c => c.dataset.type === "asr"); const k = $$(".subtab[data-kind]").find(x => x.dataset.kind === "openvino"); if (k) k.click(); if (t) t.click(); }, 300); });
    // Auswahlfelder
    const opt = (o, cur) => Object.entries(o).map(([k, l]) => `<option value="${esc(k)}" ${k === cur ? "selected" : ""}>${esc(l)}</option>`).join("");
    $("#vModel").innerHTML = d.models.length ? d.models.map(m => `<option value="${esc(m.id)}" ${m.id === s.voice_model ? "selected" : ""}>${esc(m.name)}</option>`).join("") : '<option value="">– noch keines –</option>';
    const devs = {}; ["GPU", "NPU", "CPU"].forEach(x => { const a = d.availability[x]; devs[x] = x + (a && a.available ? "" : " (nicht verfügbar)") + (x === d.default_device ? " – empfohlen" : ""); });
    $("#vDevice").innerHTML = opt(devs, s.voice_device || d.default_device);
    $("#vLang").innerHTML = opt(d.languages, s.voice_language);
    $("#vHotkey").innerHTML = opt(d.hotkeys, s.voice_hotkey);
    $("#vMode").value = s.voice_mode;
    $("#vTranslateTo").innerHTML = opt(d.translate_languages, s.voice_translate_to || "en");
    if (document.activeElement !== $("#vWords")) $("#vWords").value = s.voice_words || "";
    $("#vAutostart").checked = !!s.voice_autostart; $("#vPolish").checked = !!s.voice_polish;
    $("#vTranslate").checked = !!s.voice_translate;
    $("#vSounds").checked = !!s.voice_sounds; $("#vRestore").checked = !!s.voice_restore_clipboard;
    const sv = d.status.svc || {};
    $("#voiceLast").innerHTML = [sv.hotkey_note ? `⚠ ${esc(sv.hotkey_note)}` : "", sv.error_mic ? `⚠ ${esc(sv.error_mic)}` : "",
      sv.last_error ? `⚠ ${esc(sv.last_error)}` : "",
      sv.last_text ? `Zuletzt erkannt (${String(sv.last_seconds).replace(".", ",")} s): „${esc(sv.last_text.slice(0, 200))}“` : ""].filter(Boolean).join("<br>");
    renderVoiceStatus(Object.assign({}, S.voiceStatus, { state: d.status.state, model: d.status.model, device: d.status.device, error: d.status.error }));
  }
  async function saveVoice(upd) {
    try { renderVoice(await api("/api/voice/settings", { body: upd })); toast("Gespeichert.", "ok"); } catch (e) { toast(e.message, "error"); loadVoice(); }
  }
  [["#vModel", "voice_model"], ["#vDevice", "voice_device"], ["#vLang", "voice_language"], ["#vHotkey", "voice_hotkey"], ["#vMode", "voice_mode"]]
    .forEach(([sel, key]) => $(sel).addEventListener("change", () => saveVoice({ [key]: $(sel).value })));
  [["#vAutostart", "voice_autostart"], ["#vPolish", "voice_polish"], ["#vTranslate", "voice_translate"],
    ["#vSounds", "voice_sounds"], ["#vRestore", "voice_restore_clipboard"]]
    .forEach(([sel, key]) => $(sel).addEventListener("change", () => saveVoice({ [key]: $(sel).checked })));
  $("#vTranslateTo").addEventListener("change", () => saveVoice({ voice_translate_to: $("#vTranslateTo").value }));
  $("#vWords").addEventListener("change", () => saveVoice({ voice_words: $("#vWords").value.trim() }));
  $("#voiceStartBtn").addEventListener("click", async () => {
    try { renderVoice(await api("/api/voice/start", { body: {} })); toast("Spracheingabe startet …"); } catch (e) { toast(e.message, "error"); }
  });
  $("#voiceStopBtn").addEventListener("click", async () => {
    try { renderVoice(await api("/api/voice/stop", { body: {} })); } catch (e) { toast(e.message, "error"); }
  });
  let voiceSrtUrl = "";
  $("#voiceFileRun").addEventListener("click", async () => {
    const file = $("#voiceFile").files[0];
    if (!file) { toast("Bitte zuerst eine Audio- oder Videodatei auswählen.", "error"); return; }
    const b = $("#voiceFileRun"), status = $("#voiceFileStatus");
    b.disabled = true; status.textContent = "Tonspur wird vorbereitet und lokal transkribiert …";
    $("#voiceFileResult").classList.add("hidden");
    try {
      const settings = S.voiceInfo && S.voiceInfo.settings || {};
      const query = new URLSearchParams({ filename: file.name, language: settings.voice_language || "de" });
      const r = await fetch("/api/voice/transcribe-file?" + query, {
        method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, body: file
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || d.error || "Fehler " + r.status);
      $("#voiceFileText").value = d.text || "";
      $("#voiceFileSummary").textContent = [d.summary || d.summary_error || "Keine Zusammenfassung verfügbar.", d.summary_note]
        .filter(Boolean).join("\n\n");
      $("#voiceFileResult").classList.remove("hidden");
      if (voiceSrtUrl) URL.revokeObjectURL(voiceSrtUrl);
      voiceSrtUrl = URL.createObjectURL(new Blob([d.srt], { type: "application/x-subrip;charset=utf-8" }));
      $("#voiceSrtDownload").href = voiceSrtUrl;
      $("#voiceSrtDownload").classList.remove("hidden");
      status.textContent = `${d.segments} Abschnitte · ${String(d.audio_seconds).replace(".", ",")} Sekunden Audio`;
    } catch (e) {
      status.textContent = "";
      toast(e.message, "error");
    } finally { b.disabled = false; }
  });

  // ---- Mikrofon-Knopf im Chat: im Browser aufnehmen, lokal erkennen lassen, ins Eingabefeld schreiben
  const MIC = { rec: false, busy: false };
  function micUi() {
    const b = $("#micBtn");
    b.classList.toggle("rec", MIC.rec); b.classList.toggle("busy", MIC.busy);
    b.title = MIC.rec ? "Aufnahme läuft – klicken zum Beenden" : MIC.busy ? "Wird erkannt …" : "Spracheingabe: klicken, sprechen, nochmals klicken (lokale Spracherkennung)";
    b.innerHTML = MIC.busy ? '<span class="spinner"></span>' : MIC.rec ? ic("square") : ic("mic");
  }
  async function micStart() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast(window.isSecureContext ? "Dieser Browser erlaubt hier keinen Mikrofon-Zugriff."
        : "Das Mikrofon im Browser geht nur direkt am Laptop (über das Heimnetz sperren Browser es ohne HTTPS). Tipp: die Diktierfunktion der Handy-Tastatur verwenden.", "error");
      return;
    }
    try {
      MIC.stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
    } catch (e) { toast("Kein Zugriff aufs Mikrofon: " + e.message + " (Browser-Berechtigung prüfen)", "error"); return; }
    const AC = window.AudioContext || window.webkitAudioContext;
    MIC.ctx = new AC();
    MIC.chunks = []; MIC.rate = MIC.ctx.sampleRate;
    MIC.src = MIC.ctx.createMediaStreamSource(MIC.stream);
    MIC.node = MIC.ctx.createScriptProcessor(4096, 1, 1);
    MIC.node.onaudioprocess = (e) => { if (MIC.rec) MIC.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0))); };
    MIC.src.connect(MIC.node); MIC.node.connect(MIC.ctx.destination);
    MIC.rec = true; micUi();
    const v = S.voiceStatus || {};
    if (v.state !== "ready") toast(v.state === "loading" ? "Spracherkennung lädt noch – sprich ruhig schon." : "Spracherkennung wird gestartet – sprich ruhig schon.");
  }
  function resample16k(chunks, rate) {
    const n = chunks.reduce((a, c) => a + c.length, 0), all = new Float32Array(n);
    let o = 0; for (const c of chunks) { all.set(c, o); o += c.length; }
    if (rate === 16000) return all;
    const ratio = rate / 16000, out = new Float32Array(Math.floor(n / ratio));
    for (let i = 0; i < out.length; i++) {  // Mittelwert über das Fenster (einfacher Tiefpass) statt nur Punkte
      const a = Math.floor(i * ratio), b = Math.min(n, Math.floor((i + 1) * ratio));
      let sum = 0; for (let j = a; j < b; j++) sum += all[j];
      out[i] = b > a ? sum / (b - a) : all[a] || 0;
    }
    return out;
  }
  async function micStop() {
    MIC.rec = false;
    try { MIC.node.disconnect(); MIC.src.disconnect(); } catch { /* */ }
    MIC.stream.getTracks().forEach(t => t.stop());
    const pcm = resample16k(MIC.chunks, MIC.rate);
    try { MIC.ctx.close(); } catch { /* */ }
    if (pcm.length < 16000 * 0.4) { micUi(); toast("Zu kurz – nochmals versuchen."); return; }
    MIC.busy = true; micUi();
    try {
      const r = await fetch("/api/voice/transcribe", { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: pcm.buffer });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "Fehler " + r.status);
      let t = (d.text || "").trim();
      if (!S.voiceInfo) S.voiceInfo = await api("/api/voice");
      const settings = S.voiceInfo.settings || {};
      if (t && settings.voice_translate) {
        const translated = await api("/api/voice/translate", { body: { text: t, target: settings.voice_translate_to || "en" } });
        t = (translated.text || "").trim();
      }
      if (!t) toast("Nichts verstanden – bitte deutlicher oder näher am Mikrofon sprechen.");
      else {
        const el = $("#input"), a = el.selectionStart ?? el.value.length, b = el.selectionEnd ?? el.value.length;
        const before = el.value.slice(0, a), sep = before && !/\s$/.test(before) ? " " : "";
        el.value = before + sep + t + el.value.slice(b);
        el.focus(); el.selectionStart = el.selectionEnd = (before + sep + t).length;
        el.dispatchEvent(new Event("input"));
      }
    } catch (e) {
      toast(e.message + (/kein Spracherkennungs-Modell/i.test(e.message) ? " – Einstellungen & System → Spracheingabe." : ""), "error");
    } finally { MIC.busy = false; micUi(); }
  }
  $("#micBtn").addEventListener("click", () => { if (MIC.busy) return; if (MIC.rec) micStop(); else micStart(); });

  // ------------------------------------------------------------------ Einstellungen & System
  async function loadSystem() {
    try {
      const d = await api("/api/system");
      const s = d.system, dv = d.devices;
      const ov = dv.openvino;
      const ovDevs = ov ? (ov.ok ? ov.devices.map(x => `<b>${esc(x.id)}</b>: ${esc(x.name)}`).join("<br>") || "keine" : `<span style="color:var(--red)">${esc(ov.error || "Fehler")}</span>`) : '<span class="spinner"></span> wird erkannt …';
      const vk = dv.vulkan;
      const vkDevs = vk ? (vk.ok ? vk.devices.map(x => esc(x.name)).join("<br>") : esc(vk.reason)) : '<span class="spinner"></span> wird erkannt …';
      $("#hwInfo").innerHTML = `
        <div class="k">Prozessor</div><div class="v">${esc(s.cpu)} (${s.cores_physical} Kerne / ${s.cores_logical} Threads)</div>
        <div class="k">Arbeitsspeicher</div><div class="v">${fmtBytes(s.ram.total)} gesamt, ${fmtBytes(s.ram.available)} frei</div>
        <div class="k">Festplatte (App-Laufwerk)</div><div class="v">${fmtBytes(s.disk.free)} frei von ${fmtBytes(s.disk.total)}</div>
        <div class="k">OpenVINO-Geräte</div><div class="v">${ovDevs}</div>
        <div class="k">Vulkan-GPU (llama.cpp)</div><div class="v">${vkDevs}</div>
        <div class="k">Betriebssystem</div><div class="v">${esc(s.os)}</div>
        <div class="k">App-Ordner</div><div class="v">${esc(s.root)}</div>`;
      const en = d.engines;
      const row = (k, label) => en[k] ? `<div class="k">${label}</div><div class="v">${esc(en[k].tag)}${en[k].installed ? ` <span class="muted small-text">(${esc(en[k].installed.replace("T", " "))})</span>` : ""}</div>` : `<div class="k">${label}</div><div class="v" style="color:var(--yellow)">nicht installiert</div>`;
      const sdRow = (k, label) => en[k] ? row(k, label) : `<div class="k">${label}</div><div class="v muted">wird beim ersten GGUF-Bildmodell geladen</div>`;
      $("#engineInfo").innerHTML = row("cpu", "llama.cpp CPU") + row("vulkan", "llama.cpp Vulkan") +
        sdRow("sd-cpu", "stable-diffusion.cpp CPU (Bilder/Videos)") + sdRow("sd-vulkan", "stable-diffusion.cpp Vulkan") +
        `<div class="k">OpenVINO / GenAI</div><div class="v">${ov && ov.ok ? esc(ov.version.split("-")[0]) + " / " + esc((ov.genai_version || "").split("-")[0]) : "–"}</div>`;
      if (!dv.detected) setTimeout(() => { if (S.tab === "settings") loadSystem(); }, 2500);
    } catch (e) { toast(e.message, "error"); }
  }
  $("#redetectBtn").addEventListener("click", async () => { await api("/api/devices/redetect", { body: {} }); toast("Geräte werden neu erkannt …"); setTimeout(loadSystem, 800); setTimeout(loadSystem, 6000); });

  $("#updateEnginesBtn").addEventListener("click", async () => {
    if (engList().length && !confirmBox("Die geladenen Modelle werden dafür entladen. Fortfahren?")) return;
    try { S.engOldPid = (await api("/api/health")).pid; } catch { S.engOldPid = null; }
    try { await api("/api/engines/update", { body: {} }); toast("Engine-Update gestartet …"); pollStatus(); }
    catch (err) { toast(err.message, "error"); }
  });

  async function waitForEngineRestart() {
    if (S.waitingRestart) return;
    S.waitingRestart = true;
    for (let i = 0; i < 300; i++) {  // bis zu 5 Minuten: uv installiert beim Neustart die neuen OpenVINO-Pakete
      await new Promise(r => setTimeout(r, 1000));
      try { const h = await (await fetch("/api/health", { cache: "no-store" })).json(); if (S.engOldPid == null || h.pid !== S.engOldPid) { location.reload(); return; } } catch { /* noch nicht bereit */ }
    }
    S.waitingRestart = false;
    $("#updateStatus").innerHTML = `<div class="note warn">LocalAI ist noch nicht wieder erreichbar. Bitte ${START()} erneut starten.</div>`;
  }

  function renderUpdate(u) {
    const box = $("#updateStatus");
    $("#updateEnginesBtn").disabled = u.running || u.restarting;
    if (u.restarting) {
      box.innerHTML = (u.results || []).map(r => `<div style="color:var(--green)">✓ ${esc(r)}</div>`).join("") +
        '<div><span class="spinner"></span> LocalAI startet neu und installiert OpenVINO (kann ein paar Minuten dauern) …</div>';
      waitForEngineRestart();
      return;
    }
    if (u.running) {
      box.innerHTML = `<span class="spinner"></span> ${esc(u.step)} ${u.message ? "– " + esc(u.message) : ""}
        ${u.progress != null ? `<div class="progress"><div style="width:${(u.progress * 100).toFixed(1)}%"></div></div>` : ""}`;
    } else if (u.finished_at) {
      box.innerHTML = (u.results || []).map(r => `<div style="color:var(--green)">✓ ${esc(r)}</div>`).join("") +
        (u.error ? `<div class="note err"><pre>${esc(u.error)}</pre></div>` : "");
    } else box.innerHTML = "";
  }

  async function loadSettings() {
    try {
      const d = await api("/api/settings");
      $("#tokenStatus").textContent = d.hf_token_set ? `Token gespeichert (${d.hf_token_preview})` : "Kein Token gespeichert.";
      if (document.activeElement !== $("#ramReserve")) $("#ramReserve").value = d.ram_reserve_mb;
      if (document.activeElement !== $("#autoUnload")) $("#autoUnload").value = d.auto_unload_minutes || 0;
      $("#autoloadFav").checked = !!d.autoload_favorites;
    } catch (e) { /* */ }
  }
  $("#saveTokenBtn").addEventListener("click", async () => {
    const t = $("#hfToken").value.trim();
    if (!t) { toast("Bitte ein Token eingeben."); return; }
    if (!t.startsWith("hf_") && !confirmBox("Das Token beginnt nicht mit „hf_“. Trotzdem speichern?")) return;
    await api("/api/settings", { body: { hf_token: t } }); $("#hfToken").value = ""; toast("Token gespeichert.", "ok"); loadSettings();
  });
  $("#saveReserveBtn").addEventListener("click", async () => {
    const v = Math.round(+$("#ramReserve").value);
    if (!(v >= 0)) { toast("Bitte eine Zahl in MB eingeben.", "error"); return; }
    if (v < 300 && !confirmBox("Weniger als 300 MB Reserve kann den Rechner bei vollem RAM hängen lassen. Trotzdem speichern?")) return;
    try { await api("/api/settings", { body: { ram_reserve_mb: v } }); toast(`RAM-Reserve: ${v} MB`, "ok"); loadSettings(); } catch (e) { toast(e.message, "error"); }
  });
  $("#saveAutoUnloadBtn").addEventListener("click", async () => {
    const v = Math.round(+$("#autoUnload").value || 0);
    try {
      const d = await api("/api/settings", { body: { auto_unload_minutes: v } });
      toast(d.auto_unload_minutes ? `Modelle werden nach ${d.auto_unload_minutes} Minuten Leerlauf entladen.` : "Automatisches Entladen ist aus.", "ok");
      loadSettings();
    } catch (e) { toast(e.message, "error"); }
  });
  $("#autoloadFav").addEventListener("change", async (ev) => {
    try { await api("/api/settings", { body: { autoload_favorites: ev.target.checked } }); toast(ev.target.checked ? "Favoriten werden beim Start geladen." : "Favoriten werden nicht mehr automatisch geladen.", "ok"); }
    catch (e) { toast(e.message, "error"); }
  });
  $("#storageBtn").addEventListener("click", async () => {
    const box = $("#storageBox"); box.innerHTML = '<span class="spinner"></span> Wird berechnet …';
    try {
      const d = await api("/api/storage");
      const rows = d.models.map(m => `<tr><td>${esc(m.name)}</td><td class="num">${fmtBytes(m.size)}</td>
        <td>${m.days_unused == null ? "nie benutzt" : m.days_unused === 0 ? "heute" : `vor ${m.days_unused} Tag${m.days_unused === 1 ? "" : "en"}`}</td>
        <td><button class="btn danger sm" data-del="${esc(m.id)}" data-name="${esc(m.name)}" data-size="${m.size}">Löschen</button></td></tr>`).join("");
      box.innerHTML = `<p class="small-text">Modelle: <b>${fmtBytes(d.models_total)}</b> · OpenVINO-Zwischenspeicher: <b>${fmtBytes(d.cache.openvino)}</b> ·
        Download-Zwischenspeicher: <b>${fmtBytes(d.cache.hf)}</b> · Freier Platz: <b>${fmtBytes(d.disk.free)}</b> von ${fmtBytes(d.disk.total)}</p>
        ${rows ? `<div style="overflow-x:auto"><table class="tbl"><thead><tr><th>Modell</th><th>Grösse</th><th>Zuletzt benutzt</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : "<p class=\"muted\">Keine Modelle vorhanden.</p>"}`;
      box.querySelectorAll("[data-del]").forEach(b => b.addEventListener("click", async () => {
        if (!confirmBox(`Modell „${b.dataset.name}“ (${fmtBytes(+b.dataset.size)}) wirklich von der Festplatte löschen?`)) return;
        try { await api("/api/models/delete", { body: { id: b.dataset.del } }); toast("Modell gelöscht.", "ok"); $("#storageBtn").click(); } catch (e) { toast(e.message, "error"); }
      }));
    } catch (e) { box.innerHTML = ""; toast(e.message, "error"); }
  });
  $("#clearTokenBtn").addEventListener("click", async () => { await api("/api/settings", { body: { hf_token: "" } }); toast("Token entfernt.", "ok"); loadSettings(); });

  // ---- Zugriff von anderen Geräten (Heimnetz, nur freigegebene MAC-Adressen)
  function ago(ts) {
    if (!ts) return "noch nie";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return "gerade eben";
    if (s < 3600) return `vor ${Math.round(s / 60)} min`;
    if (s < 86400) return `vor ${Math.round(s / 3600)} h`;
    return new Date(ts * 1000).toLocaleDateString("de-DE");
  }
  const LAN = { sig: "" };
  async function loadLan() {
    let d;
    try { d = await api("/api/lan"); } catch (e) { $("#lanBody").innerHTML = `<div class="note err">${esc(e.message)}</div>`; return; }
    const sig = JSON.stringify([d.enabled, d.active, d.urls, d.devices.map(x => [x.mac, x.name, x.ip]), d.pending.map(x => [x.mac, x.ip, x.label])]);
    if (sig === LAN.sig && $("#lanBody").dataset.ok) { updateLanTimes(d); return; }
    LAN.sig = sig; LAN.d = d;
    $("#lanBody").dataset.ok = "1";
    renderLan(d);
  }
  function updateLanTimes(d) {
    d.devices.forEach(x => { const el = $(`.lan-seen[data-mac="${x.mac}"]`); if (el) el.textContent = ago(x.last_seen); });
  }
  function renderLan(d) {
    const box = $("#lanBody");
    if (!d.local) {
      box.innerHTML = `<p class="muted small-text">Dieses Gerät ist freigegeben und greift über das Heimnetz auf LocalAI zu.
        Freigaben können nur direkt am Laptop geändert werden.</p>
        <p class="muted small-text">Die Chats sind auf allen Geräten dieselben (gespeichert auf dem Laptop) – du kannst am Handy weiterschreiben, wo du am Laptop aufgehört hast.
        Das Mikrofon im Chat funktioniert am Handy nicht (Browser erlauben es nur über HTTPS) – nimm einfach das Mikrofon der Handy-Tastatur.</p>`;
      return;
    }
    let h = `<p class="muted small-text">Standardmässig ist LocalAI nur auf diesem Laptop erreichbar. Eingeschaltet können Handy oder Tablet
      im <b>selben WLAN</b> zugreifen – aber nur Geräte, deren <b>MAC-Adresse</b> hier freigegeben ist. Alle anderen sehen nur „nicht freigegeben“.</p>
      <label class="switch-row"><input type="checkbox" id="lanEnabled" ${d.enabled ? "checked" : ""}> <b>Zugriff im Heimnetz erlauben</b></label>`;
    if (d.restart_needed) {
      h += `<div class="note warn">${d.enabled ? "Wird nach einem Neustart von LocalAI aktiv." : "LocalAI ist noch im Heimnetz erreichbar – nach einem Neustart nur noch auf diesem Laptop."}
        Geladene Modelle werden dabei entladen.
        <div style="margin-top:8px"><button class="btn primary" id="lanRestartBtn">Jetzt neu starten</button></div></div>`;
    }
    if (d.active && d.urls.length) {
      const u = d.urls[0];
      h += `<div class="lan-url">
        <img class="lan-qr" src="/api/lan/qr.svg?url=${encodeURIComponent(u)}" alt="QR-Code">
        <div><div class="muted small-text">Am Handy im Browser öffnen (oder QR-Code mit der Kamera scannen):</div>
          <div class="lan-addr">${esc(u)}</div>
          ${d.urls.length > 1 ? `<div class="muted small-text">Andere Adressen dieses Laptops: ${d.urls.slice(1).map(esc).join(", ")}</div>` : ""}
          <div class="muted small-text" style="margin-top:6px">Das Handy erscheint danach unten unter <b>Anfragen</b> – dort mit einem Tipp freigeben.</div></div></div>`;
      if (d.windows) h += `<div class="note small-text">Klappt es am Handy nicht (Seite lädt ewig)? Dann blockiert die Windows-Firewall: Beim ersten Start fragt Windows
        „Zugriff zulassen?“ – dort <b>Private Netzwerke</b> erlauben. Nachträglich: Windows-Sicherheit → Firewall- &amp; Netzwerkschutz →
        „Zugriff von App durch Firewall zulassen“ → <b>Python</b> bei „Privat“ anhaken. Das WLAN muss in Windows als <b>privates Netzwerk</b> eingestellt sein.</div>`;
    }
    if (d.pending.length) {
      h += `<h4>Anfragen (nicht freigegebene Geräte)</h4><div class="lan-list">` + d.pending.map((x, i) => `
        <div class="lan-item pending">
          <div class="lan-main"><b>${esc(x.label || "Gerät")}</b> <span class="muted small-text">${esc(x.ip)} · ${ago(x.last)}</span>
            <div class="lan-mac">${x.mac ? esc(x.mac) : "MAC nicht ermittelbar (anderes Netz / VPN?)"}</div></div>
          ${x.mac ? `<button class="btn primary small lan-allow" data-i="${i}">Freigeben</button>` : ""}
        </div>`).join("") + `</div>`;
    }
    h += `<h4>Freigegebene Geräte</h4>`;
    h += d.devices.length ? `<div class="lan-list">` + d.devices.map(x => `
        <div class="lan-item">
          <div class="lan-main"><input class="lan-name" data-mac="${esc(x.mac)}" value="${esc(x.name)}" placeholder="Name, z. B. Handy" maxlength="60">
            <div class="lan-mac">${esc(x.mac)} <span class="muted small-text">· zuletzt: <span class="lan-seen" data-mac="${esc(x.mac)}">${ago(x.last_seen)}</span></span></div></div>
          <button class="btn small danger lan-del" data-mac="${esc(x.mac)}">Entfernen</button>
        </div>`).join("") + `</div>` : `<p class="muted small-text">Noch keine Geräte freigegeben.</p>`;
    h += `<details class="lan-manual"><summary>Gerät manuell hinzufügen</summary>
        <div class="lan-add">
          <input id="lanAddName" placeholder="Name, z. B. Handy" maxlength="60">
          <input id="lanAddMac" placeholder="MAC, z. B. 3c:22:fb:12:ab:9e" autocapitalize="off" autocomplete="off" spellcheck="false">
          <button class="btn primary" id="lanAddBtn">Hinzufügen</button></div>
      </details>
      <details class="lan-help"><summary>Tipps zur MAC-Adresse am Handy</summary>
        <ul class="small-text muted">
          <li>Am einfachsten: am Handy die Adresse oben öffnen – es erscheint dann unter „Anfragen“.</li>
          <li>Handys verwenden pro WLAN eine eigene, „private“ MAC-Adresse. Die bleibt normalerweise gleich.
            <b>iPhone</b>: Einstellungen → WLAN → (i) beim Netzwerk → „Private WLAN-Adresse“ auf <b>Fest</b> (nicht „Rotierend“).
            <b>Android</b>: WLAN → Netzwerk → Datenschutz → „Zufällige MAC“ ist ok, solange nicht „bei jeder Verbindung neu“ gewählt ist.</li>
          <li>Ändert sich die Adresse doch einmal, erscheint das Handy wieder unter „Anfragen“ – einfach erneut freigeben.</li>
          <li>Sicherheit: Eine MAC-Adresse kann man fälschen. Die Freigabe schützt im eigenen Heimnetz, nicht in fremden oder öffentlichen WLANs –
            dort den Zugriff im Heimnetz besser ausschalten.</li>
          <li>Die Chats sind auf allen Geräten dieselben (auf dem Laptop gespeichert). Das Mikrofon im Chat geht dort nicht (nur über HTTPS) – die Diktierfunktion der Handy-Tastatur funktioniert.</li>
        </ul></details>`;
    const openDet = $$("details[open]", box).map(x => x.className);
    box.innerHTML = h;
    openDet.forEach(c => { const el = $("details." + c.split(" ")[0], box); if (el) el.open = true; });
    $("#lanEnabled").addEventListener("change", async (ev) => {
      try { renderLan(await api("/api/lan/settings", { body: { enabled: ev.target.checked } })); LAN.sig = ""; } catch (e) { toast(e.message, "error"); }
    });
    const rb = $("#lanRestartBtn");
    if (rb) rb.addEventListener("click", lanRestart);
    $$(".lan-allow", box).forEach(b => b.addEventListener("click", async () => {
      const x = d.pending[+b.dataset.i];
      try { renderLan(await api("/api/lan/devices", { body: { mac: x.mac, name: x.label } })); LAN.sig = ""; toast("Gerät freigegeben – am Gerät die Seite neu laden.", "ok"); } catch (e) { toast(e.message, "error"); }
    }));
    $$(".lan-del", box).forEach(b => b.addEventListener("click", async () => {
      if (!confirmBox("Dieses Gerät nicht mehr zulassen?")) return;
      try { renderLan(await api("/api/lan/devices/remove", { body: { mac: b.dataset.mac } })); LAN.sig = ""; } catch (e) { toast(e.message, "error"); }
    }));
    $$(".lan-name", box).forEach(inp => inp.addEventListener("change", async () => {
      try { await api("/api/lan/devices/rename", { body: { mac: inp.dataset.mac, name: inp.value } }); LAN.sig = ""; toast("Name gespeichert.", "ok"); } catch (e) { toast(e.message, "error"); }
    }));
    $("#lanAddBtn").addEventListener("click", async () => {
      try {
        renderLan(await api("/api/lan/devices", { body: { mac: $("#lanAddMac").value, name: $("#lanAddName").value } })); LAN.sig = "";
        toast("Gerät hinzugefügt.", "ok");
      } catch (e) { toast(e.message, "error"); }
    });
  }
  async function lanRestart() {
    if (!confirmBox("LocalAI jetzt neu starten? Geladene Modelle werden entladen.")) return;
    let oldPid = null;
    try { oldPid = (await api("/api/health")).pid; } catch { /* */ }
    try { await api("/api/lan/restart", { body: {} }); } catch (e) { toast(e.message, "error"); return; }
    $("#lanBody").innerHTML = '<span class="spinner"></span> LocalAI startet neu …';
    for (let i = 0; i < 120; i++) {
      await new Promise(r => setTimeout(r, 1000));
      try { const h = await (await fetch("/api/health", { cache: "no-store" })).json(); if (h.pid !== oldPid) { location.reload(); return; } } catch { /* noch nicht bereit */ }
    }
    $("#lanBody").innerHTML = `<div class="note warn">LocalAI ist noch nicht wieder erreichbar. Bitte ${START()} erneut starten.</div>`;
  }
  setInterval(() => { if (S.tab === "settings" && !S.stopped && !document.hidden && !(document.activeElement && document.activeElement.closest && document.activeElement.closest("#lanBody"))) loadLan(); }, 3000);

  $("#selftestBtn").addEventListener("click", async () => {
    const box = $("#selftestResults");
    $("#selftestBtn").disabled = true;
    box.innerHTML = '<span class="spinner"></span> Diagnose läuft (bis zu 30 s) …';
    try {
      const d = await api("/api/selftest");
      const ic = { ok: "✓", warn: "!", fail: "✗" };
      box.innerHTML = d.results.map(r => `<div class="st-row ${r.status}"><span class="ic">${ic[r.status]}</span>
        <div><div>${esc(r.name)}</div><div class="d">${esc(r.detail)}</div>${r.hint ? `<div class="h">${esc(r.hint)}</div>` : ""}</div></div>`).join("");
    } catch (e) { box.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
    $("#selftestBtn").disabled = false;
  });

  $("#clearCacheBtn").addEventListener("click", async () => {
    if (!confirmBox("OpenVINO-Cache leeren? Der nächste GPU/NPU-Start dauert dann wieder länger.")) return;
    try { const d = await api("/api/cache/clear", { body: {} }); $("#cacheStatus").textContent = `${fmtBytes(d.freed)} freigegeben.`; }
    catch (e) { toast(e.message, "error"); }
  });

  async function loadLogs() {
    try {
      const d = await api(`/api/logs?source=${$("#logSource").value}&lines=200`);
      const v = $("#logView");
      const atBottom = v.scrollHeight - v.scrollTop - v.clientHeight < 40;
      v.textContent = d.lines.join("\n") || "(leer)";
      if (atBottom) v.scrollTop = v.scrollHeight;
    } catch (e) { /* */ }
  }
  $("#logSource").addEventListener("change", () => { $("#logView").scrollTop = 1e9; loadLogs().then(() => ($("#logView").scrollTop = 1e9)); });

  // ------------------------------------------------------------------ LocalAI-Update (von GitHub)
  function fmtVersion(v) {
    if (!v || !v.sha) return "unbekannt";
    const d = v.date ? new Date(v.date).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" }) : "";
    return `${esc(v.sha.slice(0, 7))}${d ? " vom " + esc(d) : ""}${v.message ? ` <span class="muted">– ${esc(v.message)}</span>` : ""}`;
  }
  function renderVersion(u) {
    S.selfupdate = u;
    const vi = $("#versionInfo");
    if (vi) vi.innerHTML = `<div class="k">Installiert</div><div class="v">${fmtVersion(u.current)}</div>
      <div class="k">Neueste</div><div class="v">${u.latest ? fmtVersion(u.latest) : `<span style="color:var(--yellow)">${esc(u.error || "unbekannt")}</span>`}</div>
      <div class="k">Status</div><div class="v">${u.available ? '<b style="color:var(--green)">Update verfügbar</b>' : u.latest ? "Aktuell" : "–"}</div>`;
  }
  async function checkUpdate(force) {
    try { const u = await api("/api/selfupdate" + (force ? "?force=true" : "")); renderVersion(u); return u; }
    catch (e) { if (force) toast(e.message, "error"); return null; }
  }
  async function openUpdateDialog(pre) {
    const asked = !!(pre && pre.available);  // automatisch beim Programmstart gefragt
    openModal(asked ? "Neue LocalAI-Version verfügbar" : "LocalAI aktualisieren", '<span class="spinner"></span> Suche nach der neuesten Version …');
    const u = asked ? pre : await checkUpdate(true);
    if (!u) { $("#modalBody").innerHTML = '<div class="note err">Keine Verbindung zum LocalAI-Server.</div>'; return; }
    const busy = [];
    const nGen = Object.keys(S.gen).length;
    if (nGen) busy.push(nGen > 1 ? `${nGen} laufende Chat-Antworten werden abgebrochen.` : "Eine laufende Chat-Antwort wird abgebrochen.");
    if (engList().length) busy.push(engList().length > 1 ? "Die geladenen Modelle werden entladen (danach einfach neu laden)." : "Das geladene Modell wird entladen (danach einfach neu laden).");
    if (S.status && S.status.downloads_active) busy.push("Laufende Downloads werden unterbrochen und laufen nach dem Neustart automatisch weiter.");
    let html = `<div class="kv"><div class="k">Installiert</div><div class="v">${fmtVersion(u.current)}</div>
      <div class="k">Neueste</div><div class="v">${u.latest ? fmtVersion(u.latest) : "–"}</div></div>`;
    if (u.error) html += `<div class="note err">${esc(u.error)}</div>`;
    if (u.dev) html += `<div class="note warn">Dieser Ordner ist ein Git-Arbeitsordner (Entwicklung). Bitte mit „git pull“ aktualisieren.</div>`;
    else if (u.latest) {
      if (u.available) {
        html += `<div class="note"><b>Neue Version verfügbar.</b>${asked ? " Soll sie jetzt installiert werden?" : ""}${u.changes && u.changes.length ? `<ul class="changes">${u.changes.map(c => `<li>${esc(c.message)}</li>`).join("")}</ul>` : ""}</div>`;
      } else html += `<div class="note good-note">LocalAI ist auf dem neuesten Stand.</div>`;
      html += `<p class="small-text">Das Update ersetzt nur die Programmdateien und startet LocalAI neu (dauert meist unter einer Minute).
        <b>Modelle, Engines, Chats und Einstellungen bleiben erhalten.</b></p>
        ${busy.length ? `<ul class="small-text">${busy.map(b => `<li>${esc(b)}</li>`).join("")}</ul>` : ""}
        <div class="row gap"><button class="btn primary" id="doUpdateBtn">${u.available ? "Jetzt aktualisieren" : "Trotzdem neu installieren"}</button>
        <button class="btn" id="cancelUpdateBtn">${asked ? "Später" : "Abbrechen"}</button></div>
        ${asked ? `<p class="muted small-text">„Später“: Du wirst beim nächsten Start von LocalAI wieder gefragt. Installieren geht
          auch jederzeit unter <i>Einstellungen &amp; System → LocalAI-Version</i>.</p>` : ""}`;
    }
    $("#modalBody").innerHTML = html;
    const c = $("#cancelUpdateBtn"); if (c) c.addEventListener("click", closeModal);
    const b = $("#doUpdateBtn");
    if (b) b.addEventListener("click", async () => {
      b.disabled = true;
      try {
        const r = await api("/api/selfupdate/apply", { body: { force: !u.available } });
        if (!r.started) { toast(r.message || "Bereits aktuell.", "ok"); closeModal(); return; }
        closeModal(); showUpdateOverlay();
      } catch (err) { b.disabled = false; toast(err.message, "error"); }
    });
  }
  $("#settingsUpdateBtn").addEventListener("click", () => openUpdateDialog());
  // Beim Programmstart: Der Server hat schon nach Updates gesucht. Gibt es eins, einmal pro Start fragen
  // (nicht bei jedem Neuladen der Seite). Installiert wird nur nach Klick auf „Jetzt aktualisieren“.
  async function askUpdateOnStart() {
    let u = null;
    for (let i = 0; i < 5 && !(u && (u.latest || u.error)); i++) {
      try { u = await api("/api/selfupdate"); } catch { u = null; }
      if (!(u && (u.latest || u.error))) await new Promise(r => setTimeout(r, 3000));
    }
    if (!u) return;
    renderVersion(u);
    if (!u.available || u.dev || !u.latest || S.updating) return;
    const key = u.boot + ":" + u.latest.sha;
    if (LS.get("updateAsked", "") === key) return;
    if (document.querySelector("#modal:not(.hidden)")) return;
    LS.set("updateAsked", key);
    openUpdateDialog(u);
  }
  $("#checkUpdateBtn").addEventListener("click", async () => { const u = await checkUpdate(true); if (u) toast(u.available ? "Neue Version verfügbar!" : u.error ? u.error : "LocalAI ist aktuell.", u.available ? "ok" : u.error ? "error" : ""); });

  // Während des Updates: Fortschritt zeigen, auf den neu gestarteten Server warten, Seite neu laden
  async function showUpdateOverlay() {
    if (S.updating) return;
    S.updating = true;
    $("#updateOverlay").classList.remove("hidden");
    let oldPid = null;
    try { oldPid = (await (await fetch("/api/health")).json()).pid; } catch { /* */ }
    const t0 = Date.now();
    let sawDown = false;
    for (;;) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const st = await (await fetch("/api/status", { cache: "no-store" })).json();
        const su = st.selfupdate || {};
        const h = await (await fetch("/api/health", { cache: "no-store" })).json();
        if ((sawDown || h.pid !== oldPid) && !su.running) { $("#updateStep").textContent = "Fertig – lade neu …"; setTimeout(() => location.reload(), 600); return; }
        if (su.error) {
          $("#updateOverlay").classList.add("hidden"); S.updating = false;
          toast("Update fehlgeschlagen: " + su.error, "error"); return;
        }
        $("#updateStep").textContent = su.step || "…";
        const pr = $("#updateProg");
        pr.classList.toggle("hidden", su.progress == null);
        if (su.progress != null) pr.firstElementChild.style.width = (su.progress * 100).toFixed(1) + "%";
      } catch {
        sawDown = true;
        $("#updateStep").textContent = "LocalAI startet neu …";
        $("#updateProg").classList.add("hidden");
      }
      if (Date.now() - t0 > 120000) $("#updateHint").innerHTML = `Dauert ungewöhnlich lange. Falls LocalAI nicht von selbst startet: <b>${esc(START())}</b> ausführen.`;
    }
  }

  // ------------------------------------------------------------------ Darstellung (Design, Schriftgrösse)
  const darkQuery = window.matchMedia("(prefers-color-scheme: light)");
  function applyLook() {
    const pref = LS.get("theme", "auto");
    const theme = pref === "auto" ? (darkQuery.matches ? "light" : "dark") : pref;
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.setProperty("--fs", (LS.get("fontSize", 14) || 14) + "px");
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === "light" ? "#f4f5f8" : "#0c0e13";
    const tb = $("#themeBtn");
    if (tb) $("use", tb).setAttribute("href", theme === "light" ? "#i-sun" : "#i-moon");
    renderLook();
  }
  function renderLook() {
    const pref = LS.get("theme", "auto"), fs = String(LS.get("fontSize", 14));
    $$("#themeSeg button").forEach(b => b.classList.toggle("active", b.dataset.theme === pref));
    $$("#fontSeg button").forEach(b => b.classList.toggle("active", b.dataset.fs === fs));
  }
  darkQuery.addEventListener("change", () => { if (LS.get("theme", "auto") === "auto") applyLook(); });
  $("#themeBtn").addEventListener("click", () => {
    LS.set("theme", document.documentElement.dataset.theme === "light" ? "dark" : "light"); applyLook();
  });
  $$("#themeSeg button").forEach(b => b.addEventListener("click", () => { LS.set("theme", b.dataset.theme); applyLook(); }));
  $$("#fontSeg button").forEach(b => b.addEventListener("click", () => { LS.set("fontSize", Number(b.dataset.fs)); applyLook(); }));
  window.addEventListener("storage", (e) => { if (e.key === "localai.theme" || e.key === "localai.fontSize") applyLook(); });

  // Einstellungen: Abschnitts-Navigation links (springt zum Abschnitt, markiert den sichtbaren)
  $$("#settingsNav a").forEach(a => a.addEventListener("click", (ev) => {
    ev.preventDefault();
    const el = document.getElementById(a.dataset.sec);
    const m = $("main");
    if (el) m.scrollTo({ top: el.getBoundingClientRect().top - m.getBoundingClientRect().top + m.scrollTop - 12, behavior: "smooth" });
  }));
  $("main").addEventListener("scroll", () => {
    if (S.tab !== "settings") return;
    const top = $("main").getBoundingClientRect().top + 80;
    let cur = null;
    $$("#settingsNav a").forEach(a => { const el = document.getElementById(a.dataset.sec); if (el && el.getBoundingClientRect().top <= top) cur = a; });
    if (!cur) cur = $("#settingsNav a");
    $$("#settingsNav a").forEach(a => a.classList.toggle("active", a === cur));
  }, { passive: true });

  // "Zum Startbildschirm hinzufügen" (PWA): Service Worker nur in sicherer Umgebung (localhost oder HTTPS)
  if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});

  // ------------------------------------------------------------------ Einstellungen: Bilder & LoRA
  async function loadImgSettings() {
    let d;
    try { d = await api("/api/tools"); } catch (e) { $("#toolModels").innerHTML = `<span class="muted">${esc(e.message)}</span>`; return; }
    S.loras = d.loras || [];
    $("#toolsDevice").value = d.device || "AUTO";
    const rows = Object.entries(d.tools).map(([k, t]) => `<div class="li"><span>${esc(t.label)}</span><span class="muted small-text">${t.ready ? "✓ bereit" : "nicht geladen · " + fmtBytes(t.missing_bytes)}</span>
      ${t.ready ? "" : `<button class="btn sm" data-inst="${k}">${ic("cloud-download", "sm")}Laden</button>`}</div>`)
      .concat(Object.entries(d.controlnets).map(([k, t]) => `<div class="li"><span>ControlNet: ${esc(t.label)}</span><span class="muted small-text">${t.ready ? "✓ bereit" : "nicht geladen · " + fmtBytes(t.size)}</span>
      ${t.ready ? "" : `<button class="btn sm" data-inst="${k}">${ic("cloud-download", "sm")}Laden</button>`}</div>`));
    $("#toolModels").innerHTML = rows.join("");
    $("#loraList").innerHTML = S.loras.length ? S.loras.map(l => `<div class="li"><span>${ic("feather", "sm")} ${esc(l.name)}</span><span class="muted small-text">${fmtBytes(l.size)}${l.folder ? " · " + esc(l.folder.replace("--", "/")) : ""}</span>
      <button class="btn sm ghost danger" data-lora-del="${esc(l.file)}" title="Löschen">${ic("trash-2", "sm")}</button></div>`).join("")
      : `<div class="muted small-text">Noch keine LoRA vorhanden. Link einfügen oder .safetensors-Dateien in den Ordner models\\loras kopieren.</div>`;
    const dl = (d.downloads || []).filter(x => x.kind === "lora");
    if (dl.length) $("#loraList").insertAdjacentHTML("beforeend", dl.map(x => `<div class="li"><span>${ic("cloud-download", "sm")} ${esc(x.label)}</span><span class="muted small-text">${x.state === "error" ? esc(x.error || "Fehler") : (x.total ? Math.round(100 * x.done / x.total) : 0) + " %"}</span></div>`).join(""));
  }
  $("#toolsDevice").addEventListener("change", async () => {
    try { await api("/api/tools/device", { body: { device: $("#toolsDevice").value } }); toast("Gespeichert.", "ok"); } catch (e) { toast(e.message, "error"); }
  });
  $("#toolModels").addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-inst]"); if (!b) return;
    b.disabled = true;
    try { await api("/api/tools/install", { body: { tool: b.dataset.inst } }); toast("Download gestartet (Modelle → Downloads).", "ok"); } catch (e) { toast(e.message, "error"); }
    setTimeout(loadImgSettings, 800);
  });
  $("#loraForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const v = $("#loraLink").value.trim(); if (!v) return;
    try { const d = await api("/api/loras/download", { body: { link: v } }); toast(`${d.job.label} wird geladen …`, "ok"); $("#loraLink").value = ""; }
    catch (e) { toast(e.message, "error"); }
    setTimeout(loadImgSettings, 800);
  });
  $("#loraList").addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-lora-del]"); if (!b) return;
    if (!confirmBox("Diese LoRA-Datei löschen?")) return;
    try { await api("/api/loras/delete", { body: { file: b.dataset.loraDel } }); } catch (e) { toast(e.message, "error"); }
    loraLoaded = 0; loadImgSettings();
  });

  // ------------------------------------------------------------------ Schnittstelle für images.js (Galerie, Werkzeuge)
  async function attachImageUrl(url, name) {
    location.hash = "#chat";
    const e = chatEngine();
    if (!e || (e.kind !== "image" && !e.vision)) { toast("Zuerst im Chat ein Bildmodell (oder ein Modell mit Bildverständnis) wählen.", "error"); return; }
    try {
      const blob = await (await fetch(url)).blob();
      await addFiles([new File([blob], name || "bild.png", { type: blob.type || "image/png" })]);
      toast("Bild angehängt.", "ok");
    } catch (err) { toast("Bild konnte nicht angehängt werden.", "error"); }
  }
  function reuseImageSettings(it) {
    location.hash = "#chat";
    if (it.model_id && engOf(it.model_id) && engOf(it.model_id).state === "ready") { chooseChatModel(it.model_id); updateChatAvailability(); }
    else if (it.model) toast(`Hinweis: erzeugt mit „${it.model}“ – für das gleiche Ergebnis dieses Modell laden.`);
    if (it.style !== undefined) { IMG.style = it.style || ""; }
    if (it.negative_prompt) IMG.neg = it.negative_prompt;
    if (it.width && it.height && IMG_SIZES.some(([w, h]) => w === it.width && h === it.height)) IMG.size = `${it.width}x${it.height}`;
    IMG.count = 1; saveImg();
    $("#input").value = it.prompt || ""; $("#input").dispatchEvent(new Event("input"));
    if (it.seed != null) $("#imgSeed").value = it.seed;
    const e = chatEngine(); if (e && e.kind === "image") renderImgOpts(e);
    setTimeout(() => $("#input").focus(), 60);
  }
  function insertIntoChat(text) {
    location.hash = "#chat";
    const inp = $("#input");
    inp.value = (inp.value ? inp.value + "\n\n" : "") + text; inp.dispatchEvent(new Event("input"));
    setTimeout(() => inp.focus(), 60);
  }
  window.LAI = { $, $$, esc, ic, api, toast, openModal, closeModal, fmtBytes, LS, download, openMenu, styleOptions, styleLabel,
    currentTab: () => S.tab, openChatById: (id) => { location.hash = "#chat"; openChat(id); }, reuseImageSettings, attachImageUrl, insertIntoChat,
    currentChat, chatEngine, saveChat: (c) => putChat(c).catch(() => saveChats(c)), renderMessages, updateComposer, startDocSummary, askKnowledge };

  // ------------------------------------------------------------------ Start
  applyLook();
  loadAssistants();
  showTab();
  if ((location.hash || "#chat") !== "#models") loadModels();  // Favoriten für die Modellwahl im Chat
  pollStatus();
  renderChatList();
  pollChats();
  setInterval(() => { if (!document.hidden) pollChats(); }, 2500);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) pollChats(); });  // Handy entsperrt
  setInterval(pollStatus, 1500);
  setTimeout(askUpdateOnStart, 1500);
  setInterval(() => { if (S.tab === "settings" && $("#logAuto").checked && !S.stopped) loadLogs(); }, 2000);
  setInterval(() => { if (S.tab === "models" && !S.stopped && !engList().some(e => e.state === "loading")) loadModels(); }, 15000);
  setInterval(() => { if (S.tab === "models" && engList().some(e => e.state === "loading")) renderHeader(); }, 1000);
})();
