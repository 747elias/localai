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
    downloads: [], prevDownloadStates: {}, chats: LS.get("chats", []), activeChat: LS.get("activeChat", null),
    generating: false, abort: null, attachment: null, recommended: [],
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

  // ------------------------------------------------------------------ Tabs
  function showTab() {
    let tab = (location.hash || "#models").slice(1);
    if (!["models", "hub", "chat", "settings"].includes(tab)) tab = "models";
    $$(".tab").forEach(t => t.classList.toggle("hidden", t.id !== "tab-" + tab));
    $$("#tabs a").forEach(a => a.classList.toggle("active", a.dataset.tab === tab));
    if (tab === "models") loadModels();
    if (tab === "hub") { if (!S.recommendedLoaded) loadRecommended(); if (!S.searchedOnce) doSearch(); }
    if (tab === "settings") { loadSystem(); loadSettings(); loadLogs(); }
    if (tab === "chat") { renderChatList(); renderMessages(); setTimeout(() => $("#input").focus(), 50); }
    S.tab = tab;
  }
  window.addEventListener("hashchange", showTab);

  // ------------------------------------------------------------------ Status / Kopfzeile
  const STATE_TXT = { idle: "bereit zum Laden", loading: "lädt …", ready: "bereit", error: "Fehler" };

  async function pollStatus() {
    if (S.stopped) return;
    try {
      const st = await api("/api/status");
      const prev = S.status;
      S.status = st;
      renderHeader();
      const e = st.engine;
      if (prev && prev.engine.state !== e.state) {
        if (e.state === "ready") toast(`Modell geladen: ${e.model_name} (${e.device})`, "ok");
        if (e.state === "error") toast("Laden fehlgeschlagen: " + (e.error || ""), "error");
        if (S.tab === "models") loadModels();
        updateChatAvailability();
      }
      if (prev && prev.update.running && !st.update.running && S.tab === "settings") loadSystem();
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
    const e = st.engine;
    const dot = $("#statusDot");
    dot.className = "dot " + (e.state === "idle" ? "" : e.state);
    let txt;
    if (!e.model_name) txt = "Kein Modell geladen";
    else txt = `${e.model_name} · ${e.device}${e.ssd ? " · SSD-Modus" : ""} · ${STATE_TXT[e.state] || e.state}`;
    if (e.state === "loading" && e.started_at) txt += ` (${Math.round(Date.now() / 1000 - e.started_at)} s)`;
    if (e.state === "error") txt = `${e.model_name || "Modell"} · ${e.device || ""} · Fehler`;
    $("#statusText").textContent = txt;
    $("#statusPill").title = e.state === "error" ? (e.error || "") : txt;
    const r = st.ram;
    const pct = r.used / r.total * 100;
    const f = $("#ramFill");
    f.style.width = pct.toFixed(1) + "%";
    f.className = "fill" + (pct > 90 ? " crit" : pct > 75 ? " warn" : "");
    $("#ramText").textContent = `${fmtBytes(r.used)} / ${fmtBytes(r.total)}`;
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
    S.userStopped = true;
    if (S.abort) S.abort.abort();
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
    } catch (e) { toast(e.message, "error"); }
  }

  function modelPrefs(id) { return LS.get("prefs", {})[id] || {}; }
  function setModelPref(id, k, v) { const p = LS.get("prefs", {}); p[id] = Object.assign(p[id] || {}, { [k]: v }); LS.set("prefs", p); }

  function renderModels(d) {
    const list = $("#modelsList");
    const models = d.models;
    $("#modelsEmpty").classList.toggle("hidden", models.length > 0);
    const total = models.reduce((a, m) => a + m.size, 0);
    $("#modelsSummary").textContent = models.length ? `${models.length} Modell(e), ${fmtBytes(total)} · frei für Modelle: ~${fmtBytes(d.ram_available_for_model)} RAM` : "";
    const un = $("#unsupportedNote");
    if (d.unsupported && d.unsupported.length) {
      un.textContent = "Nicht unterstützte OpenVINO-Ordner (keine openvino_model.xml, z. B. Bildmodelle): " + d.unsupported.join(", ");
      un.classList.remove("hidden");
    } else un.classList.add("hidden");

    // Offene Eingaben nicht zerstören: nur neu rendern, wenn kein Element fokussiert ist
    if (list.contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;
    const st = S.status ? S.status.engine : {};
    list.innerHTML = "";
    for (const m of models) list.appendChild(modelCard(m, st, d.availability[m.format]));
  }

  function modelCard(m, st, avail) {
    const prefs = modelPrefs(m.id);
    const isCur = st.model_id === m.id;
    const state = isCur ? st.state : null;
    const card = document.createElement("div");
    card.className = "card" + (state === "ready" ? " loaded" : state === "loading" ? " loading" : "");
    const devices = m.devices;
    let device = prefs.device;
    if (!device || !devices.includes(device) || (avail[device] && !avail[device].available)) {
      device = devices.find(x => avail[x] && avail[x].available) || "CPU";
    }
    const maxCtx = m.context_max || 131072;
    const ctxOpts = CTX_OPTIONS.filter(c => c <= Math.max(maxCtx, 2048));
    const defCtx = device === "NPU" ? 4096 : 8192;
    let ctx = prefs["ctx_" + device] || Math.min(defCtx, ctxOpts[ctxOpts.length - 1]);

    const npuTag = m.format === "openvino" ? `<span class="tag ${m.npu === "good" ? "good" : m.npu === "bad" ? "bad" : "warn"}" title="${esc(m.npu_text)}">NPU: ${m.npu === "good" ? "geeignet" : m.npu === "bad" ? "ungeeignet" : m.npu === "ok" ? "möglich" : "?"}</span>` : "";
    const compat = devices.map(x => `<span class="tag ${avail[x] && avail[x].available ? "" : "bad"}" title="${esc(avail[x] && avail[x].reason || "")}">${x}</span>`).join("");
    const loadedTag = state === "ready" ? `<span class="tag good">● geladen auf ${esc(st.device)}</span>` :
      state === "loading" ? `<span class="tag warn"><span class="spinner"></span> lädt auf ${esc(st.device)} …</span>` :
        state === "error" ? `<span class="tag bad">Fehler beim Laden</span>` : "";

    card.innerHTML = `
      <div class="card-head">
        <div>
          <div class="card-title">${esc(m.name)}</div>
          <div class="card-sub">${esc(m.repo)}${m.parts > 1 ? ` · ${m.parts} Teildateien` : ""}${m.architecture ? " · " + esc(m.architecture) : ""}</div>
        </div>
        <span class="light ram-light ${m.ram_light.level}" title="Geschätzter Bedarf: ${fmtBytes(m.ram_need)}">${esc(m.ram_light.text)}</span>
      </div>
      <div class="tags">
        <span class="tag fmt-${m.format}">${m.format === "gguf" ? "GGUF" : "OpenVINO"}</span>
        <span class="tag">${esc(m.quant)}</span>
        <span class="tag">${fmtBytes(m.size)}</span>
        ${m.mmproj ? '<span class="tag good" title="Bildverständnis über mmproj-Datei">Bilder (mmproj)</span>' : ""}
        ${m.moe ? '<span class="tag" title="Mixture of Experts: pro Wort wird nur ein kleiner Teil des Modells gebraucht – ideal für den SSD-Modus">MoE</span>' : ""}
        ${m.context_max ? `<span class="tag">max. Kontext ${fmtNum(m.context_max)}</span>` : ""}
        ${npuTag}
        <span class="muted small-text" style="margin-left:6px">Geräte:</span>${compat}
        ${loadedTag}
        ${m.complete ? "" : '<span class="tag bad">unvollständig</span>'}
      </div>
      <div class="controls">
        <label>Gerät
          <select class="dev">${devices.map(x => `<option value="${x}" ${x === device ? "selected" : ""} ${avail[x] && avail[x].available ? "" : "disabled"}>${x}${avail[x] && avail[x].available ? "" : " (nicht verfügbar)"}</option>`).join("")}</select>
        </label>
        <label>Kontextgröße
          <select class="ctx">${ctxOpts.map(c => `<option value="${c}" ${c === ctx ? "selected" : ""}>${fmtNum(c)}</option>`).join("")}</select>
        </label>
        <div class="extra"></div>
        <div class="btns">
          <button class="btn primary load">${state === "ready" ? "Neu laden" : "Laden"}</button>
          <button class="btn unload" ${isCur && state !== "idle" ? "" : "disabled"}>Entladen</button>
          <button class="btn danger del">Löschen</button>
        </div>
        <div class="ssd-slot"></div>
      </div>
      <div class="reasons"></div>
      <div class="errslot"></div>`;

    const devSel = $(".dev", card), ctxSel = $(".ctx", card), extra = $(".extra", card), reasons = $(".reasons", card);
    const unavailable = devices.filter(x => avail[x] && !avail[x].available).map(x => `${x}: ${avail[x].reason}`);
    reasons.innerHTML = unavailable.map(r => `<div class="reason">⚠ ${esc(r)}</div>`).join("");

    const ssdOn = () => m.format === "gguf" && modelPrefs(m.id).ssd === true;
    function renderExtra() {
      const dev = devSel.value;
      let html = "";
      if (m.format === "gguf" && dev === "GPU" && !(ssdOn() && m.moe && modelPrefs(m.id).ssd_cpumoe !== false)) {
        const layers = (m.layers || 32) + 1;
        let ngl = prefs.ngl == null ? (ssdOn() ? 0 : layers) : Math.min(prefs.ngl, layers);
        html += `<div class="ngl-box">GPU-Layers: <b class="nglv">${ngl >= layers ? "alle" : ngl}</b> / ${layers}
          <input type="range" class="ngl" min="0" max="${layers}" value="${ngl}">
          <div class="hint">Die iGPU kann nur einen Teil des RAMs nutzen (meist ca. die Hälfte). Ist das Modell zu groß, weniger Layers wählen – der Rest läuft auf der CPU.</div></div>`;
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
      if (m.format !== "gguf") {
        slot.innerHTML = m.ram_light.level === "red" ? `<div class="ssd-box muted small-text">Der SSD-Modus für grosse Modelle geht nur mit GGUF-Modellen – OpenVINO-Modelle müssen komplett in den RAM passen.</div>` : "";
        return;
      }
      const p = modelPrefs(m.id);
      if (p.ssd === undefined && m.ram_light.level === "red") setModelPref(m.id, "ssd", true);  // Vorschlag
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
      $(".ssd-on", slot).addEventListener("change", (ev) => { setModelPref(m.id, "ssd", ev.target.checked); if (ev.target.checked && devSel.value === "GPU" && !m.moe) { devSel.value = "CPU"; setModelPref(m.id, "device", "CPU"); } renderExtra(); });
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
      if (!ssd && m.ram_light.level === "red" && !confirmBox("Das Modell passt wahrscheinlich nicht in den freien Arbeitsspeicher." + (m.format === "gguf" ? "\n\nTipp: Den SSD-Modus einschalten." : "") + "\n\nTrotzdem laden?")) return;
      if (ssd && est && !est.possible && !confirmBox("Selbst für den SSD-Modus ist gerade sehr wenig RAM frei. Andere Programme schliessen oder einen kleineren Kontext wählen.\n\nTrotzdem versuchen?")) return;
      if (ssd && est && est.speed === "crawl" && !confirmBox(`Geschätzt nur ca. ${est.tps.toString().replace(".", ",")} Tokens/s – eine Antwort kann viele Minuten dauern.\n\nTrotzdem laden?`)) return;
      const body = { id: m.id, device: dev, ctx: +ctxSel.value, mmproj: m.mmproj ? p.mmproj !== false : false };
      if (m.format === "gguf" && dev === "GPU") { const r = $(".ngl", card); if (r && +r.value < +r.max) body.ngl = +r.value; }
      if (ssd) body.ssd = { enabled: true, kv_quant: p.ssd_kv !== false, small_batch: p.ssd_batch !== false, warmup: !!p.ssd_warmup, cpu_moe: p.ssd_cpumoe !== false, threads: +p.ssd_threads || 0 };
      try {
        await api("/api/models/load", { body });
        toast(`Lade ${m.name} auf ${dev}${ssd ? " im SSD-Modus" : ""} …`);
        await pollStatus(); loadModels();
      } catch (e) { toast(e.message, "error"); }
    });
    $(".unload", card).addEventListener("click", async () => {
      try { await api("/api/models/unload", { body: {} }); await pollStatus(); loadModels(); } catch (e) { toast(e.message, "error"); }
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

  // ------------------------------------------------------------------ Hugging Face
  $$("#hubKind .subtab").forEach(b => b.addEventListener("click", () => {
    S.hubKind = b.dataset.kind;
    $$("#hubKind .subtab").forEach(x => x.classList.toggle("active", x === b));
    renderRecommended(); doSearch();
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
  $("#sortSelect").addEventListener("change", doSearch);

  async function doSearch() {
    S.searchedOnce = true;
    const q = $("#searchInput").value, sort = $("#sortSelect").value, kind = S.hubKind;
    $("#searchStatus").innerHTML = '<span class="spinner"></span> Suche …';
    try {
      const d = await api(`/api/hf/search?q=${encodeURIComponent(q)}&kind=${kind}&sort=${sort}`);
      $("#searchStatus").textContent = d.results.length ? `${d.results.length} Treffer${q ? "" : " (beliebteste)"}` : "Keine Treffer.";
      $("#searchResults").innerHTML = d.results.map((r, i) => `
        <div class="result" data-i="${i}">
          <div class="name">${esc(r.id)}</div>
          ${r.gated ? '<span class="tag warn" title="Zugang auf huggingface.co anfordern + Token eintragen">zugangsbeschränkt</span>' : ""}
          ${r.npu_hint ? '<span class="tag good">NPU</span>' : ""}
          ${r.pipeline && r.pipeline !== "text-generation" ? `<span class="tag">${esc(r.pipeline)}</span>` : ""}
          <span class="meta">⬇ ${fmtNum(r.downloads)}</span><span class="meta">♥ ${fmtNum(r.likes)}</span>
          <span class="meta">${fmtDate(r.lastModified)}</span>
        </div>`).join("");
      $$(".result", $("#searchResults")).forEach(el => el.addEventListener("click", () => openRepo(d.results[+el.dataset.i].id, kind)));
    } catch (e) { $("#searchStatus").textContent = e.message; $("#searchResults").innerHTML = ""; }
  }

  function openModal(title, html) { $("#modalTitle").textContent = title; $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden"); }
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
    if (kind === "gguf") {
      if (d.mmproj.length) {
        html += `<div class="note"><label class="row gap"><input type="checkbox" id="mmCheck" checked> Bildverständnis-Datei (mmproj) mitladen:</label>
          <select id="mmSelect" style="margin-top:6px">${d.mmproj.map((x, i) => `<option value="${i}">${esc(x.label)} (${fmtBytes(x.size)})</option>`).join("")}</select>
          <div class="small-text muted">Wird nur für Bilder im Chat gebraucht.</div></div>`;
      }
      html += `<table class="files"><thead><tr><th>Quantisierung</th><th>Datei</th><th>Größe</th><th>RAM</th><th></th></tr></thead><tbody>`;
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
            ${!e.aux && e.ram_light.level === "red" && e.ssd ? `<div class="small-text ${e.ssd.possible && e.ssd.tps >= 1 ? "" : "muted"}">SSD-Modus: ca. ${e.ssd.tps >= 10 ? Math.round(e.ssd.tps) : String(e.ssd.tps).replace(".", ",")} Tokens/s – ${esc(e.ssd.label)}</div>` : ""}</td>
          <td>${e.aux ? "" : `<button class="btn small primary" data-e="${i}">Herunterladen</button>`}</td></tr>`;
      });
      html += "</tbody></table>";
      html += `<p class="muted small-text">Tipp: Q4_K_M ist ein guter Kompromiss aus Qualität und Größe. Für die GPU (Arc 140V) passen Modelle bis ca. 12–14 GB am besten.</p>`;
    } else {
      const e = d.entries[0];
      html += `<table class="files"><thead><tr><th>Modell</th><th>Quantisierung</th><th>Größe</th><th>RAM</th><th>NPU</th><th></th></tr></thead><tbody>
        <tr><td><b>${esc(e.name)}</b><div class="small-text muted">${e.parts} Dateien (ganzes Repository)</div></td><td>${esc(e.quant)}</td><td>${fmtBytes(e.size)}</td>
        <td><span class="light ${e.ram_light.level}">${esc(e.ram_light.text)}</span></td>
        <td><span class="tag ${e.npu === "good" ? "good" : e.npu === "bad" ? "bad" : "warn"}">${esc(e.npu_text)}</span></td>
        <td><button class="btn small primary" data-e="0" ${e.supported ? "" : "disabled"}>Herunterladen</button></td></tr></tbody></table>
        ${e.supported ? "" : `<div class="note warn">${esc(e.unsupported_reason)}</div>`}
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
  function saveChats() { LS.set("chats", S.chats); LS.set("activeChat", S.activeChat); }
  function currentChat() { return S.chats.find(c => c.id === S.activeChat) || null; }
  function newChat() {
    const c = { id: "c" + Date.now().toString(36), title: "Neuer Chat", created: Date.now(), messages: [] };
    S.chats.unshift(c); S.activeChat = c.id; saveChats(); renderChatList(); renderMessages();
    $("#input").focus();
    return c;
  }
  $("#newChatBtn").addEventListener("click", newChat);

  function renderChatList() {
    const box = $("#chatList");
    box.innerHTML = S.chats.map(c => `
      <div class="chat-item ${c.id === S.activeChat ? "active" : ""}" data-id="${c.id}">
        <span class="t" title="${esc(c.title)}">${esc(c.title)}</span>
        <button data-act="ren" title="Umbenennen">✎</button><button data-act="del" title="Löschen">🗑</button>
      </div>`).join("") || '<div class="muted small-text" style="padding:6px">Noch keine Chats.</div>';
    $$(".chat-item", box).forEach(el => el.addEventListener("click", (ev) => {
      const id = el.dataset.id, act = ev.target.dataset && ev.target.dataset.act;
      const c = S.chats.find(x => x.id === id);
      if (act === "ren") {
        const t = window.prompt("Neuer Name für den Chat:", c.title);
        if (t && t.trim()) { c.title = t.trim().slice(0, 80); saveChats(); renderChatList(); renderMessages(); }
        return;
      }
      if (act === "del") {
        if (!confirmBox(`Chat „${c.title}“ löschen?`)) return;
        S.chats = S.chats.filter(x => x.id !== id);
        if (S.activeChat === id) S.activeChat = S.chats[0] ? S.chats[0].id : null;
        saveChats(); renderChatList(); renderMessages();
        return;
      }
      if (S.generating) { toast("Bitte erst die laufende Antwort stoppen."); return; }
      S.activeChat = id; saveChats(); renderChatList(); renderMessages();
    }));
  }

  function splitThink(text) {
    // <think>...</think> aus dem Antworttext herausloesen (z. B. Qwen3 über OpenVINO)
    let think = "", rest = text;
    const m = rest.match(/^\s*<think>([\s\S]*?)(<\/think>|$)/);
    if (m) { think = m[1]; rest = m[2] ? rest.slice(m[0].length) : ""; }
    return { think, rest, open: m && !m[2] };
  }

  function msgHtml(msg, streaming) {
    if (msg.role === "user") {
      const img = msg.image ? `<img src="${msg.image}" alt="Bild">` : "";
      return `<div class="msg user">${img}${esc(msg.content)}</div>`;
    }
    const sp = splitThink(msg.content || "");
    const think = (msg.reasoning || "") + sp.think;
    const thinkOpen = streaming && (!sp.rest || sp.open);
    const thinkHtml = think.trim() ? `<details class="think" ${thinkOpen ? "open" : ""}><summary>Gedankengang${thinkOpen ? " …" : ""}</summary><div class="think-body">${esc(think.trim())}</div></details>` : "";
    const body = window.renderMarkdown(sp.rest);
    let stats = msg.stopped && !msg.stats ? `<div class="stats"><span>${msg.interrupted ? "(unterbrochen – der Server wurde neu gestartet)" : "(gestoppt)"}</span></div>` : "";
    if (msg.stats) {
      const s = msg.stats;
      stats = `<div class="stats">${s.ttft != null ? `<span>⏱ ${s.ttft.toFixed(2).replace(".", ",")} s bis zum ersten Token</span>` : ""}
        ${s.tps ? `<span>⚡ ${s.tps.toFixed(1).replace(".", ",")} Tokens/s</span>` : ""}<span>${fmtNum(s.tokens)} Tokens</span>
        ${msg.model ? `<span>${esc(msg.model)}</span>` : ""}${msg.stopped ? "<span>(gestoppt)</span>" : ""}</div>`;
    }
    return `<div class="msg assistant ${msg.error ? "error" : ""}"><div class="body md ${streaming ? "cursor" : ""}">${thinkHtml}${body || (streaming ? "" : "<i class='muted'>(leere Antwort)</i>")}</div>${stats}</div>`;
  }

  function renderMessages() {
    const c = currentChat();
    $("#chatTitle").textContent = c ? c.title : "Chat";
    const box = $("#messages");
    if (!c || !c.messages.length) {
      box.innerHTML = `<div class="empty"><h3>Worüber möchtest du sprechen?</h3><p>Lade ein Modell unter „Meine Modelle“ und schreibe unten eine Nachricht.</p></div>`;
    } else box.innerHTML = c.messages.map(m => msgHtml(m, false)).join("");
    box.scrollTop = box.scrollHeight;
    updateChatAvailability();
  }

  function updateChatAvailability() {
    const e = S.status ? S.status.engine : null;
    const ready = e && e.state === "ready";
    $("#noModelHint").classList.toggle("hidden", !!ready || !S.status);
    if (e && e.state === "loading") { $("#noModelHint").classList.remove("hidden"); $("#noModelHint").innerHTML = '<span class="spinner"></span> Modell wird geladen …'; }
    else $("#noModelHint").innerHTML = 'Kein Modell geladen. Bitte zuerst unter <a href="#models">Meine Modelle</a> ein Modell laden.';
    $("#attachBtn").classList.toggle("hidden", !(ready && e.vision));
    if (!(ready && e.vision)) clearAttachment();
  }

  // Einstellungen des Chats
  const chatSettings = LS.get("chatSettings", { system: "Du bist ein hilfreicher Assistent. Antworte auf Deutsch.", temperature: 0.7, max_tokens: 2048 });
  $("#sysPrompt").value = chatSettings.system;
  $("#temperature").value = chatSettings.temperature; $("#tempVal").textContent = chatSettings.temperature;
  $("#maxTokens").value = chatSettings.max_tokens;
  function saveChatSettings() {
    chatSettings.system = $("#sysPrompt").value;
    chatSettings.temperature = +$("#temperature").value;
    chatSettings.max_tokens = Math.max(16, +$("#maxTokens").value || 2048);
    $("#tempVal").textContent = chatSettings.temperature;
    LS.set("chatSettings", chatSettings);
  }
  ["#sysPrompt", "#temperature", "#maxTokens"].forEach(s => $(s).addEventListener("input", saveChatSettings));
  $("#chatSettingsBtn").addEventListener("click", () => $("#chatSettings").classList.toggle("hidden"));

  // Eingabe
  const input = $("#input");
  input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(220, input.scrollHeight) + "px"; });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#composer").requestSubmit(); } });
  $("#composer").addEventListener("submit", (e) => { e.preventDefault(); send(); });
  $("#stopGenBtn").addEventListener("click", stopGeneration);

  $("#attachInput").addEventListener("change", () => {
    const f = $("#attachInput").files[0];
    if (!f) return;
    if (f.size > 15 * 1024 * 1024) { toast("Bild ist zu groß (max. 15 MB).", "error"); return; }
    const rd = new FileReader();
    rd.onload = () => { S.attachment = rd.result; $("#attachPreview").innerHTML = `<img src="${rd.result}"><button class="btn small" id="rmAttach">Entfernen</button>`; $("#attachPreview").classList.remove("hidden"); $("#rmAttach").onclick = clearAttachment; };
    rd.readAsDataURL(f);
  });
  function clearAttachment() { S.attachment = null; $("#attachPreview").classList.add("hidden"); $("#attachPreview").innerHTML = ""; $("#attachInput").value = ""; }

  function setGenerating(on) {
    S.generating = on;
    $("#sendBtn").classList.toggle("hidden", on);
    $("#stopGenBtn").classList.toggle("hidden", !on);
  }

  async function stopGeneration() {
    try { await api("/api/chat/stop", { body: {} }); } catch (e) { /* egal */ }
    // Falls der Server nicht antwortet: nach 4 s lokal beenden
    const ab = S.abort;
    setTimeout(() => { if (S.abort === ab && ab) { S.userStopped = true; ab.abort(); } }, 4000);
  }

  async function send() {
    if (S.generating) return;
    const text = input.value.trim();
    if (!text && !S.attachment) return;
    const e = S.status && S.status.engine;
    if (!e || e.state !== "ready") { toast(e && e.state === "loading" ? "Das Modell wird noch geladen – bitte kurz warten." : "Kein Modell geladen. Bitte zuerst unter „Meine Modelle“ ein Modell laden.", "error"); return; }
    let c = currentChat() || newChat();
    const userMsg = { role: "user", content: text };
    if (S.attachment) userMsg.image = S.attachment;
    c.messages.push(userMsg);
    if (c.title === "Neuer Chat" && text) c.title = text.slice(0, 48) + (text.length > 48 ? "…" : "");
    input.value = ""; input.style.height = "auto";
    clearAttachment();
    const jobId = "j" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
    const asst = { role: "assistant", content: "", reasoning: "", model: `${e.model_name} · ${e.device}`, job: jobId };

    // Nachrichten für die API
    const apiMsgs = [];
    if (chatSettings.system.trim()) apiMsgs.push({ role: "system", content: chatSettings.system.trim() });
    for (const m of c.messages) {
      if (m.error) continue;
      if (m.role === "user" && m.image && e.vision) apiMsgs.push({ role: "user", content: [{ type: "text", text: m.content || "Beschreibe das Bild." }, { type: "image_url", image_url: { url: m.image } }] });
      else if (m.role === "assistant") apiMsgs.push({ role: "assistant", content: splitThink(m.content).rest });
      else apiMsgs.push({ role: m.role, content: m.content });
    }
    c.messages.push(asst);
    saveChats(); renderChatList(); renderMessages();
    const body = JSON.stringify({ job_id: jobId, chat_id: c.id, messages: apiMsgs, temperature: chatSettings.temperature, max_tokens: chatSettings.max_tokens });
    await followJob(c, asst, (signal) => fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, signal, body }));
  }

  // Liest eine Antwort aus dem Server. Die Antwort wird im Server erzeugt – unabhängig vom Browser.
  // Bricht die Verbindung ab (WLAN, Server kurz weg) oder wird die Seite neu geladen, hängt sich
  // die Seite wieder an und holt die verpassten Teile nach (?from=Anzahl bereits erhaltener Teile).
  async function followJob(c, asst, firstRequest) {
    const box = $("#messages");
    let lastRender = 0, lastSave = 0, received = 0, finished = false, warned = false, tries = 0;
    setGenerating(true);
    S.userStopped = false;

    const apply = (ev) => {
      if (ev.type === "delta") asst.content += ev.text;
      else if (ev.type === "think") asst.reasoning += ev.text;
      else if (ev.type === "done") { asst.stats = ev.stats; asst.stopped = ev.stopped; finished = true; }
      else if (ev.type === "error") { asst.error = true; asst.content += (asst.content ? "\n\n" : "") + "**Fehler:** " + ev.message; finished = true; }
    };
    const redraw = (final) => {
      const now = performance.now();
      if (!final && now - lastRender < 60) return;
      lastRender = now;
      if (now - lastSave > 1500 || final) { lastSave = now; saveChats(); }  // Zwischenstand sichern
      if (currentChat() !== c) return;
      const idx = c.messages.indexOf(asst);
      const node = idx >= 0 ? box.children[idx] : null;
      if (!node) return;
      const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
      const tmp = document.createElement("div");
      tmp.innerHTML = msgHtml(asst, !final);
      node.replaceWith(tmp.firstElementChild);
      if (atBottom) box.scrollTop = box.scrollHeight;
    };

    let request = firstRequest;
    while (!finished && !S.stopped) {
      S.abort = new AbortController();
      try {
        const r = await request(S.abort.signal);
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
        if (err.name === "AbortError" && (S.userStopped || S.stopped)) { asst.stopped = true; finished = true; break; }
      }
      if (finished || S.stopped) break;
      // Verbindung unterbrochen -> warten und neu anhängen (die Antwort läuft im Server weiter)
      tries++;
      if (!warned && tries > 1) { toast("Verbindung zum Server unterbrochen – warte und verbinde neu …"); warned = true; }
      await new Promise(res => setTimeout(res, Math.min(5000, 500 * tries)));
      request = (signal) => fetch(`/api/chat/jobs/${encodeURIComponent(asst.job)}/stream?from=${received}`, { signal });
    }
    delete asst.job;
    setGenerating(false); S.abort = null;
    saveChats(); redraw(true);
  }

  // Nach Neuladen der Seite: laufende/fertige Antworten wieder anhängen
  async function resumePendingJobs() {
    for (const c of S.chats) {
      const asst = c.messages[c.messages.length - 1];
      if (!asst || asst.role !== "assistant" || !asst.job) continue;
      if (S.activeChat !== c.id) { S.activeChat = c.id; saveChats(); renderChatList(); renderMessages(); }
      // alles ab Beginn neu abholen (der Server hat die komplette Antwort)
      const backup = { content: asst.content, reasoning: asst.reasoning };
      asst.content = ""; asst.reasoning = "";
      let gotAny = false;
      await followJob(c, asst, async (signal) => {
        const r = await fetch(`/api/chat/jobs/${encodeURIComponent(asst.job)}/stream?from=0`, { signal });
        gotAny = r.ok;
        return r;
      });
      if (!gotAny && !asst.content) { asst.content = backup.content; asst.reasoning = backup.reasoning; saveChats(); renderMessages(); }
      return;  // nur eine Antwort gleichzeitig
    }
  }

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
      $("#engineInfo").innerHTML = row("cpu", "llama.cpp CPU") + row("vulkan", "llama.cpp Vulkan") +
        `<div class="k">OpenVINO / GenAI</div><div class="v">${ov && ov.ok ? esc(ov.version.split("-")[0]) + " / " + esc((ov.genai_version || "").split("-")[0]) : "–"}</div>`;
      if (!dv.detected) setTimeout(() => { if (S.tab === "settings") loadSystem(); }, 2500);
    } catch (e) { toast(e.message, "error"); }
  }
  $("#redetectBtn").addEventListener("click", async () => { await api("/api/devices/redetect", { body: {} }); toast("Geräte werden neu erkannt …"); setTimeout(loadSystem, 800); setTimeout(loadSystem, 6000); });

  $("#updateEnginesBtn").addEventListener("click", async () => {
    const e = S.status && S.status.engine;
    if (e && e.state !== "idle" && !confirmBox("Das geladene Modell wird dafür entladen. Fortfahren?")) return;
    try { await api("/api/engines/update", { body: {} }); toast("Engine-Update gestartet …"); pollStatus(); }
    catch (err) { toast(err.message, "error"); }
  });

  function renderUpdate(u) {
    const box = $("#updateStatus");
    $("#updateEnginesBtn").disabled = u.running;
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
    } catch (e) { /* */ }
  }
  $("#saveTokenBtn").addEventListener("click", async () => {
    const t = $("#hfToken").value.trim();
    if (!t) { toast("Bitte ein Token eingeben."); return; }
    if (!t.startsWith("hf_") && !confirmBox("Das Token beginnt nicht mit „hf_“. Trotzdem speichern?")) return;
    await api("/api/settings", { body: { hf_token: t } }); $("#hfToken").value = ""; toast("Token gespeichert.", "ok"); loadSettings();
  });
  $("#clearTokenBtn").addEventListener("click", async () => { await api("/api/settings", { body: { hf_token: "" } }); toast("Token entfernt.", "ok"); loadSettings(); });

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

  // ------------------------------------------------------------------ Start
  showTab();
  pollStatus();
  resumePendingJobs();
  setInterval(pollStatus, 1500);
  setInterval(() => { if (S.tab === "settings" && $("#logAuto").checked && !S.stopped) loadLogs(); }, 2000);
  setInterval(() => { if (S.tab === "models" && !S.stopped && !(S.status && S.status.engine.state === "loading")) loadModels(); }, 15000);
  setInterval(() => { if (S.tab === "models" && S.status && S.status.engine.state === "loading") renderHeader(); }, 1000);
})();
