# LocalAI – Hinweise für Claude

* **Immer auf `main` pushen**, wenn eine Änderung fertig und getestet ist. Der Nutzer aktualisiert seine
  Installation über den Knopf „Update“ in der Weboberfläche (`app/selfupdate.py` lädt `main` von GitHub).
* Nutzer ist Einsteiger: Oberfläche und Meldungen auf Deutsch (Schweizer Schreibweise: „ss“ statt „ß“).
* `start.bat`/`stop.bat`: nur ASCII, CRLF (in git als `-text` gespeichert). `start.sh`/`stop.sh`: LF.
  `python3 scripts/package.py` prüft das und baut `dist/localai-main.zip` (Windows) und
  `dist/localai-linux.tar.gz` (Linux).
* Keine festen Pfade: alles relativ zum Projektordner (`app/paths.py`). Nur `127.0.0.1`.
* Keine Admin-/Root-Rechte, nichts systemweit installieren.
* Laufzeitordner (`models/`, `engines/`, `data/`, `cache/`, `logs/`, `tools/`, `.venv/`) nie anfassen
  oder committen – das Self-Update lässt sie ebenfalls unberührt.
* Frontend: reines HTML/CSS/JS ohne Build-Schritt (`app/static/`).
