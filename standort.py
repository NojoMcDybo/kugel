"""Wo stand diese Kamera? Findet den Standort neuer Bilder in einer fertigen Aufnahme.

COLMAP kennt nach Schritt 4 viele Punkte im Raum und weiß, wie sie in den alten Bildern aussahen. Ein neues Bild wird mit den
alten verglichen (wie in abgleich.py); jeder Treffer sagt: In diese Richtung liegt jener Punkt. Aus drei solchen Richtungen
folgt ein Standort (P3P), der mit den meisten Treffern gewinnt (RANSAC) und wird dann mit allen passenden verfeinert.

Gerechnet wird mit Blickrichtungen statt Bildpunkten. So zählen alle Ansichten eines 360°-Bildes zusammen als eine Kamera.
"""
from __future__ import annotations

import abgleich  # setzt OPENBLAS_NUM_THREADS vor numpy

import os
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

MAX_ERROR = np.radians(0.5)  # so weit darf ein passender Punkt neben seiner Blickrichtung liegen
MIN_HITS = 25
LIKELY = 24  # so viele alte Bilder je neuem Bild werden ganz verglichen


# --- Die fertige Aufnahme lesen ----------------------------------------------------------------------------------
def read_points(model: Path) -> dict[int, tuple]:
    """points3D.bin: Nummer -> Ort."""
    b, out, o = (model / "points3D.bin").read_bytes(), {}, 8
    for _ in range(struct.unpack_from("<Q", b)[0]):
        i, x, y, z = struct.unpack_from("<Q3d", b, o)
        out[i] = (x, y, z)
        o += 51 + 8 * struct.unpack_from("<Q", b, o + 43)[0]
    return out


def read_seen(model: Path) -> dict[str, np.ndarray]:
    """images.bin: Bildname -> je Merkmal die Nummer seines Punktes im Raum (-1: keiner)."""
    b, out, o = (model / "images.bin").read_bytes(), {}, 8
    for _ in range(struct.unpack_from("<Q", b)[0]):
        end = b.index(b"\0", o + 64)
        n = struct.unpack_from("<Q", b, end + 1)[0]
        rec = np.frombuffer(b, np.dtype([("xy", "<f8", 2), ("p", "<i8")]), n, end + 9)
        out[b[o + 64:end].decode()] = rec["p"].copy()
        o = end + 9 + 24 * n
    return out


def _features(db: Path) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Name -> (Merkmale, Keypoints) aus einer COLMAP-Datenbank."""
    c = sqlite3.connect(db)
    try:
        names = dict(c.execute("select image_id, name from images"))
        keys = {i: np.frombuffer(b, np.float32).reshape(r, k) for i, r, k, b in
                c.execute("select image_id, rows, cols, data from keypoints") if r}
        return {names[i]: (np.frombuffer(b, np.uint8).reshape(r, k), keys[i]) for i, r, k, b in
                c.execute("select image_id, rows, cols, data from descriptors") if r and i in keys}
    finally:
        c.close()


class Scene:
    """Punkte einer fertigen Aufnahme und wie sie aussehen (colmap/ eines Projekts nach Schritt 4)."""

    def __init__(self, colmap: Path):
        model = colmap / "sparse" / "0"
        self.points, self.seen = read_points(model), read_seen(model)
        self.old = {n: f for n, f in _features(colmap / "database.db").items() if n in self.seen}

    def matches(self, new: dict, progress=lambda done, total: None) -> dict[str, tuple]:
        """Neue Bilder (Name -> Merkmale, Keypoints) mit allen alten vergleichen. Liefert je Bild die Nummern der Merkmale (n),
        die Orte im Raum dazu (n x 3) und je altem Bild, welche davon es bestätigt (Liste von Nummern).
        Falsche sind noch dabei, vor allem bei Mustern, die sich wiederholen."""
        points, seen = self.points, self.seen

        def small(f):
            return abgleich._unit(f[0][np.argsort(-abgleich._scale(f[1]), kind="stable")[:abgleich.PROBE]])
        few_old, few_new = {n: small(f) for n, f in self.old.items()}, {n: small(f) for n, f in new.items()}
        jobs, out = [(a, b) for a in new for b in self.old], {}
        votes: dict[str, dict] = {n: {} for n in new}
        pairs: dict[str, list] = {n: [] for n in new}
        with ThreadPoolExecutor(os.cpu_count() or 4) as pool:
            hits = list(pool.map(lambda j: len(abgleich.match(few_new[j[0]], few_old[j[1]])), jobs, chunksize=16))
            # Es genügen die ähnlichsten alten Bilder; ist der Standort erst ungefähr bekannt, findet guided den Rest
            ranked = sorted(zip(hits, jobs), key=lambda e: -e[0])
            jobs = [j for a in new for n, j in [e for e in ranked if e[1][0] == a][:LIKELY] if n >= abgleich.PROBE_HITS]
            full = pool.map(lambda j: abgleich.match(abgleich._unit(new[j[0]][0]), abgleich._unit(self.old[j[1]][0])), jobs)
            for k, ((a, b), m) in enumerate(zip(jobs, full), 1):
                pairs[a].append([(int(i), int(p)) for i, p in zip(m[:, 0], seen[b][m[:, 1]]) if p >= 0 and int(p) in points])
                for hit in pairs[a][-1]:
                    votes[a][hit] = votes[a].get(hit, 0) + 1
                progress(k, len(jobs))
        for name, v in votes.items():
            best: dict[int, tuple[int, int]] = {}  # je Merkmal der Punkt, den die meisten alten Bilder nennen
            for (i, p), n in v.items():
                if n > best.get(i, (0, 0))[0]:
                    best[i] = (n, p)
            idx = sorted(best)
            place = {(i, best[i][1]): n for n, i in enumerate(idx)}
            groups = [np.array([place[h] for h in hits if h in place], int) for hits in pairs[name]]
            out[name] = (np.array(idx, int), np.array([points[best[i][1]] for i in idx]).reshape(-1, 3), groups)
        return out

    def looks(self) -> tuple[np.ndarray, np.ndarray]:
        """Orte aller Punkte (n x 3) und ihr mittleres Aussehen (n x 128, Einheitsvektoren)."""
        ids = {p: n for n, p in enumerate(self.points)}
        look = np.zeros((len(ids), 128), np.float32)
        for name, (d, _) in self.old.items():
            at = np.nonzero(self.seen[name] >= 0)[0]
            np.add.at(look, [ids[int(p)] for p in self.seen[name][at]], abgleich._unit(d[at]))
        return np.array(list(self.points.values())), look / np.maximum(np.linalg.norm(look, axis=1, keepdims=True), 1e-9)


def guided(r, t, rays, looks, xyz, look, radius=np.radians(1.2)):
    """Zweiter Abgleich, wenn der Standort ungefähr bekannt ist: Jedes Merkmal muss nur noch gegen die Punkte gewinnen, die dort
    im Bild liegen müssten. Das findet viel mehr richtige Treffer. Liefert (Merkmal, Punkt) als n x 2."""
    p = xyz @ r.T + t
    p = (p / np.maximum(np.linalg.norm(p, axis=1, keepdims=True), 1e-9)).astype(np.float32)
    visible = np.nonzero((p @ rays.T.astype(np.float32)[:, ::7]).max(1) > np.cos(np.radians(8)))[0]
    p, seen_look, near = p[visible], look[visible], np.cos(radius)

    def block(at):
        s = looks[at:at + 256] @ seen_look.T
        s[(rays[at:at + 256].astype(np.float32) @ p.T) < near] = -1
        row = np.arange(len(s))
        j = s.argmax(1)
        first = s[row, j].copy()
        # der zweitbeste zählt nur, wenn er woanders liegt: dicht benachbarte Punkte sind oft derselbe
        s[(p[j] @ p.T) > np.cos(radius / 6)] = -1
        second = s.max(1)
        good = (np.arccos(np.clip(first, -1, 1)) < abgleich.MAX_ANGLE) & (
            np.arccos(np.clip(first, -1, 1)) < 0.85 * np.arccos(np.clip(second, -1, 1)))
        return [(at + i, visible[j[i]], first[i]) for i in np.nonzero(good)[0]]
    with ThreadPoolExecutor(os.cpu_count() or 4) as pool:
        out = [hit for part in pool.map(block, range(0, len(rays), 256)) for hit in part]
    best = {}  # je Punkt nur das ähnlichste Merkmal
    for i, k, v in out:
        if v > best.get(k, (0, 0))[0]:
            best[k] = (v, i)
    return np.array([(i, k) for k, (_, i) in best.items()], int).reshape(-1, 2)


# --- Standort aus Blickrichtungen ---------------------------------------------------------------------------------
def p3p(b: np.ndarray, x: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Alle Lagen (R, t) mit b_i parallel zu R x_i + t für drei Punkte (Grunert). b: Einheitsvektoren 3 x 3, x: Orte 3 x 3."""
    a2, b2, c2 = ((x[1] - x[2]) ** 2).sum(), ((x[0] - x[2]) ** 2).sum(), ((x[0] - x[1]) ** 2).sum()
    if min(a2, b2, c2) < 1e-12:
        return []
    ca, cb, cg = b[1] @ b[2], b[0] @ b[2], b[0] @ b[1]
    q, r, s = (a2 - c2) / b2, (a2 + c2) / b2, c2 / b2
    poly = [(q - 1) ** 2 - 4 * s * ca ** 2,
            4 * (q * (1 - q) * cb - (1 - r) * ca * cg + 2 * s * ca ** 2 * cb),
            2 * (q ** 2 - 1 + 2 * q ** 2 * cb ** 2 + 2 * (1 - s) * ca ** 2 - 4 * r * ca * cb * cg + 2 * (1 - a2 / b2) * cg ** 2),
            4 * (-q * (1 + q) * cb + 2 * a2 / b2 * cg ** 2 * cb - (1 - r) * ca * cg),
            (1 + q) ** 2 - 4 * a2 / b2 * cg ** 2]
    out = []
    for v in np.roots(poly):
        if abs(v.imag) > 1e-6 or v.real <= 0 or abs(cg - v.real * ca) < 1e-9:
            continue
        v = v.real
        u = ((q - 1) * v * v - 2 * q * cb * v + 1 + q) / (2 * (cg - v * ca))
        s1 = b2 / (1 + v * v - 2 * v * cb)
        if u <= 0 or s1 <= 0:
            continue
        cam = b * (np.sqrt(s1) * np.array([1, u, v]))[:, None]
        out.append(_align(x, cam))
    return out


def _align(x, y):
    """Drehung und Verschiebung, die x auf y legt (Kabsch)."""
    mx, my = x.mean(0), y.mean(0)
    u, _, vt = np.linalg.svd((y - my).T @ (x - mx))
    r = u @ np.diag([1, 1, np.linalg.det(u @ vt)]) @ vt
    return r, my - r @ mx


def _error(r, t, rays, x):
    p = x @ r.T + t
    return np.arccos(np.clip((p * rays).sum(1) / np.maximum(np.linalg.norm(p, axis=1), 1e-12), -1, 1))


def _turn(w):
    a = np.linalg.norm(w)
    k = np.array([[0, -w[2], w[1]], [w[2], 0, -w[0]], [-w[1], w[0], 0]])
    return np.eye(3) + k + k @ k / 2 if a < 1e-8 else np.eye(3) + np.sin(a) / a * k + (1 - np.cos(a)) / a ** 2 * k @ k


def _refine(r, t, rays_of, x, f, free_f: bool, rounds=25):
    """Alle passenden Punkte zugleich bestmöglich treffen (Gauß-Newton, Ausreißer zählen kaum)."""
    def miss(r, t, f):
        p = x @ r.T + t
        return (p / np.linalg.norm(p, axis=1, keepdims=True) - rays_of(f)).ravel()
    for _ in range(rounds):
        e = miss(r, t, f)
        size = max(np.linalg.norm(t), 1e-6)
        steps = [(_turn(w) @ r, t, f) for w in np.eye(3) * 1e-6] + [(r, t + w * size, f) for w in np.eye(3) * 1e-6]
        if free_f:
            steps.append((r, t, f * (1 + 1e-6)))
        j = np.stack([(miss(*s) - e) / 1e-6 for s in steps], 1)
        n = np.linalg.norm(e.reshape(-1, 3), axis=1)
        w = np.repeat(1 / (1 + (n / (MAX_ERROR / 2)) ** 2), 3)
        a = j.T @ (j * w[:, None])
        d = -np.linalg.solve(a + 1e-9 * np.trace(a) / len(a) * np.eye(len(a)), j.T @ (e * w))
        r, t, f = _turn(d[:3]) @ r, t + d[3:6] * size, f * (1 + d[6]) if free_f else f
        if np.abs(d).max() < 1e-9:
            break
    return r, t, f


def locate(rays_of, x: np.ndarray, groups: list, focals=(None,), free=True, tries=1500, seed=0):
    """Standort und Blick einer Kamera. rays_of(f): Blickrichtungen (n x 3) bei Brennweite f; x: Orte im Raum dazu;
    groups: je altem Bild die Treffer, die es bestätigt. focals: zu probierende Brennweiten (None: bekannt).
    Liefert mögliche Lagen (R, t, f, passt) mit R: Kamera <- Welt, die beste zuerst.

    Die drei Treffer für einen Versuch kommen immer aus demselben alten Bild: Wo dieses wirklich dieselbe Stelle zeigt,
    stimmen die meisten seiner Treffer. Quer durch alle gezogen wäre bei 13 % richtigen nur jeder 500. Versuch brauchbar."""
    groups = [g for g in groups if len(g) >= 8]
    if len(x) < MIN_HITS or not groups:
        return []
    rng = np.random.default_rng(seed)
    votes = np.bincount(np.concatenate(groups), minlength=len(x)).astype(float)
    weight = np.sqrt(votes)
    size = np.array([len(g) for g in groups], float)
    order = np.cumsum(size) / size.sum()
    results = []
    for f in focals:
        rays, best, since = rays_of(f), (0, None), 0
        for _ in range(tries):
            pick = rng.choice(groups[min(len(groups) - 1, np.searchsorted(order, rng.random()))], 3, replace=False)
            since += 1
            for r, t in p3p(rays[pick], x[pick]):
                score = weight[_error(r, t, rays, x) < 2 * MAX_ERROR].sum()
                if score > best[0]:
                    best, since = (score, (r, t)), 0
            if since > 400 and best[0] >= weight.mean() * MIN_HITS:
                break
        if best[1]:
            got = polish(rays_of, x, *best[1], f, (0.7 * focals[0], 1.5 * focals[-1]) if f and free else None)
            results += [got] if got else []
    return sorted(results, key=lambda g: -weight[g[3]].sum())


def polish(rays_of, x, r, t, f, f_range=None):
    """Ungefähren Standort mit allen passenden Treffern verfeinern. Bei f_range wird auch die Brennweite gesucht."""
    for limit in (3, 2, 1):  # erst grob, dann eng
        ok = np.nonzero(_error(r, t, rays_of(f), x) < limit * MAX_ERROR)[0]
        if len(ok) < MIN_HITS:
            return None
        r, t, f = _refine(r, t, lambda g: rays_of(g)[ok], x[ok], f, f_range is not None)
        if f_range and not f_range[0] < f < f_range[1]:  # unendlich weit weg passt scheinbar alles
            return None
    ok = _error(r, t, rays_of(f), x) < MAX_ERROR
    return (r, t, f, ok) if ok.sum() >= MIN_HITS else None


def find(scene: Scene, new_db: Path, rays_for, focals=(None,), same=None, progress=lambda done, total: None):
    """Alles zusammen: Merkmale der neuen Bilder aus new_db, Standort dazu. rays_for(Bildname, Bildpunkte, f): Blickrichtungen im
    gemeinsamen System der Kamera. same: Brennweite, falls es wahrscheinlich dieselbe Kamera ist wie in der Aufnahme; passt sie
    fast so gut wie eine frei gesuchte, gilt sie. Liefert (R, t, f, Zahl der Treffer, mittlere Abweichung in Grad) oder None."""
    new = _features(new_db)
    hits, names = scene.matches(new, progress), list(new)
    x, groups, parts, n = [], [], [], 0
    for name in names:
        idx, where, own = hits[name]
        x.append(where)
        groups += [g + n for g in own]
        parts.append(new[name][1][idx, :2].astype(float))
        n += len(idx)
    x = np.concatenate(x) if x else np.zeros((0, 3))
    def some_rays(f):
        return np.concatenate([rays_for(k, uv, f) for k, uv in zip(names, parts)])
    f_range = (0.7 * focals[0], 1.5 * focals[-1]) if focals[0] else None
    found = [(g, f_range) for g in locate(some_rays, x, groups, focals)[:5]]
    if same:
        found = [(g, None) for g in locate(some_rays, x, groups, (same,), free=False)] + found
    every = [new[k][1][:, :2].astype(float) for k in names]
    looks = np.concatenate([abgleich._unit(new[k][0]) for k in names])
    xyz, look = scene.looks()

    def all_rays(f):
        return np.concatenate([rays_for(k, uv, f) for k, uv in zip(names, every)])
    best = None
    for (r, t, f, ok), limits in found:
        for _ in range(3):
            m = guided(r, t, all_rays(f), looks, xyz, look)
            got = polish(lambda g: all_rays(g)[m[:, 0]], xyz[m[:, 1]], r, t, f, limits)
            if not got:
                break
            r, t, f, ok = got
            miss = _error(r, t, all_rays(f)[m[:, 0]][ok], xyz[m[:, 1]][ok])
            # Sich wiederholende Muster passen auch an falscher Stelle ungefähr, aber nie so genau wie an der richtigen
            score = (1 / (1 + (miss / np.radians(0.1)) ** 2)).sum() * (1.3 if same and not limits else 1)
            if not best or score > best[0]:
                best = (score, (r, t, f, int(ok.sum()), float(np.degrees(np.median(miss)))))
    return best[1] if best else None


def pinhole(uv: np.ndarray, f: float, w: int, h: int) -> np.ndarray:
    """Blickrichtungen zu Bildpunkten einer normalen Kamera (x rechts, y unten, z vorne)."""
    d = np.stack([(uv[:, 0] - w / 2) / f, (uv[:, 1] - h / 2) / f, np.ones(len(uv))], 1)
    return d / np.linalg.norm(d, axis=1, keepdims=True)
