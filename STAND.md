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
| 5 | Werkzeuge im Chat: Werkzeugschleife, OpenVINO-Tool-Aufrufe, Websuche-Fallback, Dateien, Quellen und Bedienung (Commit `aa752b0`, auf `main`) |
| 6 | Audio: lokale deutsche Sprachausgabe, Sprachgespräch, Whisper-Dateitranskription mit Zusammenfassung/Protokoll und SRT, Übersetzen beim Diktieren |

## In Arbeit: Phase 7, Modelle & Leistung

Fertig (noch nicht auf Windows getestet):
- Tempo testen (Benchmark pro Modell und Gerät)
- automatisches Entladen bei Leerlauf und Favoriten beim Start laden
- Speicher aufräumen (Übersicht, Löschen am längsten ungenutzter Modelle)
- Fix: OpenVINO-Engine-Update sperrte DLL-Dateien und liess eine kaputte Installation zurück

Offen:
- NPU-int4-Umwandlung
- Speculative Decoding
- Assistent „Welches Modell passt zu mir?“
- Hinweis auf neue Modellversionen
- Modellordner verschieben

**Phase 5:** auf `main` gepusht. Die angeforderten Qwen-Modelltests konnten in dieser Umgebung nicht
ausgeführt werden, ohne `models/` anzufassen.

**Phase 6:** Backend- und UI-Flows wurden mit Mock-Modellen getestet; eine WAV-Datei wurde mit ffmpeg
end-to-end verarbeitet. Ein echtes Whisper-Modell liess sich wegen fehlender DNS-/Netzwerkverbindung nicht
herunterladen. Windows-Hotkey und echte Sprachausgabe wurden nicht auf einem Windows-Zielrechner getestet.

## Danach

- **Phase 8, Integration, Handy und Komfort:**
  - OpenAI-kompatible API mit Schlüssel
  - Windows-Hotkey auf markierten Text
  - PWA, HTTPS, Benachrichtigungen, PIN zusätzlich zur MAC-Freigabe
  - Backup und Wiederherstellen
  - Autostart mit Tray-Symbol, Akku-Modus, Profile
- **Phase 9:** Dokumentation, Gesamttest, Pakete bauen und ein ehrlicher Abschlussbericht, der auch nennt, was nur unter Windows getestet werden kann.
