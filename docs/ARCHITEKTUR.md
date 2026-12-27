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
| `maske.py` | Findet, wer die Kamera trägt, und blendet die Person aus | Der eigene Körper geht mit der Kamera mit und führt COLMAP sonst in die Irre |
| `abgleich.py` | Findet gleiche Stellen in den Ansichten einer 360°-Aufnahme | COLMAPs eigener Vergleich braucht dafür ohne NVIDIA-Karte die meiste Zeit des ganzen Laufs |
| `insv.py` | Rohdateien der Insta360: Anhang mit der Linsenvermessung lesen, beide Dateien finden, Karten für ffmpeg `remap` rechnen | Kein Insta360 Studio nötig, keine Naht im Bild |
| `standort.py` | Findet, wo in einem fertigen Splat eine neue Kamera stand | COLMAPs eigene Registrierung kennt Kugels Vergleich nicht und findet schwierige Handybilder nicht |
| `moment.py` | Bewegte Person: leeren Ort herausrechnen, Boden finden, ausschneiden, Platz je Bild | Läuft ohne NVIDIA-Karte und ohne KI-Modell in unter einer Minute |
| `web/person.js` | Spielt die Person im Splat ab, mit gewölbtem Körper und Schatten | |
| `web/app.js` | Liste, Schrittleiste, Qualitätswahl, Ansicht je Schritt | Zeichnet nur, was sich geändert hat |
| `web/viewer.js` | 3D-Ansicht: Punktwolke (three.js) und Splat (Spark), Startansicht, Kamerafahrt, Fliegen mit WASD und Maus, Regler „Sauber ↔ Nebel“ | Spark läuft mit WebGL2 auch auf AMD-Karten |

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
Damit gemessen: 216 von 216 Ansichten verortet, 1,4 cm mittlerer Fehler auf 12,3 m Weg.

Mit einer echten Aufnahme (Waldweg, Kamera vor der Brust) kam dazu:

- **Ausschnitt statt Verkleinerung:** Die Vermessung gilt für 3040 Bildpunkte je Linse, das Video hat 2880. Es ist ein Ausschnitt
  aus der Mitte (Feld 27 im Anhang), nicht das verkleinerte Bild. Geprüft an der Naht: Als Ausschnitt gelesen passen vorne und
  hinten auf unter ein halbes Grad zusammen, verkleinert gelesen gar nicht.
- **Linsenkurve:** Ältere Dateien (Vermessung Fassung 1) nennen nur einen Linsentyp. Die Kurven dazu stehen in `insv._CURVES`.
- **Lage der Linsen:** Fassung 1 nennt den Abstand der Linsen nicht. COLMAP findet ihn dann selbst.

### Wer die Kamera trägt (`maske.py`)

Der eigene Körper ist in jedem Bild an derselben Stelle. COLMAP hält ihn sonst für einen Teil der Welt, der stillsteht. Auf dem
Waldweg sprang der Kameraweg dadurch wild umher, obwohl alle 216 Ansichten als „verortet“ galten; mit Maske ist er glatt.

1. Was sich über alle Bilder kaum ändert, während der Rest vorbeizieht, gehört zum Körper (gemessen auf 120 Punkten Bildhöhe,
   damit wackelnder Stoff nicht wie Umgebung aussieht).
2. Von dort lernt Kugel die Farben der Kleidung und findet damit auch Arme, die nur manchmal im Bild sind.
3. Steht die Kamera still oder ist niemand im Bild, wird nichts ausgeblendet.

Grenze: Kleidung in den Farben der Umgebung wird nur dort erkannt, wo sie stillhält. Andere Personen werden nicht erkannt; dafür
gibt es die Wahl des Abschnitts.

Brush sucht die Maske zu `X/v0/f0001.jpg` unter `X/masks/f0001.png` und ignoriert falsch abgelegte Masken **ohne Hinweis**.
`training_folder` legt sie richtig hin. Prüfen lässt sich das, indem man die ausgeblendeten Stellen pink übermalt: Im Splat darf
kein Pink auftauchen.

### Wo oben ist

Insta360 Studio richtet den Horizont aus, die Rohdatei nicht. Vor der Brust hing die Kamera 40° nach vorne gekippt, und so schief
stand dann auch der Wald. `level` rückt das gerade: Man geht überwiegend waagerecht, also muss „oben“ quer zum Weg stehen. Danach
blieben 3° zum Waldboden. Auf Treppen und steilen Hängen stimmt es weniger; genauer ginge es mit dem Lagesensor, dessen Werte
ebenfalls im Anhang der Datei stehen.

### Verortet heißt nicht richtig verortet

`path_spikes` zählt Aufnahmeorte, die aus dem Weg herausspringen, und zeigt sie bei den Kamerapositionen an.

## Handyvideos und Live-Aufnahme

- **Normale Videos** laufen durch dieselben fünf Schritte. Schritt 3 bringt die Bilder nur auf die Arbeitsgröße, statt sie zu zerlegen.
  COLMAP rechnet ohne Rig, schätzt den Blickwinkel des Objektivs mit (Startwert wie eine Handy-Hauptkamera) und nimmt pro Stufe mehr Bilder,
  weil ein Handybild viel weniger sieht als ein 360°-Bild. Hochkant-Videos und iPhone-HDR werden beim Lesen berücksichtigt.
- **Mapper:** Beim Handy zuerst der schrittweise, er ist im Beispielraum viel genauer (1,5 cm mittlerer Fehler; der globale lag über einen Meter daneben). Verortet er weniger als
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
Beim Beispielraum lagen die berechneten Positionen im Mittel 2,8 cm neben der echten Fahrt, auf einem Weg von 12,5 m.

**Brennweite festhalten** (`fixed_optics`): Kugel schneidet die Ansichten selbst aus, ihre Brennweite ist also genau bekannt.
Anfangs durfte COLMAP sie nachstellen. Blicken alle Ansichten waagerecht („Schnell“ und „Ausgewogen“), fällt eine falsche
senkrechte Brennweite aber nicht auf: Im Beispielraum wurde aus 320 der Wert 217, und der Raum geriet 1,5-mal zu hoch.
Aufgefallen ist das erst, als eine zweite Kamera ihren Platz darin finden sollte. 360°-Aufnahmen von davor gelten als veraltet.

## Schneller zuordnen

Um den Weg der Kamera zu finden, sucht COLMAP gleiche Stellen in je zwei Bildern. Beim Waldweg waren das 14.364 Paare und
14,5 von 17 Minuten. Davon führten nur 2.165 Paare zu einem Ergebnis, denn die meisten Ansichten schauen in verschiedene
Richtungen. `abgleich.py` macht dasselbe in drei Schritten:

1. **Vortest:** Von jeder Ansicht zählen nur die 600 größten Merkmale. Finden zwei Ansichten so keine 4 gemeinsamen Stellen,
   fällt das Paar weg. Das dauert wenige Sekunden, lässt ein Viertel der Paare übrig und kostet 0,2 % der Treffer.
2. **Voller Vergleich** der übrigen Paare nach COLMAPs eigener Regel, als große Matrixrechnung in numpy.
3. **Geometrie prüfen** mit COLMAPs `geometric_verifier`, mit höchstens 2.000 statt 10.000 Versuchen je Paar. Das hilft
   bei sich wiederholenden Mustern, wo viele falsche Paare sonst bis zur Grenze durchgerechnet werden.

Das Ergebnis ist gleich gut: Der Weg im Wald weicht um 0,003 % seiner Länge vom alten ab, im Beispielraum ist der Fehler zur
wahren Fahrt vorher und nachher gleich. Scheitert der eigene Vergleich, nimmt Kugel den von COLMAP. Handyvideos nutzen
weiter COLMAPs Vergleich: Dort sind es wenige Paare und unter einer Minute.

## Bewegte Person (`standort.py`, `moment.py`, `web/person.js`)

```mermaid
flowchart LR
  A[Video vom Stativ] --> B[Leerer Ort<br>Median aus 21 Bildern]
  B --> C[Standort der Kamera<br>im fertigen Splat]
  A --> D[Wo ist es anders<br>als am leeren Ort?]
  B --> D
  C --> E[Boden unter den Füßen<br>gibt die Entfernung]
  D --> E
  D --> F[Ausschneiden, wölben]
  E --> G[person.json + person.bin]
  F --> G
```

- **Leerer Ort:** Steht die Kamera still, ist an jeder Stelle meist der Hintergrund zu sehen. Der mittlere Wert über die Zeit
  zeigt den Ort ohne Person. Bewegt sich fast das ganze Bild, stand die Kamera nicht still, und Kugel sagt das.
- **Standort:** Der leere Ort bekommt dieselben Merkmale wie die Bilder des Splats. Zu jeder gemeinsamen Stelle ist der Ort im
  Raum schon bekannt; aus dreien folgt eine Kameralage (P3P). Viele Treffer sind falsch, beim Handy vor Wiederholmustern bis zu
  87 %. Deshalb stammen die drei Treffer eines Versuchs immer aus demselben alten Bild: Zeigt es wirklich dieselbe Stelle,
  stimmen die meisten. Mit der gefundenen Lage sucht ein zweiter Durchgang gezielt weitere Treffer.
- **Brennweite:** Beim Handy wird sie mitgesucht. Stammt der Raum vom selben Handy, ist sie bekannt. Das zählt: Ohne sie lag die
  Kamera bis zu 96 cm daneben, mit ihr 3 cm.
- **Schatten:** Ein Schatten macht den Boden dunkler, ohne seine Farbe zu ändern. Rund um die Füße zählt so eine Verdunklung
  deshalb kaum als Person.
- **Entfernung:** Mit einer Kamera weiß man nur die Richtung. Kugel legt eine Ebene durch die Splats am Boden und schneidet sie
  mit dem Blick zu den Füßen. In der Luft trifft dieser Blick den Boden weit hinter der Person; die gerade Linie vom Absprung zur
  Landung ersetzt diese Bilder (`chords`).
- **Anzeige:** Je Bild eine Karte mit Durchsichtigkeit (WebP), darunter ein Streifen mit der Wölbung aus dem Umriss, wie bei einem
  aufgeblasenen Ballon. Der Shader zieht daraus Vorder- und Rückseite auseinander. Die Karte schreibt Tiefe, deshalb verdecken
  Splats davor die Person richtig. Ihr Schatten dunkelt die Splats am Boden ab, im Sprung weiter und schwächer.
- **Neuer Raum, neue Person:** COLMAPs Koordinaten ändern sich mit jeder Rechnung. Wird der Raum neu berechnet, setzt Kugel die
  Person danach von selbst neu ein.

Gemessen mit der künstlichen Figur (`demo_scene.py --figur`), deren Weg bekannt ist:

| Video | Standort der Kamera | Platz am Boden, Mitte / 90 % / höchstens |
|---|---|---|
| Handy | 3 bis 5 cm | 9 / 22 / 26 cm |
| 360°, fertiges Video | 1,8 cm | 10 / 20 / 23 cm |
| 360°, Rohdatei | 2,1 cm | 9 / 16 / 21 cm |

## Frei fliegen

Die Maus fängt der Browser ein (Pointer Lock), Esc gibt sie frei und beendet das Fliegen. Lehnt der Browser das ab, dreht
Ziehen mit gedrückter Taste. W, A, S und D bewegen waagerecht, unabhängig von der Neigung des Blicks, sonst taucht man beim
Blick nach unten in den Boden. Ist die Aufnahme ein Weg und kein Raum, folgt die Höhe der Steigung des Kamerawegs: Der
Waldweg steigt um mehr als die halbe Augenhöhe. COLMAP kennt keine Meter, deshalb richtet sich das Tempo nach der Größe des gut
gesehenen Bereichs.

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
| `streifen.jpg` | Filmstreifen zum Auswählen des Abschnitts |
| `quelle\` | Die beiden Rohdateien, wenn sie von der Kamera kopiert wurden |
| `masken\v0 …\` | Schwarz = ausgeblendet. Nur bei Rohdateien der Insta360 und nur, wenn jemand gefunden wurde |
| `training\` | Nur während des Trainings: Verknüpfungen auf Bilder und Masken in der Anordnung, die Brush braucht |
| `colmap\images\v0 … v8\` | Die Ansichten je Blickrichtung |
| `colmap\sparse\0\` | Kamerapositionen und Punkte (COLMAP-Format, das Brush direkt liest) |
| `stuecke\1`, `stuecke\2` … | Kamerapositionen der anderen Stücke, falls eine Handyaufnahme zerfallen ist |
| `vorschau_punkte.json` | Verkleinerte Punktwolke, Kameraweg mit Blickrichtungen und Objektiv für die Anzeige |
| `splat\ergebnis.ply` | Der fertige Gaussian Splat |
| `person\` | Die bewegte Person: `person.bin` (alle Bilder hintereinander), `person.json` (Platz, Richtung und Größe je Bild) |
| `protokoll.txt` | Alles, was die Programme ausgegeben haben |
