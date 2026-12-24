# Architektur von Kugel

Kugel ist ein kleiner Server auf dem eigenen PC (`127.0.0.1`), der eine Webseite in einem eigenen Fenster anzeigt.
Eingang ist ein Video: 360° (Rohdatei der Insta360 oder fertiges 2:1-Video) oder normal (Handy). Es kommt als Datei oder entsteht live aus Bildern vom iPhone.
Die eigentliche Rechenarbeit machen drei bewährte Programme: **ffmpeg** für das Video, **COLMAP** für die Kamerapositionen und **Brush** für das Training.
Kugel verbindet sie, merkt sich jedes Zwischenergebnis und zeigt es an.

```mermaid
flowchart LR
  V[360°-Video<br>2:1 MP4] --> P1[1 Video prüfen<br>ffprobe]
  P1 --> P2[2 Bilder<br>ffmpeg blurdetect:<br>schärfstes je Abschnitt]
  P2 --> P3[3 Ansichten<br>ffmpeg v360:<br>6–9 Kamerabilder je 360°-Bild]
  P3 --> P4[4 Kamerapositionen<br>COLMAP: Merkmale, Rig,<br>Zuordnung, Global Mapper]
  P4 --> P5[5 Splat<br>Brush auf der Grafikkarte]
  P5 --> R[ergebnis.ply]
  subgraph App
    UI[Fenster<br>web/app.js + viewer.js] <-->|alle 0,6 s Zustand| S[kugel_app.py]
    S --> PL[pipeline.py<br>ein Lauf zur Zeit]
  end
  PL -.steuert.-> P1 & P2 & P3 & P4 & P5
  P4 -.Punktwolke.-> UI
  P5 -.Zwischenstände.-> UI
```

## Die Teile

| Teil | Aufgabe | Warum so |
|---|---|---|
| `kugel_app.py` | Server, Fenster (Edge im App-Modus), Dateiauswahl, Projekte hinzufügen, entfernen und umbenennen | Keine Installation nötig, nur Python-Standardbibliothek und numpy |
| `pipeline.py`, `Project` | Ein Ordner je Aufnahme. `projekt.json` hält den Stand jedes Schritts | Bricht die App ab, bleibt alles Fertige erhalten |
| `pipeline.py`, `Runner` | Arbeitet die Schritte ab, liest den Fortschritt aus den Programmen und schätzt die Restzeit | Es läuft immer nur eine Berechnung, damit sich COLMAP und Brush nicht gegenseitig bremsen |
| Schlüssel je Schritt | Jeder Schritt merkt sich die Einstellungen, von denen er abhängt | Bei einer neuen Qualitätsstufe rechnet Kugel nur neu, was sich wirklich ändert |
| `_leistung.json` | Gemessene Geschwindigkeit je Schritt (gleitender Mittelwert) | Die Zeitschätzung passt sich dem PC an |
| `insv.py` | Rohdateien der Insta360: Anhang mit der Linsenvermessung lesen, beide Dateien finden, Karten für ffmpeg `remap` rechnen | Kein Insta360 Studio nötig, keine Naht im Bild |
| `web/app.js` | Liste, Schrittleiste, Qualitätswahl, Ansicht je Schritt | Zeichnet nur, was sich geändert hat |
| `web/viewer.js` | 3D-Ansicht: Punktwolke (three.js) und Splat (Spark), Startansicht, Kamerafahrt, Regler „Sauber ↔ Nebel“ | Spark läuft mit WebGL2 auch auf AMD-Karten |

## Rohdateien der Insta360 (.insv)

Die ONE R / ONE RS schreibt je Linse eine Datei (`_00_` vorne, `_10_` hinten) mit einem runden Fischaugenbild. Insta360 Studio
setzt beide zu einem 360°-Bild zusammen. Weil die Linsen ein paar Zentimeter auseinander sitzen, entstehen an der Naht doppelte
Kanten, und die stören Kamerapositionen und Splat. Kugel lässt diesen Schritt weg:

- **Vermessung:** Am Dateiende steht, wie jede Linse im Werk vermessen wurde (Mitte, Brennweite, Verzerrung, Drehung, Ort).
  `insv.py` liest daraus nur Kameraname und Vermessung; Seriennummer und Ortsdaten bleiben unbeachtet.
- **Ansichten:** Jede Ansicht kommt aus genau einer Linse, höchstens 50° neben deren Mitte. So liegt keine auf der Naht.
  Gründlich nimmt je Linse eine Ansicht nach oben und unten dazu.
- **Rig:** COLMAP bekommt für die Ansichten der hinteren Linse deren wahren Ort mit.
- **Von der Kamera:** Liegt das Video auf einem Laufwerk mit `DCIM`-Ordner, kopiert Schritt 1 es zuerst nach `quelle\` im
  Projektordner. Der Webcam-Modus der Kamera hilft nicht: Er liefert nur zwei schmale Streifen ohne Decke und Boden.

`demo_scene.py --insv` erzeugt eine künstliche Aufnahme dieser Art samt Anhang und wahrer Kamerafahrt.
Damit gemessen: 216 von 216 Ansichten verortet, 6,6 cm mittlerer Fehler auf 12,3 m Weg, so genau wie beim fertigen 360°-Video.
**Noch nicht mit einer echten Datei der ONE RS geprüft.** Unsicher ist vor allem, ob die Drehung der Linsen in der Vermessung
so gemeint ist, wie `insv.py` sie liest. Erkennungszeichen wäre ein schiefes Übersichtsbild oder ein Bruch zwischen vorne und hinten.

## Handyvideos und Live-Aufnahme

- **Normale Videos** laufen durch dieselben fünf Schritte. Schritt 3 bringt die Bilder nur auf die Arbeitsgröße, statt sie zu zerlegen.
  COLMAP rechnet ohne Rig, schätzt den Blickwinkel des Objektivs mit (Startwert wie eine Handy-Hauptkamera) und nimmt pro Stufe mehr Bilder,
  weil ein Handybild viel weniger sieht als ein 360°-Bild. Hochkant-Videos und iPhone-HDR werden beim Lesen berücksichtigt.
- **Mapper:** Beim Handy zuerst der schrittweise, er ist im Beispielraum viel genauer (5,6 statt 156 cm). Verortet er weniger als
  die Hälfte der Bilder, folgt der globale, und das Ergebnis mit mehr Bildern gewinnt. In der echten Zimmeraufnahme waren das
  54 statt 23 Bilder im größten Stück.
- **Zerfallene Aufnahmen:** Schritt 4 merkt sich alle Stücke ab drei Bildern mit ihrer Zeit im Video. Die Kamerapositionen der
  nicht genutzten Stücke ab acht Bildern hebt er in `stuecke\` auf. `/api/stueck/<id>` macht daraus eine eigene Aufnahme mit fertigen
  Schritten 1 bis 4. Neu rechnen wäre schlechter: Dabei zerfiel ein Stück mit 49 Bildern wieder in 36 und 27.
- **Live-Aufnahme** (`capture.py`): Bilder kommen einzeln als JPEG an. Vorschau sind sie immer, gespeichert werden sie nur während der Aufnahme.
  Beim Stopp setzt ffmpeg sie zu `aufnahme.mp4` zusammen, daraus wird eine normale Aufnahme.

```mermaid
flowchart LR
  I1[iPhone<br>Notch-App oder Safari] -->|JPEG| N[Notch<br>Kamera „Notch iPhone“]
  N -->|getUserMedia| W[Kugel-Fenster]
  W -->|POST /api/aufnahme/bild| C[capture.py]
  I2[iPhone Safari<br>Seite per QR-Code] -->|HTTPS im WLAN<br>POST /handy/schlüssel/bild| C
  C -->|Stopp: ffmpeg| V[aufnahme.mp4] --> P[Pipeline]
  P -.Fortschritt, fertig.-> NA[Notch: Live Activity + Ablage]
```

| Weg | Sicherheit |
|---|---|
| Über die Notch | Kugel sieht nur die Windows-Kamera. Kopplung und Schlüssel bleiben in der Notch |
| Direkt | Zweiter Server im WLAN (Port 47832, HTTPS mit eigenem Zertifikat aus openssl). Er kennt nur die Handyseite und Bild-Uploads unter einem zufälligen Schlüssel. Die übrige App bleibt auf 127.0.0.1 |
| Notch-Anzeige | Nur `127.0.0.1:47800`. Läuft die Notch nicht, passiert nichts |

### Live-Analyse beim Filmen (`web/spur.js`)

Ein verkleinertes Graubild (192 px lange Seite) wird pro Kamerabild untersucht:
1. **Ecken:** Shi-Tomasi im 6-px-Raster. Der Anteil der Zellen mit brauchbarer Ecke ist die *Struktur*.
2. **Verfolgung:** Jeder Punkt wird im nächsten Bild gesucht, erst grob auf halber Auflösung mit der letzten Bewegung als Vorhersage, dann fein. Er gilt als wiedergefunden ab einer Korrelation von 0,7. Der Anteil der wiedergefundenen Punkte ist die *Verfolgung*.
3. **Netz:** Delaunay-Dreiecke über den Punkten. Lange Kanten fallen weg, sie würden glatte Flächen überspannen. Punkte, die mehrere Bilder überlebt haben, leuchten heller.

Daraus ergibt sich der Zustand:

| Zustand | Bedingung (geglättet) |
|---|---|
| zu wenig | Struktur < 0,08 |
| zu schnell | Verfolgung < 0,45 |
| gut | sonst |

Eingestellt an einer echten Handyaufnahme, bei der COLMAP in drei Stücke zerfiel: Beide Bruchstellen werden gemeldet, ruhige Stellen nicht.
Beim direkten Weg rechnet das iPhone und schickt die Punkte im Header `X-Spur` mit jedem Bild. Das Kugel-Fenster bekommt nur etwa 3 Vorschaubilder pro Sekunde, zu wenige zum Verfolgen; es zeichnet deshalb nur, was das iPhone geschickt hat.

## Regler „Sauber ↔ Nebel“ (`web/viewer.js`)

Spark rechnet für jeden Splat auf der Grafikkarte aus, ob er Nebel ist. Das wirkt sofort, die Datei bleibt unverändert.

- **Nicht gesehen:** Kein Aufnahmeort (Stichprobe von 24) hatte den Splat im Bild. Gilt nur beim Handy, 360° sieht alles.
- **Zu weit weg:** Er liegt deutlich weiter vom Kameraweg entfernt als fast alle echten Punkte (98 %).
- **Größe zählt nicht:** Glatte Wände bestehen auch aus großen Splats. Eine Trennung nach Größe löschte die Zimmerwand.

Links blendet der Regler diese Splats aus, rechts macht er sie länger, weicher und blasser.

## Warum die 360°-Bilder zerlegt werden

COLMAP rechnet mit normalen Kamerabildern. Deshalb zerlegt Kugel jedes 360°-Bild in einen Ring aus Ansichten mit 90° Blickwinkel.
Diese Ansichten gehören fest zusammen: Sie sind im selben Augenblick am selben Ort entstanden. Kugel sagt das COLMAP als sogenanntes **Rig**.
Dadurch findet COLMAP nur eine Position je 360°-Bild statt sechs voneinander unabhängige, was die Berechnung stabiler und genauer macht.
Beim Beispielraum lagen die berechneten Positionen im Mittel 6 cm neben der echten Fahrt, auf einem Weg von 12,5 m.

## Fortschritt und Laden

- Jeder Schritt meldet seinen Fortschritt: in der Schrittleiste als Lichtstrich, an der Aufnahme in der Liste und als Karte im Bereich des Schritts.
- Brush meldet selbst keinen Fortschritt. Kugel lässt es deshalb regelmäßig Zwischenstände speichern und rechnet dazwischen hoch.
  Jeder Zwischenstand erscheint sofort in der 3D-Ansicht.
- Große Dateien wie den Splat lädt die Ansicht mit eigener Fortschrittsanzeige. Die Anzeige erscheint dort, wo der Splat erscheinen wird, und nicht als Fenster über allem.

## Ordner einer Aufnahme

| Pfad | Inhalt |
|---|---|
| `projekt.json` | Name, Video, Qualitätsstufe, Stand und Ergebnis jedes Schritts |
| `titelbild.jpg` | Mittleres Bild des Videos |
| `bilder\`, `vorschau\` | Ausgewählte 360°-Bilder in voller Größe und als kleine Vorschau, dazu `auswahl.json` mit der Schärfe |
| `colmap\images\v0 … v8\` | Die Ansichten je Blickrichtung |
| `colmap\sparse\0\` | Kamerapositionen und Punkte (COLMAP-Format, das Brush direkt liest) |
| `stuecke\1`, `stuecke\2` … | Kamerapositionen der anderen Stücke, falls eine Handyaufnahme zerfallen ist |
| `vorschau_punkte.json` | Verkleinerte Punktwolke, Kameraweg mit Blickrichtungen und Objektiv für die Anzeige |
| `splat\ergebnis.ply` | Der fertige Gaussian Splat |
| `protokoll.txt` | Alles, was die Programme ausgegeben haben |
