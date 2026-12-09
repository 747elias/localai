# Arbeitsstand LocalAI-Ausbau

## Auftrag

Alle aufgezählten Features einbauen, nicht nur die mit Stern, und die Weboberfläche professioneller gestalten. Gebaut wird in Phasen. Jede Phase wird getestet und dann auf `main` gepusht, damit in LocalAI nur noch „Update“ geklickt werden muss.

## Erledigt und auf GitHub

| Phase | Inhalt |
|---|---|
| 1 | Neues, professionelles Design der Weboberfläche |
| 2 | Chat-Funktionen |
| 3 | Bilder: Galerie, Hochskalieren, Gesichter verbessern, Hintergrund entfernen, Text erkennen (OCR), Bereich neu malen, Bild erweitern, Varianten, Stile, LoRA, ControlNet (Skizze/Pose → Bild), Bild animieren, Video flüssiger machen und hochskalieren, Prompt-Verbesserer |
| 4 | Wissen: eigene Dokumente befragen. Antworten mit Quellenangabe (Datei, Seite), Zusammenfassungen langer PDFs, Texterkennung für gescannte PDFs |

## In Arbeit: Phase 5, Werkzeuge für Modelle

Das Modell soll im Chat selbst Werkzeuge aufrufen können.

**Fertig:** `app/tools.py`. Darin stecken:
- Rechner, Datum & Zeit, Einheiten umrechnen
- Datei erstellen (Word, Excel, CSV, Markdown, Text)
- Python ausführen (eigener Prozess, 30 s Zeitlimit)
- Websuche und Webseite lesen (Adressen im eigenen Computer und Heimnetz sind gesperrt)
- Dokumente durchsuchen
- Gedächtnis

Die lokalen Werkzeuge sind getestet.

**Noch offen:**
1. **Websuche:** DuckDuckGo blockt zufällig und antwortet dann mit HTTP 202. Geplant sind Wiederholungen und eine Ausweich-Suchmaschine.
2. **Werkzeugschleife in `server.py`:** im Chat-Ablauf `_produce`, mit höchstens 6 Runden.
3. **Download-Endpunkt** `/api/outputs/<id>/<name>`.
4. **OpenVINO (`ov_server.py`):** Werkzeuge übergeben und `<tool_call>` in der Ausgabe erkennen.
5. **Erkennung:** Ob ein Modell Werkzeuge kann, wird aus seiner Chat-Vorlage gelesen (`runner.py`).
6. **Bedienung (`static/tools.js`):** Werkzeug-Knopf im Chat mit Menü. Websuche und Python sind nur auf Wunsch an und werden sichtbar markiert.
7. Testen, README ergänzen, committen, pushen.

## Danach

- **Phase 6, Audio:** deutsche Sprachausgabe, Transkription mit Zusammenfassung/Protokoll und SRT-Untertiteln, Sprachgespräch, Übersetzen beim Diktieren.
- **Phase 7, Modelle:**
  - Benchmark
  - NPU-int4-Umwandlung
  - automatisches Entladen und Favoriten beim Start laden
  - Speculative Decoding
  - Assistent „Welches Modell?“
  - Hinweis „neue Version verfügbar“
  - Speicher aufräumen und Modelle verschieben
- **Phase 8, Integration, Handy und Komfort:**
  - OpenAI-kompatible API mit Schlüssel
  - Windows-Hotkey auf markierten Text
  - PWA, HTTPS, Benachrichtigungen, PIN zusätzlich zur MAC-Freigabe
  - Backup und Wiederherstellen
  - Autostart mit Tray-Symbol, Akku-Modus, Profile
- **Phase 9:** Dokumentation, Gesamttest, Pakete bauen und ein ehrlicher Abschlussbericht, der auch nennt, was nur unter Windows getestet werden kann.
