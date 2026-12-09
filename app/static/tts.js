/* Lokale Sprachausgabe über die Stimmen des Betriebssystems. */
(function () {
  "use strict";
  const button = document.querySelector("#voiceChatBtn");
  const synth = window.speechSynthesis;
  const spoken = new WeakSet();
  let autoRead = false;
  try { autoRead = localStorage.getItem("localai.voiceAutoRead") === "1"; } catch { /* Speichern ist optional. */ }

  function updateButton() {
    if (!button) return;
    button.classList.toggle("on", autoRead);
    button.setAttribute("aria-pressed", String(autoRead));
    button.title = autoRead ? "Sprachgespräch ist an – Antworten werden vorgelesen"
      : "Sprachgespräch: Antworten automatisch vorlesen";
  }

  function plainText(value) {
    return String(value || "")
      .replace(/<think>[\s\S]*?<\/think>/gi, " ")
      .replace(/```[\s\S]*?```/g, " Code ")
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/<[^>]*>/g, " ")
      .replace(/[#*_`~>|]/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function getLocalGermanVoice() {
    return synth.getVoices().find(v => /^de(?:-|$)/i.test(v.lang) && v.localService === true);
  }

  async function speak(value) {
    const text = plainText(value);
    if (!text) return;
    if (!synth || typeof SpeechSynthesisUtterance === "undefined") {
      window.LAI?.toast("Dieser Browser unterstützt keine lokale Sprachausgabe.", "error");
      return;
    }
    synth.cancel();
    let voice = getLocalGermanVoice();
    if (!voice) {
      await new Promise(resolve => {
        const changed = () => { clearTimeout(timer); resolve(); };
        const timer = setTimeout(() => {
          synth.removeEventListener("voiceschanged", changed);
          resolve();
        }, 900);
        synth.addEventListener("voiceschanged", changed, { once: true });
      });
      voice = getLocalGermanVoice();
    }
    if (!voice) {
      window.LAI?.toast("Keine lokale deutsche Stimme gefunden. Installiere eine Stimme in den Spracheinstellungen deines Betriebssystems.", "error");
      return;
    }
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.voice = voice;
    utterance.lang = voice.lang || "de-DE";
    utterance.onerror = event => {
      if (event.error !== "canceled" && event.error !== "interrupted") {
        window.LAI?.toast("Die Sprachausgabe konnte nicht gestartet werden.", "error");
      }
    };
    synth.speak(utterance);
  }

  if (button) {
    button.addEventListener("click", () => {
      autoRead = !autoRead;
      if (!autoRead && synth) synth.cancel();
      try { localStorage.setItem("localai.voiceAutoRead", autoRead ? "1" : "0"); } catch { /* Speichern ist optional. */ }
      updateButton();
    });
    updateButton();
  }

  window.LAI_speak = (text) => speak(text);
  window.LAI_tts = {
    autoReadEnabled: () => autoRead,
    readOnce: (message, text) => {
      if (!autoRead || !message || spoken.has(message)) return;
      spoken.add(message);
      void speak(text);
    },
  };
})();
