"""Beispielraum: rendert ein künstliches 360-Video (equirektangulär, 2:1) eines texturierten Raums.

Die Kamera läuft wie eine Person mit Selfiestick auf 1,6 m Höhe einmal durch den Raum. Weil Raum und
Kamerafahrt bekannt sind, dient das Video als Testfall für die ganze Kette (Bilder -> COLMAP -> Splat)
und als Beispiel in der App, solange keine eigene Aufnahme da ist.

    .venv\\Scripts\\python demo_scene.py [ziel.mp4] [--sekunden 15] [--fps 12] [--breite 2048]
    .venv\\Scripts\\python demo_scene.py beispiel/handyvideo.mp4 --flach --sekunden 18 --fps 15 --breite 1280

Mit --flach entsteht stattdessen ein normales Handyvideo (16:9, 65° Blickwinkel), das beim Gehen hin und her schwenkt.

Schreibt das Video und daneben <name>.wahrheit.json mit der Kameraposition je Bild.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

from tools import tool

# Raum (Meter): x links/rechts, y oben, z vorne/hinten
ROOM = (np.array([-4.0, 0.0, -3.0]), np.array([4.0, 3.0, 3.0]))
# Möbel als Quader (min, max, Farbe)
BOXES = [
    (np.array([-1.2, 0.0, -2.6]), np.array([1.2, 0.8, -1.7]), (0.55, 0.38, 0.25)),   # Tisch
    (np.array([3.1, 0.0, -1.0]), np.array([3.9, 2.1, 1.2]), (0.30, 0.42, 0.55)),     # Schrank
    (np.array([-0.25, 0.0, 0.9]), np.array([0.25, 3.0, 1.4]), (0.70, 0.70, 0.66)),   # Säule
    (np.array([-3.8, 0.0, 1.6]), np.array([-2.0, 0.5, 2.8]), (0.45, 0.55, 0.32)),    # Bank
    (np.array([-3.6, 0.0, -2.8]), np.array([-2.8, 1.2, -2.0]), (0.62, 0.30, 0.30)),  # Kiste
]
WALL_COLORS = {  # (Achse, Seite) -> Grundfarbe der Raumfläche
    (0, 0): (0.78, 0.74, 0.66), (0, 1): (0.66, 0.72, 0.78),
    (1, 0): (0.50, 0.46, 0.42), (1, 1): (0.86, 0.86, 0.84),
    (2, 0): (0.74, 0.68, 0.74), (2, 1): (0.70, 0.76, 0.68),
}


def _hash(ix, iy, seed):
    """Deterministischer Zufallswert 0..1 je Gitterzelle."""
    h = (ix.astype(np.int64) * 374761393 + iy.astype(np.int64) * 668265263 + seed * 2147483647) & 0xFFFFFFFF
    h = ((h ^ (h >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((h ^ (h >> 16)) & 0xFFFF) / 65535.0


def _noise(u, v, scale, seed):
    """Weiches Wertrauschen (bilinear) auf einem Gitter der Größe scale (Meter)."""
    x, y = u / scale, v / scale
    ix, iy = np.floor(x), np.floor(y)
    fx, fy = x - ix, y - iy
    fx, fy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
    a, b = _hash(ix, iy, seed), _hash(ix + 1, iy, seed)
    c, d = _hash(ix, iy + 1, seed), _hash(ix + 1, iy + 1, seed)
    return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy


def texture(u, v, base, seed):
    """Fliesen mit zufälliger Helligkeit, Fugen, Flecken und feinem Rauschen: genug Ecken für SIFT."""
    tile = 0.45
    tu, tv = np.floor(u / tile), np.floor(v / tile)
    shade = 0.72 + 0.28 * _hash(tu, tv, seed)
    fu, fv = (u / tile) % 1.0, (v / tile) % 1.0
    joint = np.where((np.minimum(fu, 1 - fu) < 0.03) | (np.minimum(fv, 1 - fv) < 0.03), 0.55, 1.0)
    detail = 0.80 + 0.12 * _noise(u, v, 0.11, seed + 1) + 0.08 * _noise(u, v, 0.035, seed + 2)
    spots = np.where(_noise(u, v, 0.23, seed + 3) > 0.78, 0.6, 1.0)
    hue = _hash(tu, tv, seed + 7)[..., None] * np.array([0.10, -0.04, -0.08]) - 0.03
    col = np.asarray(base)[None, :] + hue
    return np.clip(col * (shade * joint * detail * spots)[..., None], 0, 1)


def _slab(o, d, lo, hi):
    """Strahl-Quader-Schnitt (Slab-Methode). Liefert t_ein, t_aus und die Achse des Eintritts/Austritts."""
    with np.errstate(divide="ignore", invalid="ignore"):
        inv = 1.0 / d
        t0, t1 = (lo - o) * inv, (hi - o) * inv
    tmin, tmax = np.minimum(t0, t1), np.maximum(t0, t1)
    t_in, ax_in = tmin.max(axis=1), tmin.argmax(axis=1)
    t_out, ax_out = tmax.min(axis=1), tmax.argmin(axis=1)
    return t_in, ax_in, t_out, ax_out


HFOV = 65.0  # Blickwinkel des Handyvideos (Grad, waagerecht)


def rays_equirect(yaw, width):
    h = width // 2
    j = (np.arange(width) + 0.5) / width
    i = (np.arange(h) + 0.5) / h
    lon = (j * 2 - 1) * np.pi + yaw
    lat = (0.5 - i) * np.pi
    lon, lat = np.meshgrid(lon, lat)
    d = np.stack([np.cos(lat) * np.sin(lon), np.sin(lat), np.cos(lat) * np.cos(lon)], axis=-1).reshape(-1, 3)
    return d, h


def focal(width):
    return width / 2 / np.tan(np.radians(HFOV) / 2)


def rays_pinhole(yaw, pitch, width):
    """Lochkamera 16:9, Blick nach yaw (um die Hochachse) und pitch (nach oben positiv)."""
    h = width * 9 // 16
    f = focal(width)
    u, v = np.meshgrid(np.arange(width) + 0.5 - width / 2, np.arange(h) + 0.5 - h / 2)
    x, y, z = u / f, -v / f, np.ones_like(u)
    cp, sp = np.cos(pitch), np.sin(pitch)
    y, z = y * cp + z * sp, -y * sp + z * cp
    cy, sy = np.cos(yaw), np.sin(yaw)
    x, z = x * cy + z * sy, -x * sy + z * cy
    d = np.stack([x, y, z], axis=-1).reshape(-1, 3)
    return d / np.linalg.norm(d, axis=1, keepdims=True), h


def render(eye, yaw, width, flat=False, pitch=0.0):
    """Ein Bild (H x W x 3) vom Augpunkt eye: equirektangulär (360°) oder als Handybild (flat)."""
    d, h = rays_pinhole(yaw, pitch, width) if flat else rays_equirect(yaw, width)
    o = np.broadcast_to(eye, d.shape)
    # Raum von innen: Austritt aus dem Raumquader
    _, _, t_best, ax = _slab(o, d, *ROOM)
    side = (d[np.arange(len(d)), ax] > 0).astype(int)
    kind = ax * 2 + side          # 0..5 = Raumflächen
    for k, (lo, hi, _) in enumerate(BOXES):
        t_in, ax_in, t_out, _ = _slab(o, d, lo, hi)
        hit = (t_in > 1e-4) & (t_in <= t_out) & (t_in < t_best)
        t_best = np.where(hit, t_in, t_best)
        ax = np.where(hit, ax_in, ax)
        kind = np.where(hit, 6 + k, kind)
    p = o + d * t_best[:, None]
    col = np.zeros_like(p)
    for k in range(6 + len(BOXES)):
        m = kind == k
        if not m.any():
            continue
        a = ax[m]
        pm = p[m]
        # Flächenkoordinaten: die beiden Achsen, die nicht die Normale sind
        u = np.where(a == 0, pm[:, 2], pm[:, 0])
        v = np.where(a == 1, pm[:, 2], pm[:, 1])
        base = WALL_COLORS[(k // 2, k % 2)] if k < 6 else BOXES[k - 6][2]
        c = texture(u + a * 17.0, v + a * 5.0, base, seed=k * 31 + 3)
        # leichte Schattierung je Flächenrichtung, damit Kanten sichtbar sind
        light = np.array([0.88, 1.0, 0.8])[a]
        col[m] = c * light[:, None]
    img = (np.clip(col, 0, 1) ** (1 / 2.2) * 255).astype(np.uint8)
    return img.reshape(h, width, 3)


def path(t):
    """Kamerafahrt t in 0..1: Schleife durch den Raum auf 1,6 m Höhe, Blick in Laufrichtung."""
    a = t * 2 * np.pi
    x, z = 2.2 * np.sin(a), 1.0 * np.sin(2 * a) - 0.3
    dx, dz = 2.2 * np.cos(a), 2.0 * np.cos(2 * a)
    return np.array([x, 1.6 + 0.04 * np.sin(6 * a), z]), float(np.arctan2(dx, dz))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("ziel", nargs="?", default="beispiel/beispielraum.mp4")
    ap.add_argument("--sekunden", type=float, default=15)
    ap.add_argument("--fps", type=int, default=12)
    ap.add_argument("--breite", type=int, default=2048)
    ap.add_argument("--flach", action="store_true", help="normales Handyvideo statt 360°")
    a = ap.parse_args(argv)
    out = Path(a.ziel)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = int(a.sekunden * a.fps)
    h = a.breite * 9 // 16 if a.flach else a.breite // 2
    enc = subprocess.Popen(
        [tool("ffmpeg"), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{a.breite}x{h}", "-r", str(a.fps), "-i", "-", "-c:v", "libx264", "-crf", "16",
         "-pix_fmt", "yuv420p", str(out)], stdin=subprocess.PIPE)
    truth = []
    for k in range(n):
        eye, yaw = path(k / n)
        pitch = 0.0
        if a.flach:  # Handy schwenkt beim Gehen hin und her und zeigt leicht nach unten
            yaw += 0.75 * np.sin(k / n * 2 * np.pi * 3)
            pitch = -0.15 + 0.1 * np.sin(k / n * 2 * np.pi * 2)
        enc.stdin.write(render(eye, yaw, a.breite, a.flach, pitch).tobytes())
        truth.append({"bild": k, "zeit": k / a.fps, "position": eye.round(4).tolist(), "blickrichtung": round(float(yaw), 5),
                      "neigung": round(float(pitch), 5)})
        print(f"\rBild {k + 1}/{n}", end="", flush=True)
    enc.stdin.close()
    enc.wait()
    print()
    out.with_suffix(".wahrheit.json").write_text(json.dumps({"fps": a.fps, "flach": a.flach,
        "brennweite": round(float(focal(a.breite)), 2) if a.flach else None, "bilder": truth}, indent=1), encoding="utf-8")
    return 0 if enc.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
