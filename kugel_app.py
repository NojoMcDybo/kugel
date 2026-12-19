"""Kugel – vom 360-Video zum Gaussian Splat. Lokaler Server (127.0.0.1) plus eigenes Fenster.

    python kugel_app.py               starten (öffnet das Fenster)
    python kugel_app.py --no-browser  nur den Server (z. B. zum Testen im Browser)
    python kugel_app.py --port 47831

Aufbau: nur Python-Standardbibliothek, die Oberfläche ist eine Seite in web/
(nojo-Design), die Rechenarbeit erledigt pipeline.py mit ffmpeg, COLMAP und Brush.
"""
from __future__ import annotations

import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import pipeline as pl
import tools

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA = Path(os.environ.get("KUGEL_DATA", ROOT / "aufnahmen"))
EXAMPLE = ROOT / "beispiel" / "beispielraum.mp4"
APP_PORT = 47831
IDLE_CHECKS = 6  # 6 × 10 s ohne Lebenszeichen der Seite: Server beendet sich
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("application/octet-stream", ".ply")

projects: dict[str, pl.Project] = {}
runner: pl.Runner | None = None
seen = [0]


def load_projects():
    DATA.mkdir(parents=True, exist_ok=True)
    for d in sorted(DATA.iterdir()):
        if d.is_dir() and not d.name.startswith("_") and (d / "projekt.json").exists():
            try:
                projects[d.name] = pl.Project(d)
            except (ValueError, KeyError):
                pass


def summary(p: pl.Project) -> dict:
    d = p.public()
    steps = d["steps"]
    last = next((s for s in reversed(pl.STEPS) if steps[s].get("status") == "done"), None)
    running = next((s for s in pl.STEPS if steps[s].get("status") == "running"), None)
    error = next((s for s in pl.STEPS if steps[s].get("status") == "error"), None)
    info = steps["pruefen"].get("result") or {}
    return {"id": p.id, "name": d["name"], "created": d["created"], "preset": d.get("preset"),
            "last_done": last, "running": running, "error": error,
            "progress": steps[running].get("progress", 0) if running else None,
            "thumb": (p.dir / "titelbild.jpg").exists(), "duration": info.get("duration"),
            "size": f"{info['width']} × {info['height']}" if info else None}


def details(p: pl.Project) -> dict:
    d = p.public()
    d["estimates"] = {k: runner.estimate(p, k) for k in pl.PRESETS}
    d["log_tail"] = _tail(p.dir / "protokoll.txt", 30)
    return d


def _tail(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 12000))
        text = fh.read().decode("utf-8", "replace")
    return [l for l in text.splitlines() if l.strip()][-n:]


def presets_public() -> dict:
    return {k: {"label": v["label"], "bilder": v["bilder"], "views": len(v["views"]), "size": v["size"],
                "steps": v["steps"]} for k, v in pl.PRESETS.items()}


def pick_video() -> str | None:
    """Windows-Dateiauswahl (PowerShell, STA)."""
    script = ("Add-Type -AssemblyName System.Windows.Forms;"
              "$d = New-Object System.Windows.Forms.OpenFileDialog;"
              "$d.Title = '360-Video auswählen';"
              "$d.Filter = '360-Videos (*.mp4;*.mov;*.insv)|*.mp4;*.mov;*.insv|Alle Dateien (*.*)|*.*';"
              "if ($d.ShowDialog() -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; $d.FileName }")
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True,
                       creationflags=NO_WINDOW)
    path = r.stdout.decode("utf-8", "replace").strip()
    return path or None


def add_project(video: Path, name: str | None = None) -> pl.Project:
    p = pl.Project.create(DATA, video, name)
    projects[p.id] = p
    # Video sofort prüfen (schnell, braucht keine Grafikkarte), damit Titelbild und Eckdaten erscheinen
    pl.Runner(DATA / "_leistung.json").start(p, p.data["preset"], "pruefen")
    return p


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # --- Antworten -------------------------------------------------------------------------------------
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path, cache: bool = False):
        if not path.is_file():
            return self._json({"fehler": "nicht gefunden"}, 404)
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "max-age=3600" if cache else "no-cache")
        self.end_headers()
        with open(path, "rb") as fh:
            shutil.copyfileobj(fh, self.wfile, 1 << 20)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    # --- GET -------------------------------------------------------------------------------------------
    def do_GET(self):
        seen[0] = 0
        url = urlparse(self.path)
        parts = [unquote(x) for x in url.path.split("/") if x]
        try:
            if not parts:
                return self._file(WEB / "index.html")
            if parts[0] == "web":
                target = (WEB / "/".join(parts[1:])).resolve()
                if WEB not in target.parents:
                    return self._json({"fehler": "verboten"}, 403)
                return self._file(target, cache="vendor" in parts)
            if parts[0] == "dateien" and len(parts) >= 3 and parts[1] in projects:
                base = projects[parts[1]].dir
                target = (base / "/".join(parts[2:])).resolve()
                if base not in target.parents:
                    return self._json({"fehler": "verboten"}, 403)
                return self._file(target)
            if parts == ["api", "zustand"]:
                cur = runner.current
                return self._json({"tools": tools.status(), "busy": runner.busy(),
                                   "current": cur.id if cur else None, "presets": presets_public(),
                                   "example": EXAMPLE.exists(),
                                   "projects": [summary(p) for p in sorted(projects.values(),
                                                                           key=lambda p: -p.data["created"])]})
            if len(parts) == 3 and parts[:2] == ["api", "projekt"] and parts[2] in projects:
                return self._json(details(projects[parts[2]]))
            if parts == ["api", "ping"]:
                return self._json({"ok": True})
            return self._json({"fehler": "unbekannt"}, 404)
        except (ConnectionError, OSError):
            pass

    # --- POST ------------------------------------------------------------------------------------------
    def do_POST(self):
        seen[0] = 0
        parts = [unquote(x) for x in urlparse(self.path).path.split("/") if x]
        body = self._body()
        p = projects.get(parts[2]) if len(parts) >= 3 else None
        try:
            if parts == ["api", "hinzufuegen"]:
                path = body.get("pfad") or pick_video()
                if not path:
                    return self._json({"abgebrochen": True})
                if not Path(path).exists():
                    return self._json({"fehler": f"Datei nicht gefunden: {path}"}, 400)
                return self._json({"id": add_project(Path(path)).id})
            if parts == ["api", "beispiel"]:
                if not EXAMPLE.exists():
                    return self._json({"fehler": "Der Beispielraum fehlt. Einmal ausführen: "
                                                 ".venv\\Scripts\\python demo_scene.py"}, 400)
                return self._json({"id": add_project(EXAMPLE, "Beispielraum").id})
            if parts == ["api", "abbrechen"]:
                runner.cancel()
                return self._json({"ok": True})
            if not p:
                return self._json({"fehler": "Projekt unbekannt"}, 404)
            if parts[1] == "start":
                preset = body.get("stufe", pl.DEFAULT_PRESET)
                if preset not in pl.PRESETS:
                    return self._json({"fehler": "Stufe unbekannt"}, 400)
                missing = [tools.LABELS[k] for k, ok in tools.status().items() if not ok]
                if missing:
                    return self._json({"fehler": "Es fehlen Werkzeuge: " + ", ".join(missing)}, 400)
                if not runner.start(p, preset, body.get("bis", "training")):
                    return self._json({"fehler": "Es läuft schon eine Berechnung."}, 409)
                return self._json({"ok": True})
            if parts[1] == "stufe":
                if body.get("stufe") in pl.PRESETS and not (runner.current is p):
                    p.data["preset"] = body["stufe"]
                    p.save()
                return self._json({"ok": True})
            if parts[1] == "umbenennen":
                name = str(body.get("name", "")).strip()[:80]
                if name:
                    p.data["name"] = name
                    p.save()
                return self._json({"ok": True})
            if parts[1] == "ordner":
                subprocess.Popen(["explorer", str(p.dir)])
                return self._json({"ok": True})
            if parts[1] == "entfernen":
                if runner.current is p:
                    return self._json({"fehler": "Erst die laufende Berechnung abbrechen."}, 409)
                bin_ = DATA / "_papierkorb"
                bin_.mkdir(exist_ok=True)
                shutil.move(str(p.dir), str(bin_ / p.dir.name))
                projects.pop(p.id, None)
                return self._json({"ok": True})
            return self._json({"fehler": "unbekannt"}, 404)
        except (ConnectionError, OSError) as e:
            try:
                return self._json({"fehler": str(e)}, 500)
            except OSError:
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def open_window(url: str):
    """Eigenes Fenster: Edge im App-Modus mit eigenem Profil (keine Tabs, keine Adresszeile)."""
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        exe = Path(base or ".") / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if base and exe.exists():
            profile = DATA / "_fenster"
            first = [] if profile.exists() else ["--start-maximized"]
            return subprocess.Popen([str(exe), f"--app={url}", f"--user-data-dir={profile}", "--no-first-run",
                                     "--no-default-browser-check", *first])
    import webbrowser
    webbrowser.open(url)
    return None


def running_url() -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{APP_PORT}/api/ping", timeout=1) as r:
            if json.loads(r.read()).get("ok"):
                return f"http://127.0.0.1:{APP_PORT}/"
    except (OSError, ValueError):
        return None
    return None


def watchdog(srv):
    """Beenden, wenn die Seite eine Minute lang nichts mehr fragt (Fenster geschlossen)."""
    while True:
        time.sleep(10)
        seen[0] += 1
        if seen[0] > IDLE_CHECKS:
            runner.cancel()
            srv.shutdown()
            return


def main():
    global runner
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else APP_PORT
    if "--no-browser" not in sys.argv and (url := running_url()):
        open_window(url)
        return
    load_projects()
    runner = pl.Runner(DATA / "_leistung.json")
    srv = Server(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{srv.server_port}/"
    print(f"Kugel läuft unter {url}", flush=True)
    if "--no-browser" not in sys.argv:
        open_window(url)
        threading.Thread(target=watchdog, args=(srv,), daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
