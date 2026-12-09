/* Werkzeuge für Text-Chats; Einstellungen werden je Chat auf dem Server gespeichert. */
(function () {
  "use strict";
  const $ = (sel) => document.querySelector(sel);
  const groups = [
    { id: "basic", label: "Rechner, Datum & Einheiten", icon: "calculator", fixed: true },
    { id: "files", label: "Dateien erstellen", icon: "file-down", fixed: true },
    { id: "python", label: "Python ausführen (Code läuft lokal)", icon: "terminal", optin: true },
    { id: "web", label: "Websuche / Internet (Suchanfragen verlassen diesen PC)", icon: "globe", optin: true },
    { id: "docs", label: "Dokumente durchsuchen", icon: "library-big" },
  ];

  function chat() {
    const c = window.LAI && window.LAI.currentChat();
    if (c && !Array.isArray(c.tool_groups)) c.tool_groups = ["basic", "files"];
    return c;
  }

  function selected(c) {
    return new Set(c && Array.isArray(c.tool_groups) ? c.tool_groups : ["basic", "files"]);
  }

  function refresh() {
    const btn = $("#chatToolsBtn");
    const chip = $("#chatToolsChip");
    if (!btn || !chip || !window.LAI) return;
    const e = window.LAI.chatEngine();
    const isImage = !!(e && e.kind === "image");
    const enabled = !!(e && e.supports_tools);
    btn.classList.toggle("hidden", isImage);
    chip.classList.toggle("hidden", isImage);
    btn.disabled = !isImage && !enabled;
    btn.title = enabled ? "Werkzeuge für diesen Chat ein- oder ausschalten"
      : isImage ? "" : "Dieses Modell kann keine Werkzeuge aufrufen. Bitte ein toolfähiges Chatmodell wählen.";
    const chosen = selected(chat());
    const active = [];
    if (chosen.has("web")) active.push("Internet an");
    if (chosen.has("python")) active.push("Python an");
    chip.textContent = active.join(" · ");
    chip.classList.toggle("hidden", isImage || !active.length);
  }

  function showMenu() {
    const c = chat();
    const btn = $("#chatToolsBtn");
    if (!c || !btn || btn.disabled || !window.LAI) return;
    const picked = selected(c);
    const items = groups.map((g) => ({
      icon: g.icon,
      label: `${picked.has(g.id) ? "✓" : "○"} ${g.label}`,
      run: () => {
        const next = selected(c);
        if (next.has(g.id)) next.delete(g.id); else next.add(g.id);
        c.tool_groups = groups.filter((x) => next.has(x.id)).map((x) => x.id);
        window.LAI.saveChat(c);
        refresh();
      },
    }));
    items.push("-", {
      icon: "brain",
      label: "Gedächtnis wird automatisch aktiviert, wenn es eingeschaltet ist",
      run: () => {},
    });
    window.LAI.openMenu(btn, items);
  }

  const previous = window.LAI_chatExtras;
  window.LAI_chatExtras = (c, e) => Object.assign({}, previous ? previous(c, e) : {},
    c && e && e.kind !== "image" ? { tools: [...selected(c)] } : {});
  $("#chatToolsBtn").addEventListener("click", showMenu);
  window.LAI_tools = { refresh };
  refresh();
})();
