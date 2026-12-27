# Kugel

Macht aus einem Video einen **Gaussian Splat**: einen Raum, durch den man sich frei bewegen kann. Das Video kann ein
360°-Video (Insta360 ONE RS) oder ein normales Handyvideo sein, oder es kommt live vom iPhone.
In den fertigen Raum lässt sich ein bewegter Mensch stellen, den man abspielen, anhalten und umfliegen kann.
Prototyp für Windows, Phase 1 aus dem Projektplan „360° zu 4D“ mit einem ersten Schritt in Phase 2. Alles läuft lokal. Eine NVIDIA-Karte ist nicht nötig, die AMD-Karte reicht.

## Starten

Doppelklick auf **Kugel** auf dem Desktop oder im Startmenü, oder auf **`Kugel starten.cmd`**.
Die Verknüpfung mit dem Kugel-Symbol (`kugel.ico`) legt dieser Befehl an:

```powershell
$sh = New-Object -ComObject WScript.Shell
foreach ($d in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {
  $l = $sh.CreateShortcut("$d\Kugel.lnk"); $l.TargetPath = "$PWD\.venv\Scripts\pythonw.exe"
  $l.Arguments = "`"$PWD\kugel_app.py`""; $l.WorkingDirectory = "$PWD"; $l.IconLocation = "$PWD\kugel.ico,0"; $l.Save()
}
```

Oder im Terminal:

```powershell
D:\Dev\kugel\.venv\Scripts\python.exe D:\Dev\kugel\kugel_app.py
```

Ein eigenes Fenster öffnet sich (Edge im App-Modus). Schließt du das Fenster, beendet sich Kugel nach etwa einer Minute von selbst.

## So benutzt du es

1. **Video hinzufügen**: Kugel erkennt selbst, ob es ein 360°-Video (2:1) oder ein normales Video ist.
   - 360°: die Rohdatei der Kamera (`VID_…_00_….insv`) direkt nehmen; die zweite Linse (`_10_`) findet Kugel selbst.
     Dafür die Insta360 auf Speicher stellen (Einstellungen → Allgemein → USB-Modus → U-Disk). Kugel kopiert die
     Aufnahme auf den PC. Wer die Kamera trägt, wird automatisch ausgeblendet. Ein fertiges 2:1-Video aus Insta360 Studio (MP4) geht auch.
   - Handy: beliebiges Video, quer oder hochkant. iPhone-HDR wird automatisch auf normale Farben umgerechnet.
   - Vom iPhone über die Notch geschickte Videos (Teilen › Notch oder LocalSend) erscheinen links unter
     „Vom iPhone über die Notch“ und lassen sich mit einem Klick übernehmen.
   - Zum Ausprobieren gibt es zwei **Beispiele**: ein künstlich gerendertes Zimmer, einmal als 360°-Video und einmal
     als Handyvideo, jeweils mit bekannter Kamerafahrt.
   **Oder live vom Handy aufnehmen** (siehe unten).
2. **Qualität wählen**: Schnell, Ausgewogen oder Gründlich. Unter jeder Stufe steht, wie lange sie voraussichtlich dauert. Die Schätzung lernt aus jedem Lauf.
3. **Splat bauen**: Kugel arbeitet fünf Schritte ab. In der Leiste unten siehst du den Fortschritt, und mit einem Klick auf einen Schritt siehst du sein Ergebnis.
   - **Video**: prüft das Format. Hier wählst du auch den **Abschnitt**: Bei Videos über einer Minute nimmt Kugel erst einmal
     30 Sekunden. Rahmen im Filmstreifen ziehen verschiebt ihn, die Ränder ziehen macht ihn kürzer oder länger.
   - **Bilder**: nimmt aus jedem Zeitabschnitt das schärfste Bild.
   - **Ansichten**: zerlegt jedes 360°-Bild in sechs normale Kamerabilder. Dunkle Stellen bist du selbst, sie zählen nicht mit.
   - **Kamerapositionen**: COLMAP berechnet, wo die Kamera stand. Ist die Aufnahme in Stücke zerfallen, stehen sie hier mit
     ihrer Zeit im Video. „Eigene Aufnahme“ macht aus einem Stück eine neue Aufnahme, bei der nur noch das Training fehlt.
   - **Splat**: Brush trainiert auf der Grafikkarte. Die Zwischenstände erscheinen live.
4. **Ansehen**:
   - Maus ziehen dreht die Ansicht, mit der rechten Maustaste ziehen verschiebt sie, das Mausrad zoomt.
   - **Fliegen**: W, A, S oder D drücken (oder den Knopf „Fliegen“), dann mit der Maus umsehen. E und Q gehen hoch und
     runter, Shift ist schneller, das Mausrad stellt das Tempo ein, Esc beendet. W, A, S und D halten deine Höhe, auch wenn
     du nach unten schaust; bei einem Weg folgen sie der Steigung. Am schärfsten ist es dort, wo die Kamera war.
   - **Kamerafahrt** fliegt den Weg der Kamera nach. Beim Handyvideo schaut sie dabei dorthin, wohin das Handy geschaut hat.
   - **Startansicht** stellt dich beim Handyvideo an den echten Aufnahmeort, an dem am meisten vom Raum im Bild war.
   - **Sauber ↔ Nebel**: links verschwinden die Schlieren um den Raum, in der Mitte ist alles wie trainiert, rechts werden
     sie als Stil betont. Am besten zu sehen, wenn du aus dem Raum herauszoomst.
   - Die fertige Datei liegt unter `aufnahmen\<Projekt>\splat\ergebnis.ply` und lässt sich in anderen Splat-Programmen öffnen.

Wechselst du später die Qualität, rechnet Kugel nur die Schritte neu, die sich dadurch ändern.

## Bewegte Person in den Splat stellen

![Die Beispielfigur steht, springt und läuft im Splat](docs/person.png)

1. Den leeren Ort filmen und den Splat bauen, wie oben.
2. Kamera am selben Ort auf ein Stativ stellen und **bis zu 20 Sekunden** filmen, wie sich jemand davor bewegt.
3. Im fertigen Splat auf **Person** klicken und das Video auswählen. Nach etwa einer Minute steht die Person an ihrem Platz.
   Zum Ausprobieren gibt es im Beispielraum das **Beispiel**, eine künstliche Figur mit Salto.

Danach läuft unten eine Leiste: abspielen und anhalten (auch mit der Leertaste und mitten im Flug), Zeitpunkt ziehen, Zeitlupe.
Umsehen und Fliegen gehen dabei wie immer. „Startansicht“ stellt dich dorthin, wo die Kamera stand.

Damit es klappt:
- **Kamera nicht bewegen**, auch nicht in der Hand halten. Am besten steht sie so, dass viel vom Raum zu sehen ist.
- **Füße im Bild.** Daran erkennt Kugel, wo die Person steht. Sprünge sind kein Problem.
- **Licht und Möbel lassen, wie sie beim ersten Film waren.** Kugel vergleicht mit dem leeren Ort.
- **Eine Person.** Sind mehrere im Bild, nimmt Kugel die größte.
- Kleidung, die sich vom Hintergrund abhebt, wird sauberer ausgeschnitten.
- Das Handy zeigt die Person schärfer, die 360°-Kamera findet ihren Standort sicherer. Beides geht.

Eine Kamera sieht nur eine Seite. Den Körper wölbt Kugel aus dem Umriss, und hinten zeigt es die gespiegelte Vorderseite.
Von vorne und schräg sieht das gut aus, genau von der Seite ist die Person zu schmal.

## Live vom Handy aufnehmen

„Vom Handy aufnehmen“ öffnet eine große Vorschau mit Aufnahmeknopf, Bildzähler und einer Schärfe-Anzeige.
Wird sie kurz, gehst du zu schnell. Es gibt zwei Wege:

| Weg | Wie | Gut für |
|---|---|---|
| **Über die Notch** | Die Notch macht das iPhone zur Windows-Kamera „Notch iPhone“ (Notch › Einstellungen › iPhone › Webcam). Kugel öffnet diese Kamera selbst. Objektiv, Zoom und Licht stellst du in der Notch ein. | Alltag, wenn die Notch ohnehin läuft. 1280 × 720 |
| **iPhone direkt** | Kugel zeigt einen QR-Code. Das iPhone öffnet damit eine Aufnahmeseite in Safari, der Aufnahmeknopf ist dann auch am iPhone. Braucht keine Notch. | Beste Bildqualität (1920 × 1080, kaum komprimiert) |

Beim direkten Weg:
- Beim ersten Öffnen warnt Safari vor der Verbindung, weil Kugel ein eigenes Zertifikat nutzt. Weiter geht es über Details › Diese Website besuchen.
- Windows fragt einmal nach der Firewall. Dort „Private Netzwerke“ erlauben.
- Die Adresse bleibt gleich, du kannst sie also als Lesezeichen auf den Home-Bildschirm legen.

Beim Stopp setzt Kugel die Bilder zu einem Video zusammen und öffnet es als neue Aufnahme.

**Netz und Halt-Anzeige:** Während du filmst, legt Kugel ein Netz über alles, woran es sich später festhalten kann:
Kanten, Muster, Gegenstände. Glatte Wände und Türen bleiben leer. Der Balken „Halt“ zeigt, wie gut das gerade klappt.
Kugel warnt, bevor die Aufnahme zerfällt:
- „Zu wenig im Bild …“: Etwas mit Muster mit ins Bild nehmen.
- „Zu schnell …“: Langsamer schwenken.

Beim direkten Weg rechnet das iPhone selbst, weil es jedes Kamerabild sieht. Das Netz erscheint auf dem iPhone und im
Kugel-Fenster. Das Auge-Symbol blendet das Netz aus.

![Netz über der Dartscheibe, die glatte Wand bleibt frei](docs/spur-netz.png)

Läuft die Notch, zeigt sie außerdem:
- den Fortschritt jeder Berechnung, mit einem Knopf zum Abbrechen,
- während einer Aufnahme einen Stopp-Knopf,
- am Ende „Splat fertig“ und die Datei in der Ablage.

## Tipps für die Aufnahme

- Langsam gehen, Kamera auf Kopfhöhe am Stab und möglichst ruhig halten.
- Kamera am langen Stab über dem Kopf statt vor der Brust: Vor der Brust verdeckt der eigene Körper fast die Hälfte der Rundumsicht.
- Gleichmäßiges Licht, keine Bewegung im Bild (Personen, Tiere, Vorhänge im Wind).
- Einen Raum ein- bis zweimal umrunden, dabei auch nah an Ecken vorbeigehen.

## Messwerte auf diesem PC (RX 6700 XT, Ryzen 7 5700X3D)

Beispielraum, 15 Sekunden Video, Stufe „Schnell“:

| Schritt | Dauer | Ergebnis |
|---|---|---|
| Bilder | 2 s | 36 von 108 Bildern ausgewählt |
| Ansichten | 2 s | 216 Ansichten |
| Kamerapositionen | 2,7 min | 216 von 216 verortet, mittlerer Fehler 2,8 cm |
| Splat | 53 s | 105.055 Splats, 25 MB |

Künstliche Figur im Beispielraum, 7 Sekunden Handyvideo in Full HD: 35 bis 50 Sekunden bis zur fertigen Person. Der Standort der Kamera
stimmt auf 2 bis 5 cm, der Platz der Figur am Boden meist auf 10 cm (höchstens 26 cm), ihre Größe auf 1 %.

Echter Waldweg aus der Rohdatei der Insta360, 24 Sekunden, Kamera vor der Brust, Stufe „Ausgewogen“:

| Schritt | Dauer | Ergebnis |
|---|---|---|
| Bilder | 13 s | 72 von 216 Bildern ausgewählt |
| Ansichten | 30 s | 432 Ansichten, 45 % der Linsenbilder ausgeblendet (die Person selbst) |
| Kamerapositionen | 3,2 min | 432 von 432 verortet, keine Sprünge im Weg |
| Splat | 8 min | 1.000.000 Splats, 236 MB (ohne Obergrenze 2,5 Millionen und 595 MB, sichtbar nicht besser) |

Das Zuordnen der Ansichten macht Kugel bei 360°-Aufnahmen selbst (`abgleich.py`), weil COLMAP dafür ohne NVIDIA-Karte sehr
lange braucht: Der Waldweg dauerte damit 17 statt 3 Minuten, bei gleichem Ergebnis.

## Werkzeuge

Kugel sucht die Programme in `D:\Dev\_tools`. Abweichende Pfade setzt du mit den Umgebungsvariablen `KUGEL_FFMPEG`, `KUGEL_FFPROBE`, `KUGEL_COLMAP` und `KUGEL_BRUSH`.

| Werkzeug | Version | Ort | Lizenz |
|---|---|---|---|
| ffmpeg | BtbN master (GPL) | `_tools\ffmpeg\ffmpeg-master-latest-win64-gpl\bin` | GPL |
| COLMAP | 4.2.1, ohne CUDA | `_tools\colmap\bin\colmap.exe` | BSD |
| Brush | 0.3.0 | `_tools\brush\brush_app.exe` | Apache 2.0 |
| Spark (Anzeige) | 2.4.0 | `web\vendor\spark` | MIT |
| three.js | 0.187.0 | `web\vendor\three` | MIT |

Python 3.14 mit numpy. Kugel braucht numpy für die Rohdateien der Insta360 (`insv.py`) und den Beispielraum (`demo_scene.py`), sonst nur die Standardbibliothek.

## Dateien

| Datei | Wofür |
|---|---|
| `Kugel starten.cmd` | Startet Kugel ohne Konsolenfenster |
| `kugel_app.py` | Startet den lokalen Server und das Fenster und beantwortet die Anfragen der Oberfläche |
| `pipeline.py` | Die fünf Schritte, Qualitätsstufen, Zeitschätzung und Zwischenspeicher |
| `insv.py` | Liest die Rohdateien der Insta360 samt Vermessung der Linsen |
| `maske.py` | Findet, wer die Kamera trägt, und blendet die Person aus |
| `abgleich.py` | Ordnet die Ansichten einander zu, etwa zehnmal so schnell wie COLMAP ohne NVIDIA-Karte |
| `standort.py` | Findet heraus, wo in einem fertigen Splat eine neue Kamera stand |
| `moment.py` | Schneidet die bewegte Person aus und bestimmt für jedes Bild ihren Platz im Raum |
| `tools.py` | Findet ffmpeg, COLMAP, Brush (und openssl für die direkte Handy-Verbindung) |
| `capture.py` | Live-Aufnahme: nimmt Bilder an (aus dem Fenster oder vom iPhone), Handy-Server im WLAN mit eigenem Zertifikat |
| `notch.py` | Anbindung an die Notch: Fortschritt als Live Activity, Ablage, Videos aus dem Empfangsordner |
| `kugel_cli.py` | Dasselbe ohne Oberfläche: `python kugel_cli.py video.mp4 --stufe schnell --abschnitt 14-38` |
| `demo_scene.py` | Rendert den Beispielraum samt echter Kamerafahrt: 360° (`beispielraum.mp4`) oder mit `--flach` als Handyvideo (`handyvideo.mp4`). Mit `--figur` steht die Kamera still und eine Figur turnt davor: `python demo_scene.py beispiel\turnen.mp4 --figur --flach --sekunden 7 --fps 25 --breite 1920` |
| `genauigkeit.py` | Vergleicht die berechneten Kamerapositionen mit der echten Fahrt des Beispielraums |
| `test_pipeline.py` | Schnelle Tests: `.venv\Scripts\python -m unittest test_pipeline -v` |
| `web\` | Oberfläche (`index.html`, `app.js`, `viewer.js`, `person.js`, `capture.js`, `app.css`) im nojo-Design, `handy.html` ist die Aufnahmeseite fürs iPhone |
| `web\spur.js` | Live-Analyse beim Filmen: Punkte finden und verfolgen, Netz zeichnen, warnen. `web\spur-pruefen.html?video=…` spielt ein Video zum Prüfen durch |
| `aufnahmen\` | Ein Ordner je Aufnahme mit allen Zwischenergebnissen und `protokoll.txt`. Entfernte Aufnahmen landen in `_papierkorb` |
| `docs\ARCHITEKTUR.md` | Wie die Teile zusammenspielen |

## Grenzen dieses Prototyps

- Getestet mit dem künstlichen Beispielraum, einer echten Handyaufnahme eines Zimmers und einer echten Rohdatei der Insta360
  (Waldweg). Die Handyseite in Safari auf einem echten iPhone steht noch aus.
- Handyvideos zerfallen an glatten Wänden und bei schnellen Schwenks in Stücke. Verbinden lassen sie sich nachträglich nicht,
  weil an der Bruchstelle nichts zum Wiedererkennen im Bild ist. Auch mehr Bilder und feinere Merkmale halfen dort nicht.
- Der Raum selbst muss stillhalten. Ausgeblendet wird nur, wer die Kamera trägt, und nur bei Rohdateien der Insta360. Andere
  Personen verschmieren; am besten einen Abschnitt ohne sie wählen.
- Die bewegte Person ist bisher nur mit der künstlichen Figur geprüft, noch nicht mit einem echten Menschen. Rundum echt
  wird sie erst mit mehreren Kameras gleichzeitig.
- Die Kamerapositionen brauchen auf dem Prozessor einige Minuten. Mit dem Mac mini oder einer NVIDIA-Karte ginge das schneller.

## Lizenz

MIT, siehe [LICENSE](LICENSE). Die mitgelieferten Bibliotheken in `web/vendor` (Spark, three.js) haben ihre eigenen MIT-Lizenzen im jeweiligen Ordner. ffmpeg, COLMAP und Brush sind nicht enthalten und stehen unter ihren eigenen Lizenzen (siehe Tabelle oben).
