"""Anbindung an die Notch (D:\\Dev\\notch), falls sie läuft. Ohne Notch passiert hier einfach nichts.

- Live Activity „Kugel“: laufende Aufnahme oder Berechnung mit Fortschritt, Abbrechen-Knopf, am Ende „Splat fertig“
  (die Notch klappt kurz auf) und die fertige Datei in der Ablage. Schnittstelle: http://127.0.0.1:47800
- Videos, die vom iPhone über „Teilen › Notch“ oder LocalSend kommen, landen in Downloads\\Notch; Kugel bietet sie an.
- Die Kamera „Notch iPhone“ nutzt das Kugel-Fenster direkt (siehe capture.py).
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:47800"
ACT_ID = "kugel"
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
RECEIVE_DIR = Path(os.environ.get("USERPROFILE", "~")).expanduser() / "Downloads" / "Notch"

_ok = {"t": 0.0, "v": False}


def _req(method: str, path: str, body: dict | None = None, timeout: float = 0.6):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return resp.read()


def available() -> bool:
    """Läuft die Notch? (höchstens alle 5 s nachgefragt)"""
    if time.time() - _ok["t"] > 5:
        try:
            _ok["v"] = _req("GET", "/health", timeout=0.4).strip() == b"ok"
        except OSError:
            _ok["v"] = False
        _ok["t"] = time.time()
    return _ok["v"]


def received_videos(known: set[str], days: int = 14) -> list[dict]:
    """Neue Videos aus dem Empfangsordner der Notch (vom iPhone geschickt), neueste zuerst."""
    if not RECEIVE_DIR.is_dir():
        return []
    cutoff = time.time() - days * 86400
    out = []
    for f in RECEIVE_DIR.iterdir():
        if f.suffix.lower() in VIDEO_EXT and f.is_file():
            st = f.stat()
            if st.st_mtime > cutoff and str(f) not in known:
                out.append({"pfad": str(f), "name": f.name, "mb": round(st.st_size / 1e6, 1), "zeit": st.st_mtime})
    return sorted(out, key=lambda x: -x["zeit"])[:5]


class Notifier:
    """Hält die Activity in der Notch aktuell. `state()` liefert, was gerade los ist (oder None)."""

    def __init__(self, state, icon_svg: Path, open_path: Path, action_url: str):
        self.state = state
        self.icon = "data:image/svg+xml;base64," + base64.b64encode(icon_svg.read_bytes()).decode()
        self.open = str(open_path)
        self.action_url = action_url
        self.last: str | None = None
        self.last_sent = 0.0
        self.shown = False

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                self.tick()
            except Exception:  # Notch ist Zugabe: nie die App stören
                pass
            time.sleep(1.0)

    def tick(self):
        want = self.state()
        if not available():
            self.shown = False
            return
        if want is None:
            if self.shown:
                try:
                    _req("DELETE", f"/activity/{ACT_ID}")
                except OSError:
                    pass
                self.shown, self.last = False, None
            return
        act = {"id": ACT_ID, "title": "Kugel", "app": "Kugel", "icon": self.icon, "open": self.open,
               "color": "#75b8ff", "ttl": 30, "priority": 1, **want}
        for a in act.get("actions", []):
            a.setdefault("post", self.action_url)
        shelf = act.pop("shelf", None)
        key = json.dumps(act, sort_keys=True)
        if key == self.last and time.time() - self.last_sent < 10:
            return
        _req("POST", "/activity", act)
        if shelf and key != self.last:
            try:
                _req("POST", "/shelf", {"paths": shelf})
            except OSError:
                pass
        self.last, self.last_sent, self.shown = key, time.time(), True
