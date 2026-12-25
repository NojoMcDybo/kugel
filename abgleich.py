"""Bilder einander zuordnen: schneller Ersatz für COLMAPs sequential_matcher bei 360°-Aufnahmen.

    python abgleich.py <database.db> --overlap 6

COLMAP hat ohne NVIDIA-Karte nur einen langsamen Vergleich und steckt gleich viel Arbeit in jedes Bildpaar. Bei einer
360°-Kamera zeigen aber die meisten Paare gar nicht dasselbe (nach vorne und nach hinten). Hier passiert zweierlei:

1. Vortest: von jedem Bild nur die 600 größten Merkmale vergleichen. Finden sich keine 4 Treffer, wird das Paar übersprungen.
2. Für die übrigen der volle Vergleich nach derselben Regel wie in COLMAP (bester gegen zweitbesten Treffer, in beide
   Richtungen), aber als große Matrixrechnung, die den Prozessor ausnutzt.

Gemessen am Waldweg (432 Ansichten): 14.364 Paare in 14,5 Minuten mit COLMAP, hier in gut einer Minute.
Die Treffer landen in der Tabelle matches; danach prüft `colmap geometric_verifier` ihre Geometrie.
"""
from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # wir verteilen selbst auf die Kerne; muss vor numpy stehen

import argparse
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MAX_ID = 2147483647  # COLMAP: pair_id = kleinere Bildnummer · MAX_ID + größere
RATIO, MAX_ANGLE = 0.8, 0.7  # wie SiftMatching.max_ratio und max_distance
PROBE, PROBE_HITS = 600, 4
MIN_MATCHES = 15  # weniger verwirft die Prüfung der Geometrie ohnehin (TwoViewGeometry.min_num_inliers)
BLOCK = 256  # so viele Merkmale auf einmal, damit die Zwischenergebnisse in den Cache passen (1024 war 25 % langsamer)


def pairs(names: dict[int, str], overlap: int) -> list[tuple[int, int]]:
    """Dieselben Paare wie sequential_matcher mit expand_rig_images: alle Ansichten eines Bildes untereinander und mit
    denen der Bilder im Abstand 1, 2, 4, 8 … (overlap Stufen). Namen: v0/f0001.jpg."""
    frames: dict[str, list[int]] = {}
    for i, name in names.items():
        frames.setdefault(name.split("/", 1)[1], []).append(i)
    order = [frames[k] for k in sorted(frames)]
    out = []
    for n, here in enumerate(order):
        out += [(min(a, b), max(a, b)) for x, a in enumerate(here) for b in here[x + 1:]]
        for step in range(overlap):
            if n + 2 ** step < len(order):
                out += [(min(a, b), max(a, b)) for a in here for b in order[n + 2 ** step]]
    return out


def _best(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Zu jedem Merkmal in a das ähnlichste in b, und ob es deutlich besser passt als das zweitbeste."""
    best_index, good = np.empty(len(a), np.int64), np.empty(len(a), bool)
    for at in range(0, len(a), BLOCK):
        s = a[at:at + BLOCK] @ b.T
        row = np.arange(len(s))
        j = s.argmax(1)
        first = s[row, j]
        s[row, j] = -1
        d1, d2 = np.arccos(np.minimum(first, 1)), np.arccos(np.clip(s.max(1), -1, 1))
        best_index[at:at + BLOCK], good[at:at + BLOCK] = j, (d1 <= MAX_ANGLE) & (d1 < RATIO * d2)
    return best_index, good


def match(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Treffer zwischen zwei Bildern (n x 2, uint32). a, b: Merkmale als Einheitsvektoren (float32)."""
    if len(a) < 2 or len(b) < 2:
        return np.zeros((0, 2), np.uint32)
    j, good = _best(a, b)
    i = np.nonzero(good)[0]
    if not len(i):
        return np.zeros((0, 2), np.uint32)
    back, good = _best(b[j[i]], a)  # Gegenprobe, nur für die gefundenen
    keep = good & (back == i)
    return np.stack([i[keep], j[i[keep]]], 1).astype(np.uint32)


def _unit(d: np.ndarray) -> np.ndarray:
    return d.astype(np.float32) / 512  # COLMAP speichert Einheitsvektoren mal 512 als Bytes


def _scale(keypoints: np.ndarray) -> np.ndarray:
    """Größe der Merkmale: 4 Spalten = x, y, Größe, Winkel; 6 Spalten = x, y und eine 2x2-Matrix."""
    return keypoints[:, 2] if keypoints.shape[1] == 4 else np.hypot(keypoints[:, 2], keypoints[:, 4])


def run(path: str, overlap: int, progress=lambda done, total: None) -> dict:
    """Alle Paare vergleichen und die Treffer in die Datenbank schreiben."""
    db = sqlite3.connect(path)
    names = dict(db.execute("select image_id, name from images"))
    desc = {i: np.frombuffer(b, np.uint8).reshape(r, c) if r else np.zeros((0, 128), np.uint8)
            for i, r, c, b in db.execute("select image_id, rows, cols, data from descriptors")}
    probe = {}
    for i, r, c, b in db.execute("select image_id, rows, cols, data from keypoints"):
        if r:
            size = _scale(np.frombuffer(b, np.float32).reshape(r, c))
            probe[i] = _unit(desc[i][np.argsort(-size, kind="stable")[:PROBE]])
    todo = [p for p in pairs(names, overlap) if p[0] in probe and p[1] in probe]
    db.execute("delete from matches")
    db.execute("delete from two_view_geometries")
    found = 0
    with ThreadPoolExecutor(os.cpu_count() or 4) as pool:
        hits = list(pool.map(lambda p: len(match(probe[p[0]], probe[p[1]])), todo, chunksize=16))
        rest = [p for p, n in zip(todo, hits) if n >= PROBE_HITS]
        progress(0, len(rest))
        for n, (p, m) in enumerate(zip(rest, pool.map(lambda p: match(_unit(desc[p[0]]), _unit(desc[p[1]])), rest)), 1):
            if len(m) >= MIN_MATCHES:
                db.execute("insert into matches (pair_id, rows, cols, data) values (?, ?, 2, ?)",
                           (p[0] * MAX_ID + p[1], len(m), m.tobytes()))
                found += 1
            if n % 25 == 0 or n == len(rest):
                progress(n, len(rest))
    db.commit()
    db.close()
    return {"paare": len(todo), "verglichen": len(rest), "mit_treffern": found}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("database")
    ap.add_argument("--overlap", type=int, default=6)
    a = ap.parse_args(argv)
    print(run(a.database, a.overlap, lambda done, total: print(f"[{done}/{total}]", flush=True)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
