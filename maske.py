"""Findet den eigenen Körper (Brust, Arme, Selfiestick) in den Bildern einer 360-Kamera und blendet ihn aus.

Wer die Kamera trägt, bewegt sich mit ihr. Für COLMAP sieht das aus wie ein Gegenstand, der an der Kamera klebt, und es
täuscht die Kamerafahrt; im Splat gibt es Schlieren. Zwei Merkmale verraten den Körper:

1. Er steht im Bild fest, während die Umgebung vorbeizieht. Gemessen wird, wie viel von der Struktur eines Bildes im
   Median aller Bilder noch steckt. Einfarbige Flächen (Jacke, überstrahlter Himmel) sagen selbst nichts aus; sie
   bekommen ihre Antwort von den Nachbarn mit ähnlicher Farbe.
2. Bewegte Arme haben meist dieselben Farben wie der Rest der Kleidung. Farben, die am Körper häufig und in der
   Umgebung selten sind, zählen in jedem Einzelbild mit.

Alles rechnet auf kleinen Bildern; die Masken werden danach auf die Ansichten übertragen.
"""
from __future__ import annotations

import struct
import zlib

import numpy as np

FIXED = 0.2       # ab diesem festen Strukturanteil gilt eine Stelle als mitbewegt
MOVING_ENOUGH = 0.6  # so viel der Bildfläche muss vorbeiziehen, sonst stand die Kamera still und die Messung taugt nichts


def _box(a: np.ndarray, r: int) -> np.ndarray:
    """Summe im Quadrat mit Radius r (Rand: außerhalb ist null)."""
    k = 2 * r + 1
    p = np.pad(a, ((r + 1, r), (r + 1, r)) + ((0, 0),) * (a.ndim - 2)).cumsum(0, dtype=np.float64).cumsum(1)
    return p[k:, k:] - p[:-k, k:] - p[k:, :-k] + p[:-k, :-k]


def _half(a: np.ndarray) -> np.ndarray:
    a = a[:, : a.shape[1] // 2 * 2, : a.shape[2] // 2 * 2]
    return (a[:, ::2, ::2] + a[:, 1::2, ::2] + a[:, ::2, 1::2] + a[:, 1::2, 1::2]) / 4


def _spread(value, weight, colour, valid, rounds=1500):
    """Antworten über ähnliche Farben ausbreiten: Stellen ohne eigene Aussage übernehmen die der Nachbarn."""
    def link(axis):
        d = ((np.diff(colour, axis=axis)) ** 2).sum(-1)
        ok = valid[1:] & valid[:-1] if axis == 0 else valid[:, 1:] & valid[:, :-1]
        return np.exp(-d / (2 * 14.0 ** 2)) * ok + 1e-6
    v, h = link(0), link(1)
    total = weight.copy()
    total[1:] += v; total[:-1] += v; total[:, 1:] += h; total[:, :-1] += h
    x = value.copy()
    for _ in range(rounds):
        s = weight * value
        s[1:] += v * x[:-1]; s[:-1] += v * x[1:]; s[:, 1:] += h * x[:, :-1]; s[:, :-1] += h * x[:, 1:]
        x = s / total
    return x


def fixed_part(frames: np.ndarray, valid: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Was mit der Kamera mitgeht und was sicher vorbeizieht. frames: N x H x W x 3 (eine Linse), valid: Bildkreis.
    None: nicht messbar.
    Gerechnet wird auf halber Größe: Das Muster von Stoff wackelt beim Gehen und sähe fein gemessen wie Umgebung aus."""
    size = valid.shape
    f = _half(frames.astype(np.float32))
    valid = _half(valid[None, ..., None].astype(np.float32))[0, ..., 0] > 0.9
    n, h, w, _ = f.shape
    med = np.median(f, axis=0)
    r = max(2, h // 40)
    count = np.maximum(_box(valid.astype(np.float32), r), 1)
    ok = valid[..., None].astype(np.float32)

    def texture(a):  # Abweichung vom Mittel der Umgebung
        return (a - _box(a * ok, r) / count[..., None]) * ok

    m = texture(med)
    num, den = np.zeros((h, w), np.float32), np.zeros((h, w), np.float32)
    for x in f:
        t = texture(x)
        num += (t * m).sum(-1)
        den += (t * t).sum(-1)
    num, den = _box(num, r), np.maximum(_box(den, r), 0)
    share = num / np.maximum(den, 1e-3)
    strength = np.sqrt(den / count / n / 3)
    weight = np.clip((strength - 7) / 10, 0, 1) ** 2 * valid + 1e-7
    value = np.clip((share - FIXED / 2) / FIXED, 0, 1)
    moving = float(((value < 0.5) & (weight > 0.05)).sum() / max(1, valid.sum()))
    fixed = _spread(value, weight, med, valid) > 0.5
    fixed &= valid
    if moving < 0.1 or fixed.sum() > MOVING_ENOUGH * 1.5 * valid.sum():
        return None
    grown = _box(fixed.astype(np.float32), max(1, h // 80)) > 0.5  # etwas Rand: der Körper wackelt

    def big(m):
        out = np.zeros(size, bool)
        m = np.repeat(np.repeat(m, 2, 0), 2, 1)
        out[:m.shape[0], :m.shape[1]] = m
        return out
    return big(grown), big((value < 0.5) & (weight > 0.3) & ~grown)


def _bins(a):
    q = a.astype(np.int32) >> 4
    return q[..., 0] * 256 + q[..., 1] * 16 + q[..., 2]


def _counts(frames, where, weight=1.0):
    out = np.zeros(4096)
    for f, m in zip(frames, where):
        b = _bins(f)
        out += weight * np.bincount(b[m] if m.ndim == 3 else b[:, m].ravel(), minlength=4096)
    return out


def _evidence(body: np.ndarray, scene: np.ndarray) -> np.ndarray:
    """Je Farbe: wie sehr sie für den Körper spricht (Logarithmus des Verhältnisses, begrenzt)."""
    ratio = (body / max(1, body.sum()) + 1e-5) / (scene / max(1, scene.sum()) + 1e-5)
    return np.clip(np.log(ratio), -2, 2)


def find(frames: list[np.ndarray], valid: list[np.ndarray]) -> tuple[list[np.ndarray], float]:
    """Masken je Linse (N x H x W, True = ausblenden) und der Anteil des Bildkreises, der ausgeblendet wird."""
    fixed, passing = [], []
    for f, v in zip(frames, valid):
        m, u = fixed_part(f, v) or (np.zeros_like(v), v)
        fixed.append(m & v)
        passing.append(u & v)
    masks = [np.repeat(m[None], len(f), 0) for f, m in zip(frames, fixed)]
    circle = sum(v.sum() * len(f) for f, v in zip(frames, valid))
    if sum(m.sum() for m in fixed) > 0.02 * sum(v.sum() for v in valid):
        # Stellen ohne klare Aussage (glatte Flächen) zählen zuerst nur schwach als Umgebung: Es kann auch Jacke sein
        unsure = [v & ~m & ~u for v, m, u in zip(valid, fixed, passing)]
        table = _evidence(_counts(frames, fixed), _counts(frames, passing) + _counts(frames, unsure, 0.1))
        for _ in range(2):  # zweite Runde mit dem genaueren Bild davon, was Körper ist
            for f, m, v, out in zip(frames, fixed, valid, masks):
                r = max(1, f.shape[1] // 80)
                count = np.maximum(_box(v.astype(np.float32), r), 1)
                for i, x in enumerate(f):
                    arms = _box(table[_bins(x)] * v, r) / count > 0.4
                    out[i] = (m | (_box(arms.astype(np.float32), max(1, r // 2)) > 0.5)) & v
            table = _evidence(_counts(frames, masks), _counts(frames, [~o & v for o, v in zip(masks, valid)]))
    return masks, float(sum(o.sum() for o in masks) / max(1, circle))


def in_view(masks: np.ndarray, xm: np.ndarray, ym: np.ndarray, h: int):
    """Masken beider Linsen (N x klein x 2·klein, nebeneinander) in eine Ansicht umrechnen: je Bild True = sichtbar.
    xm, ym: Quellpunkt je Bildpunkt im Bild der Höhe h, 65535 = außerhalb der Linse (wie insv.view_map, uint16)."""
    seen = xm != 65535
    small = masks.shape[1]
    # erst auf int64: 2880 · 240 passt nicht in 16 Bit
    x = np.where(seen, xm, 0).astype(np.int64) * small // h
    y = np.where(seen, ym, 0).astype(np.int64) * small // h
    for m in masks:
        yield seen & ~m[y, x]


def png(image: np.ndarray) -> bytes:
    """Graustufen-PNG aus uint8, oder aus einer Maske: weiß = nutzen, schwarz = ausblenden."""
    h, w = image.shape
    rows = np.zeros((h, w + 1), np.uint8)
    rows[:, 1:] = image * np.uint8(255) if image.dtype == bool else image

    def part(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + part(b"IDAT", zlib.compress(rows.tobytes(), 1)) + part(b"IEND", b""))
