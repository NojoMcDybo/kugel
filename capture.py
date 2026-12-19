"""Live-Aufnahme vom Handy: Bilder kommen einzeln als JPEG an und werden zu einem Video.

Zwei Wege, ein Ziel (dieselbe Aufnahme):
- **Über die Notch:** Die Notch macht das iPhone zur Windows-Kamera „Notch iPhone“. Das Kugel-Fenster öffnet diese
  Kamera selbst (getUserMedia) und schickt Bilder an `POST /api/aufnahme/bild` (nur 127.0.0.1).
- **Direkt:** Kugel startet einen zweiten Server im WLAN (HTTPS, eigenes Zertifikat, weil Safari die Kamera nur über
  HTTPS hergibt). Das iPhone öffnet die Seite per QR-Code und schickt Bilder an `POST /handy/<schlüssel>/bild`.
  Dieser Server kennt nur die Handy-Seite und diese Adressen, nichts von der übrigen App.

Bilder kommen immer als Vorschau an; gespeichert werden sie nur, solange die Aufnahme läuft. Beim Stopp setzt ffmpeg
sie zu `aufnahme.mp4` zusammen, daraus wird eine normale Aufnahme in Kugel.
"""
from __future__ import annotations

import json
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import tools

LAN_PORT = 47832
MAX_FRAME = 8 * 1024 * 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Breite und Höhe aus dem JPEG-Kopf (ohne Bildbibliothek)."""
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + seg
    return None


def lan_ip() -> str:
    """Adresse dieses PCs im WLAN/LAN (es wird nichts gesendet)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Capture:
    """Eine laufende oder vorbereitete Aufnahme. Thread-sicher; alle Zugriffe über die Methoden."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.lock = threading.Lock()
        self.active = False
        self.dir: Path | None = None
        self.frames = 0
        self.size: tuple[int, int] | None = None
        self.started = 0.0
        self.stopped = 0.0
        self.source = ""
        self.preview = b""
        self.preview_seq = 0
        self.preview_size: tuple[int, int] | None = None
        self.preview_spur = ""   # Live-Analyse des iPhones zu diesem Bild (Punkte fürs Netz), unverändert weitergereicht
        self.seen: dict[str, dict] = {}   # Quelle -> {zeit, name}
        self.rejected = 0
        self.saving: dict | None = None   # {"progress": 0..1} während des Zusammensetzens
        self.lan: ThreadingHTTPServer | None = None
        self.lan_url = ""
        self.lan_error = ""
        self.on_stop_request = None        # vom Handy ausgelöstes Stopp: App setzt zusammen
        self.key = self._load_key()

    # --- Schlüssel für die Handy-Adresse (bleibt gleich, damit ein Lesezeichen weiter passt) ---------------
    def _load_key(self) -> str:
        f = self.data_dir / "_handy.json"
        try:
            return json.loads(f.read_text(encoding="utf-8"))["schluessel"]
        except (OSError, ValueError, KeyError):
            key = secrets.token_urlsafe(12)
            self.data_dir.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"schluessel": key}), encoding="utf-8")
            return key

    # --- Bilder ------------------------------------------------------------------------------------------
    def frame(self, jpeg: bytes, source: str, name: str = "", spur: str = "") -> dict:
        """Ein Bild von einer Quelle. Immer Vorschau, gespeichert nur während der Aufnahme."""
        size = jpeg_size(jpeg)
        if not size:
            return {"ok": False, "fehler": "kein JPEG"}
        with self.lock:
            self.seen[source] = {"zeit": time.time(), "name": name or source}
            self.preview, self.preview_size = jpeg, size
            self.preview_spur = spur if len(spur) < 8000 and spur.isascii() else ""
            self.preview_seq += 1
            if not self.active or (self.source and source != self.source):
                return self._state_locked(ok=True)
            if self.size and size != self.size:
                self.rejected += 1  # anders gehalten als beim Start: COLMAP braucht gleich große Bilder
                return self._state_locked(ok=False, fehler="drehung")
            self.size = self.size or size
            self.frames += 1
            path = self.dir / f"b{self.frames:05d}.jpg"
            t = time.time() - self.started
        path.write_bytes(jpeg)
        with open(self.dir / "zeiten.txt", "a", encoding="utf-8") as fh:
            fh.write(f"{path.name} {t:.3f}\n")
        with self.lock:
            return self._state_locked(ok=True)

    def start(self, source: str) -> dict:
        with self.lock:
            if self.active or self.saving:
                return self._state_locked(ok=False, fehler="läuft schon")
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.dir = self.data_dir / "_aufnahme" / stamp
            self.dir.mkdir(parents=True)
            self.active, self.frames, self.size, self.rejected = True, 0, None, 0
            self.started, self.source = time.time(), source
            return self._state_locked(ok=True)

    def discard(self):
        with self.lock:
            d, self.active, self.dir = self.dir, False, None
        if d:
            shutil.rmtree(d, ignore_errors=True)

    def stop_and_build(self) -> Path | None:
        """Aufnahme beenden und als Video zusammensetzen. Gibt den Pfad des Videos zurück (oder None)."""
        with self.lock:
            if not self.active:
                return None
            self.active = False
            self.stopped = time.time()
            d, n = self.dir, self.frames
            dur = max(0.5, self.stopped - self.started)
            self.saving = {"progress": 0.0}
        if n < 8:
            shutil.rmtree(d, ignore_errors=True)
            with self.lock:
                self.saving = None
            raise ValueError("Zu wenige Bilder für einen Splat (mindestens 8).")
        fps = max(1.0, min(30.0, n / dur))
        out = d / "aufnahme.mp4"
        cmd = [tools.tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-framerate", f"{fps:.3f}",
               "-i", str(d / "b%05d.jpg"), "-c:v", "libx264", "-crf", "14", "-preset", "fast",
               "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-pix_fmt", "yuv420p", "-progress", "pipe:1", "-nostats",
               str(out)]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, creationflags=NO_WINDOW)
        for line in p.stdout:
            if line.startswith("frame="):
                with self.lock:
                    self.saving = {"progress": min(1.0, int(line[6:].strip() or 0) / n)}
        p.wait()
        with self.lock:
            self.saving = None
        if p.returncode != 0 or not out.exists():
            raise ValueError("Die Aufnahme ließ sich nicht als Video speichern (ffmpeg).")
        for f in d.glob("b*.jpg"):  # Einzelbilder stecken jetzt im Video
            f.unlink()
        return out

    # --- Zustand -----------------------------------------------------------------------------------------
    def _state_locked(self, **extra) -> dict:
        now = time.time()
        return {"aktiv": self.active, "bilder": self.frames, "quelle": self.source,
                "dauer": round((now if self.active else self.stopped) - self.started, 1) if self.started else 0,
                "groesse": self.size or self.preview_size, "abgelehnt": self.rejected, "speichern": self.saving,
                "vorschau": self.preview_seq,
                "quellen": {k: {"name": v["name"], "vor": round(now - v["zeit"], 1)} for k, v in self.seen.items()
                            if now - v["zeit"] < 30}, **extra}

    def state(self) -> dict:
        with self.lock:
            d = self._state_locked()
        d.update(handy={"url": self.lan_url, "fehler": self.lan_error, "an": self.lan is not None})
        return d

    def latest(self, after: int, wait: float = 0.6) -> tuple[int, bytes, str]:
        """Neuestes Vorschaubild; wartet kurz, falls noch keins neuer als `after` da ist."""
        end = time.time() + wait
        while time.time() < end:
            with self.lock:
                if self.preview_seq > after:
                    return self.preview_seq, self.preview, self.preview_spur
            time.sleep(0.03)
        with self.lock:
            return self.preview_seq, self.preview, self.preview_spur

    # --- direkter Weg: HTTPS-Server im WLAN ---------------------------------------------------------------
    def _cert(self, ip: str) -> tuple[Path, Path]:
        d = self.data_dir / "_zertifikat"
        d.mkdir(exist_ok=True)
        cert, key, stamp = d / "kugel.pem", d / "kugel-key.pem", d / "fuer.txt"
        host = socket.gethostname().lower()
        names = f"IP:{ip},DNS:{host}.local,DNS:{host}"
        if cert.exists() and key.exists() and stamp.exists() and stamp.read_text() == names:
            return cert, key
        openssl = tools.find("openssl")
        if not openssl:
            raise RuntimeError("Für die direkte Verbindung fehlt openssl (kommt mit Git für Windows).")
        r = subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                            "-out", str(cert), "-days", "800", "-subj", "/CN=Kugel", "-addext",
                            f"subjectAltName={names}"], capture_output=True, creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError("Das Zertifikat ließ sich nicht erzeugen: " + r.stderr.decode(errors="replace")[-200:])
        stamp.write_text(names)
        return cert, key

    def lan_start(self, files: dict) -> dict:
        """files: Pfad unter /handy/<schlüssel>/ -> (Inhalt, Content-Type); "" ist die Seite."""
        if self.lan:
            return self.state()
        try:
            ip = lan_ip()
            cert, key = self._cert(ip)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            srv = ThreadingHTTPServer(("0.0.0.0", LAN_PORT), _phone_handler(self, files))
            srv.daemon_threads = True
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.lan, self.lan_error = srv, ""
            self.lan_url = f"https://{ip}:{LAN_PORT}/handy/{self.key}/"
        except (OSError, RuntimeError, ssl.SSLError) as e:
            self.lan_error = str(e)
        return self.state()

    def lan_stop(self):
        if self.lan:
            self.lan.shutdown()
            self.lan.server_close()
            self.lan, self.lan_url = None, ""


def _phone_handler(cap: Capture, files: dict):
    class Phone(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _route(self) -> str | None:
            parts = [x for x in urlparse(self.path).path.split("/") if x]
            if len(parts) < 2 or parts[0] != "handy" or not secrets.compare_digest(parts[1], cap.key):
                self._json({"fehler": "Adresse ungültig. Bitte den QR-Code in Kugel neu scannen."}, 403)
                return None
            return "/".join(parts[2:])

        def do_GET(self):
            sub = self._route()
            if sub is None:
                return
            if sub in files:
                body, ctype = files[sub]
                return self._send(200, body.encode("utf-8"), ctype)
            if sub == "zustand":
                return self._json(cap.state())
            self._json({"fehler": "nicht gefunden"}, 404)

        def do_POST(self):
            sub = self._route()
            n = int(self.headers.get("Content-Length") or 0)
            if sub is None or n > MAX_FRAME:
                return
            body = self.rfile.read(n)
            q = dict(p.split("=", 1) for p in (urlparse(self.path).query or "").split("&") if "=" in p)
            who = "handy:" + q.get("c", self.client_address[0])[:40]
            if sub == "bild":
                return self._json(cap.frame(body, who, "iPhone (direkt)", self.headers.get("X-Spur") or ""))
            if sub == "steuern":
                action = json.loads(body or b"{}").get("aktion")
                if action == "start":
                    return self._json(cap.start(who))
                if action == "stopp" and cap.on_stop_request:
                    threading.Thread(target=cap.on_stop_request, daemon=True).start()
                    return self._json({"ok": True})
            self._json({"fehler": "nicht gefunden"}, 404)

    return Phone
