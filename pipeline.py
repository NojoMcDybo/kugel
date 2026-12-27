"""Die Kette vom Video zum Gaussian Splat, in fünf Schritten. Drei Arten Video: fertiges 360-Video (2:1),
Rohdatei der Insta360 (.insv, je Linse ein Fischaugenbild) und normales Video (Handy, Kamera; „flach“).

    1 pruefen     Video lesen (Auflösung, Bildrate, Dauer, Drehung, HDR), Art erkennen (360, insv oder flach);
                  liegt es auf der Karte einer Kamera, erst auf den PC kopieren
    2 bilder      scharfe Einzelbilder wählen (ffmpeg blurdetect, das schärfste je Zeitfenster)
    3 ansichten   360: jedes Bild in normale Kamerabilder zerlegen (ffmpeg v360, 90° Blickwinkel);
                  insv: dasselbe direkt aus den beiden Linsenbildern, mit der Vermessung aus der Datei (insv.py);
                  dabei wird ausgeblendet, wer die Kamera trägt (maske.py);
                  flach: nur auf die Arbeitsgröße bringen
    4 kamera      Kamerapositionen mit COLMAP: Merkmale, bei 360 ein Rig (Ansichten eines Bildes sind fest
                  verbunden), Zuordnung entlang der Zeit, globale Rekonstruktion
    5 training    Gaussian Splat mit Brush trainieren (läuft auch auf AMD), Zwischenstände als PLY

Jeder Schritt merkt sich seine Einstellungen. Ist ein Schritt mit denselben Einstellungen schon fertig,
wird er übersprungen; ändert sich etwas, laufen er und alle folgenden neu. Fortschritt, Restzeit und
Ergebnis jedes Schritts stehen im Zustand des Projekts, den die Oberfläche alle halbe Sekunde liest.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import insv
import maske
import tools

STEPS = ["pruefen", "bilder", "ansichten", "kamera", "training"]
STEP_LABELS = {"pruefen": "Video", "bilder": "Bilder", "ansichten": "Ansichten", "kamera": "Kamerapositionen",
               "training": "Splat"}

# Qualitätsstufen. views: (Gierwinkel, Neigung) je Ansicht; 0° = Blickrichtung der Kamera.
_RING6 = [(y, 0) for y in range(0, 360, 60)]
_RING8 = [(y, 0) for y in range(0, 360, 45)]
PRESETS = {
    "schnell": {"label": "Schnell", "bilder": 36, "views": _RING6, "size": 640, "features": 4096,
                "steps": 4000, "overlap": 6, "splats": 500_000},
    "ausgewogen": {"label": "Ausgewogen", "bilder": 72, "views": _RING6, "size": 960, "features": 4096,
                   "steps": 12000, "overlap": 6, "splats": 1_000_000},
    "gruendlich": {"label": "Gründlich", "bilder": 140, "views": _RING8 + [(0, 90)], "size": 1280,
                   "features": 4096, "steps": 30000, "overlap": 6, "splats": 2_500_000},
}
# splats: Obergrenze. Ein Wald wuchs sonst in „Ausgewogen“ auf über 2 Millionen Splats und fast 500 MB.
# 360°: Merkmale und Überlappung bleiben in jeder Stufe gleich. Jedes Bild wird mit allen Ansichten der nächsten Bilder
# verglichen, die Zeit wächst also mit dem Quadrat der Merkmale. 4096 lagen im Wald schon bei 0,5 Pixel Fehler.
# Normales Video: ein Bild sieht viel weniger als ein 360-Bild, also mehr Bilder; size = lange Bildseite
_FLACH = {"schnell": {"bilder": 60, "size": 960, "overlap": 10},
          "ausgewogen": {"bilder": 120, "size": 1280, "features": 6144, "overlap": 12},
          "gruendlich": {"bilder": 220, "size": 1600, "features": 8192, "overlap": 15}}
for _k, _v in _FLACH.items():
    PRESETS[_k]["flach"] = _v
# Rohdatei der Insta360: Jede Linse sieht etwa 95° weit zur Seite. Ansichten bis 50° neben der Mitte passen noch
# ganz hinein; so liegt keine Ansicht auf der Naht zwischen den Linsen.
_INSV6 = [(y, 0) for y in (0, 50, 130, 180, 230, 310)]
_INSV = {"schnell": _INSV6, "ausgewogen": _INSV6, "gruendlich": _INSV6 + [(0, 50), (0, -50), (180, 50), (180, -50)]}
DEFAULT_PRESET = "ausgewogen"
# So oft probiert COLMAP je Bildpaar, eine gemeinsame Geometrie zu finden (sonst 10.000 Mal). Gute Paare brauchen nur
# wenige Versuche. Falsche, etwa bei sich wiederholenden Mustern, laufen immer bis zur Grenze und kosten dann Minuten.
TRIALS = 2000
MIN_PIECE = 8  # kleinere Bruchstücke einer Aufnahme lohnen keinen eigenen Splat


def kind_of(project: "Project") -> str:
    """'360', 'insv' oder 'flach' (aus Schritt 1); vor der Prüfung gilt 360."""
    return (project.step("pruefen").get("result") or {}).get("kind", "360")


def effective(preset: dict, kind: str) -> dict:
    """Die Einstellungen einer Stufe für diese Art Video."""
    if kind == "insv":
        key = next(k for k, v in PRESETS.items() if v["label"] == preset["label"])
        return {**preset, "views": _INSV[key], "aspect": 1.0}
    if kind != "flach":
        return {**preset, "aspect": 1.0}
    # Handy: schrittweiser Mapper. Der globale verliert sich bei kleinem Abstand zwischen den Bildern
    # (Beispielraum: 156 cm statt 5,6 cm mittlerer Fehler)
    return {**preset, **preset["flach"], "views": [(0, 0)], "aspect": 9 / 16, "mapper": "inkrementell"}

# Startwerte für die Zeitschätzung (Sekunden je Einheit), werden nach jedem Lauf durch Messwerte ersetzt
RATE_DEFAULTS = {"bilder": 0.07, "ansichten": 0.005, "kamera": 1.0, "training": 0.012}
RATE_VERSION = 3  # hochzählen, wenn sich eine Einheit in units() ändert: Dann gelten gemerkte Messwerte nicht mehr

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Cancelled(Exception):
    pass


class StepError(Exception):
    """Fehler mit einer verständlichen Meldung für die Oberfläche."""


def _hash(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]


def _any_of(terms: list[str]) -> str:
    """Verknüpft Bedingungen für ffmpeg als ausgeglichenen Baum. Eine lange Kette a+b+c+…
    überschreitet ab etwa 100 Gliedern die Verschachtelungsgrenze von ffmpeg."""
    if len(terms) <= 8:
        return "+".join(terms)
    mid = len(terms) // 2
    return f"({_any_of(terms[:mid])})+({_any_of(terms[mid:])})"


def units(step: str, preset: dict, info: dict | None, done: dict | None = None) -> float:
    """Arbeitsmenge eines Schritts für die Zeitschätzung (Einheit je Schritt verschieden)."""
    n = preset["bilder"]
    if info and info.get("duration"):
        n = min(n, max(8, int(info["duration"] * per_second(info))))
    if done and ((done.get("bilder") or {}).get("result") or {}).get("count"):
        n = done["bilder"]["result"]["count"]
    mpx = preset["size"] ** 2 * preset.get("aspect", 1.0) / 1e6
    if step == "pruefen":
        return 0
    if step == "bilder":
        return (info or {}).get("duration", 30) * 3 * (info or {}).get("width", 3840) / 3840
    if step == "ansichten":
        return n * len(preset["views"]) * mpx * 4
    if step == "kamera":
        # Ungefähr Sekunden. 360°: Der Vortest in abgleich.py lässt je Ansicht nur die paar Nachbarn übrig, die dasselbe
        # zeigen, also wächst alles mit der Zahl der Ansichten.
        if preset.get("mapper") != "inkrementell":
            return 0.5 * n * len(preset["views"])
        # Handy: COLMAP vergleicht jedes Bild mit den nächsten, und je Paar jedes Merkmal mit jedem
        return 0.022 * n * preset["overlap"] * (preset["features"] / 4096) ** 2
    return preset["steps"] * max(0.25, mpx / 0.41)  # Trainingsschritte, normiert auf 640 × 640


def section(project: "Project") -> tuple[float, float]:
    """Genutzter Abschnitt des Videos: Beginn und Länge in Sekunden (ohne Auswahl das ganze Video)."""
    dur = (project.step("pruefen").get("result") or {}).get("duration") or 0
    a, b = project.data.get("abschnitt") or (0, dur)
    a = min(max(0.0, a), max(0.0, dur - 2))
    return a, max(2.0, min(b, dur) - a)


def set_section(project: "Project", a: float, b: float):
    """Abschnitt wählen; das ganze Video zählt als keine Auswahl."""
    dur = (project.step("pruefen").get("result") or {}).get("duration") or 0
    if not (math.isfinite(a) and math.isfinite(b)):
        raise ValueError("Der Abschnitt ist ungültig.")
    a, b = max(0.0, float(a)), min(float(b), dur)
    if b - a < 2:
        raise ValueError("Der Abschnitt muss mindestens 2 Sekunden lang sein.")
    project.data["abschnitt"] = None if a < 0.05 and b > dur - 0.05 else [round(a, 2), round(b, 2)]


def used_info(project: "Project") -> dict | None:
    """Eckdaten des Videos mit der Länge des genutzten Abschnitts (für Bilderzahl und Zeitschätzung)."""
    info = project.step("pruefen").get("result")
    return {**info, "duration": section(project)[1]} if info else None


LONG, SECTION = 60, 30  # ab dieser Länge (s) schlägt Kugel einen Abschnitt vor; so lang ist er
STRIP, STRIP_W, STRIP_H = 12, 72, 108  # Filmstreifen: Anzahl und Größe der Bilder (hochkant, der Streifen ist schmal)


def title_time(dur: float) -> float:
    """Zeitpunkt fürs Titelbild: am Anfang greift man oft noch an die Kamera."""
    return 1 + SECTION / 2 if dur > LONG else min(1.0, dur / 2)


def training_folder(project: "Project") -> Path:
    """Ordner, aus dem Brush trainiert. Ohne Masken einfach colmap/. Mit Masken braucht Brush eine eigene Anordnung:
    Es sucht die Maske zu X/v0/f0001.jpg unter X/masks/f0001.png, und das Bild über das Ende seines Pfads.
    Darum bekommt jede Ansicht ein eigenes X. Liegt eine Maske falsch, ignoriert Brush sie ohne Hinweis."""
    colmap, masks, out = project.dir / "colmap", project.dir / "masken", project.dir / "training"
    shutil.rmtree(out, ignore_errors=True)
    if not masks.exists():
        return colmap

    def link(a: Path, b: Path):
        b.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(a, b)
        except OSError:  # z. B. exFAT kennt keine Verknüpfungen
            shutil.copyfile(a, b)
    for f in (colmap / "sparse").rglob("*.*"):
        link(f, out / f.relative_to(colmap))
    for f in (colmap / "images").glob("*/*.jpg"):
        view = f.parent.name
        link(f, out / f"ansicht_{view}" / view / f.name)
        link(masks / view / f"{f.name}.png", out / f"ansicht_{view}" / "masks" / f"{f.stem}.png")
    return out


def film_strip(project: "Project", inputs: list[Path], dur: float, graph: str):
    """streifen.jpg: kleine Bilder über die ganze Länge, zum Auswählen des Abschnitts. Fehlt es, geht es auch ohne."""
    def one(i: int) -> bytes:
        more = [a for f in inputs[1:] for a in ("-i", str(f))]
        r = subprocess.run([tools.tool("ffmpeg"), "-loglevel", "error", "-noautorotate" if more else "-autorotate", "-ss",
                            f"{(i + 0.5) * dur / STRIP:.2f}", "-i", str(inputs[0]), *more, "-filter_complex", f"[0:v]{graph}[o]",
                            "-map", "[o]", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True, creationflags=NO_WINDOW)
        return r.stdout if len(r.stdout) == STRIP_W * STRIP_H * 3 else bytes(STRIP_W * STRIP_H * 3)
    with ThreadPoolExecutor(4) as pool:
        img = np.concatenate([np.frombuffer(b, np.uint8).reshape(STRIP_H, STRIP_W, 3) for b in pool.map(one, range(STRIP))], axis=1)
    subprocess.run([tools.tool("ffmpeg"), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{STRIP_W * STRIP}x{STRIP_H}",
                    "-i", "-", "-frames:v", "1", "-q:v", "4", str(project.dir / "streifen.jpg")], input=img.tobytes(),
                   capture_output=True, creationflags=NO_WINDOW)


def per_second(info: dict) -> int:
    """Höchstens so viele Bilder je Sekunde Video (ein Handy bewegt sich langsamer durch den Raum)."""
    return 4 if info.get("kind") == "flach" else 3


class Project:
    """Ein Projekt = ein Video plus alle Zwischenergebnisse in einem Ordner."""

    def __init__(self, folder: Path):
        self.dir = folder.resolve()
        self.lock = threading.Lock()
        data = json.loads((folder / "projekt.json").read_text(encoding="utf-8"))
        self.data = data
        for s in STEPS:
            st = data.setdefault("steps", {}).setdefault(s, {"status": "idle"})
            if st.get("status") == "running":  # App wurde während eines Laufs beendet
                st.update(status="error", detail="Unterbrochen, weil die App beendet wurde.")
        if (data.get("person") or {}).get("status") == "running":
            data["person"].update(status="error", detail="Unterbrochen, weil die App beendet wurde.")

    @property
    def id(self) -> str:
        return self.dir.name

    @staticmethod
    def create(root: Path, video: Path, name: str | None = None) -> "Project":
        stamp = time.strftime("%Y%m%d-%H%M%S")
        plain = (name or video.stem).lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
        slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:40] or "aufnahme"
        folder = root / f"{stamp}-{slug}"
        folder.mkdir(parents=True)
        data = {"name": name or video.stem, "video": str(video), "created": time.time(), "preset": DEFAULT_PRESET,
                "steps": {s: {"status": "idle"} for s in STEPS}}
        (folder / "projekt.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        return Project(folder)

    def save(self):
        with self.lock:
            text = json.dumps(self.data, indent=1, ensure_ascii=False)
        tmp = self.dir / "projekt.json.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.dir / "projekt.json")

    def step(self, s: str) -> dict:
        return self.data["steps"][s]

    def update(self, s: str, **kw):
        with self.lock:
            self.data["steps"][s].update(kw)

    def public(self) -> dict:
        with self.lock:
            d = json.loads(json.dumps(self.data))
        d["id"] = self.id
        return d


class Runner:
    """Führt die Schritte eines Projekts nacheinander aus; immer nur ein Lauf gleichzeitig (Rechenleistung)."""

    def __init__(self, rates_file: Path):
        self.rates_file = rates_file
        self.rates = dict(RATE_DEFAULTS)
        if rates_file.exists():
            try:
                known = json.loads(rates_file.read_text(encoding="utf-8"))
                if known.pop("fassung", 1) != RATE_VERSION:
                    known.pop("kamera", None)
                self.rates.update(known)
            except ValueError:
                pass
        self.current: Project | None = None
        self.proc: subprocess.Popen | None = None
        self.cancel_flag = threading.Event()
        self.thread: threading.Thread | None = None

    # --- Steuerung -------------------------------------------------------------------------------------
    def busy(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, project: Project, preset_key: str, until: str = "training") -> bool:
        if self.busy():
            return False
        project.data["preset"] = preset_key
        self.cancel_flag.clear()
        self.current = project
        self.thread = threading.Thread(target=self._run, args=(project, preset_key, until), daemon=True)
        self.thread.start()
        return True

    def start_person(self, project: Project, video: Path) -> bool:
        """Einen bewegten Menschen aus einem zweiten Video in den fertigen Splat stellen (moment.py)."""
        if self.busy():
            return False
        self.cancel_flag.clear()
        self.current = project
        project.data["person"] = {"status": "running", "progress": 0.0, "detail": "startet …", "video": str(video), "started": time.time()}
        self.thread = threading.Thread(target=self._run_person, args=(project,), daemon=True)
        self.thread.start()
        return True

    def _run_person(self, project: Project):
        import moment  # erst hier: moment.py braucht selbst dieses Modul
        state, folder = project.data["person"], project.dir / "person"

        def put(**kw):
            with project.lock:
                state.update(kw)

        def progress(share: float, text: str):
            self._check()  # so greift „Abbrechen“ auch mitten im Rechnen
            gone = time.time() - state["started"]
            put(progress=round(share, 4), detail=text, eta=round(gone * (1 - share) / share) if share > 0.05 and gone > 3 else state.get("eta"))
        try:
            put(status="running", detail="Video prüfen", started=time.time(), progress=0.0, eta=None, result=None)
            project.save()
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir()
            (folder / "projekt.json").write_text(json.dumps({"name": "Person", "video": state["video"], "created": time.time()}), encoding="utf-8")
            clip = Project(folder)
            info = self._pruefen(clip, PRESETS[DEFAULT_PRESET], "pruefen")
            clip.update("pruefen", status="done", result=info)
            clip.save()
            log = project.dir / "protokoll.txt"
            result = moment.build(project, clip, folder, lambda cmd: self._exec(cmd, log=log), progress, self._check)
            put(status="done", progress=1.0, detail="", eta=0, result=result, finished=time.time(), seconds=round(time.time() - state["started"], 1))
        except Cancelled:
            put(status="cancelled", detail="Abgebrochen.", progress=0)
        except (StepError, FileNotFoundError) as e:
            put(status="error", detail=str(e))
        except Exception as e:
            put(status="error", detail=f"Unerwarteter Fehler: {e}")
        project.save()
        self.current = None
        self.proc = None

    def cancel(self):
        self.cancel_flag.set()
        p = self.proc
        if p and p.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True,
                           creationflags=NO_WINDOW)

    def estimate(self, project: Project, preset_key: str) -> dict:
        """Geschätzte Sekunden je Schritt für eine Qualitätsstufe (bereits fertige Schritte zählen 0)."""
        preset = effective(PRESETS[preset_key], kind_of(project))
        info = used_info(project)
        frames = project.step("bilder")  # die echte Bilderzahl gilt nur, wenn die Bilder dieser Stufe schon da sind
        steps = project.data["steps"] if frames.get("key") == self._key(project, "bilder", preset) else None
        out, total = {}, 0.0
        for s in STEPS:
            st = project.step(s)
            if st.get("status") == "done" and st.get("key") == self._key(project, s, preset):
                sec = 0.0
            else:
                sec = units(s, preset, info, steps) * self.rates.get(s, 0) + (2 if s == "pruefen" else 0)
            out[s] = round(sec)
            total += sec
        out["gesamt"] = round(total)
        return out

    # --- Ablauf ----------------------------------------------------------------------------------------
    def _key(self, project: Project, s: str, preset: dict) -> str:
        """Einstellungen, von denen das Ergebnis eines Schritts abhängt (inklusive der vorherigen)."""
        parts = {"video": project.data["video"]}
        if STEPS.index(s) >= 1:
            parts["bilder"] = preset["bilder"]
            if project.data.get("abschnitt"):
                parts["abschnitt"] = project.data["abschnitt"]
        if STEPS.index(s) >= 2:
            parts["views"] = preset["views"]
            parts["size"] = preset["size"]
        if STEPS.index(s) >= 3:
            parts["features"] = preset["features"]
            parts["overlap"] = preset["overlap"]
            if kind_of(project) == "360" and not any(p for _, p in preset["views"]):
                parts["brennweite"] = "fest"  # davor verzog COLMAP hier die Höhe des Raums, siehe fixed_optics
            if preset.get("mapper"):
                parts["mapper"] = preset["mapper"]
        if STEPS.index(s) >= 4:
            parts["steps"] = preset["steps"]
        return _hash(parts)

    def _run(self, project: Project, preset_key: str, until: str):
        fns = {"pruefen": self._pruefen, "bilder": self._bilder, "ansichten": self._ansichten,
               "kamera": self._kamera, "training": self._training}
        stale = False
        for s in STEPS[: STEPS.index(until) + 1]:
            preset = effective(PRESETS[preset_key], kind_of(project))  # Art steht erst nach Schritt 1 fest
            key = self._key(project, s, preset)
            st = project.step(s)
            if not stale and st.get("status") == "done" and st.get("key") == key:
                continue
            stale = True
            for later in STEPS[STEPS.index(s) + 1:]:  # alles danach ist veraltet
                if project.step(later).get("status") != "idle":
                    project.update(later, status="idle", progress=0, detail="", result=None, key=None)
            if s != "training" and project.data.get("person"):  # der Raum bekommt andere Maße, die Person muss neu hinein
                project.data["person"].update(status="veraltet", detail="", result=None)
            t0 = time.time()
            project.update(s, status="running", progress=0.0, detail="startet …", started=t0, result=None,
                           eta=self.estimate(project, preset_key).get(s))
            project.save()
            try:
                result = fns[s](project, preset, s)
            except Cancelled:
                project.update(s, status="cancelled", detail="Abgebrochen.", progress=0)
                project.save()
                break
            except StepError as e:
                project.update(s, status="error", detail=str(e))
                project.save()
                break
            except FileNotFoundError as e:
                project.update(s, status="error", detail=str(e))
                project.save()
                break
            except Exception as e:  # unerwartet: Meldung zeigen statt still zu enden
                project.update(s, status="error", detail=f"Unerwarteter Fehler: {e}")
                project.save()
                break
            sec = time.time() - t0
            key = self._key(project, s, preset)  # Schritt 1 kann das Video erst auf den PC geholt haben
            project.update(s, status="done", progress=1.0, detail="", result=result, key=key,
                           seconds=round(sec, 1), finished=time.time(), eta=0)
            project.save()
            preset = effective(PRESETS[preset_key], kind_of(project))
            if s == "pruefen" and result["duration"] > LONG and "abschnitt" not in project.data:
                set_section(project, 1, 1 + SECTION)  # über das ganze Video verteilt lägen die Bilder zu weit auseinander
                project.save()
            self._learn(s, sec, units(s, preset, used_info(project), project.data["steps"]))
        if (project.data.get("person") or {}).get("status") == "veraltet" and project.step("training").get("status") == "done":
            self._run_person(project)
        self.current = None
        self.proc = None

    def _learn(self, s: str, seconds: float, amount: float):
        """Gemessene Geschwindigkeit merken, damit die nächste Schätzung stimmt (gleitender Mittelwert)."""
        if amount <= 0 or seconds < 1:
            return
        rate = seconds / amount
        old = self.rates.get(s, rate)
        self.rates[s] = round(0.5 * old + 0.5 * rate, 6)
        self.rates_file.write_text(json.dumps({"fassung": RATE_VERSION, **self.rates}, indent=1), encoding="utf-8")

    def _check(self):
        if self.cancel_flag.is_set():
            raise Cancelled()

    def _exec(self, cmd: list[str], on_line=None, cwd: Path | None = None, log: Path | None = None,
              on_tick=None) -> int:
        """Startet ein Werkzeug, liest seine Ausgabe zeilenweise (für Fortschritt) und ist abbrechbar."""
        self._check()
        logf = open(log, "a", encoding="utf-8", errors="replace") if log else None
        if logf:
            logf.write("\n$ " + " ".join(cmd) + "\n")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=cwd,
                                     creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
                                     bufsize=1)
        stop = threading.Event()
        if on_tick:  # für Werkzeuge ohne Fortschrittsausgabe (Brush): regelmäßig von außen nachsehen
            def tick():
                while not stop.wait(0.5):
                    try:
                        on_tick()
                    except Exception:
                        pass
            threading.Thread(target=tick, daemon=True).start()
        buf = ""
        try:
            while True:
                ch = self.proc.stdout.read(1)
                if not ch:
                    break
                if ch in "\r\n":
                    if buf and on_line:
                        on_line(buf)
                    if buf and logf:
                        logf.write(buf + "\n")
                    buf = ""
                else:
                    buf += ch
            if buf and on_line:
                on_line(buf)
            code = self.proc.wait()
        finally:
            stop.set()
            if logf:
                logf.close()
        self._check()
        return code

    def _progress(self, project: Project, s: str, frac: float, detail: str):
        st = project.step(s)
        elapsed = time.time() - st.get("started", time.time())
        eta = st.get("eta")
        if frac > 0.04 and elapsed > 3:
            eta = round(elapsed / frac - elapsed)
        project.update(s, progress=round(max(0.0, min(1.0, frac)), 4), detail=detail, eta=eta)

    # --- 1 Video prüfen --------------------------------------------------------------------------------
    def _pruefen(self, project: Project, preset: dict, s: str) -> dict:
        video = Path(project.data["video"])
        if not video.exists():
            raise StepError(f"Video nicht gefunden: {video}")
        if video.suffix.lower() == ".insp":
            raise StepError("Das ist ein Foto der Insta360. Für einen Splat braucht es ein Video.")
        if on_card(video):
            video = self._holen(project, video, s)
        if video.suffix.lower() == ".insv":
            return self._pruefen_insv(project, video)
        r = subprocess.run([tools.tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,r_frame_rate,nb_frames,codec_name,color_transfer:"
                            "stream_side_data=rotation:stream_tags=rotate:format=duration",
                            "-of", "json", str(video)], capture_output=True, text=True, creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise StepError("Das Video lässt sich nicht lesen.")
        j = json.loads(r.stdout)
        st = (j.get("streams") or [{}])[0]
        w, h = int(st.get("width", 0)), int(st.get("height", 0))
        num, den = (st.get("r_frame_rate") or "0/1").split("/")
        fps = float(num) / float(den or 1)
        dur = float(j.get("format", {}).get("duration", 0))
        if not w or not h:
            raise StepError("Im Video wurde keine Bildspur gefunden.")
        rot = 0.0
        for sd in st.get("side_data_list") or []:
            if "rotation" in sd:
                rot = float(sd["rotation"])
        rot = rot or float((st.get("tags") or {}).get("rotate", 0) or 0)
        if round(abs(rot)) % 180 == 90:  # hochkant aufgenommen: ffmpeg dreht beim Lesen, Seiten tauschen
            w, h = h, w
        kind = "360" if abs(w / h - 2) <= 0.02 else "flach"
        if dur < 2:
            raise StepError("Das Video ist kürzer als 2 Sekunden. Für einen Splat braucht es eine Fahrt durch den Raum.")
        hdr = st.get("color_transfer") in ("arib-std-b67", "smpte2084")
        thumb = project.dir / "titelbild.jpg"
        size = "768:-1" if kind == "360" else "-1:384"
        film_strip(project, [video], dur, tonemap(hdr) + f"scale={STRIP_W}:{STRIP_H}:force_original_aspect_ratio=increase,crop={STRIP_W}:{STRIP_H}")
        subprocess.run([tools.tool("ffmpeg"), "-y", "-loglevel", "error", "-ss", f"{title_time(dur):.2f}", "-i",
                        str(video), "-frames:v", "1", "-vf", tonemap(hdr) + f"scale={size}", "-q:v", "4", str(thumb)],
                       creationflags=NO_WINDOW)
        return {"width": w, "height": h, "fps": round(fps, 3), "duration": round(dur, 2), "kind": kind,
                "hdr": hdr, "codec": st.get("codec_name"), "megapixel": round(w * h / 1e6, 1)}

    def _holen(self, project: Project, video: Path, s: str) -> Path:
        """Eine Aufnahme von der Karte der Kamera auf den PC kopieren, damit die Kamera wieder weg kann."""
        files = [insv.first_file(video)]
        second = insv.second_file(files[0])
        if second and second.exists():
            files.append(second)
        total = sum(f.stat().st_size for f in files)
        target = project.dir / "quelle"
        if shutil.disk_usage(project.dir).free < total + 5e9:
            raise StepError(f"Auf dem PC ist zu wenig Platz, um die Aufnahme zu kopieren ({total / 1e9:.1f} GB).".replace(".", ",", 1))
        target.mkdir(exist_ok=True)
        done = 0
        for f in files:
            tmp = target / (f.name + ".teil")
            try:
                with open(f, "rb") as src, open(tmp, "wb") as dst:
                    while block := src.read(8 << 20):
                        self._check()
                        dst.write(block)
                        done += len(block)
                        self._progress(project, s, 0.95 * done / total,
                                       f"Von der Kamera kopieren: {done / 1e6:.0f} von {total / 1e6:.0f} MB")
            except OSError as e:
                raise StepError(f"Das Kopieren von der Kamera ist abgebrochen. Kabel prüfen und noch einmal starten. ({e.strerror})") from None
            finally:
                if tmp.exists() and tmp.stat().st_size != f_size(f):
                    tmp.unlink()
            tmp.replace(target / f.name)
        project.data["video"] = str(target / files[0].name)
        return target / files[0].name

    def _pruefen_insv(self, project: Project, video: Path) -> dict:
        """Rohdatei der Insta360: beide Linsen finden und ihre Vermessung lesen."""
        front = insv.first_file(video)
        if front.name.upper().startswith("LRV"):
            raise StepError("Das ist nur die kleine Vorschau der Kamera (LRV). Bitte die Datei nehmen, die mit VID beginnt.")
        try:
            meta = insv.read_meta(front)
            offset = insv.best_offset(meta)
            lenses = insv.parse_offset(offset, meta.get("fenster"))
        except insv.InsvError as e:
            raise StepError(str(e)) from None
        if len(lenses) != 2:
            raise StepError("Diese Aufnahme hat nur eine Linse. Für 360° muss das 360-Objektiv auf der Kamera stecken.")
        tracks, dur = _tracks(front)
        w, h = tracks[0]["width"], tracks[0]["height"]
        files, layout = [front], "doppelt"  # beide Linsen nebeneinander in einem Bild
        if len(tracks) > 1:
            layout = "spuren_umgekehrt" if meta.get("stream_type") == 4 else "spuren"
        elif abs(w / h - 1) < 0.02:
            second = insv.second_file(front)
            if not second or not second.exists():
                name = second.name if second else "VID_…_10_….insv"
                raise StepError(f"Die Datei der zweiten Linse fehlt: {name}. Sie gehört in denselben Ordner.")
            t2, d2 = _tracks(second)
            files, layout, dur = [front, second], "dateien", min(dur, d2)
            if (t2[0]["width"], t2[0]["height"]) != (w, h):
                raise StepError("Die Dateien der beiden Linsen passen nicht zusammen (verschiedene Größe).")
        if layout == "doppelt":
            w //= 2
        if dur < 2:
            raise StepError("Das Video ist kürzer als 2 Sekunden. Für einen Splat braucht es eine Fahrt durch den Raum.")
        info = {"width": 2 * w, "height": h, "fps": round(tracks[0]["fps"], 3), "duration": round(dur, 2), "kind": "insv",
                "hdr": False, "codec": tracks[0]["codec"], "megapixel": round(2 * w * h / 1e6, 1),
                "kamera": meta.get("kamera", "Insta360"), "dateien": [str(f) for f in files], "aufbau": layout, "offset": offset,
                "fenster": meta.get("fenster")}
        with tempfile.TemporaryDirectory() as tmp:
            xm, ym, _ = insv.pano_map(lenses, 1536, w, h)
            maps = [Path(tmp) / "x.pgm", Path(tmp) / "y.pgm"]
            insv.write_pgm(maps[0], xm)
            insv.write_pgm(maps[1], ym)
            inputs, graph = source(project, info, seek=title_time(dur))
            n = len(files)
            subprocess.run([tools.tool("ffmpeg"), "-y", "-loglevel", "error", *inputs, "-i", str(maps[0]), "-i", str(maps[1]),
                            "-filter_complex", f"{graph}format=gbrp[a];[a][{n}:v][{n + 1}:v]remap,scale=768:-1:flags=area[t]",
                            "-map", "[t]", "-frames:v", "1", "-q:v", "4", str(project.dir / "titelbild.jpg")],
                           creationflags=NO_WINDOW)
            # Filmstreifen: Blick der vorderen Linse nach vorne, nur aus deren Datei
            if layout == "dateien":
                xm, ym, _ = insv.view_map(lenses, 0, 0, 0, 320, w, h)
                insv.write_pgm(maps[0], xm)
                insv.write_pgm(maps[1], ym)
                film_strip(project, [front, *maps], dur, f"format=gbrp[a];[a][1:v][2:v]remap,scale={STRIP_H}:{STRIP_H}:flags=area,crop={STRIP_W}:{STRIP_H}")
        return info

    # --- 2 scharfe Bilder wählen -----------------------------------------------------------------------
    def _bilder(self, project: Project, preset: dict, s: str) -> dict:
        info = project.step("pruefen")["result"]
        start, dur = section(project)
        fps = info["fps"]
        target = min(preset["bilder"], max(8, int(dur * per_second(info))))
        cand_rate = min(fps, max(1.0, 3 * target / dur))  # etwa drei Kandidaten je gewähltem Bild
        expected = max(1, int(dur * cand_rate))
        inputs, first = source(project, info, seek=start, length=dur)
        log = project.dir / "protokoll.txt"
        blur: list[tuple[int, float, float]] = []  # (Index, Zeit, Unschärfe)
        cur = {"n": None, "t": 0.0}

        def on_line(line: str):
            m = re.match(r"frame:\s*(\d+)\s+pts:\s*\S+\s+pts_time:([\d.]+)", line)
            if m:
                cur["n"], cur["t"] = int(m.group(1)), float(m.group(2))
                if cur["n"] % 5 == 0:
                    self._progress(project, s, 0.8 * cur["n"] / expected, f"Schärfe messen: Bild {cur['n']} von {expected}")
                return
            m = re.match(r"lavfi\.blur=([\d.]+)", line)
            if m and cur["n"] is not None:
                blur.append((cur["n"], cur["t"], float(m.group(1))))

        vf = f"{first}fps={cand_rate:.4f},scale=960:-2,blurdetect=block_width=32:block_height=32,metadata=print:file=-[b]"
        code = self._exec([tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", vf,
                           "-map", "[b]", "-f", "null", "-"], on_line, log=None)
        if code != 0 or not blur:
            raise StepError("Die Schärfe der Bilder ließ sich nicht messen (ffmpeg).")
        # je Zeitfenster das schärfste Bild (kleinster Unschärfewert)
        window = dur / target
        chosen = {}
        for n, t, b in blur:
            k = min(target - 1, int(t / window))
            if k not in chosen or b < chosen[k][2]:
                chosen[k] = (n, t, b)
        picks = sorted(chosen.values())
        out, prev = project.dir / "bilder", project.dir / "vorschau"
        for d in (out, prev):
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir()
        sel = _any_of([f"eq(n\\,{n})" for n, _, _ in picks])
        graph = (f"{first}fps={cand_rate:.4f},select='{sel}',{tonemap(info.get('hdr'))}split=2[a][b];[b]scale=480:-2[t]")
        total = len(picks)

        def on_prog(line: str):
            m = re.match(r"frame=(\d+)", line)
            if m:
                self._progress(project, s, 0.8 + 0.2 * int(m.group(1)) / total, f"Bilder speichern: {m.group(1)} von {total}")

        code = self._exec([tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", *inputs,
                           "-filter_complex", graph, "-map", "[a]", "-fps_mode", "passthrough", "-q:v", "2",
                           str(out / "f%04d.jpg"), "-map", "[t]", "-fps_mode", "passthrough", "-q:v", "5",
                           str(prev / "f%04d.jpg"), "-progress", "pipe:1", "-nostats"], on_prog, log=log)
        files = sorted(out.glob("f*.jpg"))
        if code != 0 or not files:
            raise StepError("Die Einzelbilder ließen sich nicht speichern (ffmpeg).")
        blurs = [b for _, _, b in picks]
        all_b = sorted(b for _, _, b in blur)
        median = all_b[len(all_b) // 2]
        meta = [{"datei": f.name, "zeit": round(start + t, 3), "unschaerfe": round(b, 3)} for f, (_, t, b) in zip(files, picks)]
        (out / "auswahl.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        return {"count": len(files), "candidates": len(blur), "frames": meta,
                "median_all": round(median, 3), "median_chosen": round(sorted(blurs)[len(blurs) // 2], 3)}

    # --- 3 Ansichten -----------------------------------------------------------------------------------
    def _ansichten(self, project: Project, preset: dict, s: str) -> dict:
        src = project.dir / "bilder"
        frames = sorted(src.glob("f*.jpg"))
        img_root = project.dir / "colmap" / "images"
        shutil.rmtree(project.dir / "colmap", ignore_errors=True)
        shutil.rmtree(project.dir / "masken", ignore_errors=True)
        img_root.mkdir(parents=True)
        size = preset["size"]
        if kind_of(project) == "flach":
            return self._groesse(project, frames, img_root, size, s)
        views = preset["views"]
        if kind_of(project) == "insv":
            return self._ansichten_insv(project, frames, img_root, views, size, s)
        total = len(frames) * len(views)
        done = 0
        for k, (yaw, pitch) in enumerate(views):
            d = img_root / f"v{k}"
            d.mkdir()
            yaw_ff = (yaw + 180) % 360 - 180  # ffmpeg erlaubt nur -180..180, gleiche Richtung
            vf = f"v360=input=e:output=flat:yaw={yaw_ff}:pitch={pitch}:h_fov=90:v_fov=90:w={size}:h={size}:interp=cubic"
            base = done

            def on_prog(line: str, base=base, k=k):
                m = re.match(r"frame=(\d+)", line)
                if m:
                    self._progress(project, s, (base + int(m.group(1))) / total,
                                   f"Ansicht {k + 1} von {len(views)}: Bild {m.group(1)} von {len(frames)}")

            code = self._exec([tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-start_number", "1",
                               "-i", str(src / "f%04d.jpg"), "-vf", vf, "-q:v", "2", str(d / "f%04d.jpg"),
                               "-progress", "pipe:1", "-nostats"], on_prog, log=project.dir / "protokoll.txt")
            if code != 0:
                raise StepError("Die Ansichten ließen sich nicht erzeugen (ffmpeg v360).")
            done += len(frames)
        return {"views": [{"yaw": y, "pitch": p} for y, p in views], "size": size, "count": total,
                "per_frame": len(views)}

    def _ansichten_insv(self, project: Project, frames: list[Path], img_root: Path, views, size: int, s: str) -> dict:
        """Rohdatei: normale Kamerabilder direkt aus den Fischaugenbildern, jede Ansicht aus genau einer Linse."""
        info = project.step("pruefen")["result"]
        lenses = insv.parse_offset(info["offset"], info.get("fenster"))
        w, h = info["width"] // 2, info["height"]
        maps = project.dir / "karten"
        shutil.rmtree(maps, ignore_errors=True)
        maps.mkdir()
        cmd = [tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-start_number", "1", "-i",
               str(project.dir / "bilder" / "f%04d.jpg")]
        n = len(views)
        graph = f"[0:v]format=gbrp,split={n}" + "".join(f"[s{k}]" for k in range(n))
        out, tail, places = [], [], []
        for k, (yaw, pitch) in enumerate(views):
            which = insv.lens_for(lenses, insv.view_rotation(yaw, pitch)[:, 2])
            # doppelt so groß abtasten und verkleinern: remap nimmt nur den nächsten Bildpunkt
            xm, ym, seen = insv.view_map(lenses, which, yaw, pitch, 2 * size, w, h)
            places.append((xm[::2, ::2], ym[::2, ::2]))
            for name, m in (("x", xm), ("y", ym)):
                insv.write_pgm(maps / f"{name}{k}.pgm", m)
                cmd += ["-i", str(maps / f"{name}{k}.pgm")]
            graph += f";[s{k}][{1 + 2 * k}:v][{2 + 2 * k}:v]remap,scale={size}:{size}:flags=area[o{k}]"
            (img_root / f"v{k}").mkdir()
            tail += ["-map", f"[o{k}]", "-q:v", "2", str(img_root / f"v{k}" / "f%04d.jpg")]
            out.append({"yaw": yaw, "pitch": pitch, "linse": which, "ort": [round(float(v), 5) for v in lenses[which].pos],
                        "sichtbar": round(seen, 3)})

        def on_prog(line: str):
            m = re.match(r"frame=(\d+)", line)
            if m:
                self._progress(project, s, 0.7 * int(m.group(1)) / len(frames), f"Ansichten: Bild {m.group(1)} von {len(frames)}")

        code = self._exec([*cmd, "-filter_complex", graph, *tail, "-progress", "pipe:1", "-nostats"], on_prog,
                          log=project.dir / "protokoll.txt")
        shutil.rmtree(maps, ignore_errors=True)
        if code != 0:
            raise StepError("Die Ansichten ließen sich nicht aus den Linsenbildern schneiden (ffmpeg).")
        hidden = self._masken(project, frames, lenses, places, w, h, s)
        return {"views": out, "size": size, "count": len(frames) * n, "per_frame": n, "maske": hidden}

    def _masken(self, project: Project, frames: list[Path], lenses, places, w: int, h: int, s: str) -> float:
        """Wer die Kamera trägt, ist in jedem Bild. Masken nach masken/ schreiben, so benannt wie COLMAP sie sucht.
        Gibt zurück, welcher Anteil der Linsenbilder ausgeblendet wird; 0 = niemand gefunden, dann ohne Masken."""
        self._progress(project, s, 0.72, "Dich selbst im Bild finden")
        small = 240
        raw = subprocess.run([tools.tool("ffmpeg"), "-loglevel", "error", "-start_number", "1", "-i",
                              str(project.dir / "bilder" / "f%04d.jpg"), "-vf", f"scale={2 * small}:{small}:flags=area",
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, creationflags=NO_WINDOW).stdout
        if len(raw) != len(frames) * small * 2 * small * 3:
            raise StepError("Die Bilder ließen sich nicht lesen (ffmpeg).")
        img = np.frombuffer(raw, np.uint8).reshape(len(frames), small, 2 * small, 3)
        self._check()
        masks, share = maske.find([img[:, :, :small], img[:, :, small:]], [insv.circle(l, small) for l in lenses])
        if share < 0.01:
            return 0
        both = np.concatenate(masks, axis=2)
        for k, (xm, ym) in enumerate(places):
            folder = project.dir / "masken" / f"v{k}"
            folder.mkdir(parents=True)
            for f, visible in zip(frames, maske.in_view(both, xm, ym, h)):
                (folder / f"{f.name}.png").write_bytes(maske.png(visible))
            self._check()
            self._progress(project, s, 0.8 + 0.2 * (k + 1) / len(places), f"Masken: Ansicht {k + 1} von {len(places)}")
        return round(share, 3)

    def _groesse(self, project: Project, frames: list[Path], img_root: Path, size: int, s: str) -> dict:
        """Normales Video: Bilder nur auf die Arbeitsgröße bringen (lange Seite = size), eine Ansicht je Bild."""
        d = img_root / "v0"
        d.mkdir()
        info = project.step("pruefen")["result"]
        w, h = info["width"], info["height"]
        k = min(1.0, size / max(w, h))
        w2, h2 = int(round(w * k / 2) * 2), int(round(h * k / 2) * 2)

        def on_prog(line: str):
            m = re.match(r"frame=(\d+)", line)
            if m:
                self._progress(project, s, int(m.group(1)) / len(frames), f"Bild {m.group(1)} von {len(frames)}")

        code = self._exec([tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-start_number", "1",
                           "-i", str(project.dir / "bilder" / "f%04d.jpg"), "-vf", f"scale={w2}:{h2}:flags=lanczos",
                           "-q:v", "2", str(d / "f%04d.jpg"), "-progress", "pipe:1", "-nostats"], on_prog,
                          log=project.dir / "protokoll.txt")
        if code != 0:
            raise StepError("Die Bilder ließen sich nicht verkleinern (ffmpeg).")
        return {"views": [{"yaw": 0, "pitch": 0}], "size": size, "width": w2, "height": h2, "count": len(frames),
                "per_frame": 1, "flach": True}

    # --- 4 Kamerapositionen ----------------------------------------------------------------------------
    def _kamera(self, project: Project, preset: dict, s: str) -> dict:
        root = project.dir / "colmap"
        db = root / "database.db"
        for p in (db, root / "sparse"):
            if p.is_dir():
                shutil.rmtree(p)
            elif p.exists():
                p.unlink()
        av = project.step("ansichten")["result"]
        views, size, n_img = av["views"], av["size"], av["count"]
        flat = bool(av.get("flach"))
        if flat:
            # unbekanntes Objektiv: Startwert wie die Hauptkamera eines Handys (~65° waagerecht), COLMAP verfeinert ihn
            w, h = av["width"], av["height"]
            f = 0.8 * max(w, h)
            cam = ["--ImageReader.single_camera", "1", "--ImageReader.camera_params", f"{f},{f},{w / 2},{h / 2}"]
        else:
            f = size / 2  # 90° Blickwinkel: Brennweite = halbe Bildbreite
            cam = ["--ImageReader.single_camera_per_folder", "1",
                   "--ImageReader.camera_params", f"{f},{f},{size / 2},{size / 2}",
                   # Merkmale immer auf 640 Pixeln suchen: Das genügt für die Kamerapositionen und hält das Vergleichen
                   # kurz. Die volle Größe braucht nur das Training.
                   "--FeatureExtraction.max_image_size", str(PRESETS["schnell"]["size"])]
        log = project.dir / "protokoll.txt"
        colmap = tools.tool("colmap")
        cpu = ["--FeatureExtraction.use_gpu", "0"]
        if av.get("maske"):
            cpu += ["--ImageReader.mask_path", str(project.dir / "masken")]

        # Anteile an der Zeit: bis wohin Merkmale, Zuordnung reichen (gemessen am Waldweg und an Handyvideos)
        part = (0.08, 0.85) if flat else (0.22, 0.68)

        # 4a Merkmale (SIFT)
        def on_feat(line: str):
            m = re.search(r"Processed file \[(\d+)/(\d+)\]", line) or re.search(r"\[(\d+)/(\d+)\]", line)
            if m:
                i, n = int(m.group(1)), int(m.group(2))
                self._progress(project, s, part[0] * i / n, f"Merkmale finden: Bild {i} von {n}")

        code = self._exec([colmap, "feature_extractor", "--database_path", str(db), "--image_path",
                           str(root / "images"), "--ImageReader.camera_model", "PINHOLE", *cam,
                           "--SiftExtraction.max_num_features", str(preset["features"]), *cpu], on_feat, log=log)
        if code != 0:
            raise StepError("COLMAP konnte keine Merkmale finden (feature_extractor).")

        # 4b Rig: alle Ansichten eines 360-Bildes teilen sich den Aufnahmeort, nur die Richtung ist verschieden
        if not flat:
            rig = [{"cameras": [self._rig_cam(k, v) for k, v in enumerate(views)]}]
            (root / "rig.json").write_text(json.dumps(rig, indent=1), encoding="utf-8")
            self._progress(project, s, part[0], "Ansichten zu einem Rig verbinden")
            code = self._exec([colmap, "rig_configurator", "--database_path", str(db), "--rig_config_path",
                               str(root / "rig.json")], log=log)
            if code != 0:
                raise StepError("COLMAP konnte die Ansichten nicht verbinden (rig_configurator).")
        rig_match = [] if flat else ["--SequentialMatching.expand_rig_images", "1", "--FeatureMatching.rig_verification", "1"]

        # 4c Zuordnung entlang der Zeit
        def on_match(line: str):
            m = re.search(r"Matching image \[(\d+)/(\d+)\]", line) or re.search(r"\[(\d+)/(\d+)\]", line)
            if m:
                i, n = int(m.group(1)), int(m.group(2))
                self._progress(project, s, part[0] + (part[1] - part[0]) * i / n, f"Bilder einander zuordnen: {i} von {n}")

        code = 1
        if not flat:  # eigener Vergleich, etwa zehnmal so schnell; COLMAP prüft danach nur noch die Geometrie
            self._progress(project, s, part[0], "Passende Ansichten suchen")
            code = self._exec([sys.executable, str(Path(__file__).with_name("abgleich.py")), str(db),
                               "--overlap", str(preset["overlap"])], on_match, log=log)
            if code == 0:
                code = self._exec([colmap, "geometric_verifier", "--database_path", str(db),
                                   "--rig_verification", "1", "--TwoViewGeometry.max_num_trials", str(TRIALS)], log=log)
        if code != 0:  # Handyvideo, oder der eigene Vergleich ist gescheitert
            code = self._exec([colmap, "sequential_matcher", "--database_path", str(db),
                               "--FeatureMatching.use_gpu", "0", "--SequentialMatching.overlap", str(preset["overlap"]),
                               *rig_match], on_match, log=log)
        if code != 0:
            raise StepError("COLMAP konnte die Bilder nicht zuordnen (sequential_matcher).")

        # 4d Rekonstruktion
        sparse = root / "sparse"
        sparse.mkdir()
        stage = {"i": 0}
        stages = ["Rotationen", "Verschiebungen", "Punkte", "Ausgleich", "Feinschliff"]

        def on_map(line: str):
            low = line.lower()
            for k, word in enumerate(["rotation", "translation", "triangulat", "bundle", "retriangulat"]):
                if word in low and k >= stage["i"]:
                    stage["i"] = k
                    self._progress(project, s, part[1] + (0.97 - part[1]) * k / len(stages), f"Rekonstruktion: {stages[k]}")

        global_cmd = [colmap, "global_mapper", "--database_path", str(db), "--image_path", str(root / "images"),
                      "--output_path", str(sparse), "--GlobalMapper.gp_use_gpu", "0", "--GlobalMapper.ba_ceres_use_gpu", "0"]
        inc_cmd = [colmap, "mapper", "--database_path", str(db), "--image_path", str(root / "images"),
                   "--output_path", str(sparse)]
        # 360: global (schnell, das Rig hält ihn stabil); Handy: schrittweise. Der andere ist jeweils der Rückfall.
        if not flat:
            global_cmd += fixed_optics("GlobalMapper", kind_of(project))
            inc_cmd += fixed_optics("Mapper", kind_of(project))
        first, second = (inc_cmd, global_cmd) if preset.get("mapper") == "inkrementell" else (global_cmd, inc_cmd)
        code = self._exec(first, on_map, log=log)
        model = self._largest_model(sparse)
        # Auch beim Handy lohnt der zweite Versuch: Nojos Zimmer zerfiel schrittweise in 23, 21, 15 und 11 Bilder,
        # global nur in 54, 49 und 11 (und der Splat daraus ist scharf).
        if code != 0 or model is None or self._registered(model) < 0.5 * n_img:
            self._progress(project, s, 0.86, "Rekonstruktion: zweiter Versuch")
            keep = sparse.with_name("sparse_erster")
            shutil.rmtree(keep, ignore_errors=True)
            sparse.rename(keep)
            sparse.mkdir()
            self._exec(second, on_map, log=log)
            model2 = self._largest_model(sparse)
            if model is not None and (model2 is None or self._registered(model2) <= self._registered(keep / model.name)):
                shutil.rmtree(sparse, ignore_errors=True)  # der erste war doch besser
                keep.rename(sparse)
                model = self._largest_model(sparse)
            else:
                shutil.rmtree(keep, ignore_errors=True)
                model = model2
        if model is None:
            raise StepError("COLMAP hat keine Kamerapositionen gefunden. Häufige Ursachen: zu schnell gelaufen, "
                            "zu wenig Struktur im Bild (weiße Wände, Schnee) oder zu wenige Bilder.")
        # Zerfallen? Größen aller Stücke merken, bevor die kleinen gelöscht werden
        pieces = self._pieces(sparse, model, project.dir / "bilder" / "auswahl.json") if flat else []
        # Die anderen Stücke außerhalb von colmap/ aufheben (Brush durchsucht den Ordner): daraus kann eine eigene Aufnahme werden
        store = project.dir / "stuecke"
        shutil.rmtree(store, ignore_errors=True)
        for i, piece in enumerate(pieces):
            folder = sparse / piece.pop("ordner")
            if not piece["genutzt"] and piece["bilder"] >= MIN_PIECE:
                store.mkdir(exist_ok=True)
                folder.rename(store / str(i))
                piece["modell"] = f"stuecke/{i}"
        for other in list(sparse.iterdir()):
            if other != model:
                shutil.rmtree(other, ignore_errors=True)
        if model.name != "0":  # Brush erwartet sparse/0
            model = model.rename(sparse / "0")

        # 4e Vorschau: Punktwolke als PLY und Kameraweg als JSON
        self._progress(project, s, 0.98, "Vorschau der Punktwolke speichern")
        txt = root / "txt"
        shutil.rmtree(txt, ignore_errors=True)
        txt.mkdir()
        self._exec([colmap, "model_converter", "--input_path", str(model), "--output_path", str(txt),
                    "--output_type", "TXT"], log=log)
        out = write_preview(project.dir, flat, n_img, tilted=kind_of(project) == "insv")
        if len(pieces) > 1:
            out["stuecke"] = pieces
        return out

    @staticmethod
    def _rig_cam(k: int, view: dict) -> dict:
        """Drehung Kamera <- Rig für eine Ansicht (COLMAP: x rechts, y unten, z vorne; Quaternion w,x,y,z)."""
        cam = {"image_prefix": f"v{k}/"}
        if k == 0:
            cam["ref_sensor"] = True
            return cam
        yaw, pitch = math.radians(view["yaw"]), math.radians(view["pitch"])
        # Rig = Ansicht 0. ffmpeg v360 dreht bei positivem yaw nach rechts, bei positivem pitch nach oben
        # (gemessen am Beispielraum). In COLMAP-Achsen ist das rig_from_cam = Ry(yaw) * Rx(pitch).
        qy = (math.cos(yaw / 2), 0.0, math.sin(yaw / 2) * YAW_SIGN, 0.0)       # Drehung um die y-Achse
        qx = (math.cos(pitch / 2), math.sin(pitch / 2) * PITCH_SIGN, 0.0, 0.0)  # Drehung um die x-Achse
        rig_from_cam = _qmul(qy, qx)
        cam_from_rig = (rig_from_cam[0], -rig_from_cam[1], -rig_from_cam[2], -rig_from_cam[3])
        cam["cam_from_rig_rotation"] = [round(v, 9) for v in cam_from_rig]
        # Ansicht einer Rohdatei: Die hintere Linse sitzt ein paar Zentimeter neben der vorderen
        R = _qrot(*cam_from_rig)
        pos = view.get("ort") or [0, 0, 0]
        cam["cam_from_rig_translation"] = [round(-sum(R[i][j] * pos[j] for j in range(3)), 9) + 0.0 for i in range(3)]
        return cam

    @staticmethod
    def _names(model: Path) -> list[str]:
        """Bildnamen eines Modells aus images.bin (je Bild: 64 Bytes Lage, Name mit 0-Byte, Anzahl Punkte, 24 Bytes je Punkt)."""
        data = (model / "images.bin").read_bytes()
        n, o, names = int.from_bytes(data[:8], "little"), 8, []
        for _ in range(n):
            end = data.index(b"\0", o + 64)
            names.append(data[o + 64:end].decode("utf-8", "replace"))
            o = end + 9 + 24 * int.from_bytes(data[end + 1:end + 9], "little")
        return names

    @classmethod
    def _pieces(cls, sparse: Path, used: Path, selection: Path) -> list[dict]:
        """Alle Stücke einer zerfallenen Aufnahme (ab 3 Bildern), das genutzte zuerst, mit Bild- und Zeitbereich."""
        times = {}
        if selection.exists():
            times = {e["datei"]: e["zeit"] for e in json.loads(selection.read_text(encoding="utf-8"))}
        out = []
        for m in sparse.iterdir():
            if not (m / "images.bin").exists():
                continue
            names = sorted(n.split("/")[-1] for n in cls._names(m))
            if len(names) < 3:
                continue
            nums = [int(re.sub(r"\D", "", n) or 0) for n in names]
            t = [times[n] for n in names if n in times]
            out.append({"ordner": m.name, "bilder": len(names), "von": nums[0], "bis": nums[-1], "genutzt": m == used,
                        "zeit": [min(t), max(t)] if t else None})
        return sorted(out, key=lambda e: (not e["genutzt"], -e["bilder"]))

    @staticmethod
    def _registered(model: Path) -> int:
        """Zahl der verorteten Bilder eines Modells (aus images.bin: erste 8 Bytes)."""
        f = model / "images.bin"
        return int.from_bytes(f.read_bytes()[:8], "little") if f.exists() else 0

    @staticmethod
    def _largest_model(sparse: Path) -> Path | None:
        """Das Stück mit den meisten verorteten Bildern (bei Gleichstand das mit mehr Punkten)."""
        best, best_key = None, (0, 0)
        for m in sparse.iterdir() if sparse.exists() else []:
            img = m / "images.bin"
            if img.exists():
                key = (Runner._registered(m), img.stat().st_size)
                if key > best_key:
                    best, best_key = m, key
        return best

    @staticmethod
    def _read_txt(txt: Path):
        """Punkte (x,y,z,r,g,b flach, höchstens 60 000) und Kameramittelpunkte der Ansicht 0 je Bild."""
        pts = []
        with open(txt / "points3D.txt", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("#") or not line.strip():
                    continue
                p = line.split()
                pts.append((float(p[1]), float(p[2]), float(p[3]), int(p[4]), int(p[5]), int(p[6])))
        step = max(1, len(pts) // 60000)
        flat = []
        for p in pts[::step]:
            flat.extend((round(p[0], 4), round(p[1], 4), round(p[2], 4), p[3], p[4], p[5]))
        centers, registered, up = [], 0, [0.0, 0.0, 0.0]
        lines = [l for l in open(txt / "images.txt", encoding="utf-8") if not l.startswith("#")]
        for i in range(0, len(lines) - 1, 2):
            p = lines[i].split()
            if len(p) < 10:
                continue
            registered += 1
            if not p[9].startswith("v0/"):
                continue
            qw, qx, qy, qz, tx, ty, tz = map(float, p[1:8])
            # Mittelpunkt = -R^T t
            R = _qrot(qw, qx, qy, qz)
            c = [-(R[0][j] * tx + R[1][j] * ty + R[2][j] * tz) for j in range(3)]
            for j in range(3):  # "oben" der Kamera (-y im Kamerabild) in Weltkoordinaten
                up[j] -= R[1][j]
            # v: Blickrichtung (z-Achse der Kamera) in Weltkoordinaten
            centers.append({"name": p[9], "c": [round(v, 4) for v in c], "v": [round(R[2][j], 4) for j in range(3)]})
        centers.sort(key=lambda x: x["name"])
        n = math.sqrt(sum(v * v for v in up)) or 1.0
        return flat, centers, registered, [round(v / n, 5) for v in up]

    # --- 5 Training ------------------------------------------------------------------------------------
    def _training(self, project: Project, preset: dict, s: str) -> dict:
        out = project.dir / "splat"
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir()
        steps = preset["steps"]
        every = max(250, steps // 12)  # Zwischenstände: Fortschritt und Live-Vorschau zugleich
        t0 = time.time()
        seen = {"n": 0, "t": t0}

        def snapshots():
            return sorted(out.glob("zwischen_*.ply"), key=lambda p: int(re.findall(r"\d+", p.stem)[-1]))

        def on_tick():
            files = snapshots()
            now = time.time()
            if files:
                n = int(re.findall(r"\d+", files[-1].stem)[-1])
                if n != seen["n"]:
                    # Tempo des letzten Stücks: Mit mehr Splats wird das Training langsamer
                    seen.update(rate=(now - seen["t"]) / max(1, n - seen["n"]), n=n, t=now)
                    project.update(s, preview=files[-1].name)
                # bis zum nächsten Zwischenstand weiterzählen, aber nie darüber hinaus
                guess = min(steps, n + 0.95 * every, n + (now - seen["t"]) / max(1e-4, seen["rate"]))
            else:
                guess = 0
            if guess:
                self._progress(project, s, guess / steps, f"Training: Schritt {int(guess):,} von {steps:,}".replace(",", "."))
            else:
                self._progress(project, s, 0.0, "Training startet (Grafikkarte wird vorbereitet) …")

        cache = project.dir.parent / "_brush_cache"  # Brush legt hier seine Grafikkarten-Abstimmung ab
        cache.mkdir(exist_ok=True)
        code = self._exec([tools.tool("brush"), str(training_folder(project)), "--total-steps", str(steps),
                           "--export-every", str(every), "--export-path", str(out),
                           "--export-name", "zwischen_{iter}.ply", "--max-resolution", str(preset["size"]),
                           "--eval-every", str(steps * 10), "--max-splats", str(preset["splats"])], cwd=cache, log=project.dir / "protokoll.txt",
                          on_tick=on_tick)
        files = snapshots()
        if code != 0 or not files:
            raise StepError("Brush hat das Training nicht abgeschlossen. Details stehen im Protokoll.")
        shutil.rmtree(project.dir / "training", ignore_errors=True)
        final = out / "ergebnis.ply"
        shutil.copyfile(files[-1], final)
        for f in files[:-1]:  # nur ein paar Zwischenstände behalten (Platz)
            if f not in files[:: max(1, len(files) // 3)]:
                f.unlink()
        size = final.stat().st_size
        return {"file": "splat/ergebnis.ply", "splats": _ply_count(final), "megabyte": round(size / 1e6, 1),
                "steps": steps, "snapshots": [f.name for f in snapshots()],
                "steps_per_second": round(steps / max(1.0, time.time() - t0), 1)}


# Vorzeichen der Drehungen zwischen ffmpeg v360 und COLMAP; per Test mit dem Beispielraum bestimmt.
YAW_SIGN = 1.0
PITCH_SIGN = 1.0


def stretched(project: Project) -> bool:
    """Stammt der Raum aus der Zeit vor fixed_optics und ist in der Höhe verzerrt? Dann fände eine zweite Kamera ihren Platz nicht."""
    path = project.dir / "colmap" / "txt" / "cameras.txt"
    if kind_of(project) != "360" or not path.exists():
        return False
    cams = [l.split() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    return any(c[1] == "PINHOLE" and abs(float(c[4]) / float(c[5]) - 1) > 0.03 for c in cams)


def fixed_optics(mapper: str, kind: str) -> list[str]:
    """Bei 360° sind Brennweite und Winkel der Ansichten bekannt, wir haben sie ja selbst ausgeschnitten.
    COLMAP darf sie nicht nachstellen: Blicken alle Ansichten waagerecht („Schnell“ und „Ausgewogen“), merkt es nicht, wenn es die
    senkrechte Brennweite verstellt, und der Beispielraum wurde so 1,5-mal zu hoch."""
    out = [f"--{mapper}.ba_refine_focal_length", "0"]
    if kind == "360":  # bei der Rohdatei bleibt der Versatz der beiden Linsen frei, die Vermessung hat kleine Fehler
        out += [f"--{mapper}.refine_sensor_from_rig" if mapper == "GlobalMapper" else f"--{mapper}.ba_refine_sensor_from_rig", "0"]
    return out


def tonemap(hdr) -> str:
    """Filterkette für HDR-Videos (iPhone filmt standardmäßig HDR/HLG): auf normale Farben abbilden."""
    if not hdr:
        return ""
    return ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=pc,format=yuvj420p,")


def on_card(path: Path) -> bool:
    """Liegt die Datei auf der Speicherkarte einer Kamera (Ordner DCIM ganz oben auf dem Laufwerk)?"""
    return len(path.parts) > 2 and path.parts[1].upper() == "DCIM"


def f_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:  # Kamera abgezogen
        return -1


def _tracks(video: Path) -> tuple[list[dict], float]:
    """Bildspuren einer Datei (Breite, Höhe, Bildrate, Codec) und die Dauer in Sekunden."""
    r = subprocess.run([tools.tool("ffprobe"), "-v", "error", "-select_streams", "v", "-show_entries",
                        "stream=width,height,r_frame_rate,codec_name:format=duration", "-of", "json", str(video)],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    j = json.loads(r.stdout) if r.returncode == 0 and r.stdout else {}
    out = []
    for st in j.get("streams") or []:
        num, den = (st.get("r_frame_rate") or "0/1").split("/")
        if st.get("width") and st.get("codec_name") != "mjpeg":
            out.append({"width": st["width"], "height": st["height"], "fps": float(num) / float(den or 1), "codec": st["codec_name"]})
    if not out:
        raise StepError(f"Das Video lässt sich nicht lesen: {video.name}")
    return out, float(j.get("format", {}).get("duration", 0))


def source(project: "Project", info: dict, seek: float = 0, length: float = 0) -> tuple[list[str], str]:
    """Eingänge für ffmpeg und der Anfang der Filterkette. Bei einer Rohdatei stehen beide Linsen nebeneinander."""
    at = ["-ss", f"{seek:.2f}"] if seek else []
    if length and length < info["duration"] - 0.01:
        at += ["-t", f"{length:.2f}"]
    if info.get("kind") != "insv":
        return [*at, "-i", project.data["video"]], "[0:v]"
    inputs = []
    for f in info["dateien"]:
        inputs += [*at, "-noautorotate", "-i", f]
    side = "hstack=inputs=2:shortest=1,"
    return inputs, {"dateien": "[0:v][1:v]" + side, "spuren": "[0:v:0][0:v:1]" + side,
                    "spuren_umgekehrt": "[0:v:1][0:v:0]" + side, "doppelt": "[0:v]"}[info["aufbau"]]


def _qmul(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw * bw - ax * bx - ay * by - az * bz, aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx, aw * bz + ax * by - ay * bx + az * bw)


def _qrot(w, x, y, z):
    return [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]


def _ply_count(path: Path) -> int:
    with open(path, "rb") as fh:
        head = fh.read(4096).decode("latin-1", "replace")
    m = re.search(r"element vertex (\d+)", head)
    return int(m.group(1)) if m else 0


def path_spikes(centres: list) -> list[int]:
    """Aufnahmeorte, die aus dem Weg herausspringen: weit weg von Vorgänger und Nachfolger, die selbst nah beieinander
    liegen. So bewegt sich niemand; COLMAP hat diese Bilder falsch verortet, obwohl sie als „verortet“ zählen."""
    c = np.array(centres, float)
    if len(c) < 8:
        return []
    before, here, after = c[:-2], c[1:-1], c[2:]
    usual = np.median(np.linalg.norm(np.diff(c, axis=0), axis=1))
    away = np.minimum(np.linalg.norm(here - before, axis=1), np.linalg.norm(after - here, axis=1))
    near = np.maximum(np.linalg.norm(after - before, axis=1), usual)
    return [int(i) + 1 for i in np.nonzero(away > 3 * near)[0]]


def level(up: list, centres: list) -> list[float]:
    """„Oben“ geraderücken, wenn die Kamera schief befestigt war (vor der Brust hing sie 40° nach vorne gekippt).
    Annahme: Man geht überwiegend waagerecht. Also zählt von der Oben-Richtung der Kamera nur, was quer zum Weg steht.
    Auf Treppen und steilen Hängen stimmt das nicht ganz."""
    u, c = np.array(up, float), np.array(centres, float)
    if len(c) < 8:
        return list(up)
    c -= c.mean(0)
    spread = c.T @ c
    if np.trace(spread) < 1e-9:
        return list(up)
    out = np.linalg.solve(spread / np.trace(spread) + 0.05 * np.eye(3), u)
    return [round(float(v), 5) for v in out / np.linalg.norm(out)]


def write_preview(folder: Path, flat: bool, n_img: int, tilted: bool = False) -> dict:
    """vorschau_punkte.json für die 3D-Ansicht aus colmap/txt: Punkte, Kameras mit Blickrichtung, oben, Objektiv.
    Gibt das Ergebnis von Schritt 4 zurück (n_img: Zahl der Bilder, die verortet werden sollten).
    tilted: Die Kamera kann schief befestigt sein (Rohdatei; ein 360-Video aus Insta360 Studio ist schon ausgerichtet)."""
    txt = folder / "colmap" / "txt"
    points, centers, registered, up = Runner._read_txt(txt)
    if tilted:
        up = level(up, [c["c"] for c in centers])
    data = {"punkte": points, "kameras": centers, "oben": up, "flach": flat}
    cams = [l.split() for l in open(txt / "cameras.txt", encoding="utf-8") if l.strip() and not l.startswith("#")]
    if cams:
        data["objektiv"] = [round(float(cams[0][4]), 1), int(cams[0][2]), int(cams[0][3])]  # Brennweite, Breite, Höhe
    (folder / "vorschau_punkte.json").write_text(json.dumps(data), encoding="utf-8")
    out = {"registered": registered, "images": n_img, "points": len(points) // 6, "frames_on_path": len(centers),
           "share": round(registered / max(1, n_img), 3), "spruenge": len(path_spikes([c["c"] for c in centers]))}
    if flat and cams:  # geschätzte Brennweite -> Blickwinkel, zum Prüfen
        out["brennweite"] = data["objektiv"][0]
        out["blickwinkel"] = round(math.degrees(2 * math.atan(data["objektiv"][1] / 2 / float(cams[0][4]))), 1)
    return out


def _renumber(images_bin: Path, names: dict[str, str]):
    """Bildnamen in images.bin austauschen (gleich lange Namen, der Rest der Datei bleibt, wie er ist)."""
    data, o = bytearray(images_bin.read_bytes()), 8
    for _ in range(int.from_bytes(data[:8], "little")):
        end = data.index(b"\0", o + 64)
        new = names[data[o + 64:end].decode()].encode()
        assert len(new) == end - o - 64
        data[o + 64:end] = new
        o = end + 9 + 24 * int.from_bytes(data[end + 1:end + 9], "little")
    images_bin.write_bytes(data)


def piece_project(parent: "Project", nr: int, root: Path, runner: Runner) -> "Project":
    """Ein nicht genutztes Stück einer zerfallenen Aufnahme als eigene Aufnahme anlegen.
    Bilder und Kamerapositionen sind schon berechnet und werden übernommen, es fehlt nur noch das Training.
    (Neu gerechnet zerfiel das Stück wieder.) Der Videoausschnitt dient als Quelle, falls man später die Qualität wechselt."""
    pieces = (parent.step("kamera").get("result") or {}).get("stuecke") or []
    piece = pieces[nr] if 0 <= nr < len(pieces) and isinstance(pieces[nr], dict) else {}
    model = parent.dir / piece.get("modell", "-")
    if not piece.get("zeit") or not (model / "images.bin").exists():
        raise ValueError("Dieses Stück ist nicht bekannt. Bitte die Kamerapositionen neu berechnen.")
    video = Path(parent.data["video"])
    if not video.exists():
        raise ValueError("Das Video dieser Aufnahme ist nicht mehr da.")
    info = parent.step("pruefen")["result"]
    t0 = max(0.0, piece["zeit"][0] - 0.2)
    dur = min(info["duration"], piece["zeit"][1] + 0.2) - t0
    clip = root / "_aufnahme" / f"{time.strftime('%Y%m%d-%H%M%S')}-stueck{nr + 1}" / "stueck.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}",
                        "-i", str(video), "-an", "-vf", tonemap(info.get("hdr")) + "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
                        "-c:v", "libx264", "-crf", "14", "-preset", "fast", str(clip)], capture_output=True, creationflags=NO_WINDOW)
    if r.returncode != 0 or not clip.exists():
        shutil.rmtree(clip.parent, ignore_errors=True)
        raise ValueError("Das Stück ließ sich nicht ausschneiden (ffmpeg).")

    # Stufe, mit der die Kamerapositionen gerechnet wurden (die gewählte kann inzwischen eine andere sein)
    done_key = parent.step("kamera").get("key")
    preset_key = next((k for k in PRESETS if runner._key(parent, "kamera", effective(PRESETS[k], "flach")) == done_key),
                      parent.data["preset"])
    p = Project.create(root, clip, f"Stück {nr + 1} · {parent.data['name']}"[:80])
    p.data["preset"] = preset_key
    Runner(runner.rates_file)._run(p, preset_key, "pruefen")

    # Bilder des Stücks fortlaufend neu nummerieren, wie nach einem normalen Lauf
    old = sorted(n.split("/")[-1] for n in Runner._names(model))
    new = {n: f"f{i:04d}.jpg" for i, n in enumerate(old, 1)}
    colmap = p.dir / "colmap"
    for sub in ("bilder", "vorschau", "colmap/images/v0"):
        (p.dir / sub).mkdir(parents=True)
        for a, b in new.items():
            shutil.copy2(parent.dir / sub / a, p.dir / sub / b)
    shutil.copytree(model, colmap / "sparse" / "0")
    _renumber(colmap / "sparse" / "0" / "images.bin", {f"v0/{a}": f"v0/{b}" for a, b in new.items()})
    (colmap / "txt").mkdir()
    subprocess.run([tools.tool("colmap"), "model_converter", "--input_path", str(colmap / "sparse" / "0"), "--output_path",
                    str(colmap / "txt"), "--output_type", "TXT"], capture_output=True, creationflags=NO_WINDOW)

    frames = [{**e, "datei": new[e["datei"]], "zeit": round(e["zeit"] - t0, 3)}
              for e in parent.step("bilder")["result"]["frames"] if e["datei"] in new]
    (p.dir / "bilder" / "auswahl.json").write_text(json.dumps(frames, indent=1), encoding="utf-8")
    results = {"bilder": {**parent.step("bilder")["result"], "count": len(old), "frames": frames},
               "ansichten": {**parent.step("ansichten")["result"], "count": len(old)},
               "kamera": write_preview(p.dir, True, len(old))}
    preset = effective(PRESETS[preset_key], "flach")
    for s, result in results.items():
        p.update(s, status="done", progress=1.0, detail="", result=result, key=runner._key(p, s, preset), seconds=0,
                 finished=time.time(), eta=0)
    p.save()
    return p


def upgrade_preview(project: "Project") -> bool:
    """Aufnahmen aus älteren Ständen: Blickrichtung nachtragen, ohne neu zu rechnen."""
    f = project.dir / "vorschau_punkte.json"
    if not f.exists() or not (project.dir / "colmap" / "txt" / "images.txt").exists():
        return False
    if '"objektiv"' in f.read_text(encoding="utf-8")[-200:]:
        return False
    write_preview(project.dir, kind_of(project) == "flach", 0, tilted=kind_of(project) == "insv")
    return True
