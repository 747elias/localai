# LocalAI für Linux – lokale KI-Modelle im Browser

LocalAI lädt KI-Sprachmodelle von Hugging Face herunter und lässt sie **komplett lokal** auf deinem
Laptop laufen – auf **CPU**, **GPU (Intel Arc 140V)** oder **NPU (Intel AI Boost)**.
Bedienung über eine Weboberfläche unter <http://127.0.0.1:8765> – auf Wunsch auch vom Handy aus
(nur freigegebene Geräte im Heimnetz). Nichts verlässt deinen Rechner
(ausser den Downloads von Hugging Face/GitHub).

Dies ist die **Linux-Version**. Programmcode und Weboberfläche sind identisch mit der Windows-Version;
nur Start/Stopp-Skripte, Engine-Pakete und Treiberhinweise sind an Linux angepasst.

**Voraussetzungen:** 64-Bit-Linux (x86_64 oder ARM64) mit glibc 2.35 oder neuer – z. B. Ubuntu 22.04+,
Debian 12+, Fedora 38+, Linux Mint 21+. `curl` oder `wget` und `tar` (fast immer vorhanden).
Für die GPU und NPU braucht es zusätzlich die Intel-Treiber (siehe *Linux-Treiber* unten) – die CPU
funktioniert immer ohne weitere Installation.

## Installation

1. Das Archiv `localai-linux.tar.gz` entpacken – zum Beispiel in den persönlichen Ordner:
   ```bash
   tar -xzf localai-linux.tar.gz -C ~
   ```
   Danach liegt alles in `~/localai/`. Ein anderer Ordner funktioniert genauso (keine Pfade sind fest
   eingebaut), solange du dort Schreibrechte hast.
2. Starten:
   ```bash
   bash ~/localai/start.sh
   ```
   Alternativ im Dateimanager: Rechtsklick auf `start.sh` → *Als Programm ausführen*.

Beim ersten Start passiert (einmalig, ca. 3–10 Minuten je nach Internet):

| Schritt | Was | Grösse |
|---|---|---|
| 1 | `uv` (Paketverwaltung) nach `tools/uv/` | ca. 20 MB |
| 2 | Python 3.12 nach `tools/python/` und alle Pakete (FastAPI, OpenVINO GenAI …) nach `.venv/` | ca. 400–600 MB |
| 3 | llama.cpp (neueste Version) für CPU und Vulkan-GPU nach `engines/` | ca. 2 × 30–80 MB |
| 4 | Webserver startet, der Browser öffnet sich automatisch | – |

Alles bleibt im App-Ordner, es wird nichts systemweit installiert, **kein sudo/root nötig**.
Ab dem zweiten Start dauert es nur noch wenige Sekunden.

## Bedienung

Oben gibt es vier Bereiche: **Chat** (Startseite), **Meine Modelle**, **Modelle finden** und
**Einstellungen & System**.

* **Terminal offen lassen** – solange es offen ist, läuft LocalAI.
* **Meine Modelle**: Gerät (CPU/GPU/NPU) und Kontextgrösse wählen → *Laden*.
  **Mehrere Modelle gleichzeitig**: Jedes weitere *Laden* lädt das Modell **zusätzlich** – die schon
  geladenen bleiben. Jedes Modell läuft in seiner eigenen Engine (auch gemischt, z. B. eins auf der GPU,
  eins auf der NPU). *Entladen* auf der Karte entlädt nur dieses Modell, *Alle entladen* (oben, ab zwei
  geladenen Modellen) alle. Die Ampel zeigt, ob das Modell **zusätzlich** in den freien Arbeitsspeicher
  passt – reicht der RAM nicht, zuerst ein anderes Modell entladen.
  * **📝 Notizen**: Neben dem Modellnamen ist ein Textfeld für eigene Notizen (z. B. „gut für Code“,
    „schnell auf der NPU“). Wird automatisch gespeichert (`data/config.json`), die Suche findet auch
    Notizen. Löscht man ein Modell, bleibt die Notiz erhalten und ist nach erneutem Herunterladen wieder da.
  * **Favoriten (★)**: Auf den Stern links neben dem Modellnamen klicken. Favoriten stehen immer zuoberst
    (mit gelbem Rand), lassen sich mit *Eigenschaft → ★ Nur Favoriten* herausfiltern und im **Chat direkt
    laden**: In der Auswahl *🤖 Modell* stehen sie unter „★ Favoriten – auswählen zum Laden“ (geladen wird
    mit Gerät, Kontextgrösse und SSD-Modus, die auf der Modellkarte eingestellt sind). Nochmals auf den
    Stern klicken entfernt den Favoriten. Gespeichert in `data/config.json`. **Standardgerät ist die GPU**, wenn sie verfügbar ist (sonst CPU).
  * Oben steht, wie viel Platz **alle Modelle auf der SSD** belegen (und wie viel auf dem Laufwerk frei ist);
    jede Karte zeigt ihre eigene Belegung (💾) und die **Parameterzahl** (z. B. `8B`, bei MoE `30B · aktiv 3B`
    – direkt aus der GGUF-Datei gezählt).
  * **Suchen, sortieren, filtern**: nach Name, Grösse, Parametern, Ø Tokens/s, zuletzt benutzt oder zuletzt
    heruntergeladen sortieren; filtern nach Format, Gerät, Parameterbereich, **Mindest-Tokens/s**, MoE/dicht,
    Bildverständnis, „passt in den RAM“, benutzt/nie benutzt. Die Einstellungen merkt sich der Browser.
  * **Ø Tokens/s**: Jede Chat-Antwort wird gemessen. Pro Modell und Gerät (CPU, GPU, NPU, SSD-Modus getrennt)
    zeigt die Karte den Durchschnitt – je mehr du ein Modell benutzt, desto genauer wird der Wert. Zusätzlich:
    Anzahl Antworten und Ø Zeit bis zum ersten Token. „Messung zurücksetzen“ setzt die Werte auf null.
  * **Ladefortschritt**: Beim Laden zeigt die Karte einen Balken mit Prozent, dem aktuellen Schritt und
    der **Restzeit** („noch ca. 20 s“). Die Restzeit stammt aus dem echten Ladefortschritt (GGUF), sonst aus der
    gemessenen Ladezeit vom letzten Mal – beim allerersten Laden ist sie nur geschätzt.
  * **Mindestens 500 MB RAM bleiben immer frei**: Ein Wächter prüft laufend den freien Arbeitsspeicher.
    Würde er beim Laden unter die Reserve fallen, bricht LocalAI das Laden ab; fällt er während der Benutzung
    darunter (z. B. weil ein anderes Programm viel RAM braucht), wird ein Modell gestoppt – mit Meldung.
    Sind mehrere geladen, trifft es das, das am längsten nicht benutzt wurde.
    So hängt sich der Rechner nicht auf. Die Reserve lässt sich unter *Einstellungen & System → Speicher &
    Cache → RAM-Reserve* ändern. Die RAM-Ampel rechnet die Reserve schon mit ein.
* **Anzeige oben**: **GPU** und **NPU** – Auslastung live in Prozent (wie im Task-Manager), daneben der
  **RAM**. Die NPU erscheint nur, wenn sie sich messen lässt. „–“ bei der GPU heisst: lässt sich hier nicht
  messen (Mauszeiger darauf zeigt den Grund).
* **Link einfügen** (oben unter *Modelle finden*): einen Hugging-Face-Link wie
  `https://huggingface.co/Qwen/Qwen4-35B-A3B` einfügen → *Öffnen*.
  * Link zu einem **GGUF- oder OpenVINO-Repo** → direkt die Dateiauswahl (Quantisierung, optional mmproj).
  * Link zu einer **einzelnen .gguf-Datei** (…/blob/main/…gguf) → diese Datei ist vorausgewählt.
  * Link zu einem **Originalmodell** (safetensors, das LocalAI nicht direkt ausführen kann) → LocalAI zeigt
    die passenden umgewandelten **GGUF- und OpenVINO-Versionen** (bekannte Anbieter wie unsloth, bartowski,
    ggml-org zuerst). Version anklicken → Datei wählen → *Herunterladen*.
  * Vorausgewählt wird die grösste Version, die laut RAM-Ampel gut passt. Zusatzdateien wie `mtp-…`
    (Multi-Token-Prediction) sind gekennzeichnet und nicht einzeln ladbar.
* **Modelle finden**: Hugging Face durchsuchen (Tabs „GGUF“ und „OpenVINO“), Datei wählen, herunterladen.
  Downloads laufen im Hintergrund weiter, auch wenn der Browser-Tab geschlossen ist.
  * **Typ** (Knöpfe unter dem Suchfeld): *Chat* (Standard: alles, was im Chat läuft), *Text → Text*,
    *Bild + Text → Text*, *Text → Bild*, *Bild → Bild*, *Video*, *Sprache → Text*, *Text → Sprache*,
    *Einbettungen/Suche*, *Alle*. Modelle, die nicht im Chat laufen, sind rot markiert;
    Bildmodelle, die LocalAI im Chat nutzen kann, sind grün (🎨 … · im Chat nutzbar).
  * **Filter** (Knopf „Filter“): Parameter in Milliarden (min/max oder Schnellwahl „bis 4B“ … „über 40B“),
    MoE oder dicht, **passt auf diesen Laptop** (gut in den RAM / knapp / RAM oder SSD-Modus mit mind.
    1 Token/s), Anbieter (bekannte oder ein bestimmter), Lizenz, Mindest-Kontext (GGUF), aktualisiert
    innerhalb, Mindest-Downloads, ohne Freischaltung, NPU-geeignet (OpenVINO).
  * **Sortierung**: Downloads, Likes, im Trend, zuletzt aktualisiert, neueste, Parameter auf-/absteigend, Name.
  * Beim Neuladen der Seite werden alle Filter und die Sortierung zurückgesetzt.
  * Jeder Treffer zeigt Parameter, MoE, Typ, Kontext, Lizenz und eine **Schätzung von Grösse und RAM-Bedarf**
    (GGUF: für Q4_K_M) – bei zu grossen Modellen auch das geschätzte Tempo im SSD-Modus.
    „Weitere Treffer laden“ holt die nächsten Ergebnisse.
  * **Pause / Fortsetzen**: bereits geladene Teile bleiben erhalten. Nur „Abbrechen“ löscht sie.
  * **Internet weg?** Der Download wartet („Wartet auf Verbindung …“) und läuft von selbst weiter,
    sobald die Verbindung wieder da ist – auch nach längerer Zeit oder Standby.
  * **LocalAI beendet** (Alles stoppen, Terminal geschlossen, Absturz)? Beim nächsten Start von
    `start.sh` laufen unterbrochene Downloads automatisch an der gleichen Stelle weiter.
* **Chat-Antworten laufen im Hintergrund weiter**: Seite neu laden (Strg+R), Tab schliessen oder kurz
  keine Verbindung – die Antwort wird im Server fertig geschrieben und erscheint wieder, sobald die
  Seite offen ist. Gestoppt wird sie nur mit dem Stopp-Knopf.
* **Chat**: Streaming, Markdown, Codeblöcke mit Kopier-Button, Systemprompt/Temperatur/max. Tokens,
  „Antwort stoppen“, Anzeige *Zeit bis zum ersten Token* und *Tokens/Sekunde*.
  **🤖 Modell** (oben im Chat): Sind mehrere Modelle geladen, wählst du hier, welches antwortet. Jeder Chat
  merkt sich sein Modell; du kannst auch mitten im Chat wechseln – unter jeder Antwort steht, welches Modell
  sie geschrieben hat.
  **Mehrere Chats gleichzeitig**: Während ein Chat noch schreibt, kannst du in einem anderen Chat schon die
  nächste Frage stellen – z. B. Chat 1 mit dem Modell auf der GPU und Chat 2 mit dem Modell auf der NPU. Ein
  Kreis in der Chatliste zeigt, welche Chats gerade schreiben. Mit verschiedenen Modellen laufen die Antworten
  wirklich gleichzeitig (am schnellsten auf verschiedenen Geräten, auf demselben Gerät teilen sie sich die
  Leistung). Benutzen zwei Chats dasselbe OpenVINO-Modell, wartet die zweite Antwort, bis die erste fertig ist.
  **🧠 Denken** (oben im Chat): wie viel ein „denkendes“ Modell (z. B. Qwen3, DeepSeek-R1, gpt-oss) vor der
  Antwort nachdenkt – *Automatisch* (wie das Modell es will), *Aus* (direkt antworten, viel schneller),
  *Wenig* / *Mittel* / *Viel* (Nachdenken auf ca. 500 / 2 000 / 8 000 Tokens begrenzt, danach wird
  geantwortet) oder *Maximal*. Kennt ein Modell eigene Stufen (gpt-oss: low/medium/high), werden diese
  verwendet. Das Nachdenken erscheint eingeklappt als „Gedankengang“. Chats werden auf dem Laptop
  gespeichert (`data/chats/`, bleibt bei Updates erhalten) – auf allen Geräten (Laptop, Handy, Tablet) siehst du dieselben Chats, und
  Änderungen erscheinen nach wenigen Sekunden überall. Läuft auf einem Gerät gerade eine Antwort, kann
  man ihr auf den anderen live zuschauen. Die fertige Antwort wird auch dann gespeichert, wenn der
  Browser, der sie gestartet hat, schon zu ist (z. B. Handy gesperrt).
  **Mehrere Chats verwalten**: Über **Auswählen** neben der Chat-Suche erscheinen Kontrollkästchen.
  Einzelne Chats anklicken oder mit **Alle auswählen** die ganze Liste markieren; bei einer Suche werden nur
  die sichtbaren Treffer markiert. **In Ordner** verschiebt die Auswahl in einen bestehenden oder neuen
  Ordner oder nimmt sie mit **Ohne Ordner** heraus. **Löschen** entfernt die Auswahl nach einer
  Sicherheitsabfrage, einschliesslich ihrer Bilder und Videos. **×** beendet den Auswahlmodus.
* **Einstellungen & System**: Hardware, „Engines aktualisieren“, LocalAI-Version, HF-Token, 🎤 Spracheingabe,
  Diagnose, Live-Log.
* **Werkzeuge im Chat**: Mit dem Schraubenschlüssel im Eingabefeld pro Chat Rechner/Datum/Einheiten und
  das Erstellen von Dateien verwenden. Python und Websuche sind standardmässig aus und werden dort bei
  Bedarf eingeschaltet; bei aktiver Websuche ist der Chip **Internet an** sichtbar und die Suchanfrage
  geht an eine öffentliche Suchmaschine. Python läuft lokal in einem eigenen Prozess mit Zeitlimit.
  Dokumente durchsuchen nutzt die ausgewählten Wissenssammlungen. Gedächtnis wird automatisch verwendet,
  wenn es unter *Einstellungen → Gedächtnis* eingeschaltet ist. Werkzeuge erscheinen nur bei Chatmodellen,
  deren Vorlage Werkzeugaufrufe unterstützt. Erstellte Dateien lassen sich direkt im Chat herunterladen;
  Bilder werden als Vorschau angezeigt, Web-Quellenverweise [n] öffnen die Quelle.
* **Updates**: LocalAI sucht bei jedem Start nach einer neuen Version und fragt dich – siehe „LocalAI aktualisieren“ unten.
* **Alles stoppen** (roter Button): beendet Modelle, Downloads und den Webserver.
  Zum Neustarten wieder `start.sh` ausführen.
* **`bash stop.sh`**: Notfall-Stopp, falls die Weboberfläche nicht mehr reagiert.
* Wird das Terminal geschlossen oder Strg+C gedrückt, enden auch alle Modell-Prozesse automatisch.

## Spracheingabe (Diktieren mit lokaler KI)

Die Spracherkennung (Whisper) läuft lokal über OpenVINO auf CPU, GPU oder NPU. Nichts geht ins Internet.

**Einrichten** (einmalig, unter *Einstellungen & System → 🎤 Spracheingabe*):

1. Ein Spracherkennungs-Modell herunterladen: Unter *Spracheingabe* stehen drei Empfehlungen mit
   *Herunterladen*-Knopf:
   * **Whisper large-v3 turbo** (ca. 900 MB, beste Erkennung).
   * **Whisper small** (280 MB).
   * **Whisper base** (90 MB, sehr schnell).

   Weitere findest du unter *Modelle finden → OpenVINO → Typ „Sprache → Text“* (Markierung „🎙 Spracheingabe“).
   Spracherkennungs-Modelle erscheinen **nicht unter „Meine Modelle“**, nur hier in den Einstellungen.
2. Modell, Gerät und Sprache (Standard: Deutsch) wählen.
3. **Starten** – oder **„Beim Start von LocalAI automatisch starten“** anhaken. Startet sonst beim ersten
   Diktat von selbst.

**Benutzen:** Im Chat auf 🎤 neben dem Eingabefeld klicken, sprechen, nochmals klicken. Der Text erscheint
im Eingabefeld. Der Browser fragt beim ersten Mal, ob er das Mikrofon benutzen darf.

* **Sprachgespräch**: den Lautsprecher-Knopf neben dem Mikrofon einschalten. LocalAI liest Antworten mit
  einer installierten lokalen deutschen Stimme des Browsers/Betriebssystems vor. Einzelne Antworten haben
  weiterhin die Aktion *Vorlesen*.
* **Übersetzen beim Diktieren**: unter *Spracheingabe* aktivieren und eine Zielsprache wählen. Dafür muss ein
  Chat-Modell geladen sein; die Übersetzung bleibt lokal.
* **Audio-/Videodateien**: unter *Spracheingabe* eine Datei auswählen und *Transkribieren, zusammenfassen &
  Protokoll erstellen* starten. Whisper/OpenVINO erkennt die Tonspur lokal; Zeitmarken werden als SRT zum
  Herunterladen angeboten. Zusammenfassung und Protokoll benötigen ein geladenes Chat-Modell.
  Maximal 512 MB und zwei Stunden pro Datei.
* Ein Tastenkürzel für alle Programme (wie unter Windows) gibt es unter Linux nicht.
* **Eigene Wörter / Namen**: z. B. Firmennamen oder Fachbegriffe, damit sie richtig geschrieben werden.
* **Text glätten** (optional): Das gerade geladene Chat-Modell entfernt Füllwörter und setzt Satzzeichen.
* Protokoll: *Live-Log → Spracheingabe* bzw. `logs/voice.log`.

## Bilder erzeugen (Text → Bild, Bild → Bild)

Bildmodelle erzeugen im **Chat** Bilder aus einer Beschreibung, lokal auf CPU oder GPU – egal ob
**OpenVINO** oder **GGUF**.

1. **Herunterladen**: unter *Modelle finden*. Unter *Empfohlen* stehen drei Bildmodelle:
   * **🎨 LCM Dreamshaper v7** (1,1 GB): schnell, nur 4 Schritte, 512 × 512.
     Hier gemessen: ca. 12 s pro Bild auf der CPU, auf der GPU schneller.
   * **🎨 Stable Diffusion XL** (3,5 GB): detaillierter, 1024 × 1024, aber deutlich langsamer.
     Am besten auf der GPU.
   * **🎨 Z-Image Turbo** (GGUF, 3,9 GB + 2,8 GB Zusatzdateien): sehr gute, fotorealistische Bilder.

   Weitere findest du mit *Typ „Text → Bild“* (bei OpenVINO **und** GGUF): Grün markierte
   („im Chat nutzbar“) funktionieren.
   * **OpenVINO**: Stable Diffusion 1.5/2/XL/3, LCM, FLUX.1 …
   * **GGUF** (läuft mit [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp)):
     Stable Diffusion 1.x/2.x/XL und SD-Turbo als Einzeldatei, Z-Image (Turbo), FLUX.1 schnell/dev,
     FLUX.2 klein, Qwen-Image (auch 2512) und Qwen-Image 2.1 (auch Turbo). Die **Engine** und nötige **Zusatzdateien** (Textencoder, VAE) lädt LocalAI beim ersten
     *Laden* automatisch herunter (einmalig, Fortschritt auf der Modellkarte). Die Karte zeigt vorher, was
     fehlt und wie gross es ist. Unbekannte GGUF-Bildmodelle (z. B. SD 3.5, Qwen-Image-Edit) sind als
     „nicht unterstützt“ markiert.
     Hier gemessen (SD-Turbo GGUF, schwache Test-CPU mit 4 Kernen): ca. 40 s pro Bild – auf dem Laptop und
     besonders auf der GPU (Vulkan) deutlich schneller.
2. **Laden**: unter *Meine Modelle* (Markierung **🎨 Text → Bild**), Gerät **GPU** oder **CPU**.
   Ein Bildmodell kann zusätzlich zu einem Chatmodell geladen sein.
3. **Im Chat** oben bei *🤖 Modell* das Bildmodell (🎨) wählen und beschreiben, was auf dem Bild sein soll.
   **Englische Beschreibungen funktionieren meist besser**, z. B. „a red fox in a snowy forest, digital
   painting“.
   * Über dem Eingabefeld:
     * **Grösse**: Quadrat, hoch oder quer.
     * **Schritte**: mehr = detaillierter, aber langsamer; leer = Standard des Modells.
     * **Seed**: gleicher Seed + gleiche Beschreibung = gleiches Bild; leer = jedes Mal neu.
     * **Ohne**: was nicht auf dem Bild sein soll (nicht bei allen Modellen).
     * **Stil**: Vorlagen wie Foto, Aquarell, Anime, Ölgemälde, Pixel-Art … (ergänzt die Beschreibung).
     * **Anzahl**: 1–4 Varianten auf einmal (gleiche Beschreibung, aufeinanderfolgende Seeds).
     * **LoRA**: Stil- oder Figuren-Erweiterung (siehe *Galerie und Bildwerkzeuge*).
     * **✨ Beschreibung verbessern** (Knopf links im Eingabefeld): macht aus einer kurzen Idee („Katze auf
       Sofa“) eine ausführliche englische Bildbeschreibung. Braucht zusätzlich ein geladenes Chatmodell.
   * Während das Bild entsteht, siehst du den Fortschritt (Schritt x von y). *Antwort stoppen* bricht ab.
   * Unter jedem Bild:
     * **⬇ Speichern**
     * **🎲 Seed übernehmen**: um Varianten desselben Bildes zu erzeugen.
     * **🪄 Bearbeiten**: Hochskalieren, Gesichter verbessern, Hintergrund entfernen, Neu malen, Erweitern …
     * Klick aufs Bild: volle Grösse.
   * **Bild → Bild**: Mit 📎 ein Bild anhängen und beschreiben, wie es aussehen soll (z. B. „the same
     house in summer“). **Veränderung** bestimmt, wie stark das Bild verändert wird.
     Beim ersten Mal wird dafür ein zweiter Teil des Modells geladen (braucht zusätzlich RAM).
* Die Bilder liegen in `data/images/` und bleiben bei Updates erhalten.
  Löscht man den Chat, werden auch seine Bilder gelöscht. Alle Bilder und Videos findest du auch in der
  **Galerie** (siehe unten).

## Videos erzeugen (Text → Video, Bild → Video)

Videomodelle funktionieren wie Bildmodelle: laden, im Chat auswählen (🎬) und beschreiben, was im Video
passieren soll. Mit 📎 ein Startbild anhängen = **Bild → Video** (je nach Modell).

* **GGUF**: Wan 2.1 (T2V 1.3B/14B, I2V – braucht ein Startbild) und **Wan 2.2 TI2V 5B** (Text oder
  Startbild, unter *Empfohlen*). Textencoder (UMT5, 3,7 GB) und VAE werden beim ersten Laden automatisch
  geladen.
* **OpenVINO**: LTX-Video (z. B. `rahmanbazarov/LTX-Video-int8-ov`, *Typ „Video“*).
* Über dem Eingabefeld: **Grösse**, **Schritte**, **Seed** und **Länge (Bilder)**. Mehr Bilder = längeres
  Video, aber deutlich langsamer.
* **Video ist sehr rechenintensiv**: auf der GPU einige Minuten pro Video, auf der CPU sehr langsam.
  Zum Ausprobieren eine kleine Grösse und wenige Bilder wählen.
* Das Video erscheint im Chat mit Abspielknopf, **⬇ Speichern** und **🎲 Seed übernehmen**.
  Format: WebM (GGUF) bzw. animiertes WebP (OpenVINO). Gespeichert in `data/images/`.

## Galerie und Bildwerkzeuge

Unter **Bilder** (linke Leiste) liegen zwei Seiten:

* **Galerie**: alle erzeugten und bearbeiteten Bilder und Videos – durchsuchen (Beschreibung, Modell), nach
  Art filtern, gross ansehen, herunterladen, löschen. Ein Klick zeigt die Einstellungen (Beschreibung, Seed,
  Grösse, Schritte, Modell). **Einstellungen übernehmen** setzt sie im Chat ein, **Im Chat anhängen** nimmt das
  Bild als Vorlage (Bild → Bild).
* **Werkzeuge** – jedes Werkzeug nimmt ein Bild aus der Galerie oder ein eigenes Bild (Datei, Drag & Drop).
  Das Ergebnis landet in der Galerie; bei Bildern zeigt ein Schieberegler *vorher/nachher*.

  | Werkzeug | Was es macht | Braucht |
  |---|---|---|
  | **Hochskalieren** ×2/×4 | schärfer und grösser; *Foto* (Real-ESRGAN) oder *Zeichnung/Anime* | 36 MB bzw. 2 MB (einmalig) |
  | **Gesichter verbessern** | unscharfe/kleine Gesichter wiederherstellen (GFPGAN oder CodeFormer) | 350 MB bzw. 390 MB |
  | **Hintergrund entfernen** | Motiv freistellen: transparent, weiss oder eigene Farbe (BiRefNet) | 115 MB |
  | **Text erkennen (OCR)** | Text aus Fotos, Screenshots, Scans – kopieren, speichern, im Chat verwenden | 10 MB |
  | **Bereich neu malen** | Stelle mit dem Pinsel markieren und neu beschreiben (Inpainting) | Bildmodell |
  | **Bild erweitern** | über den Rand hinaus weitermalen (Outpainting), 25–100 % | Bildmodell |
  | **Varianten** | 1–4 ähnliche Bilder zu einem vorhandenen Bild | Bildmodell |
  | **Skizze → Bild** | grob zeichnen, das Modell macht ein Bild daraus; optional *genau an die Linien* (ControlNet) | Bildmodell (+690 MB) |
  | **Pose → Bild** | Strichfigur in die gewünschte Haltung ziehen (Vorlagen: stehen, winken, sitzen …) | SD-1.5-Modell (GGUF) + 690 MB |
  | **Bild animieren** | aus einem Bild ein kurzes Video | Videomodell (z. B. Wan 2.2 TI2V) |
  | **Video flüssiger** | Zwischenbilder berechnen: doppelte bis vierfache Bildrate | – |
  | **Video hochskalieren** | jedes Einzelbild ×2/×4 | 36 MB |

  Die kleinen Zusatzmodelle lädt LocalAI beim ersten Gebrauch über den Knopf *Jetzt herunterladen* (Fortschritt
  auch unter *Modelle → Downloads*). Sie liegen in `models/tools/` und laufen mit OpenVINO direkt im Server,
  auf dem Grafikchip oder der CPU (*Einstellungen → Bilder & LoRA → Gerät*). Nach 5 Minuten ohne Nutzung
  werden sie aus dem Speicher entfernt.
* **LoRA** (*Einstellungen → Bilder & LoRA*): Link zu einer LoRA auf Hugging Face einfügen (`.safetensors`), dann
  im Chat bei **LoRA** wählen und die Stärke einstellen. Die LoRA muss zum Bildmodell passen (z. B. SD 1.5 oder
  SDXL). Liegen in `models/loras/`.
* **ControlNet** (Skizze genau, Pose) funktioniert mit Stable-Diffusion-1.5-Modellen im GGUF-Format. LocalAI
  startet das Bildmodell dafür kurz mit dem ControlNet neu.

## Dateien und Bilder im Chat anhängen

Mit **📎** (oder per Drag & Drop bzw. Einfügen mit Strg+V) lassen sich Dateien anhängen – auch mehrere.

* **Dokumente** (alle Chatmodelle): PDF, Word (.docx), PowerPoint (.pptx), Excel (.xlsx), OpenDocument
  (.odt/.ods/.odp), RTF sowie Text- und Code-Dateien (.txt, .md, .csv, .json, .py, .js …).
  LocalAI liest den **Text** aus und gibt ihn dem Modell zusammen mit deiner Frage („Fasse zusammen“,
  „Was steht auf Seite 3?“). **Eingescannte PDFs** liest LocalAI mit der Texterkennung (OCR, 10 MB, einmalig
  unter *Einstellungen → Bilder & LoRA* oder im *Wissen* herunterladen). Bilder in Dokumenten werden nicht gelesen.
  Ist die Datei grösser als die Kontextgrösse des Modells, warnt LocalAI – dann eine grössere
  Kontextgrösse wählen. Alte Formate (.doc/.xls/.ppt) bitte als .docx/.xlsx/.pptx oder PDF speichern.
* **Bilder** (Fotos, Screenshots): nur mit Modellen mit **Bildverständnis** (👁 im Chat):
  * **GGUF** mit `mmproj`-Datei (z. B. Gemma 3, Qwen-VL)
  * **OpenVINO**-Modelle mit Bildverständnis (VLM, z. B. *Qwen3-VL 4B* unter *Empfohlen*, Qwen3.5, Gemma 3/4,
    Phi-3.5-vision, InternVL, MiniCPM-V). Laufen auf CPU oder GPU. Hier getestet: Qwen3.5-0.8B erkennt
    einen roten Kreis richtig.
* Bei **Bild- und Videomodellen** ist ein angehängtes Bild die Vorlage (Bild → Bild bzw. Bild → Video).
* Was das gewählte Modell nicht kann, lässt sich nicht anhängen (📎 zeigt dann nur passende Dateien).

## Wissen: eigene Dokumente befragen (mit Quellenangabe)

Für viele oder lange Dokumente gibt es **Wissen** (linke Leiste):

1. **Sammlung anlegen** (z. B. „Wohnung“, „Steuern 2025“, „Anleitungen“) und **Dateien hinzufügen** – PDF, Word,
   Excel, PowerPoint, OpenDocument, Text, Code und auch **Scans und Fotos von Dokumenten** (Texterkennung).
   LocalAI liest jede Datei einmal ein (Fortschritt pro Datei) und teilt sie in kurze Abschnitte mit Seitenzahl.
2. **Im Chat fragen**: öffnet einen Chat, der mit dieser Sammlung antwortet. In jedem Chat lässt sich Wissen auch
   über den Knopf **📚** im Eingabefeld ein- und ausschalten (mehrere Sammlungen möglich).
   LocalAI sucht zu jeder Frage die passendsten Abschnitte und gibt sie dem Modell. Die Antwort enthält
   **Verweise [1] [2]**, unter der Antwort stehen die **Quellen** (Datei, Seite). Ein Klick zeigt die Stelle
   und öffnet die Datei – bei PDFs direkt auf der richtigen Seite.
3. **Zusammenfassen** (bei jeder Datei): kurz, Übersicht oder ausführlich. Lange Dokumente liest das Modell in
   Teilen und führt die Notizen danach zusammen (Fortschritt „Teil 3 von 12“). Das Ergebnis erscheint als
   neuer Chat, in dem du gleich weiterfragen kannst.

* **Suche**: ohne Zusatz nach **Stichwörtern**. Mit dem **Suchmodell** (BGE-M3, mehrsprachig, 580 MB, einmalig
  links unter *Suche* laden) findet LocalAI auch Stellen, die dieselbe Sache mit anderen Worten beschreiben
  (Frage „Darf ich ein Haustier halten?“ → Abschnitt über Katzen und Hunde). Bereits eingelesene Dateien werden
  danach automatisch nachbearbeitet.
* Das Suchfeld *Ausprobieren* zeigt genau die Abschnitte, die das Modell im Chat bekommen würde.
* **Gelesenen Text ansehen** (Menü ⋮ einer Datei) zeigt, was LocalAI aus der Datei gelesen hat – nützlich bei
  Scans.
* Gute Antworten mit Quellenverweisen geben Modelle ab ca. 3–4 Milliarden Parametern (z. B. Qwen3 4B,
  Gemma 3 4B). Sehr kleine Modelle (unter 2B) lassen die Verweise oft weg – die Quellenliste erscheint trotzdem.
* Alles bleibt lokal in `data/knowledge/` (Kopien der Dateien, gelesener Text, Suchindex).

## Zugriff vom Handy oder Tablet (Heimnetz)

LocalAI läuft auf dem Laptop – andere Geräte im **gleichen WLAN** können die Oberfläche aber im
Browser öffnen und mit den Modellen des Laptops chatten. Das ist **standardmässig aus**, und nur
Geräte, die du ausdrücklich freigibst (über ihre **MAC-Adresse**), kommen hinein.

So geht's:

1. Am Laptop: *Einstellungen & System* → **Zugriff von anderen Geräten** → Häkchen bei
   „Zugriff im Heimnetz erlauben“ → **Jetzt neu starten** (dauert ein paar Sekunden).
2. Danach steht dort die Adresse (z. B. `http://192.168.1.23:8765`) und ein **QR-Code**.
   Mit der Handy-Kamera den QR-Code scannen oder die Adresse im Handy-Browser eintippen.
3. Das Handy sieht zuerst „Dieses Gerät ist nicht freigegeben“. Am Laptop erscheint es
   gleichzeitig unter **Anfragen** (z. B. „iPhone“ mit seiner MAC-Adresse) →
   **Freigeben** klicken. Am Handy auf „Erneut versuchen“ tippen – fertig.
4. Freigegebene Geräte kannst du dort umbenennen oder mit **Entfernen** wieder sperren. Eine MAC-Adresse
   kannst du auch von Hand eintragen (*Gerät manuell hinzufügen*).

Gut zu wissen:

* **Freigaben ändern geht nur am Laptop selbst** – ein freigegebenes Handy kann keine weiteren
  Geräte freischalten.
* **Private WLAN-Adresse am Handy**: iPhone und Android verwenden pro WLAN eine eigene, „private“
  MAC-Adresse. Die bleibt im gleichen WLAN normalerweise gleich – die Freigabe hält also. Ändert sie
  sich doch (z. B. „Private WLAN-Adresse: Rotierend“ oder WLAN „vergessen“), einfach neu freigeben.
  Am iPhone: *Einstellungen → WLAN → (i) beim Netz → Private WLAN-Adresse* auf „Fest“ stellen.
* **Chats** sind auf allen Geräten dieselben (gespeichert auf dem Laptop): Am Handy kannst du dort
  weiterschreiben, wo du am Laptop aufgehört hast – und umgekehrt.
* **Mikrofon**: Das 🎤 im Chat geht am Handy nicht (Browser erlauben das Mikrofon nur über HTTPS).
  Stattdessen die Diktierfunktion der Handy-Tastatur verwenden.
* **Sicherheit**: Die Verbindung im Heimnetz ist nicht verschlüsselt (http), und MAC-Adressen lassen
  sich fälschen. Die Freigabe schützt gut vor neugierigen Mitbewohnern/Gästen im WLAN, ist aber kein
  Schutz für öffentliche WLANs (Zug, Café, Hotel) – dort den Zugriff ausgeschaltet lassen.
* Die Oberfläche passt sich an kleine Bildschirme an (Chat-Liste über **☰ Chats**).
* **Klappt es am Handy nicht (Seite lädt ewig)?** Dann blockiert eine Firewall auf dem Laptop
  (z. B. `ufw`) den Port 8765. Freigeben (einmalig, braucht sudo):
  `sudo ufw allow from 192.168.0.0/16 to any port 8765 proto tcp`.

## Erstes Modell zum Testen

Unter **Modelle finden → Empfohlen für diesen Laptop**:

1. **Qwen3 4B Instruct 2507 (GGUF)**, Datei **Q4_K_M** (2,5 GB) → in *Meine Modelle* laden (Standard: **GPU**).
   Zum Vergleich auch **CPU** ausprobieren – die gemessenen Tokens/s stehen danach auf der Karte.
2. Für die NPU: **Phi-3.5 mini (NPU)** bzw. **Qwen3 8B (NPU)** (OpenVINO, INT4 „cw“) → Gerät **NPU**.
   Der erste NPU-Start kompiliert das Modell und kann einige Minuten dauern; danach liegt das Ergebnis im
   Cache (`cache/openvino/NPU`) und der nächste Start ist deutlich schneller.

## LocalAI aktualisieren

Bei **jedem Start** sucht LocalAI automatisch nach einer neuen Version. Gibt es eine, erscheint in der
Weboberfläche die Frage **„Neue LocalAI-Version verfügbar“** mit der installierten und der neuen Version:

* **Jetzt aktualisieren** → das Update wird installiert und LocalAI startet neu.
* **Später** → nichts passiert. Beim nächsten Start von LocalAI wirst du wieder gefragt.

Ohne deine Zustimmung wird nie etwas installiert. Von Hand geht es jederzeit unter
*Einstellungen & System → LocalAI-Version* (**Nach Updates suchen** / **Update …**).


* Die neueste Version kommt von GitHub (`github.com/747elias/localai`, Branch `main`).
* Ersetzt werden **nur Programmdateien** (`app/`, Start-/Stopp-Skript, README, `pyproject.toml`, `uv.lock`).
  **Modelle, Engines, Chats, Einstellungen, Downloads und Messwerte bleiben erhalten.**
* Danach startet LocalAI von selbst neu (das Terminal bleibt offen; neue
  Python-Pakete installiert `start.sh` dabei automatisch). Die Webseite lädt sich von selbst neu.
  Ein geladenes Modell muss danach neu geladen werden; laufende Downloads machen von selbst weiter.
* Falls LocalAI nach einem Update nicht wieder startet: `start.sh` ausführen. Das Update-Protokoll steht
  unter *Live-Log → LocalAI-Update* bzw. in `logs/selfupdate.log`.

## Grosse Modelle: SSD-Modus

Modelle, die **grösser als der freie Arbeitsspeicher** sind (z. B. 35B-, 50B- oder 70B-Modelle), lassen
sich trotzdem starten: In *Meine Modelle* bei einem GGUF-Modell den Schalter **„SSD-Modus“** einschalten
(er ist nie von selbst eingeschaltet; bei zu grossen Modellen steht ein Hinweis) → *Laden*. Was nicht in den RAM passt, liest llama.cpp
dann bei Bedarf direkt von der SSD.

* **Am besten geeignet: MoE-Modelle** (Mixture of Experts, Name enthält z. B. `35B-A3B`, `30B-A3B`,
  `235B-A22B`; LocalAI zeigt das Etikett **MoE**). Pro Wort wird nur ein kleiner Teil des Modells gebraucht,
  und häufig genutzte Teile bleiben im RAM. Gemessen: ein 18,6-GB-MoE-Modell auf einem Rechner mit nur
  15 GB RAM → **6–8 Tokens/s**.
* **Grosse „dichte“ Modelle** (z. B. 32B, 50B, 70B ohne „A…B“ im Namen) brauchen für **jedes** Wort das
  ganze Modell. Passt es nicht in den RAM, wird bei jedem Wort praktisch das ganze Modell von der SSD
  gelesen → **extrem langsam** (mehrere Sekunden bis Minuten pro Wort). Funktioniert, ist aber nur zum
  Ausprobieren. **Besser:** eine kleinere Quantisierung desselben Modells wählen, die in den RAM passt
  (z. B. ein 50B-Modell als `Q3_K_M`/`IQ3_XS` mit ca. 20–22 GB statt `Q4_K_M` mit ca. 30 GB).
* Die Karte zeigt eine **Tempo-Schätzung** (grob!) und wie viel des Modells im RAM bleibt. Auch beim
  Herunterladen steht bei zu grossen Dateien, wie schnell sie im SSD-Modus etwa laufen würden.
* **Weitere Einstellungen** (aufklappbar, die Standardwerte passen meist):
  * *KV-Cache komprimieren (8 Bit)* – halbiert den Speicher für den Kontext (an).
  * *Kleine Rechenpuffer* – spart RAM, lange Eingaben werden etwas langsamer eingelesen (an).
  * *Warmup* – Modell beim Laden einmal durchrechnen; Laden dauert länger, erste Antwort kommt schneller (aus).
  * *Experten auf CPU/SSD, Rest auf der GPU* – nur MoE-Modelle mit Gerät GPU (an).
  * *CPU-Threads* – „Automatisch“ ist meist am schnellsten.
* Tipps: Andere Programme schliessen (jeder freie GB hilft), kleineren Kontext wählen (4096), Modell auf
  der internen SSD speichern (nicht USB-Stick/Festplatte). Dichte Modelle im SSD-Modus auf der **CPU** laden.
* Nur für **GGUF** (llama.cpp). OpenVINO-Modelle müssen komplett in den Speicher passen.
* Beim Laden liest llama.cpp die Datei einmal komplett durch (bei 20 GB etwa 1–2 Minuten). Die **erste
  Antwort** danach dauert noch einmal länger (gemessen: ca. 50 s bis zum ersten Wort), weil die gebrauchten
  Teile erst dann von der SSD kommen – ab der zweiten Antwort geht es deutlich schneller.

## Modelle verwalten: Tempo, Leerlauf, Favoriten, Speicher

* **Tempo testen:** Auf der Karte eines geladenen Chat-Modells (Reiter „Meine Modelle“) den Knopf „Tempo testen“ drücken.
  Das Modell schreibt kurz (ca. 128 Tokens). Das Ergebnis erscheint als Meldung und fliesst in die Anzeige
  „Ø Tokens/s“ pro Gerät ein. So lassen sich CPU, GPU und NPU direkt vergleichen.
* **Automatisches Entladen:** Einstellungen & System → „Automatisches Entladen“. Nach der eingestellten Zeit ohne
  Benutzung (mindestens 5 Minuten) wird das Modell entladen und der Arbeitsspeicher frei. Während eine Antwort
  läuft, wird nie entladen. 0 schaltet die Funktion aus.
* **Favoriten beim Start laden:** Einstellungen & System → Haken setzen. Beim Programmstart werden alle Favoriten (★)
  nacheinander mit den zuletzt benutzten Einstellungen (Gerät, Kontext) geladen. Bildmodelle werden übersprungen.
* **Speicher aufräumen:** Einstellungen & System → „Speicher anzeigen“. Zeigt die Grösse aller Modelle und der
  Zwischenspeicher sowie den freien Platz. Am längsten ungenutzte Modelle stehen oben und lassen sich dort löschen.

## Geräte – was läuft wo?

| Modellformat | Engine | Geräte |
|---|---|---|
| GGUF (`.gguf`) | llama.cpp (`llama-server`) | CPU, GPU (Vulkan) |
| OpenVINO IR (`openvino_model.xml`) | OpenVINO GenAI (`ov_server.py`) | CPU, GPU, NPU |
| OpenVINO-Bild-/Videomodell (`model_index.json`) | OpenVINO GenAI (`image_server.py`) | CPU, GPU |
| OpenVINO mit Bildverständnis (`openvino_language_model.xml`) | OpenVINO GenAI VLM (`ov_server.py`) | CPU, GPU |
| GGUF-Bild-/Videomodell (SD, Z-Image, FLUX, Wan) | stable-diffusion.cpp (`sd-server`, über `sd_server.py`) | CPU, GPU (Vulkan) |

* **NPU**: braucht Modelle mit **symmetrischer INT4-Quantisierung**, am besten kanalweise
  (meist „int4-cw“ im Namen). LocalAI liest die Quantisierung aus dem Modell und zeigt, ob es NPU-tauglich ist.
* **GPU (GGUF/Vulkan)**: Mit dem Regler *GPU-Layers* lässt sich festlegen, wie viel auf der iGPU läuft.
* **Macht Vulkan auf der GPU Probleme**, ein **OpenVINO-Modell auf der GPU** verwenden.
* Nicht verfügbare Geräte sind ausgegraut – die Begründung nennt unter Linux direkt den fehlenden
  Treiber bzw. das fehlende Recht und den passenden Befehl.

## Linux-Treiber (nur für GPU und NPU, einmalig, braucht sudo)

LocalAI selbst braucht keine Root-Rechte. Die **Treiber** für GPU und NPU gehören aber zum System und
müssen – wie jeder Treiber – einmalig mit `sudo` installiert werden. Ohne sie läuft alles auf der CPU.
Danach in LocalAI unter *Einstellungen & System* auf **„Geräte neu erkennen“** klicken.

**Zugriffsrechte (GPU und NPU):** Dein Benutzer braucht Zugriff auf `/dev/dri/renderD*` (GPU) und
`/dev/accel/accel0` (NPU). Auf Desktop-Systemen ist das meist schon so; sonst:
```bash
sudo usermod -aG render $USER
```
danach ab- und wieder anmelden.

**GPU mit GGUF (Vulkan):** Mesa-Vulkan-Treiber – auf Desktop-Distributionen meist vorinstalliert.
```bash
sudo apt install mesa-vulkan-drivers libvulkan1          # Ubuntu/Debian/Mint
sudo dnf install mesa-vulkan-drivers vulkan-loader       # Fedora
```
Für die Arc 140V (Lunar Lake, Xe2) wird **Mesa 24.2 oder neuer** empfohlen (Ubuntu 24.10+, Fedora 41+).

**GPU mit OpenVINO:** Intel Compute Runtime (OpenCL + Level Zero).
```bash
sudo apt install intel-opencl-icd libze-intel-gpu1 libze1   # Ubuntu 24.10+/Debian 13
sudo dnf install intel-compute-runtime                       # Fedora
```
Für Lunar Lake braucht es eine aktuelle Version (2024 Q4 oder neuer). Unter Ubuntu 24.04 liefert
Intels Paketquelle aktuelle Versionen: `sudo add-apt-repository ppa:kobuk-team/intel-graphics`,
danach den apt-Befehl oben.

**NPU:** Linux-Kernel **6.8 oder neuer** (für Lunar Lake besser 6.11+; enthält den Kerneltreiber
`intel_vpu`) plus Intels NPU-Treiberpakete von
<https://github.com/intel/linux-npu-driver/releases> (dort steht pro Ubuntu-Version, welche `.deb`-Pakete
zu installieren sind). Prüfen: `ls /dev/accel/` muss `accel0` zeigen.

## Ordnerstruktur

```
localai/
  start.sh, stop.sh, README.md, pyproject.toml, uv.lock
  app/                  Programmcode (Python + Weboberfläche in app/static/)
  models/gguf/<owner>--<repo>/...        heruntergeladene GGUF-Modelle
  models/openvino/<owner>--<repo>/...    heruntergeladene OpenVINO-Modelle
  engines/llamacpp-cpu/, engines/llamacpp-vulkan/
  engines/sdcpp-cpu/, engines/sdcpp-vulkan/   stable-diffusion.cpp (GGUF-Bilder/-Videos, wird bei Bedarf geladen)
  models/sd-components/   Zusatzdateien für GGUF-Bild-/Videomodelle (Textencoder, VAE)
  cache/                OpenVINO-Kompilate (GPU/NPU) und Hugging-Face-Zwischendateien
  logs/                 server.log, engine.log (+ engine-2.log … pro weiterem Modell), voice.log, downloads.log, update.log, selfupdate.log, start.log
  data/config.json      Einstellungen (HF-Token, RAM-Reserve, Favoriten, Notizen, Spracheingabe)
  data/pids.json        laufende Prozesse (zum Aufräumen nach Abstürzen)
  data/downloads.json   Download-Warteschlange (unterbrochene Downloads laufen weiter)
  data/chats/         alle Chats (eine Datei pro Chat, für alle Geräte gleich)
  data/stats.json       gemessene Tokens/s und Ladezeiten pro Modell und Gerät
  data/installed.json   installierte LocalAI-Version (für die Update-Prüfung)
  data/images/          erzeugte und bearbeitete Bilder/Videos (Galerie, mit Einstellungen als .json daneben)
  data/knowledge/       Wissen: Sammlungen, Kopien der Dateien, gelesener Text, Suchindex
  data/outputs/         im Chat erstellte Dateien zum Herunterladen
  models/tools/         kleine Zusatzmodelle (Hochskalieren, Gesichter, Freistellen, Texterkennung, Suchmodell)
  models/loras/, models/controlnet/   LoRAs und ControlNets für Bildmodelle
  tools/                uv und Python 3.12
  .venv/                Python-Pakete
```

Eigene Modelle kann man auch von Hand ablegen: `.gguf`-Dateien in einen Unterordner von `models/gguf/`,
OpenVINO-Modelle (Ordner mit `openvino_model.xml`) in einen Unterordner von `models/openvino/`.

**Deinstallieren:** LocalAI stoppen und den Ordner (z. B. `~/localai`) löschen. Sonst bleibt nichts zurück.

## Probleme lösen

* **Erst „Diagnose“ klicken** (Einstellungen & System). Grün = ok, gelb = Hinweis, rot = Problem.
* **Neue Modellarchitektur wird nicht erkannt** („unknown model architecture“):
  *Engines aktualisieren* klicken (holt die neueste llama.cpp-Version und aktualisiert openvino-genai).
* **Modell lädt nicht**: Die Karte zeigt die echte Fehlermeldung aus dem Engine-Log. Häufig: zu wenig
  RAM → kleinere Quantisierung, kleineren Kontext oder weniger GPU-Layers wählen.
* **NPU/GPU ausgegraut**: Die Begründung neben dem Gerät nennt den fehlenden Treiber – siehe
  *Linux-Treiber*. Danach „Geräte neu erkennen“.
* **`start.sh` öffnet sich nur im Texteditor**: im Terminal `bash start.sh` ausführen.
* **„Permission denied“**: `bash start.sh` statt `./start.sh` verwenden (dann braucht die Datei
  kein Ausführungsrecht).
* **Browser öffnet sich nicht**: <http://127.0.0.1:8765> von Hand öffnen.
* **„Port 8765 belegt“**: Ein anderes Programm nutzt den Port – `bash stop.sh` ausführen oder neu starten.
* **Logs**: `logs/` bzw. in der Oberfläche unter *Live-Log*.

## Technik & getroffene Entscheidungen

* **Backend**: Python 3.12, FastAPI, uvicorn; verwaltet mit `uv` (`pyproject.toml`, `uv.lock`).
  Alle Pfade relativ zum Ordner der `start.sh` (pathlib); alles bindet nur an `127.0.0.1`
  (ausser der Weboberfläche, wenn der Zugriff aus dem Heimnetz eingeschaltet ist – siehe unten).
* **Frontend**: reines HTML/CSS/JavaScript ohne Build-Schritt, eigener kleiner Markdown-Renderer.
* **Ports**: Weboberfläche 8765, Engines ab 8781 (erster freier Port wird automatisch gewählt).
* **llama.cpp**: llama.cpp veröffentlicht seit 2026 zwei Arten von Releases: Builds (`b12980` …, als
  Vorabversion markiert) mit allen Programmpaketen und offizielle Versionen (`v1.1.1` …), die nur auf einen
  Build verweisen (`nightly-tag.txt`). `releases/latest` liefert deshalb eine Version **ohne** Programmpakete.
  LocalAI nimmt den **neuesten Build mit passenden Paketen** (`bin-ubuntu-x64.tar.gz` / `bin-ubuntu-vulkan-x64.tar.gz`,
  per Muster gesucht) – wichtig für brandneue Modellarchitekturen. Reihenfolge: GitHub-API Release-Liste →
  API `releases/latest` + Verweis → Release-Webseite (falls das API-Limit erreicht ist). Start mit
  `--host 127.0.0.1 --port … -c … -ngl … --jinja` (CPU: `-ngl 0`, GPU: Standard „alle“ = 999).
  Ist eine `mmproj`-Datei vorhanden, kann sie optional mitgeladen werden (Bilder im Chat).
* **OpenVINO GenAI**: eigener OpenAI-kompatibler Server `app/ov_server.py` (`/v1/chat/completions` inkl.
  Streaming, `/v1/models`) um `openvino_genai.LLMPipeline`. Chatverlauf wird als `ChatHistory` übergeben,
  das Chat-Template des Modells wird automatisch angewendet. Unterstützt das Modell Werkzeuge, reicht der
  Server Tool-Definitionen und Tool-Nachrichten an `ChatHistory` weiter und gibt erkannte Tool-Aufrufe
  zusätzlich zu `<tool_call>…</tool_call>` auch aus reinen JSON-Antworten an den Webserver zurück.
* **Chat-Werkzeuge** (`app/tools.py`, `app/server.py`): bis zu sechs Chat-Runden mit Tool-Aufrufen,
  Ergebnissen und Quellen; die letzte Runde läuft ohne Werkzeuge. Rechner, Datei-Erstellung und Gedächtnis
  bleiben lokal; Python und Internet-Suche sind pro Chat optional. Websuche wiederholt vorübergehende
  DuckDuckGo-Fehler und verwendet bei Ausfall eine Ausweichsuche. Ausgabedateien liegen unter
  `data/outputs/` und werden über einen Download-Endpunkt ausgeliefert.
  * **NPU**: `MAX_PROMPT_LEN` und `MIN_RESPONSE_LEN` werden als Pipeline-Eigenschaften gesetzt
    (aus dem Quellcode von openvino.genai 2026.5 geprüft; Standardwerte dort 1024/128).
    LocalAI nutzt: `MIN_RESPONSE_LEN = Kontext/4`, `MAX_PROMPT_LEN = Kontext − MIN_RESPONSE_LEN`
    (bei Kontext 4096 also 3072/1024).
  * **Cache**: `CACHE_DIR` = `cache/openvino/<GERÄT>` für GPU und NPU (CPU kompiliert schnell und
    braucht keinen Cache – das spart Speicherplatz).
* **Geräteerkennung**: `openvino.Core().available_devices` in einem separaten Prozess (so sperrt der
  Webserver keine OpenVINO-DLLs und das Update kann sie ersetzen); Vulkan-GPU über
  `llama-server --list-devices`.
* **Antworten im Hintergrund**: `/api/chat` startet die Erzeugung als Hintergrund-Aufgabe im Server
  (`ChatJob`), die Browser-Verbindung schaut nur zu. Jede Antwort hat eine ID (im Chat
  gespeichert); nach Neuladen/Abbruch – oder auf einem anderen Gerät – holt die Seite über
  `/api/chat/jobs/<id>/stream?from=N` die Teile nach. Fertige Antworten hält der Server 30 Minuten
  bereit und schreibt sie selbst in den gespeicherten Chat.
* **Chats auf dem Server** (`app/chats.py`): eine JSON-Datei pro Chat in `data/chats/`, jede Änderung
  bekommt eine fortlaufende Revisionsnummer. Die Browser holen alle 2,5 s (und beim Entsperren des
  Handys) nur die Änderungen seit ihrer letzten Nummer (`GET /api/chats?since=N`) und speichern
  geänderte Chats einzeln (`PUT /api/chats/<id>`, `DELETE` zum Löschen; gelöschte Chats werden
  gemerkt, damit sie nicht von einem anderen Gerät zurückkommen). Bei gleichzeitiger Änderung gewinnt
  die zuletzt gespeicherte Fassung. Chats, die früher nur im Browser (localStorage) lagen, werden
  beim ersten Öffnen einmalig übernommen (`POST /api/chats/import`). Unterbrochene Antworten (Neustart
  während einer Antwort) werden beim Start als abgebrochen markiert. Pro Gerät bleibt nur, welcher
  Chat gerade offen ist.
  Die Mehrfachauswahl ist rein lokaler Browser-Zustand und verwendet dieselben `PUT`-/`DELETE`-Aufrufe
  wie Einzelaktionen; Ordner und Löschmarken synchronisieren deshalb weiterhin über den Server.
* **Self-Update** (`app/selfupdate.py`): Prüfung einmal bei jedem Programmstart im Hintergrund (nur prüfen);
  die Weboberfläche fragt einmal pro Start (Kennung `boot`), installiert wird nur nach Zustimmung. Neueste
  Version über die GitHub-API (`commits/main`, Ersatz:
  Git-Protokoll `info/refs`), Download als ZIP des Commits, Prüfung, dann Dateien einzeln atomar ersetzen;
  im Repository entfernte Dateien unter `app/` werden gelöscht. Der Server beendet sich mit **Code 42**;
  `start.bat`/`start.sh` starten darauf neu (mit `uv sync`, ohne neues Browserfenster). Eine laufende
  `start.bat` darf nicht überschrieben werden – die neue Version wird als `start.bat.new` abgelegt und in
  einer einzigen Befehlszeile übernommen, bevor die neue `start.bat` startet. `start.sh` wird atomar ersetzt
  (bash liest die alte Datei weiter) und per `exec` neu gestartet. Version: `data/installed.json`,
  nach dem Entpacken des ZIP/tar.gz `app/build.json`.
* **Parameterzahl**: aus der Tensor-Liste der GGUF-Datei gezählt (bei MoE werden die Experten-Tensoren
  `*_exps` anteilig gerechnet → aktive Parameter). OpenVINO: aus dem Namen oder grob aus `config.json`.
  Bei der Suche: Name (z. B. `35B-A3B`) vor `gguf.total` von Hugging Face (das stammt manchmal aus einer
  mmproj- oder MTP-Datei). Filter nach Parametern laufen für GGUF direkt bei Hugging Face
  (`num_parameters`), alles andere wird lokal geprüft (bis zu 5 Seiten à 100 Modelle pro Suche).
* **Tokens/s-Statistik** (`app/stats.py`, `data/stats.json`): pro Modell und Gerät Summe der Tokens und
  der Rechenzeit → Ø = Tokens / Zeit (lange Antworten zählen stärker). Antworten unter 8 Tokens werden
  nicht gezählt. Gemessen wird im Server, also auch, wenn der Browser zwischendurch zu ist.
* **RAM-Wächter** (`app/runner.py`): prüft alle 0,3 s den freien Arbeitsspeicher. Zweimal hintereinander
  unter der Reserve (`ram_reserve_mb` in `data/config.json`, Standard 500) → laufendes Laden abbrechen,
  sonst das am längsten nicht benutzte Modell stoppen; danach neu messen. Die Reserve fliesst auch in RAM-Ampel und SSD-Modus-Berechnung ein.
* **Mehrere Modelle** (`app/runner.py`): `EngineManager` hält pro Modell eine `Engine` (eigener Prozess,
  eigener Port ab 8781, eigenes Log). `/api/status` liefert alle als `engines`; der Chat schickt `model_id`
  mit, Stoppen gilt nur für die eigene Antwort (`job_id`). Antworten laufen pro Chat (mehrere gleichzeitig);
  `ov_server` stellt gleichzeitige Anfragen in eine Warteschlange, statt die laufende abzubrechen.
* **Bilder** (`app/image_server.py`): eigener Engine-Prozess pro Bildmodell mit
  `openvino_genai.Text2ImagePipeline` (bzw. `Image2ImagePipeline` für Bild → Bild, wird erst bei Bedarf geladen).
  Bildmodelle sind OpenVINO-Ordner mit `model_index.json` (diffusers-Aufbau: `text_encoder/`, `unet/` bzw.
  `transformer/`, `vae_decoder/` …). Sie erscheinen als *ein* Modell in *Meine Modelle*.
  Der `safety_checker` (ca. 1,2 GB) wird nicht heruntergeladen, weil OpenVINO GenAI ihn nicht nutzt.
  Fortschritt und Abbrechen laufen über den Callback der Pipeline (Server-Sent Events wie beim Chat).
  Die Erzeugung läuft im Server weiter, auch wenn die Seite neu geladen wird. Das fertige PNG wird in
  `data/images/<auftrag>.png` gespeichert; im Chat steht nur der Link dazu.
  Videomodelle (LTX-Video) nutzen `Text2VideoPipeline` bzw. `Image2VideoPipeline`; das Ergebnis wird als
  animiertes WebP gespeichert (Anzahl Bilder wird auf 8n+1 gerundet).
  Standardwerte je Modellart (aus `model_index.json`):
  * LCM: 4 Schritte, 512 × 512
  * SDXL/SD3: 25–28 Schritte, 1024 × 1024
  * FLUX: 4 Schritte, 1024 × 1024
  * SD 1.5: 25 Schritte, 512 × 512
* **Spracheingabe** (`app/voice.py`, `app/voice_server.py`): eigener Prozess (Port ab 8890) mit
  `openvino_genai.WhisperPipeline` (Sprache, Aufgabe „transcribe“, eigene Wörter als `initial_prompt`).
  Für Datei-Transkripte werden Audio-/Videodateien mit `media.audio_pcm16k` dekodiert; segmentweise
  Zeitmarken erzeugen SRT. Übersetzung und Zusammenfassung laufen optional über ein geladenes Chat-Modell.
  `app/static/tts.js` nutzt ausschliesslich lokale deutsche Browser-/Betriebssystem-Stimmen. Whisper-Modelle
  sind OpenVINO-Ordner mit `openvino_encoder_model.xml` + `openvino_decoder_model.xml`. Sie werden in
  `models/openvino/` gespeichert, aber in *Meine Modelle* ausgeblendet.
  Der Mikrofon-Knopf im Chat nimmt im Browser auf (16 kHz mono) und schickt die Rohdaten an
  `/api/voice/transcribe`. Unter Windows hört der Dienst zusätzlich mit `pynput` auf das Tastenkürzel, nimmt mit
  `sounddevice` auf und fügt per Zwischenablage + Strg+V ein. Danach wird die alte Zwischenablage wiederhergestellt.
  „Glätten“ schickt den Text an das geladene Chat-Modell (Denken aus). Die Antwort wird nur übernommen,
  wenn mind. 75 % ihrer Wörter im Diktat vorkommen. So wird verhindert, dass das Modell eine diktierte Frage
  beantwortet, statt sie zu glätten.
* **Filter** in *Meine Modelle* und *Modelle finden* werden beim Neuladen der Seite zurückgesetzt.
* **Restzeit beim Laden**: llama-server meldet über `/models/sse` den Fortschritt beim Einlesen der Gewichte;
  daraus und aus der gespeicherten Ladezeit (gleitender Mittelwert in `data/stats.json`, `load_times`) wird
  die Restzeit berechnet. OpenVINO meldet keinen Fortschritt – dort zählt die letzte gemessene Ladezeit.
* **Denk-Stufe**: LocalAI liest beim Laden die Chat-Vorlage (`/props`). Stufen der Vorlage →
  `reasoning_effort`; sonst an/aus über `chat_template_kwargs.enable_thinking` und ein Denk-Budget
  (`thinking_budget_tokens`). Der eigene OpenVINO-Server setzt das Budget selbst um: Er stoppt nach N
  Denk-Tokens, schliesst den Denkblock (`</think>`) und lässt das Modell die Antwort schreiben.
* **Auslastung** (`app/monitor.py`): Intel-GPU über die Stromspar-Zeit in sysfs
  (xe: `gtidle/idle_residency_ms`, i915: `rc6_residency_ms`), NPU über `npu_busy_time_us` (intel_vpu), sekündlich.
* **Download-Zustand**: `data/downloads.json` (Warteschlange, pausierte und unterbrochene Downloads);
  fertige 16-MB-Stücke stehen in `<datei>.part.json`, damit nach einer Unterbrechung höchstens die
  gerade laufenden Stücke neu geladen werden. Netzwerkfehler werden unbegrenzt wiederholt,
  endgültige Fehler (Zugriff verweigert, nicht gefunden, Festplatte voll) beenden den Download, die
  Teile bleiben für „Erneut versuchen“ erhalten.
* **Downloads**: eigener paralleler Downloader (`app/hf_worker.py`) in einem eigenen Prozess (sauber
  abbrechbar). Jede Datei wird in 16-MB-Stücke geteilt, die über **8 gleichzeitige Verbindungen**
  (Range-Requests) geladen werden – eine einzelne Verbindung zum HF-CDN schafft über WLAN oft nur
  2–4 MB/s. Abgebrochene Verbindungen (WLAN-Aussetzer) werden an der Abbruchstelle fortgesetzt; abgelaufene CDN-Links werden neu angefordert; die Dateigrösse wird am
  Ende geprüft. Anzahl Verbindungen änderbar über die Umgebungsvariable `LOCALAI_DL_CONNECTIONS`.
  Fortschritt/Geschwindigkeit/Restzeit meldet der Download-Prozess; Warteschlange, immer ein
  Download gleichzeitig. Mehrteilige GGUF-Dateien (`-00001-of-0000N`) gelten als EIN Eintrag.
  OpenVINO-Repos werden vollständig geladen. OpenVINO-Modelle mit Bildverständnis (VLM) werden mit
  `VLMPipeline` geladen; Audio-/Omni-Modelle sind als „nicht unterstützt“ markiert.
* **GGUF-Bilder/-Videos** (`app/sdcpp.py`, `app/sd_server.py`): GGUF-Dateien ohne Tokenizer werden anhand
  der Tensornamen erkannt (`model.diffusion_model` + VAE = SD-Einzeldatei, `double_blocks` = FLUX,
  `cap_embedder` = Z-Image, `txt_in`/`img_in` = Qwen-Image, `patch_embedding` = Wan …) und einer Modellfamilie zugeordnet. GGUF-Dateien ohne Tokenizer gehen nie an llama.cpp (das könnte sie
  nicht laden), sondern gelten als Bild-/Videomodell – unbekannte als „nicht unterstützt“. Jede Familie kennt
  ihre Standardwerte und Zusatzdateien (Textencoder/VAE von Hugging Face, `models/sd-components/`,
  Download mit Fortsetzen). `sd_server.py` installiert beim ersten Laden die passende
  stable-diffusion.cpp-Version (GitHub-Release, CPU oder Vulkan), lädt fehlende Zusatzdateien (Fortschritt
  über `/health`), startet `sd-server` auf einem freien Port (nur 127.0.0.1) und übersetzt dessen
  Auftrags-API (`/sdcpp/v1/img_gen`, `/vid_gen`, `/jobs/{id}`) in dieselben Server-Sent Events wie
  `image_server.py`. Videos: WebM (sonst MP4/WebP). Die Engine wird beim Engine-Update mit aktualisiert.
* **Bildverständnis mit OpenVINO** (`ov_server.py --vlm`): `VLMPipeline` mit `ChatHistory`; angehängte Bilder
  werden als `ov.Tensor` übergeben und im Text mit `<ov_genai_image_N>` markiert.
* **Dateien im Chat** (`app/extract.py`, `POST /api/files/extract`): Text aus PDF (pypdf), docx/pptx/xlsx/
  odt/ods/odp (direkt aus dem ZIP/XML), RTF und Textdateien; höchstens 60 MB bzw. 400 000 Zeichen. Der Text
  wird der Nachricht vorangestellt („Datei: name“ + Inhalt); im Chatverlauf steht nur der Dateiname.
* **SSD-Modus** (Technik): llama-server mit `--load-mode mmap` (Datei nur einblenden; das Betriebssystem
  lädt fehlende Seiten bei Bedarf und verdrängt selten genutzte – die Automatik schaltet mmap bei manchen
  GPU-Backends sonst ab), `--no-repack` (sonst kopiert llama.cpp Gewichte für die CPU in eigenen RAM und
  hebelt das Einblenden aus), `-fa on -ctk q8_0 -ctv q8_0`, `-b 256 -ub 256`, `--no-warmup`, optional
  `-t N` und bei MoE + GPU `--cpu-moe` (+ `-ngl 999`). Optionen, die die installierte llama.cpp-Version
  nicht kennt, werden anhand von `llama-server --help` weggelassen (aus dem Quellcode von llama.cpp,
  `common/arg.cpp` und `src/llama-mmap.cpp`, Dezember 2026, geprüft).
  Tempo-Schätzung: Anteil im RAM = (freier RAM − KV-Cache − 1,5 GB) / Modellgrösse; MoE-Anteil pro Token
  aus den GGUF-Metadaten (`expert_count`/`expert_used_count`) bzw. aus dem Namen (`30B-A3B`); dicht:
  nachzulesende Menge ≈ ganzes Modell pro Token (gemessen: beim Durchlesen verdrängt das System genau
  die Teile, die als Nächstes gebraucht werden), MoE: Anteil pro Token × (fehlender Anteil)³;
  0,8 GB/s effektives Lesen bei Seitenfehlern, 35 GB/s RAM-Bandbreite. Kalibriert an zwei Messungen
  (18,6-GB-MoE und 19,8-GB-dichtes Modell auf 15 GB RAM). Der eingeblendete Datei-Cache eines geladenen
  Modells zählt nicht als „privater“ Engine-Speicher (sonst würde freier RAM doppelt gezählt).
* **RAM-Ampel**: Bedarf ≈ Dateigrösse × 1,05 + KV-Cache (ca. 0,75 GB je 8k Kontext) + 0,8–1,2 GB Puffer;
  grün ≤ 80 % des freien RAMs, gelb ≤ 100 %, sonst rot. Der RAM eines gerade geladenen Modells zählt als frei,
  weil es beim Laden eines anderen beendet wird. Grobe Schätzung!
* **Prozesse**: siehe *Linux-Besonderheiten* unten. Zusätzlich `data/pids.json`: beim Start werden verwaiste Prozesse aufgeräumt.
  „Alles stoppen“ beendet ganze Prozessbäume (psutil).
* **Engines aktualisieren**: lädt die neueste llama.cpp-Version (ersetzt den Ordner atomar) und führt
  `uv lock --upgrade-package openvino-genai … ` + `uv sync` aus. Ein geladenes Modell wird vorher entladen.
* **Empfohlene Modelle** (per HF-API auf Existenz geprüft, Dezember 2026):
  `OpenVINO/Qwen3-8B-int4-cw-ov` (NPU), `OpenVINO/Phi-3.5-mini-instruct-int4-cw-ov` (NPU),
  `OpenVINO/Qwen3-4B-int4-ov` (GPU), `unsloth/Qwen3-4B-Instruct-2507-GGUF` (CPU/GPU),
  `unsloth/gemma-3-4b-it-GGUF` (mit Bildverständnis), `unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF` (MoE, CPU).
* **Linux-Besonderheiten**:
  * llama.cpp: offizielle Pakete `llama-<build>-bin-ubuntu-x64.tar.gz` und
    `…-bin-ubuntu-vulkan-x64.tar.gz` (bzw. `arm64`), Namen aus dem Release-Workflow von llama.cpp.
    Die Programme finden ihre Bibliotheken über `$ORIGIN`; LocalAI setzt zusätzlich `LD_LIBRARY_PATH`.
    Gebaut auf Ubuntu 22.04 → läuft auf Systemen mit glibc ≥ 2.35.
  * Prozesse: Unterprozesse bekommen `PR_SET_PDEATHSIG` – endet der Webserver (auch bei Absturz), enden
    Modelle und Downloads automatisch. Schliessen des Terminals (SIGHUP) beendet LocalAI sauber.
  * `stop.sh` beendet zusätzlich jeden Prozess, dessen Programmdatei im App-Ordner liegt.
  * Die Visual-C++-Laufzeit (`msvc-runtime`) wird unter Linux nicht installiert.
* **Getestet** unter Linux (x86_64, nur CPU – keine Intel-GPU/NPU vorhanden): Frischinstallation aus dem
  Archiv mit `start.sh` (uv, Python, Pakete), alle API-Endpunkte, Suche/Link einfügen, parallele
  Downloads inkl. Pause/Fortsetzen/Neustart und Prüfsummen, Laden/Chatten/Stoppen mit GGUF (llama.cpp)
  und OpenVINO (CPU), Antworten im Hintergrund bei Neuladen der Seite, „Alles stoppen“, `stop.sh`,
  Terminal schliessen, Engine-Installation aus einem `.tar.gz`-Paket. **Nicht** getestet werden konnten:
  Vulkan-GPU, OpenVINO-GPU und NPU (keine Hardware) sowie der echte Download der llama.cpp-Pakete von
  GitHub (in der Testumgebung gesperrt).
* **Zugriff aus dem Heimnetz** (`app/lan.py`): standardmässig aus. Eingeschaltet bindet uvicorn an
  `0.0.0.0` (wirkt erst nach Neustart; Neustart über Exit-Code 42 wie beim Update). Eine Middleware
  lässt Anfragen vom Laptop selbst (127.x, ::1, eigene IPs) immer durch; bei allen anderen wird die
  MAC-Adresse aus der ARP-Tabelle gelesen (Windows: `SendARP` aus `iphlpapi`, Linux: `/proc/net/arp`
  bzw. `ip neigh`) und mit der Freigabeliste in `data/config.json` (`lan_devices`) verglichen.
  Unbekannte Geräte bekommen eine Hinweisseite (HTTP 403) und erscheinen am Laptop unter
  „Anfragen“. Änderungen an `/api/lan` nur vom Laptop aus. Die Engines bleiben immer auf
  `127.0.0.1`. QR-Code als SVG mit `segno`. Funktioniert nur im gleichen Netzsegment (ARP);
  MAC-Adressen sind fälschbar – gedacht fürs Heimnetz, nicht für öffentliche WLANs.
* **Handy-Ansicht**: reines CSS (`@media (max-width: 700px)`): kompakte Kopfzeile, wischbare Tabs,
  einklappbare Chat-Liste, Eingabefelder mit 16px (kein Auto-Zoom auf dem iPhone), Datei-Tabellen als
  Karten. Auf Touch-Geräten macht Enter im Chat eine neue Zeile, gesendet wird mit dem Knopf.

### Modelle verwalten (Phase 7)

* `app/housekeeping.py` enthält die Logik. Das Entladen bei Leerlauf prüft alle 30 s `last_used` jeder Engine und
  überspringt Modelle mit laufender Antwort (`CHAT_JOBS`). Der Wert `auto_unload_minutes` liegt in `data/config.json`.
* Favoriten beim Start: `autoload_favorites`. Die zuletzt benutzten Einstellungen merkt sich `last_loads` (max. 200 Modelle).
* Tempo-Test: feste Aufgabe, Denken aus, 128 Tokens; Ergebnis wird mit `stats.record` wie eine normale Antwort eingerechnet.
* OpenVINO-Engine-Update: Das Update führt nur `uv lock --upgrade-package …` aus und startet LocalAI neu. Das eigentliche
  `uv sync` macht der Start, wenn kein Prozess mehr OpenVINO-Dateien sperrt (sonst „Zugriff verweigert“ unter Windows).

