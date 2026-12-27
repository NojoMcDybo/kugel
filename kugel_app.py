"""Kugel – vom Video (360° oder Handy) zum Gaussian Splat. Lokaler Server (127.0.0.1) plus eigenes Fenster.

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

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # wir verteilen selbst auf die Kerne; muss vor numpy stehen, sonst mehr als doppelt so langsam

import capture
import insv
import notch
import pipeline as pl
import tools

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA = Path(os.environ.get("KUGEL_DATA", ROOT / "aufnahmen"))
EXAMPLE = ROOT / "beispiel" / "beispielraum.mp4"
FLAT_EXAMPLE = ROOT / "beispiel" / "handyvideo.mp4"
FIGURE_EXAMPLE = ROOT / "beispiel" / "turnen.mp4"
APP_PORT = 47831
IDLE_CHECKS = 6  # 6 × 10 s ohne Lebenszeichen der Seite: Server beendet sich
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("application/octet-stream", ".ply")

projects: dict[str, pl.Project] = {}
runner: pl.Runner | None = None
cap: capture.Capture | None = None
seen = [0]
last_capture = {"id": None, "fehler": None}


def load_projects():
    DATA.mkdir(parents=True, exist_ok=True)
    for d in sorted(DATA.iterdir()):
        if d.is_dir() and not d.name.startswith("_") and (d / "projekt.json").exists():
            try:
                projects[d.name] = pl.Project(d)
                pl.upgrade_preview(projects[d.name])
            except (ValueError, KeyError):
                pass


def summary(p: pl.Project) -> dict:
    d = p.public()
    steps = d["steps"]
    last = next((s for s in reversed(pl.STEPS) if steps[s].get("status") == "done"), None)
    running = next((s for s in pl.STEPS if steps[s].get("status") == "running"), None)
    error = next((s for s in pl.STEPS if steps[s].get("status") == "error"), None)
    info = steps["pruefen"].get("result") or {}
    person = d.get("person") or {}
    if person.get("status") == "running":
        running, steps = "person", {**steps, "person": person}
    return {"id": p.id, "name": d["name"], "created": d["created"], "preset": d.get("preset"),
            "last_done": last, "running": running, "error": error,
            "progress": steps[running].get("progress", 0) if running else None,
            "thumb": (p.dir / "titelbild.jpg").exists(), "duration": info.get("duration"), "kind": info.get("kind"),
            "size": f"{info['width']} × {info['height']}" if info else None}


def details(p: pl.Project) -> dict:
    d = p.public()
    d["estimates"] = {k: runner.estimate(p, k) for k in pl.PRESETS}
    d["log_tail"] = _tail(p.dir / "protokoll.txt", 30)
    d["verzerrt"] = pl.stretched(p)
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
                "steps": v["steps"], "flach": v["flach"]} for k, v in pl.PRESETS.items()}


def camera_folder(drives=None) -> Path | None:
    """Der Aufnahmeordner einer angesteckten Kamera (DCIM\\Camera01 bei der Insta360, sonst DCIM)."""
    for d in drives or [Path(f"{c}:/") for c in "DEFGHIJKLMNOPQRSTUVWXYZ"]:
        try:
            dcim = d / "DCIM"
            if dcim.is_dir():
                return dcim / "Camera01" if (dcim / "Camera01").is_dir() else dcim
        except OSError:  # Laufwerk ohne Karte
            continue
    return None


def pick_video(title="Video auswählen (360° oder Handy)") -> str | None:
    """Windows-Dateiauswahl (PowerShell, STA). Hängt eine Kamera als Laufwerk am PC, beginnt sie dort."""
    card = camera_folder()
    start = f"$d.InitialDirectory = '{card}';" if card else ""
    script = ("Add-Type -AssemblyName System.Windows.Forms;"
              "$d = New-Object System.Windows.Forms.OpenFileDialog;"
              f"$d.Title = '{title}';"
              "$d.Filter = 'Videos (*.mp4;*.mov;*.m4v;*.insv)|*.mp4;*.mov;*.m4v;*.insv|Alle Dateien (*.*)|*.*';"
              + start +
              "if ($d.ShowDialog() -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; $d.FileName }")
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True,
                       creationflags=NO_WINDOW)
    path = r.stdout.decode("utf-8", "replace").strip()
    return path or None


def finish_capture():
    """Aufnahme beenden, als Video speichern und als neue Aufnahme anlegen (vom Fenster, Handy oder der Notch)."""
    try:
        video = cap.stop_and_build()
    except (ValueError, FileNotFoundError) as e:
        last_capture.update(id=None, fehler=str(e))
        return None
    if not video:
        return None
    p = add_project(video, time.strftime("Handy %d.%m. %H:%M"))
    last_capture.update(id=p.id, fehler=None)
    return p


def notch_state() -> dict | None:
    """Was die Notch zeigen soll (None: nichts)."""
    st = cap.state() if cap else {}
    if st.get("aktiv"):
        sec = int(st["dauer"])
        return {"subtitle": f"Aufnahme läuft · {st['bilder']} Bilder", "value": f"{sec // 60}:{sec % 60:02d}",
                "progress": -1, "actions": [{"id": "stopp", "label": "Stopp", "icon": "stop"}]}
    if st.get("speichern"):
        return {"subtitle": "Aufnahme wird gespeichert", "progress": st["speichern"]["progress"]}
    cur = runner.current if runner else None
    if cur and runner.busy():
        s = next((k for k in pl.STEPS if cur.step(k).get("status") == "running"), None)
        if s:
            prog = cur.step(s).get("progress", 0)
            return {"subtitle": f"{cur.data['name']} · {pl.STEP_LABELS[s]}", "value": f"{round(prog * 100)} %",
                    "progress": prog, "actions": [{"id": "abbrechen", "label": "Abbrechen", "icon": "close"}]}
        person = cur.data.get("person") or {}
        if person.get("status") == "running":
            prog = person.get("progress", 0)
            return {"subtitle": f"{cur.data['name']} · Person", "value": f"{round(prog * 100)} %", "progress": prog,
                    "actions": [{"id": "abbrechen", "label": "Abbrechen", "icon": "close"}]}
    # kurz nach dem Ende: Ergebnis zeigen (10 min), beim ersten Mal klappt die Notch auf
    for p in projects.values():
        tr = p.step("training")
        age = time.time() - (tr.get("finished") or 0)
        if tr.get("status") == "done" and age < 600:
            ply = p.dir / "splat" / "ergebnis.ply"
            return {"subtitle": f"{p.data['name']} · Splat fertig", "value": "✓", "progress": 1,
                    "alert": age < 4, "ttl": 600, "shelf": [str(ply)] if ply.exists() else None}
    return None


def add_project(video: Path, name: str | None = None) -> pl.Project:
    p = pl.Project.create(DATA, video, name or insv.title(video))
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

    def _guard(self, fn):
        """Unerwartete Fehler: als Antwort melden und mitschreiben, statt die Verbindung wortlos zu schließen."""
        try:
            fn()
        except (ConnectionError, BrokenPipeError):
            pass
        except Exception as e:
            import traceback
            with open(DATA / "_server_fehler.txt", "a", encoding="utf-8") as fh:
                fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {self.command} {self.path}\n{traceback.format_exc()}\n")
            try:
                self._json({"fehler": f"Interner Fehler: {e}"}, 500)
            except OSError:
                pass

    def do_GET(self):
        self._guard(self._get)

    def do_POST(self):
        self._guard(self._post)

    # --- GET -------------------------------------------------------------------------------------------
    def _get(self):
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
                known = {p.data["video"] for p in projects.values()}
                return self._json({"tools": tools.status(), "busy": runner.busy(),
                                   "current": cur.id if cur else None, "presets": presets_public(),
                                   "example": EXAMPLE.exists(), "flach_beispiel": FLAT_EXAMPLE.exists(),
                                   "figur_beispiel": FIGURE_EXAMPLE.exists(),
                                   "notch": {"an": notch.available(), "videos": notch.received_videos(known)},
                                   "projects": [summary(p) for p in sorted(projects.values(),
                                                                           key=lambda p: -p.data["created"])]})
            if len(parts) == 3 and parts[:2] == ["api", "projekt"] and parts[2] in projects:
                return self._json(details(projects[parts[2]]))
            if parts == ["api", "ping"]:
                return self._json({"ok": True})
            if parts == ["api", "aufnahme"]:
                return self._json({**cap.state(), "notch": notch.available(), "letzte": last_capture})
            if parts == ["api", "aufnahme", "vorschau"]:
                after = int((dict(q.split("=", 1) for q in url.query.split("&") if "=" in q)).get("nach", 0) or 0)
                seq, jpeg, spur = cap.latest(after)
                if not jpeg:
                    return self._json({"fehler": "noch kein Bild"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg)))
                self.send_header("X-Bild", str(seq))
                if spur:
                    self.send_header("X-Spur", spur)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(jpeg)
            return self._json({"fehler": "unbekannt"}, 404)
        except (ConnectionError, OSError):
            pass

    # --- POST ------------------------------------------------------------------------------------------
    def _post(self):
        seen[0] = 0
        parts = [unquote(x) for x in urlparse(self.path).path.split("/") if x]
        if parts == ["api", "aufnahme", "bild"]:  # Bild aus dem Kugel-Fenster (Kamera „Notch iPhone“ o. a.)
            n = int(self.headers.get("Content-Length") or 0)
            if n > capture.MAX_FRAME:
                return self._json({"fehler": "zu groß"}, 413)
            return self._json(cap.frame(self.rfile.read(n), "fenster", "Kamera am PC", self.headers.get("X-Spur") or ""))
        body = self._body()
        p = projects.get(parts[2]) if len(parts) >= 3 else None
        try:
            if parts == ["api", "aufnahme", "start"]:
                src = "fenster"
                if body.get("quelle") == "handy":  # das Handy, das zuletzt Bilder geschickt hat
                    phones = {k: v for k, v in cap.state()["quellen"].items() if k.startswith("handy:") and v["vor"] < 5}
                    if not phones:
                        return self._json({"fehler": "Kein Handy verbunden. QR-Code mit dem iPhone scannen."}, 409)
                    src = min(phones, key=lambda k: phones[k]["vor"])
                return self._json(cap.start(src))
            if parts == ["api", "aufnahme", "stopp"]:
                p2 = finish_capture()
                if not p2:
                    return self._json({"fehler": last_capture["fehler"] or "Es läuft keine Aufnahme."}, 409)
                return self._json({"id": p2.id})
            if parts == ["api", "aufnahme", "verwerfen"]:
                cap.discard()
                return self._json({"ok": True})
            if parts == ["api", "handy", "an"]:
                return self._json(cap.lan_start({
                    "": ((WEB / "handy.html").read_text(encoding="utf-8"), "text/html; charset=utf-8"),
                    "spur.js": ((WEB / "spur.js").read_text(encoding="utf-8"), "text/javascript; charset=utf-8")}))
            if parts == ["api", "handy", "aus"]:
                cap.lan_stop()
                return self._json({"ok": True})
            if parts == ["api", "notch"]:  # Knopf in der Notch-Activity
                if body.get("action") == "abbrechen":
                    runner.cancel()
                elif body.get("action") == "stopp":
                    threading.Thread(target=finish_capture, daemon=True).start()
                return self._json({"ok": True})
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
                if body.get("art") == "flach":
                    if not FLAT_EXAMPLE.exists():
                        return self._json({"fehler": "Das Beispiel-Handyvideo fehlt (demo_scene.py --flach)."}, 400)
                    return self._json({"id": add_project(FLAT_EXAMPLE, "Beispielraum (Handy)").id})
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
            if parts[1] == "person":
                if p.step("training").get("status") != "done":
                    return self._json({"fehler": "Erst den Splat fertig bauen, dann kommt die Person hinein."}, 409)
                if pl.stretched(p):
                    return self._json({"fehler": "Dieser Raum ist zu hoch geraten. Klick erst einmal auf „Weiterbauen“."}, 409)
                if runner.busy():
                    return self._json({"fehler": "Es läuft schon eine Berechnung."}, 409)
                path = str(FIGURE_EXAMPLE) if body.get("beispiel") else body.get("pfad") or pick_video("Video mit der Person auswählen")
                if not path:
                    return self._json({"abgebrochen": True})
                if not Path(path).exists():
                    return self._json({"fehler": f"Datei nicht gefunden: {path}"}, 400)
                if not runner.start_person(p, Path(path)):
                    return self._json({"fehler": "Es läuft schon eine Berechnung."}, 409)
                return self._json({"ok": True})
            if parts[1] == "person-weg":
                if runner.current is p:
                    return self._json({"fehler": "Erst die laufende Berechnung abbrechen."}, 409)
                if (p.dir / "person").exists():
                    bin_ = DATA / "_papierkorb"
                    bin_.mkdir(exist_ok=True)
                    shutil.move(str(p.dir / "person"), str(bin_ / f"{p.dir.name}-person-{time.strftime('%H%M%S')}"))
                p.data.pop("person", None)
                p.save()
                return self._json({"ok": True})
            if parts[1] == "stueck":
                try:
                    piece = pl.piece_project(p, int(body.get("nr", -1)), DATA, runner)
                    projects[piece.id] = piece
                    return self._json({"id": piece.id})
                except (ValueError, TypeError) as e:
                    return self._json({"fehler": str(e)}, 409)
            if parts[1] == "stufe":
                if body.get("stufe") in pl.PRESETS and not (runner.current is p):
                    p.data["preset"] = body["stufe"]
                    p.save()
                return self._json({"ok": True})
            if parts[1] == "abschnitt":
                if runner.current is p:
                    return self._json({"fehler": "Der Abschnitt lässt sich während der Berechnung nicht ändern."}, 409)
                try:
                    pl.set_section(p, float(body.get("von")), float(body.get("bis")))
                except (ValueError, TypeError) as e:
                    return self._json({"fehler": str(e)}, 400)
                p.save()
                return self._json({"abschnitt": p.data["abschnitt"]})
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
            if cap and cap.active:  # Handy nimmt gerade auf: weiterlaufen
                seen[0] = 0
                continue
            runner.cancel()
            srv.shutdown()
            return


def main():
    global runner, cap
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else APP_PORT
    if "--no-browser" not in sys.argv and (url := running_url()):
        open_window(url)
        return
    load_projects()
    runner = pl.Runner(DATA / "_leistung.json")
    cap = capture.Capture(DATA)
    cap.on_stop_request = finish_capture
    srv = Server(("127.0.0.1", port), Handler)
    notch.Notifier(notch_state, WEB / "kugel.svg", ROOT / "Kugel starten.cmd",
                   f"http://127.0.0.1:{srv.server_port}/api/notch").start()
    url = f"http://127.0.0.1:{srv.server_port}/"
    print(f"Kugel läuft unter {url}", flush=True)
    if "--no-browser" not in sys.argv:
        open_window(url)
        threading.Thread(target=watchdog, args=(srv,), daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
