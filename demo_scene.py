"""Beispielraum: rendert ein künstliches 360-Video (equirektangulär, 2:1) eines texturierten Raums.

Die Kamera läuft wie eine Person mit Selfiestick auf 1,6 m Höhe einmal durch den Raum. Weil Raum und
Kamerafahrt bekannt sind, dient das Video als Testfall für die ganze Kette (Bilder -> COLMAP -> Splat)
und als Beispiel in der App, solange keine eigene Aufnahme da ist.

    .venv\\Scripts\\python demo_scene.py [ziel.mp4] [--sekunden 15] [--fps 12] [--breite 2048]
    .venv\\Scripts\\python demo_scene.py beispiel/handyvideo.mp4 --flach --sekunden 18 --fps 15 --breite 1280

    .venv\\Scripts\\python demo_scene.py beispiel/VID_20260101_120000_00_001.insv --insv --breite 1920

    .venv\\Scripts\\python demo_scene.py beispiel/turnen.mp4 --figur --flach --sekunden 7 --fps 25 --breite 1920

Mit --figur steht die Kamera fest, und eine Figur läuft an, macht einen Salto und geht zurück (Testfall für moment.py).
Mit --insv entstehen zwei Dateien wie von der Insta360 (je Linse ein Fischaugenbild, Vermessung am Dateiende). Die
Linsen sitzen wie in echt ein Stück auseinander; --breite ist die Breite beider Bilder zusammen.
Mit --flach entsteht stattdessen ein normales Handyvideo (16:9, 65° Blickwinkel), das beim Gehen hin und her schwenkt.

Schreibt das Video und daneben <name>.wahrheit.json mit der Kameraposition je Bild.
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # wir verteilen selbst auf die Kerne; muss vor numpy stehen
import numpy as np

import insv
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


# Erfundene, aber plausible Linsenvermessung (Fassung 3) für die künstliche Rohdatei: leicht verschobene Mitten,
# Verzerrung, die hintere Linse etwas schief und 30 mm hinter der vorderen
OFFSET = ("2_2.0_2590_2590_1446.0_1437.5_0_0_90_0_0_0_-0.04_0.01_0_0_0_5760_2880_19"
          "_2.0_2604_2604_4313.0_1444.0_0.4_-0.3_90.5_0_0_-0.03_-0.04_0.01_0_0_0_5760_2880_19_196608")


def rays_fisheye(lens, yaw, width):
    """Strahlen einer Fischaugenlinse (width x width) in Weltrichtung, dazu die Maske des runden Bildes."""
    table = np.linspace(0, lens.limit, 4000)
    axis = np.stack([np.sin(table), np.zeros_like(table), np.cos(table)], axis=-1) @ lens.rot.T
    u0, v0, _ = lens.project(lens.rot[:, 2][None, :], width)
    u, v, _ = lens.project(axis, width)
    radius = np.hypot(u - u0, v - v0)
    x, y = np.meshgrid(np.arange(width) + 0.5 - u0[0], np.arange(width) + 0.5 - v0[0])
    r = np.hypot(x, y)
    theta = np.interp(r, radius, table)
    s = np.sin(theta) / np.maximum(r, 1e-9)
    d = np.stack([x * s, y * s, np.cos(theta)], axis=-1).reshape(-1, 3) @ lens.rot.T  # im Rig: y nach unten
    return rig_to_world(d, yaw), (r <= radius[-1]).reshape(width, width)


def rig_to_world(d, yaw):
    cy, sy = np.cos(yaw), np.sin(yaw)
    x, y, z = d[..., 0], -d[..., 1], d[..., 2]
    return np.stack([x * cy + z * sy, y, -x * sy + z * cy], axis=-1)


def trailer(offset: str) -> bytes:
    """Anhang wie am Ende einer .insv-Datei, mit Kameraname und Linsenvermessung."""
    def text(tag, value):
        n, raw = len(value), value.encode()
        head = bytes([(tag << 3 | 2) & 0x7F | (0x80 if tag > 15 else 0)]) + (bytes([tag >> 4]) if tag > 15 else b"")
        return head + (bytes([n]) if n < 128 else bytes([n & 0x7F | 0x80, n >> 7])) + raw
    meta = text(2, "Beispielkamera") + text(54, offset)
    body = meta + struct.pack("<BBI", 1, 1, len(meta))
    return body + bytes(32) + struct.pack("<II", len(body) + insv.FOOTER, 3) + insv.MAGIC


def render(eye, yaw, width, flat=False, pitch=0.0, rays=None):
    """Ein Bild (H x W x 3) vom Augpunkt eye: equirektangulär (360°), als Handybild (flat) oder mit eigenen Strahlen."""
    d, h = rays if rays else rays_pinhole(yaw, pitch, width) if flat else rays_equirect(yaw, width)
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


# --- Figur, die sich vor einer festen Kamera bewegt ---------------------------------------------------------------
STAND = np.array([-1.6, 1.4, 2.75])  # Standort der festen Kamera
STAND_YAW, STAND_PITCH = float(np.arctan2(1.0, -3.9)), -0.07
SKIN, SHIRT, TROUSERS, SHOES = (0.72, 0.50, 0.38), (0.80, 0.16, 0.12), (0.10, 0.13, 0.30), (0.85, 0.85, 0.80)


def motion(t):
    """Ablauf (Sekunden): stehen, anlaufen, Salto vorwärts, landen, stehen, zurückgehen.
    Liefert Ort am Boden (x, z), Höhe über dem Boden, Blickrichtung, Drehung im Salto, Anhocken 0..1, Schrittphase, Arme 0..1."""
    def part(a, b):
        return float(np.clip((t - a) / (b - a), 0, 1))
    def soft(q):
        return q * q * (3 - 2 * q)
    run, jump, back = part(0.8, 2.0), part(2.0, 2.7), part(4.2, 6.5)
    x = -2.0 + 1.4 * run ** 1.5 + 1.0 * jump + 0.1 * soft(part(2.7, 3.0)) - 2.0 * soft(back)
    z = -1.2 + 0.6 * soft(back)
    air = 9.81 * 0.7 ** 2 / 2 * jump * (1 - jump)
    crouch = 0.9 * np.sin(np.pi * jump) ** 0.7 if 0 < jump < 1 else 0.35 * np.sin(np.pi * part(2.7, 3.2))
    phase = 9 * run ** 1.3 if run < 1 else 7 * back
    swing = (0 < run < 1) or (0 < back < 1)
    heading = np.pi / 2 + np.pi * soft(part(3.9, 4.2)) + (0.29 if back else 0)
    return x, z, air, heading, 2 * np.pi * soft(jump), crouch, phase * np.pi if swing else 0.0, soft(part(3.2, 3.6)) - soft(part(3.8, 4.1))


def body(t):
    """Die Figur als Kapseln (Anfang, Ende, Radius, Farbe) in Weltkoordinaten, dazu die Hüfte."""
    x, z, air, heading, spin, crouch, phase, arms = motion(t)
    ahead, side = np.array([np.sin(heading), 0, np.cos(heading)]), np.array([np.cos(heading), 0, -np.sin(heading)])
    up = np.array([0.0, 1.0, 0.0])
    middle = np.array([x, air + 0.95 - 0.28 * crouch * (air == 0), z])
    c, s = np.cos(spin), np.sin(spin)

    def at(f, u, r=0.0):  # vorne, oben, rechts; gedreht um die Hüfte
        return middle + ahead * (f * c + u * s) + up * (u * c - f * s) + side * r
    lean = 0.12 * bool(phase) + 0.5 * crouch
    neck = (0.5 * np.sin(lean), 0.5 * np.cos(lean))
    head = (neck[0] + 0.19 * np.sin(1.3 * lean), neck[1] + 0.19 * np.cos(1.3 * lean))
    parts = [(at(0, 0.02), at(*neck), 0.135, SHIRT), (at(*head), at(*head), 0.115, SKIN)]
    for k in (-1, 1):
        a = 0.55 * np.sin(phase + (k > 0) * np.pi) * bool(phase) + 1.5 * crouch
        bend = 0.5 * max(0.0, np.cos(phase + (k > 0) * np.pi)) * bool(phase) + 2.3 * crouch
        knee = (0.43 * np.sin(a), -0.43 * np.cos(a))
        foot = (knee[0] + 0.43 * np.sin(a - bend), knee[1] - 0.43 * np.cos(a - bend))
        parts += [(at(0, 0, 0.09 * k), at(*knee, 0.09 * k), 0.08, TROUSERS), (at(*knee, 0.09 * k), at(*foot, 0.09 * k), 0.06, TROUSERS),
                  (at(*foot, 0.09 * k), at(foot[0] + 0.14, foot[1], 0.09 * k), 0.05, SHOES)]
        b = -0.6 * np.sin(phase + (k > 0) * np.pi) * bool(phase) + 1.1 * crouch + 2.9 * arms
        shoulder = (neck[0] * 0.92, neck[1] * 0.92)
        elbow = (shoulder[0] + 0.28 * np.sin(b), shoulder[1] - 0.28 * np.cos(b))
        hand = (elbow[0] + 0.27 * np.sin(b + 0.5), elbow[1] - 0.27 * np.cos(b + 0.5))
        parts += [(at(*shoulder, 0.19 * k), at(*elbow, 0.22 * k), 0.05, SHIRT), (at(*elbow, 0.22 * k), at(*hand, 0.21 * k), 0.042, SKIN)]
    low = min(p[1] - r for a, b, r, _ in parts for p in (a, b))
    shift = up * ((0.0 if air == 0 else max(low, 0.02)) - low)  # Füße auf den Boden, solange die Figur nicht springt
    return [(a + shift, b + shift, r, col) for a, b, r, col in parts], middle + shift


def add_body(img, eye, d, t):
    """Die Figur samt weichem Schatten auf dem Boden in ein fertiges Bild malen. img: H x W x 3 (0..255)."""
    parts, middle = body(t)
    flat, best = np.array(img).reshape(-1, 3), np.full(len(d), np.inf)
    to = middle - eye
    look = np.nonzero(d @ (to / np.linalg.norm(to)) > np.cos(np.arctan(1.5 / np.linalg.norm(to))))[0]
    floor = look[(d[look, 1] < -0.02)]
    ground = eye + d[floor] * (-eye[1] / d[floor, 1])[:, None]
    r2 = (ground[:, 0] - middle[0]) ** 2 + (ground[:, 2] - middle[2]) ** 2
    flat[floor] *= (1 - 0.38 * np.exp(-r2 / 0.09) / (1 + 2 * max(0, middle[1] - 0.95)))[:, None]
    around = look
    for a, b, r, colour in parts:
        to = (a + b) / 2 - eye  # nur Strahlen, die in die Nähe dieses Körperteils zeigen
        dist = np.linalg.norm(to)
        look = around[d[around] @ (to / dist) > np.cos(np.arctan(1.1 * (np.linalg.norm(b - a) / 2 + r) / dist))]
        v = d[look]
        ba, oa = b - a, eye - a
        bb, bo, oo, bd, do = ba @ ba, ba @ oa, oa @ oa, v @ ba, v @ oa
        with np.errstate(divide="ignore", invalid="ignore"):
            qa, qb, qc = bb - bd ** 2, bb * do - bo * bd, bb * oo - bo ** 2 - r * r * bb
            h = qb ** 2 - qa * qc
            s = (-qb - np.sqrt(h)) / qa
            y = bo + s * bd
            hit = np.where((h >= 0) & (y > 0) & (y < bb), s, np.inf)
        for end in (oa, eye - b):
            q = v @ end
            h = q * q - (end @ end - r * r)
            hit = np.minimum(hit, np.where(h >= 0, -q - np.sqrt(np.maximum(h, 0)), np.inf))
        won = hit < best[look]
        i = look[won]
        best[i] = hit[won]
        p = eye + d[i] * hit[won][:, None]
        along = np.clip((p - a) @ ba / max(bb, 1e-9), 0, 1)
        normal = (p - a - along[:, None] * ba) / r
        light = 0.62 + 0.38 * np.clip(normal @ np.array([0.35, 0.85, 0.39]), -0.4, 1)
        stripes = 1 - 0.35 * (np.floor(along * 6) % 2) * (colour == SHIRT)
        flat[i] = (np.clip(np.array(colour) * (light * stripes)[:, None], 0, 1) ** (1 / 2.2)) * 255
    return flat.reshape(img.shape), np.isfinite(best).reshape(img.shape[:2])


_loaded = {}  # je Prozess: Hintergrund, Strahlen und ein Vorrat Rauschen


def _figure_frame(job):
    k, t, back, rays, eye = job
    if _loaded.get("von") != back:
        img, d = np.load(back).astype(np.float32), np.load(rays)
        noise = np.random.default_rng(1).normal(0, 2.0, (img.shape[0] + 97, *img.shape[1:])).astype(np.float32)
        _loaded.update(von=back, bild=img, strahlen=d, rauschen=noise)
    img, _ = add_body(_loaded["bild"], eye, _loaded["strahlen"], t)
    # Rauschen und leicht schwankende Belichtung wie bei einer echten Kamera
    noise = np.roll(_loaded["rauschen"][k * 31 % 97:][:len(img)], k * 57, axis=1)
    return np.clip(img * (1 + 0.012 * np.sin(k / 9)) + noise, 0, 255).astype(np.uint8).tobytes()


def figure_files(out: Path, n: int, fps: int, width: int, flat: bool, raw: bool) -> int:
    """Feste Kamera (Handy, 360° oder Rohdatei) und bewegte Figur. Die Wahrheit nennt je Bild den Ort der Hüfte."""
    import tempfile
    code = 0
    with tempfile.TemporaryDirectory() as tmp, ProcessPoolExecutor(max(1, (os.cpu_count() or 2) // 2)) as pool:
        for i in range(2 if raw else 1):
            eye, target, mask = STAND, out, None
            if raw:
                lens = insv.parse_offset(OFFSET)[i]
                target, eye = (out, insv.second_file(out))[i], STAND + rig_to_world(lens.pos, STAND_YAW)
                d, mask = rays_fisheye(lens, STAND_YAW, width)
                w = h = width
            elif flat:
                (d, h), w = rays_pinhole(STAND_YAW, STAND_PITCH, width), width
            else:
                (d, h), w = rays_equirect(STAND_YAW, width), width
            back = render(eye, STAND_YAW, w, rays=(d, h))
            if mask is not None:
                back = back * mask[..., None]
            np.save(Path(tmp) / f"b{i}.npy", back)
            np.save(Path(tmp) / f"d{i}.npy", d)
            enc = subprocess.Popen(
                [tool("ffmpeg"), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
                 "-i", "-", "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-f", "mp4", str(target)], stdin=subprocess.PIPE)
            jobs = [(k, k / fps, str(Path(tmp) / f"b{i}.npy"), str(Path(tmp) / f"d{i}.npy"), eye) for k in range(n)]
            for k, img in enumerate(pool.map(_figure_frame, jobs)):
                enc.stdin.write(img)
                print(f"\rBild {k + 1}/{n}", end="", flush=True)
            enc.stdin.close()
            code |= enc.wait()
            if raw:
                with open(target, "ab") as fh:
                    fh.write(trailer(OFFSET))
            print()
    truth = [{"bild": k, "zeit": k / fps, "huefte": body(k / fps)[1].round(4).tolist()} for k in range(n)]
    out.with_suffix(".wahrheit.json").write_text(json.dumps({"fps": fps, "flach": flat, "kamera": STAND.tolist(),
        "blickrichtung": STAND_YAW, "neigung": STAND_PITCH if flat else 0.0, "brennweite": round(float(focal(width)), 2) if flat else None,
        "bilder": truth}, indent=1), encoding="utf-8")
    return 1 if code else 0


def _fisheye_frame(job):
    i, t, width = job
    lens = insv.parse_offset(OFFSET)[i]
    eye, yaw = path(t)
    d, mask = rays_fisheye(lens, yaw, width)
    img = render(eye + rig_to_world(lens.pos, yaw), yaw, width, rays=(d, width))
    return (img * mask[..., None]).astype(np.uint8).tobytes()


def insv_files(out: Path, n: int, fps: int, width: int) -> int:
    """Beide Linsendateien schreiben, dazu die wahre Kamerafahrt (Ort der vorderen Linse)."""
    code = 0
    pool = ProcessPoolExecutor(max(1, (os.cpu_count() or 2) // 2))
    for i in range(2):
        target = out if i == 0 else insv.second_file(out)
        if target is None:
            raise SystemExit("Der Name muss wie bei der Kamera aussehen, zum Beispiel VID_20260101_120000_00_001.insv")
        enc = subprocess.Popen(
            [tool("ffmpeg"), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{width}",
             "-r", str(fps), "-i", "-", "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", "-f", "mp4", str(target)],
            stdin=subprocess.PIPE)
        for k, img in enumerate(pool.map(_fisheye_frame, [(i, k / n, width) for k in range(n)])):
            enc.stdin.write(img)
            print(f"\rLinse {i + 1}, Bild {k + 1}/{n}", end="", flush=True)
        enc.stdin.close()
        code |= enc.wait()
        with open(target, "ab") as fh:
            fh.write(trailer(OFFSET))
        print()
    pool.shutdown()
    truth = [{"bild": k, "zeit": k / fps, "position": path(k / n)[0].round(4).tolist(), "blickrichtung": round(path(k / n)[1], 5)}
             for k in range(n)]
    out.with_suffix(".wahrheit.json").write_text(json.dumps({"fps": fps, "flach": False, "brennweite": None, "bilder": truth},
                                                            indent=1), encoding="utf-8")
    return 1 if code else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("ziel", nargs="?", default="beispiel/beispielraum.mp4")
    ap.add_argument("--sekunden", type=float, default=15)
    ap.add_argument("--fps", type=int, default=12)
    ap.add_argument("--breite", type=int, default=2048)
    ap.add_argument("--flach", action="store_true", help="normales Handyvideo statt 360°")
    ap.add_argument("--insv", action="store_true", help="Rohdatei wie von der Insta360, zwei Linsen in zwei Dateien")
    ap.add_argument("--figur", action="store_true", help="feste Kamera, davor bewegt sich eine Figur")
    a = ap.parse_args(argv)
    out = Path(a.ziel)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = int(a.sekunden * a.fps)
    if a.figur:
        return figure_files(out, n, a.fps, a.breite // 2 if a.insv else a.breite, a.flach, a.insv)
    if a.insv:
        return insv_files(out, n, a.fps, a.breite // 2)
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
