"""Vergleicht die von COLMAP gefundene Kamerafahrt mit der wahren Fahrt des Beispielraums.

    python genauigkeit.py <projektordner>

COLMAP kennt weder Maßstab noch Ursprung. Deshalb wird die gefundene Fahrt erst per Ähnlichkeits-
transformation (Drehung, Verschiebung, Maßstab; Umeyama) auf die wahre gelegt, dann der mittlere
Abstand in Zentimetern berechnet.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np


def umeyama(src: np.ndarray, dst: np.ndarray):
    """Beste Ähnlichkeitstransformation dst ≈ s * R @ src + t."""
    mu_s, mu_d = src.mean(0), dst.mean(0)
    a, b = src - mu_s, dst - mu_d
    cov = b.T @ a / len(src)
    u, d, vt = np.linalg.svd(cov)
    sign = np.eye(3)
    if np.linalg.det(u @ vt) < 0:
        sign[2, 2] = -1
    r = u @ sign @ vt
    s = np.trace(np.diag(d) @ sign) / a.var(0).sum()
    return s, r, mu_d - s * r @ mu_s


def check(project: Path, truth_file: Path) -> dict:
    truth = json.loads(truth_file.read_text(encoding="utf-8"))
    fps = truth["fps"]
    pos = np.array([b["position"] for b in truth["bilder"]])
    sel = json.loads((project / "bilder" / "auswahl.json").read_text(encoding="utf-8"))
    times = {s["datei"]: s["zeit"] for s in sel}
    cams = json.loads((project / "vorschau_punkte.json").read_text(encoding="utf-8"))["kameras"]
    src, dst = [], []
    for c in cams:
        name = c["name"].split("/")[-1]
        if name in times:
            src.append(c["c"])
            dst.append(pos[min(len(pos) - 1, round(times[name] * fps))])
    src, dst = np.array(src), np.array(dst)
    s, r, t = umeyama(src, dst)
    err = np.linalg.norm((s * (r @ src.T)).T + t - dst, axis=1)
    path_len = np.linalg.norm(np.diff(dst, axis=0), axis=1).sum()
    return {"bilder": len(src), "mittel_cm": round(float(err.mean() * 100), 2), "max_cm": round(float(err.max() * 100), 2),
            "weg_m": round(float(path_len), 2)}


if __name__ == "__main__":
    proj = Path(sys.argv[1])
    print(check(proj, Path(__file__).parent / "beispiel" / "beispielraum.wahrheit.json"))
