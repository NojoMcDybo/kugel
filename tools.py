"""Findet die externen Werkzeuge (ffmpeg, ffprobe, COLMAP, Brush).

Gesucht wird zuerst über Umgebungsvariablen (KUGEL_FFMPEG, KUGEL_COLMAP, KUGEL_BRUSH), dann in
D:\\Dev\\_tools, dann im PATH. So läuft die App ohne Installation, solange die Ordner dort liegen.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

TOOLS_DIR = Path(os.environ.get("KUGEL_TOOLS", r"D:\Dev\_tools"))

_CANDIDATES = {
    "ffmpeg": ["ffmpeg/ffmpeg-master-latest-win64-gpl/bin/ffmpeg.exe", "ffmpeg/bin/ffmpeg.exe"],
    "ffprobe": ["ffmpeg/ffmpeg-master-latest-win64-gpl/bin/ffprobe.exe", "ffmpeg/bin/ffprobe.exe"],
    "colmap": ["colmap/bin/colmap.exe"],
    "brush": ["brush/brush_app.exe"],
}
# nur für die direkte Handy-Verbindung (eigenes HTTPS-Zertifikat); kommt mit Git für Windows
_OPTIONAL = {"openssl": [r"C:\Program Files\Git\usr\bin\openssl.exe", r"C:\Program Files\Git\mingw64\bin\openssl.exe"]}

LABELS = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "colmap": "COLMAP", "brush": "Brush"}


def find(name: str) -> str | None:
    env = os.environ.get(f"KUGEL_{name.upper()}")
    if env and Path(env).exists():
        return env
    for rel in _CANDIDATES.get(name, []) + _OPTIONAL.get(name, []):
        p = TOOLS_DIR / rel  # absolute Pfade bleiben absolut
        if p.exists():
            return str(p)
    return shutil.which(name)


def tool(name: str) -> str:
    path = find(name)
    if not path:
        raise FileNotFoundError(f"{LABELS.get(name, name)} fehlt. Erwartet unter {TOOLS_DIR} (siehe README).")
    return path


def status() -> dict:
    """Welche Werkzeuge gefunden wurden: für die Anzeige in der App."""
    return {name: bool(find(name)) for name in _CANDIDATES}
