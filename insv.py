"""Liest Rohdateien der Insta360 (.insv) direkt, ohne Insta360 Studio.

Eine 360-Aufnahme der ONE R / ONE RS besteht aus zwei Dateien, je Linse eine (VID_…_00_….insv und VID_…_10_….insv).
Jede ist ein normales Video mit einem kreisrunden Fischaugenbild und einem Anhang am Dateiende. Im Anhang steht als
Text die Vermessung der beiden Linsen aus dem Werk („offset“): Mitte, Brennweite, Verzerrung, Drehung, Abstand.

Kugel setzt die beiden Bilder nicht zu einem 360-Bild zusammen (dabei entsteht eine Naht mit doppelten Kanten),
sondern schneidet aus jeder Linse eigene Kamerabilder. COLMAP und Brush rechnen dann mit zwei Linsen an zwei Orten.

Achsen überall wie in COLMAP: x rechts, y unten, z vorne. Rig = Linse 0.

Aufbau des Anhangs und der Vermessung nach github.com/AdrianEddy/telemetry-parser (MIT/Apache-2.0), dort aus
echten Dateien ermittelt; eine Beschreibung des Herstellers gibt es nicht.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

MAGIC = b"8db42d694ccc418790edff439fe026bf"
FOOTER = 72  # 32 Füllbytes, Länge des Anhangs (u32), Version (u32), MAGIC
_TEXT = {2: "kamera", 5: "offset", 53: "offset_v2", 54: "offset_v3"}  # Felder der Beschreibung (Protobuf)
_NUMBER = {131: "stream_type"}
_WINDOW = 27  # Ausschnitt: Vermessungsbild Breite, Höhe -> Videobild Breite, Höhe, Versatz x, y


class InsvError(Exception):
    """Fehler mit einer verständlichen Meldung für die Oberfläche."""


# --- Anhang ---------------------------------------------------------------------------------------------------
def _varint(b: bytes, o: int) -> tuple[int, int]:
    v = shift = 0
    while True:
        c = b[o]
        o += 1
        v |= (c & 0x7F) << shift
        if c < 0x80:
            return v, o
        shift += 7


def _fields(b: bytes):
    """Felder einer Protobuf-Nachricht: (Nummer, Wert); Untergruppen bleiben Bytes."""
    o = 0
    while o < len(b):
        key, o = _varint(b, o)
        kind = key & 7
        if kind == 0:
            v, o = _varint(b, o)
        elif kind == 1:
            v, o = b[o:o + 8], o + 8
        elif kind == 2:
            n, o = _varint(b, o)
            v, o = b[o:o + n], o + n
        elif kind == 5:
            v, o = b[o:o + 4], o + 4
        else:
            return
        yield key >> 3, v


def read_meta(path: Path) -> dict:
    """Kameraname und Linsenvermessung aus dem Anhang. Seriennummer und Ort werden bewusst nicht gelesen."""
    size = path.stat().st_size
    with open(path, "rb") as fh:
        if size < FOOTER:
            raise InsvError("Die Datei ist zu kurz für eine Insta360-Aufnahme.")
        fh.seek(size - FOOTER)
        foot = fh.read(FOOTER)
        if not foot.endswith(MAGIC):
            raise InsvError("Der Datei fehlen die Angaben der Kamera am Ende. Vielleicht ist sie nicht vollständig kopiert.")
        total = struct.unpack_from("<I", foot, 32)[0]
        if not FOOTER <= total <= size:
            raise InsvError("Die Angaben der Kamera am Dateiende sind beschädigt.")

        def at(pos: int, n: int) -> bytes:  # pos zählt vom Dateiende
            fh.seek(size - pos)
            return fh.read(n)

        data, pos = None, FOOTER + 6
        for _ in range(256):  # Einträge rückwärts: Daten, dann Format (u8), Art (u8), Länge (u32)
            if pos > total:
                break
            _, rid, n = struct.unpack("<BBI", at(pos, 6))
            if pos + n > total:
                break
            if rid == 0:  # Verzeichnis: Art (u8), Format (u8), Länge (u32), Ort ab Anfang des Anhangs (u32)
                table = at(pos + n, n)
                for k in range(0, len(table) - 9, 10):
                    r, _, ln, off = struct.unpack_from("<BBII", table, k)
                    if r == 1:
                        data = at(total - off, ln)
            elif rid == 1:
                data = at(pos + n, n)
            if data is not None:
                break
            pos += n + 6
    if data is None:
        raise InsvError("In der Datei fehlt die Beschreibung der Kamera.")
    out = {}
    try:
        for tag, v in _fields(data):
            if tag in _TEXT and isinstance(v, bytes):
                out[_TEXT[tag]] = v.decode("utf-8", "replace")
            elif tag in _NUMBER and isinstance(v, int):
                out[_NUMBER[tag]] = v
            elif tag == _WINDOW and isinstance(v, bytes):
                w = dict(_fields(v))
                signed = [x - (1 << 64) if x >> 63 else x for x in (w.get(i, 0) for i in range(1, 7))]
                if all(signed[:4]):
                    out["fenster"] = signed
    except IndexError:
        pass  # abgeschnitten: was bis dahin gelesen wurde, reicht oft
    return out


# --- Linsen ---------------------------------------------------------------------------------------------------
@dataclass
class Lens:
    """Eine Linse: von einer Richtung im Rig zum Bildpunkt. Angaben in Bildpunkten des Vermessungsbildes."""
    kind: str                      # "mei" (Kugelmodell), "poly" (r als Polynom des Winkels)
    focal: tuple[float, float]
    centre: tuple[float, float]
    width: float                   # Breite und Höhe des Vermessungsbildes je Linse
    height: float
    limit: float                   # größter Winkel zur Blickrichtung, den die Linse sieht (Bogenmaß)
    xi: float = 0.0
    k: tuple = ()                  # mei: k1 k2 k3 p1 p2; poly: Beiwerte von θ, θ², θ³, θ⁴ (in Bildpunkten)
    rot: np.ndarray = field(default_factory=lambda: np.eye(3))  # Rig <- Linse
    pos: np.ndarray = field(default_factory=lambda: np.zeros(3))  # Ort der Linse im Rig (Meter)

    def project(self, d: np.ndarray, width: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Richtungen im Rig (… x 3) -> Bildpunkte (u, v) in einem Bild dieser Breite und ob die Linse dorthin sieht."""
        d = d @ self.rot  # Linse <- Rig: R^T d, als Zeilenvektoren d R
        d = d / np.linalg.norm(d, axis=-1, keepdims=True)
        theta = np.arccos(np.clip(d[..., 2], -1, 1))
        seen = theta <= self.limit
        if self.kind == "mei":
            z = np.maximum(d[..., 2] + self.xi, 1e-6)
            x, y = d[..., 0] / z, d[..., 1] / z
            k1, k2, k3, p1, p2 = self.k
            r2 = x * x + y * y
            radial = 1 + r2 * (k1 + r2 * (k2 + r2 * k3))
            u = self.focal[0] * (x * radial + 2 * p1 * x * y + p2 * (r2 + 2 * x * x))
            v = self.focal[1] * (y * radial + p1 * (r2 + 2 * y * y) + 2 * p2 * x * y)
        else:
            r = sum(c * theta ** (i + 1) for i, c in enumerate(self.k))
            s = np.maximum(np.hypot(d[..., 0], d[..., 1]), 1e-9)
            u, v = r * d[..., 0] / s, r * d[..., 1] / s
        scale = width / (self.width - 1)  # die Vermessung zählt Bildpunktmitten ab null
        return (u + self.centre[0]) * scale, (v + self.centre[1]) * scale, seen


def _rx(a):
    c, s = np.cos(a), np.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def _ry(a):
    c, s = np.cos(a), np.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _rz(a):
    c, s = np.cos(a), np.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def _vendor(yaw, pitch, roll, half_turn: bool) -> np.ndarray:
    """Drehung aus der Vermessung (Grad): Linse <- Welt. Linse 0 steht im Text um 180° verdreht."""
    y, p, r = np.radians([yaw, pitch, roll])
    m = _ry(p + np.pi / 2) @ _rz(y) @ _rx(r)
    return m @ _rz(np.pi) if half_turn else m


# Fassung 1 nennt nur den Bildradius. Die Linsenkurve dazu gehört zum Linsentyp: r(θ) ~ c1·θ + c2·θ² + c3·θ³ + c4·θ⁴,
# θ in Grad (Werte aus telemetry-parser). 33 = 360-Objektiv der ONE R.
_CURVES = {33: (0.024134, -7.4557e-05, 2.0846e-06, -1.4576e-08), 27: (0.023693, -5.9584e-05, 1.8402e-06, -1.4809e-08),
           38: (0.024336, -7.55532e-05, 2.13171e-06, -1.5040305e-08), 39: (0.0236785, -5.894477e-05, 1.810191e-06, -1.4521993e-08),
           40: (0.0259398, -7.3377467e-05, 2.2925e-06, -1.7776969e-08), 41: (0.02413266, -7.451592e-05, 2.0839511e-06, -1.4573211e-08),
           43: (0.02586, -8.1e-05, 2.41e-06, -1.819e-08)}
_CURVES[19] = _CURVES[33]
HALF_FIELD = {**{t: 100.0 for t in (19, 33, 38, 40, 41, 44, 70, 71)}}  # Grad je Linsentyp, sonst 95


def parse_offset(text: str, window: list | None = None) -> list[Lens]:
    """Die Linsenvermessung lesen. Es gibt sie in mehreren Fassungen, erkennbar an der letzten Zahl.
    window: Das Video ist nur die Mitte des Vermessungsbildes (ONE R: 2880 von 3040 Bildpunkten)."""
    try:
        num = [float(t) for t in text.strip().split("_")]
        n, version = int(num[0]), int(num[-1]) >> 16
        per = {0: 6, 2: 16, 3: 19}[version]
        if n not in (1, 2) or len(num) != n * per + (4 if version == 0 else 2):
            raise ValueError
    except (ValueError, KeyError, IndexError):
        raise InsvError("Die Linsenvermessung in der Datei hat ein unbekanntes Format.") from None
    lenses, base = [], _vendor(0, 0, 90, n == 2)
    for i in range(n):
        t = num[1 + i * per: 1 + (i + 1) * per]
        if version == 3:
            xi, fx, fy, cx, cy, yaw, pitch, roll = t[:8]
            pos, k, (w, h, kind) = t[8:11], t[11:16], t[16:]
        else:
            radius, cx, cy, yaw, pitch, roll = t[:6]
            pos, k, (w, h, kind) = (t[6:9], t[9:13], t[13:]) if version == 2 else \
                ([0, 0, 0], None, (num[-3], num[-2], int(num[-1]) & 0xFF))
            if k is None:  # unbekannter Typ: gleichmäßig über den Winkel
                k = [c * np.degrees(1) ** (j + 1) for j, c in enumerate(_CURVES.get(int(kind), (1, 0, 0, 0)))]
        limit = np.radians(HALF_FIELD.get(int(kind), 95.0))
        shape = dict(centre=(cx - i * w / n, cy), width=w / n, height=h, limit=float(limit),
                     rot=base @ _vendor(yaw, pitch, roll, n == 2 and i == 0).T, pos=np.array(pos, float))
        if version == 3:
            lenses.append(Lens("mei", (fx, fy), xi=xi, k=tuple(k), **shape))
        else:  # radius = Bildradius am Rand des Blickfelds
            f = radius / sum(c * limit ** (j + 1) for j, c in enumerate(k))
            lenses.append(Lens("poly", (f, f), k=tuple(f * c for c in k), **shape))
    for lens in lenses:
        if window and abs(lens.width * window[1] - lens.height * window[0]) < 1:
            src, dst, k = np.array(window[:2]), np.array(window[2:4]), window[0] / lens.width
            lens.centre = tuple(k * (np.array(lens.centre) + 0.5) - 0.5 - (src - dst) / 2 - np.array(window[4:6]))
            lens.focal, lens.width, lens.height = tuple(k * f for f in lens.focal), float(dst[0]), float(dst[1])
            if lens.kind == "poly":
                lens.k = tuple(k * c for c in lens.k)
    origin = lenses[0].pos.copy()  # Rig = Linse 0
    for lens in lenses:
        lens.pos = lens.pos - origin
    return lenses


def best_offset(meta: dict) -> str:
    """Die genaueste vorhandene Fassung der Vermessung, die sich lesen lässt."""
    last = None
    for key in ("offset_v3", "offset_v2", "offset"):
        if meta.get(key):
            try:
                parse_offset(meta[key])
                return meta[key]
            except InsvError as e:
                last = e
    raise last or InsvError("In der Datei fehlt die Linsenvermessung der Kamera.")


# --- Dateien einer Aufnahme -------------------------------------------------------------------------------------
_NAME = re.compile(r"^(VID_\d{8}_\d{6})_(\d\d)_(\d+)$", re.I)


def first_file(path: Path) -> Path:
    """Die Datei der vorderen Linse, auch wenn die der hinteren gewählt wurde."""
    m = _NAME.match(path.stem)
    if m and m[2] == "10":
        front = path.with_name(f"{m[1]}_00_{m[3]}{path.suffix}")
        if front.exists():
            return front
    return path


def second_file(path: Path) -> Path | None:
    """Die Datei der hinteren Linse zur vorderen (None, wenn der Name nicht dem Muster der Kamera folgt)."""
    m = _NAME.match(path.stem)
    return path.with_name(f"{m[1]}_10_{m[3]}{path.suffix}") if m and m[2] == "00" else None


def title(path: Path) -> str | None:
    """Lesbarer Name aus dem Dateinamen der Kamera, z. B. „360° 25.12. 14:05“."""
    m = _NAME.match(path.stem)
    return f"360° {m[1][10:12]}.{m[1][8:10]}. {m[1][13:15]}:{m[1][15:17]}" if m else None


# --- Ansichten --------------------------------------------------------------------------------------------------
def view_rotation(yaw: float, pitch: float) -> np.ndarray:
    """Rig <- Ansicht (Grad): yaw nach rechts, pitch nach oben, wie bei den Ansichten aus einem 360-Video."""
    return _ry(np.radians(yaw)) @ _rx(np.radians(pitch))


def lens_for(lenses: list[Lens], d: np.ndarray) -> int:
    """Die Linse, die in diese Richtung am geradesten blickt."""
    return int(np.argmax([lens.rot[:, 2] @ d for lens in lenses]))


def _to_map(lenses, d, width, height, which=None):
    """Karten für ffmpeg remap: Zu jedem Zielpunkt der Quellpunkt im Doppelbild (Linse 0 links, Linse 1 rechts)."""
    if which is None:  # je Richtung die bessere Linse (für das Übersichtsbild)
        pick = np.argmax(np.stack([d @ lens.rot[:, 2] for lens in lenses]), axis=0)
    else:
        pick = np.full(d.shape[:-1], which)
    mx, my = np.zeros(pick.shape), np.zeros(pick.shape)
    seen = np.zeros(pick.shape, bool)
    for i, lens in enumerate(lenses):
        u, v, ok = lens.project(d, width)
        ok &= (u >= 0) & (u < width) & (v >= 0) & (v < height)
        sel = pick == i
        mx[sel], my[sel], seen[sel] = u[sel] + i * width, v[sel], ok[sel]
    outside = 65535  # remap füllt Punkte außerhalb des Bildes schwarz
    xm = np.where(seen, np.floor(mx), outside).astype(np.uint16)
    ym = np.where(seen, np.floor(my), outside).astype(np.uint16)
    return xm, ym, float(seen.mean())


def view_map(lenses, which: int, yaw: float, pitch: float, size: int, width: int, height: int):
    """Karte für eine normale Kamera mit 90° Blickwinkel, size x size. Dritter Wert: Anteil, den die Linse sieht."""
    c = (np.arange(size) + 0.5) / size * 2 - 1
    x, y = np.meshgrid(c, c)
    d = np.stack([x, y, np.ones_like(x)], axis=-1) @ view_rotation(yaw, pitch).T
    return _to_map(lenses, d, width, height, which)


def circle(lens: Lens, size: int) -> np.ndarray:
    """Der runde Bildbereich einer Linse als Maske size x size, knapp innerhalb des Randes."""
    edge = np.array([[np.sin(lens.limit * 0.97), 0, np.cos(lens.limit * 0.97)], [0, 0, 1]]) @ lens.rot.T
    u, v, _ = lens.project(edge, size)
    y, x = np.mgrid[0:size, 0:size] + 0.5
    return np.hypot(x - u[1], y - v[1]) < np.hypot(u[0] - u[1], v[0] - v[1])


def pano_map(lenses, out_width: int, width: int, height: int):
    """Karte für ein einfaches 360-Übersichtsbild (2:1, mit Naht): Titelbild in der Oberfläche."""
    lon = ((np.arange(out_width) + 0.5) / out_width * 2 - 1) * np.pi
    lat = (0.5 - (np.arange(out_width // 2) + 0.5) / (out_width // 2)) * np.pi
    lon, lat = np.meshgrid(lon, lat)
    d = np.stack([np.cos(lat) * np.sin(lon), -np.sin(lat), np.cos(lat) * np.cos(lon)], axis=-1)
    return _to_map(lenses, d, width, height)


def write_pgm(path: Path, m: np.ndarray):
    """16-Bit-Graubild, das ffmpeg als Karte liest."""
    h, w = m.shape
    path.write_bytes(f"P5\n{w} {h}\n65535\n".encode() + m.astype(">u2").tobytes())
