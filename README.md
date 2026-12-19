# Kugel

Macht aus einem 360°-Video (Insta360 ONE RS) einen **Gaussian Splat**: einen Raum, durch den man sich frei bewegen kann.
Erster Prototyp für Windows, Phase 1 aus dem Projektplan „360° zu 4D“. Alles läuft lokal. Eine NVIDIA-Karte ist nicht nötig, die AMD-Karte reicht.

## Starten

Doppelklick auf **`Kugel starten.cmd`**. Oder im Terminal:

```powershell
D:\Dev\kugel\.venv\Scripts\python.exe D:\Dev\kugel\kugel_app.py
```

Ein eigenes Fenster öffnet sich (Edge im App-Modus). Schließt du das Fenster, beendet sich Kugel nach etwa einer Minute von selbst.

## So benutzt du es

1. **Video hinzufügen**: die Aufnahme vorher in Insta360 Studio als 360°-MP4 exportieren. Kugel nimmt kein `.insv`, nur das fertige 2:1-Video.
   Zum Ausprobieren gibt es den **Beispielraum**: ein künstlich gerendertes Zimmer mit bekannter Kamerafahrt.
2. **Qualität wählen**: Schnell, Ausgewogen oder Gründlich. Unter jeder Stufe steht, wie lange sie voraussichtlich dauert. Die Schätzung lernt aus jedem Lauf.
3. **Splat bauen**: Kugel arbeitet fünf Schritte ab. In der Leiste unten siehst du den Fortschritt, und mit einem Klick auf einen Schritt siehst du sein Ergebnis.
   - **Video**: prüft das Format.
   - **Bilder**: nimmt aus jedem Zeitabschnitt das schärfste Bild.
   - **Ansichten**: zerlegt jedes 360°-Bild in sechs normale Kamerabilder.
   - **Kamerapositionen**: COLMAP berechnet, wo die Kamera stand.
   - **Splat**: Brush trainiert auf der Grafikkarte. Die Zwischenstände erscheinen live.
4. **Ansehen**:
   - Maus ziehen dreht die Ansicht, mit der rechten Maustaste ziehen verschiebt sie, das Mausrad zoomt.
   - **Kamerafahrt** fliegt den Weg nach, den die 360-Kamera gelaufen ist.
   - Die fertige Datei liegt unter `aufnahmen\<Projekt>\splat\ergebnis.ply` und lässt sich in anderen Splat-Programmen öffnen.

Wechselst du später die Qualität, rechnet Kugel nur die Schritte neu, die sich dadurch ändern.

## Tipps für die Aufnahme

- Langsam gehen, Kamera auf Kopfhöhe am Stab und möglichst ruhig halten.
- Gleichmäßiges Licht, keine Bewegung im Bild (Personen, Tiere, Vorhänge im Wind).
- Einen Raum ein- bis zweimal umrunden, dabei auch nah an Ecken vorbeigehen.

## Messwerte auf diesem PC (RX 6700 XT, Ryzen 7 5700X3D)

Beispielraum, 15 Sekunden Video, Stufe „Schnell“:

| Schritt | Dauer | Ergebnis |
|---|---|---|
| Bilder | 2 s | 36 von 108 Bildern ausgewählt |
| Ansichten | 2 s | 216 Ansichten |
| Kamerapositionen | 4,7 min | 216 von 216 verortet, mittlerer Fehler 6 cm |
| Splat | 54 s | 102.631 Splats, 24 MB |

Die meiste Zeit kostet das Zuordnen der Bilder in COLMAP. Das läuft ohne NVIDIA nur auf dem Prozessor.

## Werkzeuge

Kugel sucht die Programme in `D:\Dev\_tools`. Abweichende Pfade setzt du mit den Umgebungsvariablen `KUGEL_FFMPEG`, `KUGEL_FFPROBE`, `KUGEL_COLMAP` und `KUGEL_BRUSH`.

| Werkzeug | Version | Ort | Lizenz |
|---|---|---|---|
| ffmpeg | BtbN master (GPL) | `_tools\ffmpeg\ffmpeg-master-latest-win64-gpl\bin` | GPL |
| COLMAP | 4.2.1, ohne CUDA | `_tools\colmap\bin\colmap.exe` | BSD |
| Brush | 0.3.0 | `_tools\brush\brush_app.exe` | Apache 2.0 |
| Spark (Anzeige) | 2.4.0 | `web\vendor\spark` | MIT |
| three.js | 0.187.0 | `web\vendor\three` | MIT |

Python 3.14 mit numpy wird nur für den Beispielraum gebraucht (`demo_scene.py`). Die App selbst nutzt nur die Standardbibliothek.

## Dateien

| Datei | Wofür |
|---|---|
| `Kugel starten.cmd` | Startet Kugel ohne Konsolenfenster |
| `kugel_app.py` | Startet den lokalen Server und das Fenster und beantwortet die Anfragen der Oberfläche |
| `pipeline.py` | Die fünf Schritte, Qualitätsstufen, Zeitschätzung und Zwischenspeicher |
| `tools.py` | Findet ffmpeg, COLMAP und Brush |
| `kugel_cli.py` | Dasselbe ohne Oberfläche: `python kugel_cli.py video.mp4 --stufe schnell` |
| `demo_scene.py` | Rendert den Beispielraum (`beispiel\beispielraum.mp4`) samt echter Kamerafahrt |
| `genauigkeit.py` | Vergleicht die berechneten Kamerapositionen mit der echten Fahrt des Beispielraums |
| `test_pipeline.py` | Schnelle Tests: `.venv\Scripts\python -m unittest test_pipeline -v` |
| `web\` | Oberfläche (`index.html`, `app.js`, `viewer.js`, `app.css`) im nojo-Design |
| `aufnahmen\` | Ein Ordner je Aufnahme mit allen Zwischenergebnissen und `protokoll.txt`. Entfernte Aufnahmen landen in `_papierkorb` |
| `docs\ARCHITEKTUR.md` | Wie die Teile zusammenspielen |

## Grenzen dieses Prototyps

- Bisher nur mit dem künstlichen Beispielraum getestet. Echte ONE-RS-Aufnahmen stehen noch aus.
- Statische Szenen, also Phase 1. Bewegte Personen verschmieren. Masken und 4D kommen später.
- Die Kamerapositionen brauchen auf dem Prozessor einige Minuten. Mit dem Mac mini oder einer NVIDIA-Karte ginge das schneller.

## Lizenz

MIT, siehe [LICENSE](LICENSE). Die mitgelieferten Bibliotheken in `web/vendor` (Spark, three.js) haben ihre eigenen MIT-Lizenzen im jeweiligen Ordner. ffmpeg, COLMAP und Brush sind nicht enthalten und stehen unter ihren eigenen Lizenzen (siehe Tabelle oben).
