"""Ein bewegter Moment im fertigen Splat: Jemand turnt vor einer stillstehenden Kamera, und Kugel stellt ihn in den Raum.

Der Raum ist schon bekannt (Schritt 1 bis 5), es fehlt nur die Person. Ablauf:

1. Leerer Ort: Über das ganze Video gemittelt (Median) verschwindet, was sich bewegt.
2. Standort: Wo in der fertigen Aufnahme stand die Kamera? (standort.py)
3. Bewegung: je Bild, was sich vom leeren Ort unterscheidet; das größte zusammenhängende Stück ist die Person.
4. Boden: Der Blick durch den tiefsten Punkt der Person trifft den Boden dort, wo sie steht. Im Sprung stimmt das nicht,
   da träfe er weit dahinter; dann gilt die gerade Linie zwischen Absprung und Landung.
5. Ausschneiden: je Bild ein Ausschnitt mit Durchsichtigkeit, als Karte aufrecht an diesen Platz gestellt.

Mit nur einer Kamera ist die Person von vorne echt. Ihre Rückseite hat niemand gefilmt: Dort sieht man die Vorderseite noch
einmal, und die Dicke ist nur aus dem Umriss geschätzt (relief). Gerechnet wird in den Einheiten der Aufnahme
(COLMAP kennt keine Meter); wie lang ein Meter ist, schätzen wir aus der Größe der Person.
"""
from __future__ import annotations

import abgleich  # noqa: F401  setzt OPENBLAS_NUM_THREADS vor numpy

import json
import os
import shutil
import subprocess
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import insv
import maske
import pipeline as pl
import standort
import tools

MAX_LENGTH, MAX_FPS = 20.0, 30  # Sekunden und Bilder je Sekunde, die höchstens gezeigt werden
PERSON = 1.7       # angenommene Größe einer stehenden Person in Metern
SAMPLES = 21       # so viele Bilder für den leeren Ort
CARD = 800         # höchstens so viele Bildpunkte hoch
RING = [(y, 0) for y in range(0, 360, 60)]


# --- Kamera ------------------------------------------------------------------------------------------------------
class Eye:
    """Wie das Bild einer Kamera Richtungen abbildet (x rechts, y unten, z vorne): Handy, 360°-Video oder Rohdatei."""

    def __init__(self, info: dict):
        self.kind, self.w, self.h, self.f = info["kind"], info["width"], info["height"], None
        self.lenses = insv.parse_offset(info["offset"], info.get("fenster")) if self.kind == "insv" else []

    def project(self, d: np.ndarray):
        """Richtungen (... x 3) -> Bildpunkt x, y (Bildpunktmitten bei .5) und ob die Kamera dorthin sieht."""
        if self.kind == "flach":
            z = np.where(d[..., 2] > 1e-6, d[..., 2], np.nan)
            x, y = d[..., 0] / z * self.f + self.w / 2, d[..., 1] / z * self.f + self.h / 2
            return x, y, (x >= 0) & (x <= self.w) & (y >= 0) & (y <= self.h)
        if self.kind == "360":
            x = (np.arctan2(d[..., 0], d[..., 2]) / (2 * np.pi) + 0.5) * self.w
            y = (np.arcsin(np.clip(d[..., 1] / np.linalg.norm(d, axis=-1), -1, 1)) / np.pi + 0.5) * self.h
            return x, y, np.ones(x.shape, bool)
        half = self.w // 2
        pick = np.argmax(np.stack([d @ lens.rot[:, 2] for lens in self.lenses]), axis=0)
        x, y, seen = np.zeros(pick.shape), np.zeros(pick.shape), np.zeros(pick.shape, bool)
        for i, lens in enumerate(self.lenses):
            u, v, ok = lens.project(d, half)
            m = pick == i
            x[m], y[m], seen[m] = u[m] + i * half, v[m], (ok & (u >= 0) & (u < half) & (v >= 0) & (v < self.h))[m]
        return x, y, seen

    def rays(self, w: int, h: int):
        """Blickrichtung jedes Bildpunktes im verkleinerten Bild (h x w x 3) und welche gelten."""
        x, y = np.meshgrid((np.arange(w) + 0.5) / w, (np.arange(h) + 0.5) / h)
        if self.kind == "flach":
            d = np.stack([(x - 0.5) * self.w / self.f, (y - 0.5) * self.h / self.f, np.ones_like(x)], -1)
            return d / np.linalg.norm(d, axis=-1, keepdims=True), np.ones(x.shape, bool)
        if self.kind == "360":
            lon, lat = (x * 2 - 1) * np.pi, (y - 0.5) * np.pi
            return np.stack([np.cos(lat) * np.sin(lon), np.sin(lat), np.cos(lat) * np.cos(lon)], -1), np.ones(x.shape, bool)
        # Rohdatei: Die Linsenformel kennt nur Richtung -> Bildpunkt, also umgekehrt aus einer dichten Tabelle ablesen
        half, out, ok = w // 2, np.zeros((h, w, 3)), np.zeros((h, w), bool)
        for i, lens in enumerate(self.lenses):
            theta = np.linspace(0, lens.limit, 400)
            line = np.stack([np.sin(theta), 0 * theta, np.cos(theta)], -1) @ lens.rot.T
            u, v, _ = lens.project(line, half)
            r = np.hypot(u - u[0], v - v[0])
            px, py = np.meshgrid(np.arange(half) + 0.5 - u[0], np.arange(h) + 0.5 - v[0])
            dist = np.hypot(px, py)
            a = np.interp(dist, r, theta)
            s = np.sin(a) / np.maximum(dist, 1e-9)
            d = np.stack([px * s, py * s, np.cos(a)], -1) @ lens.rot.T
            best = np.argmax(np.stack([d @ other.rot[:, 2] for other in self.lenses]), axis=0) == i
            out[:, i * half:(i + 1) * half], ok[:, i * half:(i + 1) * half] = d, (dist < r[-1] * 0.985) & best
        return out, ok

    def density(self) -> float:
        """Bildpunkte je Bogenmaß in der Mitte des Bildes."""
        if self.kind == "flach":
            return self.f
        return self.w / 2 / np.pi if self.kind == "360" else self.w / 2 / (2 * self.lenses[0].limit)


def sampler(x: np.ndarray, y: np.ndarray, w: int, h: int, wrap=False):
    """Bilder der Größe w x h an gebrochenen Stellen ablesen (bilinear). x, y: Bildpunktmitten bei .5. Liefert eine Funktion,
    damit mehrere Bilder an denselben Stellen nur einmal Rechenarbeit für die Stellen kosten."""
    x, y = np.nan_to_num(x) - 0.5, np.nan_to_num(y) - 0.5
    x0, y0 = np.floor(x).astype(np.int64), np.floor(y).astype(np.int64)
    fx, fy = (x - x0).astype(np.float32), (y - y0).astype(np.float32)
    xs = [i % w if wrap else np.clip(i, 0, w - 1) for i in (x0, x0 + 1)]
    ys = [np.clip(j, 0, h - 1) * w for j in (y0, y0 + 1)]
    parts = [((j + i).ravel(), (gy * gx).ravel()[:, None]) for j, gy in zip(ys, (1 - fy, fy)) for i, gx in zip(xs, (1 - fx, fx))]

    def read(img):
        flat = img.reshape(w * h, -1)
        out = np.zeros((x.size, flat.shape[1]), np.float32)
        if flat.dtype == np.uint8 and flat.shape[1] == 4:  # vier Farbwerte als eine Zahl holen ist viel schneller als einzeln
            whole = np.ascontiguousarray(flat).view(np.uint32).ravel()
            for at, weight in parts:
                out += np.take(whole, at).view(np.uint8).reshape(-1, 4) * weight
            return out.reshape(*x.shape, 4)[..., :3]
        for at, weight in parts:
            out += np.take(flat, at, axis=0) * weight
        return out.reshape(*x.shape, -1)
    return read


def sample(img: np.ndarray, x: np.ndarray, y: np.ndarray, wrap=False) -> np.ndarray:
    return sampler(x, y, img.shape[1], img.shape[0], wrap)(img)


def frames(video: pl.Project, info: dict, start: float, length: float, fps: float, w: int, h: int, check=lambda: None, depth=3):
    """Bilder eines Videoabschnitts nacheinander (h x w x depth, uint8; der vierte Wert ist nur Füllung)."""
    inputs, chain = pl.source(video, info, seek=start, length=length)
    size = "" if (w, h) == (info["width"], info["height"]) else f"scale={w}:{h}:flags=area,"
    p = subprocess.Popen([tools.tool("ffmpeg"), "-loglevel", "error", *inputs, "-filter_complex",
                          f"{chain}{pl.tonemap(info.get('hdr'))}fps={fps:.4f},{size}format={'rgb24' if depth == 3 else 'rgb0'}[o]", "-map", "[o]", "-f", "rawvideo", "-"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=pl.NO_WINDOW, bufsize=0)
    n = w * h * depth
    try:
        while True:
            check()
            buf = bytearray(n)
            view, got = memoryview(buf), 0
            while got < n and (k := p.stdout.readinto(view[got:])):
                got += k
            if got < n:
                return
            yield np.frombuffer(buf, np.uint8).reshape(h, w, depth)
    finally:
        p.kill()
        p.wait()


def parallel(work, items, workers=min(12, os.cpu_count() or 4)):
    """work auf alle Dinge anwenden, mehrere zugleich, Ergebnisse der Reihe nach. Holt nur so viel voraus, wie gerade nötig."""
    with ThreadPoolExecutor(workers) as pool:
        waiting = deque()
        for item in items:
            waiting.append(pool.submit(work, item))
            if len(waiting) > workers + 2:
                yield waiting.popleft().result()
        while waiting:
            yield waiting.popleft().result()


# --- 1 Der leere Ort -----------------------------------------------------------------------------------------------
def span(video: pl.Project, info: dict, check=lambda: None) -> tuple[float, float, float, float]:
    """Welcher Teil taugt? Liefert Anfang und Länge des Teils, in dem die Kamera still steht, und Anfang und Länge der Bewegung."""
    rate, w = 6.0, 160 if info["kind"] == "flach" else 320
    h = max(2, round(w * info["height"] / info["width"] / 2) * 2)
    img = np.stack(list(frames(video, info, 0, info["duration"], rate, w, h, check)) or [np.zeros((h, w, 3), np.uint8)]).astype(np.float32)
    if len(img) < 6:
        raise pl.StepError("Das Video ist zu kurz oder lässt sich nicht lesen.")
    img = img.mean(-1)
    img *= np.median(img) / np.maximum(np.median(img.reshape(len(img), -1), 1), 1)[:, None, None]  # Belichtung angleichen
    changed = np.abs(img - np.median(img, 0)) > 14
    share = changed.mean((1, 2))
    # Kamera angefasst oder verwackelt: Dann ändert sich fast überall etwas, nicht nur an einer Stelle
    ok = share < 0.35
    best, at = (0, 0), None
    for i, good in enumerate([*ok, False]):
        if good and at is None:
            at = i
        elif not good and at is not None:
            best, at = max(best, (i - at, at)), None
    n, a = best
    if n < 1.5 * rate or n < 0.3 * len(img):
        raise pl.StepError("Im Video bewegt sich fast das ganze Bild. Für einen Moment muss die Kamera stillstehen, am besten auf einem Stativ.")
    move = np.nonzero(share[a:a + n] > (0.002 if info["kind"] == "flach" else 0.0006))[0]  # bei 360° ist eine Person klein
    if len(move) < 3:
        raise pl.StepError("In diesem Video bewegt sich niemand.")
    # der längste Teil bis MAX_LENGTH mit der meisten Bewegung
    size = int(MAX_LENGTH * rate)
    first, last = move[0], move[-1] + 1
    if last - first > size:
        total = np.convolve(share[a + first:a + last], np.ones(size), "valid")
        first += int(total.argmax())
        last = first + size
    t0 = max(0.0, (a + first) / rate - 0.3)
    end = min((a + n) / rate, (a + last) / rate + 0.3, info["duration"])
    return a / rate, n / rate, t0, end - t0


def empty_place(video: pl.Project, info: dict, start: float, length: float, folder: Path, check=lambda: None) -> np.ndarray:
    """Der Ort ohne Person in voller Auflösung: Median aus Bildern, die über den stillen Teil verteilt sind."""
    w, h = info["width"], info["height"]
    raw = folder / "leer.roh"  # auf der Platte statt im Speicher: 21 Bilder einer Rohdatei sind über 1 GB
    n = 0
    with open(raw, "wb") as fh:
        for img in frames(video, info, start, length, (SAMPLES - 0.5) / length, w, h, check):
            fh.write(img.data)
            n += 1
    if n < 5:
        raw.unlink(missing_ok=True)
        raise pl.StepError("Das Video lässt sich nicht lesen (ffmpeg).")
    stack = np.memmap(raw, np.uint8, "r", shape=(n, h, w, 3))
    out = np.empty((h, w, 3), np.uint8)

    def rows(y):
        check()
        out[y:y + 32] = np.partition(np.array(stack[:, y:y + 32]), n // 2, axis=0)[n // 2]
    with ThreadPoolExecutor(os.cpu_count() or 4) as pool:
        list(pool.map(rows, range(0, h, 32)))
    del stack
    raw.unlink(missing_ok=True)
    return out


# --- 2 Standort ----------------------------------------------------------------------------------------------------
def stand(room: pl.Project, eye: Eye, empty: np.ndarray, folder: Path, run, progress=lambda f: None):
    """Lage der Kamera in der fertigen Aufnahme: R (Kamera <- Welt), Ort, Güte. Setzt bei einem Handyvideo eye.f."""
    pics = folder / "platte"
    shutil.rmtree(pics, ignore_errors=True)
    pics.mkdir(parents=True)
    grey = empty.astype(np.float32).mean(-1, keepdims=True)
    size = 900
    if eye.kind == "flach":
        k = min(1.0, 1600 / max(eye.w, eye.h))
        w, h = round(eye.w * k), round(eye.h * k)
        x, y = np.meshgrid((np.arange(w) + 0.5) / k, (np.arange(h) + 0.5) / k)
        (pics / "v0.png").write_bytes(maske.png(sample(grey, x, y)[..., 0].astype(np.uint8)))
        focals = [max(w, h) * q for q in (0.5, 0.6, 0.7, 0.8, 0.95, 1.1, 1.3, 1.6)]
    else:
        c = (np.arange(size) + 0.5) / size * 2 - 1
        x, y = np.meshgrid(c, c)
        d = np.stack([x, y, np.ones_like(x)], -1)
        for i, view in enumerate(RING):
            u, v, seen = eye.project(d @ insv.view_rotation(*view).T)
            (pics / f"v{i}.png").write_bytes(maske.png((sample(grey, u, v, eye.kind == "360")[..., 0] * seen).astype(np.uint8)))
        focals = (None,)
    db = folder / "platte.db"
    db.unlink(missing_ok=True)
    code = run([tools.tool("colmap"), "feature_extractor", "--database_path", str(db), "--image_path", str(pics),
                "--ImageReader.camera_model", "PINHOLE", "--ImageReader.single_camera", "1",
                "--SiftExtraction.max_num_features", "6144", "--FeatureExtraction.use_gpu", "0"])
    if code != 0:
        raise pl.StepError("COLMAP konnte keine Merkmale finden (feature_extractor).")
    progress(0.2)
    same = None
    if eye.kind == "flach":
        lens = json.loads((room.dir / "vorschau_punkte.json").read_text(encoding="utf-8")).get("objektiv")
        if pl.kind_of(room) == "flach" and lens and abs(lens[1] / lens[2] - eye.w / eye.h) < 0.02:
            same = lens[0] / lens[1] * w  # wohl dasselbe Handy

    def rays_for(name, uv, f):
        if eye.kind == "flach":
            return standort.pinhole(uv, f, w, h)
        return standort.pinhole(uv, size / 2, size, size) @ insv.view_rotation(*RING[int(name[1])]).T
    got = standort.find(standort.Scene(room.dir / "colmap"), db, rays_for, focals, same,
                        progress=lambda done, total: progress(0.2 + 0.6 * done / max(1, total)))
    shutil.rmtree(pics, ignore_errors=True)
    db.unlink(missing_ok=True)
    if not got:
        raise pl.StepError("Kugel erkennt den Ort nicht wieder. Das Video muss am selben Ort entstanden sein wie der Splat, bei ähnlichem "
                           "Licht, und genug vom Raum zeigen.")
    r, t, f, hits, miss = got
    if eye.kind == "flach":
        eye.f = f / k
    return r, -r.T @ t, {"treffer": hits, "abweichung_grad": round(miss, 3)}


# --- 3 Was sich bewegt -----------------------------------------------------------------------------------------------
def components(mask: np.ndarray) -> tuple[np.ndarray, int]:
    """Zusammenhängende Flächen nummerieren (1, 2, …; 0 = leer), Zeile für Zeile über Abschnitte."""
    h, w = mask.shape
    edge = np.diff(np.pad(mask, ((0, 0), (1, 1))).astype(np.int8), axis=1)
    ys, a = np.nonzero(edge == 1)
    b = np.nonzero(edge == -1)[1]
    parent = list(range(len(a)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    row = np.searchsorted(ys, np.arange(h + 1))
    for y in range(1, h):
        i, j = row[y - 1], row[y]
        while i < row[y] and j < row[y + 1]:
            if a[i] <= b[j] and a[j] <= b[i]:  # berühren sich, auch über Eck
                parent[root(i)] = root(j)
            if b[i] < b[j]:
                i += 1
            else:
                j += 1
    roots = [root(i) for i in range(len(a))]
    number = {r: n for n, r in enumerate(dict.fromkeys(roots), 1)}
    flat = np.zeros((h, w + 1), np.int32)
    for y, s, e, r in zip(ys, a, b, roots):
        flat[y, s:e] = number[r]
    return flat[:, :w], len(number)


def evidence(img: np.ndarray, empty: np.ndarray, ignore: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Wie sicher ein Bildpunkt nicht der leere Ort ist (0 = gleich, ab 1 = verschieden). Ein Schatten macht den Ort nur dunkler,
    ohne die Farbe zu ändern. Graue Kleidung sieht genauso aus, darum zwei Werte: einmal zählt solche Dunkelheit etwas, einmal
    fast nicht (für die Gegend um die Füße, wo Schatten liegt). ignore: Bereich, der beim Angleichen der Belichtung nicht zählt."""
    i, b = img.astype(np.float32), empty.astype(np.float32)
    use = (b.min(-1) > 12) & (b.max(-1) < 245) & (i.max(-1) < 250)
    if ignore is not None:
        use &= ~ignore
    if use[::3, ::3].sum() > 200:
        b = b * np.median((i[::3, ::3] + 1)[use[::3, ::3]] / (b[::3, ::3] + 1)[use[::3, ::3]], axis=0)
    bb = np.maximum((b * b).sum(-1), 300.0)
    k = (i * b).sum(-1) / bb  # wie viel heller oder dunkler
    colour = np.sqrt(((i - k[..., None] * b) ** 2).sum(-1))  # was an Farbe übrig bleibt
    size = np.sqrt(bb)
    lighter, darker = np.maximum(k - 1, 0) * size, np.maximum(1 - k, 0) * size
    shadow = np.minimum(darker, 0.45 * size)
    clear = (colour / 20) ** 2 + (lighter / 34) ** 2 + ((darker - shadow) / 22) ** 2
    return np.sqrt(clear + (shadow / 110) ** 2), np.sqrt(clear + (shadow / 280) ** 2)


def _soft(a: np.ndarray, r: int) -> np.ndarray:
    """Mittelwert im Quadrat mit Radius r."""
    if r < 1:
        return a
    a = a.astype(np.float32, copy=False)
    for axis in (0, 1):  # erst senkrecht, dann waagerecht, je als Differenz laufender Summen
        n = a.shape[axis]
        run = np.empty((n + 1, a.shape[1]) if axis == 0 else (a.shape[0], n + 1), np.float32)
        lo, hi = np.maximum(np.arange(n) - r, 0), np.minimum(np.arange(n) + r + 1, n)
        if axis == 0:
            run[0] = 0
            np.cumsum(a, 0, out=run[1:])
            a = (run[hi] - run[lo]) / (hi - lo)[:, None].astype(np.float32)
        else:
            run[:, 0] = 0
            np.cumsum(a, 1, out=run[:, 1:])
            a = (np.take(run, hi, 1) - np.take(run, lo, 1)) / (hi - lo).astype(np.float32)
    return a


def pieces(ev: np.ndarray, floor_ev: np.ndarray) -> tuple[np.ndarray, list]:
    """Zusammenhängende Stücke eines Bildes, die nicht zum leeren Ort gehören: Karte der Nummern und je Stück
    (Nummer, Fläche, Kasten). Reine Schatten sind schon weg."""
    mask = _soft(np.minimum(ev, 2.0), 1) > 0.75
    mask = _soft(mask.astype(np.float32), 1) > 0.34  # kleine Lücken schließen
    label, n = components(mask)
    area = np.bincount(label.ravel(), minlength=n + 1)
    solid = np.bincount(label.ravel(), weights=(floor_ev > 0.75).ravel(), minlength=n + 1)
    out = []
    for k in np.nonzero((area > max(6, 0.00002 * mask.size)) & (solid > 0.3 * area))[0]:
        if k:
            out.append(int(k))
    ys, xs = np.nonzero(label)
    ks = label[ys, xs]
    box = np.zeros((n + 1, 4), int)
    box[:, ::2] = 10 ** 6
    np.minimum.at(box[:, 0], ks, ys), np.maximum.at(box[:, 1], ks, ys), np.minimum.at(box[:, 2], ks, xs), np.maximum.at(box[:, 3], ks, xs)
    return label, [(k, int(area[k]), box[k]) for k in out]


def person(label: np.ndarray, found: list, last: np.ndarray | None) -> np.ndarray | None:
    """Die Person: das größte Stück (bevorzugt dort, wo sie eben war) samt nahen Teilen."""
    if not found:
        return None
    before = np.bincount(label[last], minlength=label.max() + 1) if last is not None else np.zeros(label.max() + 1)
    main, area, (y0, y1, x0, x1) = max(found, key=lambda p: p[1] + 3 * before[p[0]])
    if area < 0.0004 * label.size:
        return None
    grow = 0.12 * max(y1 - y0, x1 - x0) + 1
    # Fuß oder Hand, durch einen Streifen Hintergrund getrennt, gehört dazu
    keep = [k for k, n, b in found if k == main or n > 0.02 * area and b[1] > y0 - grow and b[0] < y1 + grow
            and b[3] > x0 - grow and b[2] < x1 + grow]
    return np.isin(label, keep)


# --- 4 Boden und Weg ------------------------------------------------------------------------------------------------
def scene_points(room: pl.Project) -> np.ndarray:
    """Dichte Punkte der Oberflächen: die Mitten der deckenden Splats, sonst die Punkte aus COLMAP."""
    ply = room.dir / "splat" / "ergebnis.ply"
    if ply.exists():
        with open(ply, "rb") as fh:
            head = b""
            while b"end_header" not in head and len(head) < 20000:
                head += fh.readline()
            at = fh.tell()
        text = head.decode("latin-1")
        names = [line.split()[2] for line in text.splitlines() if line.startswith("property float")]
        if "opacity" in names and "binary_little_endian" in text:
            count = int(text.split("element vertex ")[1].split()[0])
            data = np.memmap(ply, np.float32, "r", at, (count, len(names)))
            xyz = np.array(data[:, [names.index(c) for c in "xyz"]], float)
            return xyz[(data[:, names.index("opacity")] > 0) & np.isfinite(xyz).all(1)]
    return np.array(list(standort.read_points(room.dir / "colmap" / "sparse" / "0").values()))


def ground(points: np.ndarray, eye: np.ndarray, up: np.ndarray, feet: np.ndarray, seed=0) -> tuple[np.ndarray, float] | None:
    """Ebene (Normale n, Abstand c mit n·x = c), auf der die Person steht. feet: Blickrichtungen zu ihren tiefsten Punkten."""
    v = points - eye
    dist = np.linalg.norm(v, axis=1)
    v = (v / np.maximum(dist, 1e-9)[:, None]).astype(np.float32)
    low = v @ up < -0.02
    near = np.nonzero(low)[0][(v[low] @ feet[:: max(1, len(feet) // 40)].T.astype(np.float32)).max(1) > np.cos(np.radians(3))]
    if len(near) < 30:
        return None
    rng = np.random.default_rng(seed)
    if len(near) > 20000:
        near = rng.choice(near, 20000, replace=False)
    p, tol = points[near], 0.012 * np.median(dist[near])
    best = (0, None)
    for _ in range(400):
        a, b, c = p[rng.choice(len(p), 3, replace=False)]
        n = np.cross(b - a, c - a)
        size = np.linalg.norm(n)
        if size < 1e-12:
            continue
        n = n / size * np.sign(n @ up or 1)
        if n @ up < np.cos(np.radians(30)):
            continue
        hits = int((np.abs(p @ n - n @ a) < tol).sum())
        if hits > best[0]:
            best = (hits, (n, n @ a))
    if not best[1]:
        return None
    n, c = best[1]
    for _ in range(5):
        q = p[np.abs(p @ n - c) < 1.5 * tol]
        m = q.mean(0)
        n2 = np.linalg.svd(q - m, full_matrices=False)[2][2]
        n = n2 * np.sign(n2 @ up)
        c = float(n @ m)
    return (n, c) if n @ up > np.cos(np.radians(35)) else None


def chords(d: np.ndarray, valid: np.ndarray, fps: float, slack: float, longest=1.1) -> np.ndarray:
    """Entfernung je Bild ohne Sprünge. In der Luft trifft der Blick unter den Füßen hindurch den Boden weit dahinter, die Entfernung
    scheint kurz größer. Die gerade Linie von vorher nach nachher (höchstens longest Sekunden) ist dann die richtige."""
    n = len(d)
    known = np.nonzero(valid)[0]
    if not len(known):
        return d
    base = np.interp(np.arange(n), known, d[known])
    reach, line = int(longest * fps), base.copy()
    for a in range(n):
        for b in range(a + 2, min(n, a + reach + 1)):
            k = np.arange(a + 1, b)
            line[k] = np.minimum(line[k], base[a] + (base[b] - base[a]) * (k - a) / (b - a))
    air = base - line > slack
    # Rand der Flugphase mitnehmen: Beim Abheben ist der Fehler noch klein
    for _ in range(max(1, round(0.06 * fps))):
        air[1:] |= air[:-1] & (base[1:] - line[1:] > slack / 6)
        air[:-1] |= air[1:] & (base[:-1] - line[:-1] > slack / 6)
    firm = np.nonzero(~air)[0]
    return np.interp(np.arange(n), firm, base[firm]) if len(firm) else line


def smooth(a: np.ndarray, sigma: float) -> np.ndarray:
    """Über die Zeit glätten (Gauß); am Rand wird gespiegelt, damit Anfang und Ende nicht hängen bleiben."""
    r = max(1, int(3 * sigma))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / max(sigma, 1e-3)) ** 2)
    k /= k.sum()
    a2 = np.asarray(a, float).reshape(len(a), -1)
    r = min(r, len(a2) - 1)
    k = k[len(k) // 2 - r: len(k) // 2 + r + 1] / k[len(k) // 2 - r: len(k) // 2 + r + 1].sum()
    padded = np.concatenate([2 * a2[:1] - a2[r:0:-1], a2, 2 * a2[-1:] - a2[-2:-r - 2:-1]])
    return np.stack([np.convolve(c, k, "valid") for c in padded.T], 1).reshape(np.shape(a))


# --- 5 Ausschneiden -------------------------------------------------------------------------------------------------
def matte(img: np.ndarray, empty: np.ndarray, rough: np.ndarray, height: float, feet=0.0) -> tuple[np.ndarray, np.ndarray]:
    """Weiche Kante: Deckung 0..1 und die Farbe der Person ohne den durchscheinenden Hintergrund.
    rough: grobe Maske 0..1 (aus dem kleinen Bild), height: Höhe der Person in Bildpunkten, feet: 1 wo Schatten liegen kann."""
    body, floor = evidence(img, empty, rough > 0.05)
    ev = body + (floor - body) * feet
    r = max(1, round(height / 260))
    ev = _soft(np.minimum(ev, 2.5), r)
    a = np.clip((ev - 0.45) / 0.5, 0, 1) * np.clip(rough * 3, 0, 1)
    # Löcher im Inneren (Kleidung in der Farbe der Wand) schließen: dort, wo ringsum fast alles Person ist
    big = max(2, round(height / 40))
    a = np.maximum(a, np.clip((_soft(a, big) - 0.62) / 0.2, 0, 1))
    # Kante an die des Bildes anlegen (geführter Filter mit dem Unterschied zum leeren Ort als Vorlage)
    g = np.abs(img - empty).mean(-1) / 64
    r2 = max(2, round(height / 110))
    mg, ma = _soft(g, r2), _soft(a, r2)
    k = (_soft(g * a, r2) - mg * ma) / (_soft(g * g, r2) - mg * mg + 0.004)
    fine = _soft(k, r2) * g + _soft(ma - k * mg, r2)
    core = _soft(a, r2) > 0.97
    a = np.where(core, 1, np.clip((fine - 0.12) / 0.76, 0, 1)) * (_soft((a > 0.5).astype(np.float32), r2) > 0.02)
    # Am Rand mischt sich der Hintergrund in die Farbe. Dort gilt die Farbe der nächsten Stellen, die ganz zur Person gehören
    solid = (a > 0.97).astype(np.float32)
    inside = _soft(solid, r2)
    solid *= inside > 0.8
    weight = _soft(_soft(solid, r2), r2)
    spread = np.stack([_soft(_soft(img[..., c] * solid, r2), r2) for c in range(3)], -1) / np.maximum(weight, 1e-4)[..., None]
    mix = (np.clip((1 - inside) * 3, 0, 1) * (weight > 0.002))[..., None]
    return a, np.clip(img * (1 - mix) + spread * mix, 0, 255)


def relief(alpha: np.ndarray, rounds=220) -> np.ndarray:
    """Wölbung aus dem Umriss, wie ein aufgeblasener Luftballon: in der Mitte breiter Teile dick, am Rand null. In Bildpunkten.
    (Löst Δh = -4 mit h = 0 außerhalb; bei einem Streifen ist √(h/2) dann genau ein Halbkreis.) Am Rand steigt sie höchstens
    mit 45° an, sonst klafft zwischen Vorder- und Rückseite ein Spalt."""
    inside = np.pad(alpha > 0.5, 1)
    h = inside.astype(np.float32)
    for _ in range(rounds):
        h[1:-1, 1:-1] = (h[:-2, 1:-1] + h[2:, 1:-1] + h[1:-1, :-2] + h[1:-1, 2:]) / 4 + 1
        h *= inside
    gy, gx = np.gradient(h / 2)
    edge = h / 2 / np.maximum(np.hypot(gx, gy), 1e-3)  # ungefährer Abstand vom Rand
    return np.minimum(0.65 * np.sqrt(h / 2), edge)[1:-1, 1:-1]  # 0,65: Körper sind flacher als breit


def build(room: pl.Project, video: pl.Project, out: Path, run, progress, check=lambda: None) -> dict:
    """Alles zusammen. room: fertige Aufnahme; video: Projekt mit dem geprüften Video der Person; out: Zielordner.
    run(cmd) startet ein Werkzeug, progress(Anteil, Text) meldet den Stand. Schreibt person.bin und person.json."""
    info = video.step("pruefen")["result"]
    eye = Eye(info)
    out.mkdir(parents=True, exist_ok=True)

    progress(0.0, "Prüfen, ob die Kamera stillsteht")
    still, still_len, t0, length = span(video, info, check)
    progress(0.08, "Den leeren Ort herausrechnen")
    empty = empty_place(video, info, still, still_len, out, check)
    progress(0.2, "Den Standort der Kamera im Splat suchen")
    r, pos, quality = stand(room, eye, empty, out, run, lambda f: (check(), progress(0.2 + 0.3 * f, "Den Standort der Kamera im Splat suchen")))

    up = np.array(json.loads((room.dir / "vorschau_punkte.json").read_text(encoding="utf-8"))["oben"], float)
    up /= np.linalg.norm(up)
    fps = min(MAX_FPS, info["fps"])
    # kleines Bild zum Finden der Person
    k = min(1.0, (640 if eye.kind == "flach" else 1440) / eye.w)
    sw, sh = int(eye.w * k) // 2 * 2, int(eye.h * k) // 2 * 2
    d, seen = eye.rays(sw, sh)
    world = d @ r  # Welt <- Kamera ist R^T, als Zeilenvektoren also @ R
    small = np.empty((sh, sw, 3), np.uint8)
    step_y, step_x = eye.h / sh, eye.w / sw
    ys = (np.arange(int(np.ceil(step_y))) * step_y / np.ceil(step_y))
    acc = np.zeros((sh, sw, 3), np.float32)
    for oy in ys:  # verkleinern durch Mitteln
        for ox in ys:
            acc += empty[np.minimum((np.arange(sh) * step_y + oy).astype(int), eye.h - 1)][:, np.minimum((np.arange(sw) * step_x + ox).astype(int), eye.w - 1)]
    small[:] = acc / len(ys) ** 2

    slope = (world @ up) / np.maximum(np.linalg.norm(world - (world @ up)[..., None] * up, axis=-1), 1e-6)
    total = max(1, round(length * fps))
    masks, last = [], None

    def find(img):
        ev, floor = evidence(img, small)
        return pieces(ev * seen, floor * seen), floor > 0.75
    for n, ((label, found), solid) in enumerate(parallel(find, frames(video, info, t0, length, fps, sw, sh, check))):
        last = person(label, found, last)
        if last is not None and last.any():  # unten an den Füßen nur, was sicher kein Schatten ist
            lo, hi = np.percentile(slope[last], [0.5, 99.5])
            last = last & (solid | (slope > lo + 0.2 * (hi - lo)))
        masks.append(last)
        progress(0.5 + 0.12 * min(1, n / total), f"Der Bewegung folgen: Bild {n + 1} von {total}")
    have = np.array([m is not None for m in masks])
    if have.sum() < max(4, 0.15 * len(masks)):
        raise pl.StepError("In diesem Video lässt sich niemand vom Hintergrund unterscheiden. Hilft: mehr Licht, andere Kleidung, keine wehenden Blätter.")
    a, b = np.nonzero(have)[0][[0, -1]]
    masks, t0 = masks[a:b + 1], t0 + a / fps
    for i in range(1, len(masks)):  # einzelne Lücken: Umriss vom Bild davor
        if masks[i] is None:
            masks[i] = masks[i - 1]

    # Waagerechte Richtung jedes Bildpunktes, bezogen auf eine Mitte, damit der Winkel nicht umspringt
    middle = np.mean([world[m].mean(0) for m in masks], 0)
    fwd = middle - (middle @ up) * up
    fwd /= np.linalg.norm(fwd)
    right = np.cross(fwd, up)  # rechtshändig (COLMAP): vorne x oben zeigt nach rechts
    side = np.arctan2(world @ right, world @ fwd)
    az, low, high, foot, cut = [], [], [], [], []
    rim = np.zeros((sh, sw), bool)
    if eye.kind == "flach":
        rim[-2:], rim[:, :2], rim[:, -2:] = True, True, True
    for m in masks:
        s, w = slope[m], side[m]
        lo, hi = np.percentile(s, [0.7, 99.6])
        near = np.abs(s - lo) < 0.04 * (hi - lo) + 1e-6
        az.append(np.median(w))
        low.append(lo)
        high.append(hi)
        foot.append(np.median(w[near]))
        cut.append((m & rim)[-2:].any())  # Füße unten aus dem Bild
    az, low, high, foot, cut = map(np.array, (az, low, high, foot, cut))
    progress(0.63, "Den Boden unter der Person suchen")
    rays = np.cos(foot)[:, None] * fwd + np.sin(foot)[:, None] * right + low[:, None] * up
    good = ~cut & (low < -0.03)
    if good.sum() < 3:
        raise pl.StepError("Die Füße sind nie im Bild. Kugel braucht sie, um zu wissen, wo die Person steht.")
    unit = rays / np.linalg.norm(rays, axis=1, keepdims=True)
    plane = ground(scene_points(room), pos, up, unit[good])
    if not plane:
        raise pl.StepError("Unter der Person hat der Splat keinen Boden. Beim Filmen des leeren Ortes auch den Boden zeigen.")
    n, c = plane
    height = c - n @ pos  # negativ: Boden liegt unter der Kamera
    along = rays @ n
    dist = np.where(along < -1e-3, height / np.minimum(along, -1e-3), np.inf)
    good &= np.isfinite(dist) & (dist > 0)
    good &= dist < 6 * np.median(dist[good])
    size = np.percentile(((high - low) * dist)[good], 60)  # so groß ist die Person, meist steht oder läuft sie
    metre = size / PERSON
    near = chords(dist, good, fps, 0.12 * size)
    near = near + 0.04 * size  # gemessen ist die vordere Kante des Fußes, die Person steht knapp dahinter
    place = near[:, None] * (np.cos(az)[:, None] * fwd + np.sin(az)[:, None] * right)
    place = smooth(place, 0.1 * fps)
    near, az = np.linalg.norm(place, axis=1), np.arctan2(place @ right, place @ fwd)

    # Karte: für alle Bilder gleich groß, in der Mitte die Person
    left, rightmost, bottom, top = [], [], [], []
    for m, a0, dd in zip(masks, az, near):
        w = np.tan(np.clip(side[m] - a0, -1.2, 1.2))
        s = slope[m] / np.cos(np.clip(side[m] - a0, -1.2, 1.2))
        left.append(w.min() * dd); rightmost.append(w.max() * dd); bottom.append(s.min() * dd); top.append(s.max() * dd)
    left, rightmost, bottom, top = map(np.array, (left, rightmost, bottom, top))
    margin = 0.06 * size
    wide = min(float(np.max(rightmost - left)), 2.6 * size) + 2 * margin
    tall = min(float(np.max(top - bottom)), 1.8 * size) + 2 * margin
    cx, cy = smooth((left + rightmost) / 2, 0.05 * fps), smooth((bottom + top) / 2, 0.05 * fps)
    px = min(CARD / tall, eye.density() / np.percentile(near, 10), 1200 / wide)
    ch, cw = max(64, int(tall * px) // 8 * 8), max(64, int(wide * px) // 8 * 8)
    # Unter jeder Karte ein Streifen mit der Wölbung als Graubild, ein Viertel so groß. Weiß = thick dick
    rh, rw, thick = ch // 4, cw // 4, 0.15 * size

    gx, gy = np.meshgrid(((np.arange(cw) + 0.5) / cw - 0.5) * wide, (0.5 - (np.arange(ch) + 0.5) / ch) * tall)
    ahead = np.cos(az)[:, None] * fwd + np.sin(az)[:, None] * right
    across = -np.sin(az)[:, None] * fwd + np.cos(az)[:, None] * right

    empty4 = np.dstack([empty, np.zeros((eye.h, eye.w, 1), np.uint8)])

    def cutout(job):
        i, img = job
        # nur rund um die Person rechnen, der Rest der Karte bleibt leer
        pad = 0.05 * size
        x0, x1 = np.searchsorted(gx[0] + cx[i], [left[i] - pad, rightmost[i] + pad])
        y0, y1 = np.searchsorted(-(gy[:, 0] + cy[i]), [-(top[i] + pad), -(bottom[i] - pad)])
        part = np.s_[y0:max(y1, y0 + 2), x0:max(x1, x0 + 2)]
        x, y = gx[part] + cx[i], gy[part] + cy[i]
        v = near[i] * ahead[i] + x[..., None] * across[i] + y[..., None] * up
        u, w, ok = eye.project(v @ r.T)
        wrap = eye.kind == "360"
        read = sampler(u, w, eye.w, eye.h, wrap)
        rough = sample(_soft(masks[i].astype(np.float32), 2)[..., None], u / step_x, w / step_y, wrap)[..., 0]
        feet = np.clip((bottom[i] + 0.2 * size - y) / (0.05 * size), 0, 1)
        alpha, colour = matte(read(img), read(empty4), rough, size * px, feet)
        card = np.zeros((ch + rh, cw, 4), np.uint8)
        card[part] = np.concatenate([colour, (alpha * ok * 255)[..., None]], -1)
        shape = card[:ch, :, 3].reshape(rh, 4, rw, 4).mean((1, 3)) / 255
        bulge = relief(shape) * tall / rh / thick
        card[ch:, :, 3] = 255  # sonst verwirft WebP die Farbe
        card[ch:, :rw, :3] = np.clip(bulge * 255, 0, 255)[..., None]
        return card.tobytes()

    cards = out / "karten"
    shutil.rmtree(cards, ignore_errors=True)
    cards.mkdir()
    # mehrere Packer nebeneinander, jeder bekommt reihum ein Bild
    packers = [subprocess.Popen([tools.tool("ffmpeg"), "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{cw}x{ch + rh}", "-r", "25",
                                 "-i", "-", "-c:v", "libwebp", "-quality", "82", "-compression_level", "2", "-f", "image2", str(cards / f"p{k}_%05d.webp")],
                                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=pl.NO_WINDOW) for k in range(4)]
    try:
        clip = frames(video, info, t0, len(masks) / fps + 0.1, fps, eye.w, eye.h, check, 4)
        for j, card in enumerate(parallel(cutout, zip(range(len(masks)), clip))):
            packers[j % 4].stdin.write(card)
            progress(0.66 + 0.32 * (j + 1) / len(masks), f"Ausschneiden: Bild {j + 1} von {len(masks)}")
        for p in packers:
            p.stdin.close()
        for p in packers:
            p.wait()
    finally:
        for p in packers:
            if p.poll() is None:
                p.kill()
    files = sorted(cards.glob("*.webp"), key=lambda f: (f.stem.split("_")[1], f.stem))
    if not files:
        raise pl.StepError("Die Person ließ sich nicht ausschneiden (ffmpeg).")
    starts = [0]
    with open(out / "person.bin", "wb") as fh:
        for f in files:
            starts.append(starts[-1] + fh.write(f.read_bytes()))
    shutil.rmtree(cards, ignore_errors=True)
    count = len(files)
    centre = pos + near[:, None] * ahead + cx[:, None] * across + cy[:, None] * up
    floor = pos + near[:, None] * ahead  # senkrecht unter der Person, auf dem Boden
    floor += ((c - floor @ n) / (n @ up))[:, None] * up

    def short(a):
        return np.round(a, 5).tolist()
    data = {"fps": round(fps, 3), "bilder": count, "bild": [cw, ch], "streifen": rh, "dicke": round(float(thick), 5), "karte": [round(wide, 5), round(tall, 5)], "stellen": starts,
            "mitte": short(centre[:count]), "rechts": short(across[:count]), "boden": short(floor[:count]), "oben": short(up),
            "meter": round(float(metre), 5), "groesse": round(float(size), 5),
            "kamera": {"ort": short(pos), "blick": short(r[2]), "unten": short(r[1]), "brennweite": eye.f and round(eye.f, 1), "bild": [eye.w, eye.h]}}
    (out / "person.json").write_text(json.dumps(data), encoding="utf-8")
    return {"bilder": count, "dauer": round(count / fps, 2), "von": round(float(t0), 2), "fps": round(fps, 2), "mb": round(starts[-1] / 1e6, 1), **quality}
