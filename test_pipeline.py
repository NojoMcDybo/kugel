"""Schnelle Tests ohne ffmpeg/COLMAP/Brush:  .venv\\Scripts\\python -m unittest test_pipeline -v"""
import json
import math
import shutil
import struct
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

import pipeline as pl


def rot(q, v):
    """Vektor v mit Quaternion q = (w, x, y, z) drehen."""
    w, x, y, z = q
    R = pl._qrot(w, x, y, z)
    return [sum(R[i][j] * v[j] for j in range(3)) for i in range(3)]


class RigTest(unittest.TestCase):
    """Die Ansichten eines 360-Bildes sind fest verbunden; die Drehungen müssen zu ffmpeg v360 passen."""

    def cam_forward_in_rig(self, yaw, pitch):
        cam = pl.Runner._rig_cam(1, {"yaw": yaw, "pitch": pitch})
        w, x, y, z = cam["cam_from_rig_rotation"]
        return rot((w, -x, -y, -z), [0, 0, 1])  # rig_from_cam * Blickrichtung (z vorne)

    def test_reference_view(self):
        self.assertTrue(pl.Runner._rig_cam(0, {"yaw": 0, "pitch": 0})["ref_sensor"])

    def test_yaw_right(self):
        f = self.cam_forward_in_rig(90, 0)  # 90° nach rechts = +x in COLMAP
        self.assertAlmostEqual(f[0], 1, places=6)
        self.assertAlmostEqual(f[2], 0, places=6)

    def test_pitch_up(self):
        f = self.cam_forward_in_rig(0, 90)  # nach oben = -y (y zeigt in COLMAP nach unten)
        self.assertAlmostEqual(f[1], -1, places=6)

    def test_unit_quaternions(self):
        for yaw in range(0, 360, 45):
            q = pl.Runner._rig_cam(1, {"yaw": yaw, "pitch": 0})["cam_from_rig_rotation"]
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in q)), 1, places=6)


class PresetTest(unittest.TestCase):
    def test_order(self):
        """Gründlicher = mehr Bilder, mehr Auflösung, mehr Training."""
        s, a, g = (pl.PRESETS[k] for k in ("schnell", "ausgewogen", "gruendlich"))
        for key in ("bilder", "size", "steps", "features"):
            self.assertLess(s[key], a[key])
            self.assertLess(a[key], g[key])

    def test_views_cover_ring(self):
        for p in pl.PRESETS.values():
            yaws = sorted(y for y, pitch in p["views"] if pitch == 0)
            gaps = [(b - a) for a, b in zip(yaws, yaws[1:] + [yaws[0] + 360])]
            self.assertLessEqual(max(gaps), 90, "Lücke im Ring wäre größer als der Blickwinkel")


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "test video.mp4"
        self.video.write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_and_reload(self):
        p = pl.Project.create(self.root, self.video)
        self.assertTrue(p.id.endswith("-test-video"))
        p.update("bilder", status="running")
        p.save()
        again = pl.Project(p.dir)
        self.assertEqual(again.step("bilder")["status"], "error")  # Lauf wurde unterbrochen
        self.assertIn("Unterbrochen", again.step("bilder")["detail"])

    def test_estimate_skips_done_steps(self):
        p = pl.Project.create(self.root, self.video)
        r = pl.Runner(self.root / "_leistung.json")
        info = {"width": 3840, "height": 1920, "duration": 20, "fps": 30}
        p.update("pruefen", status="done", result=info, key=r._key(p, "pruefen", pl.PRESETS["schnell"]))
        full = r.estimate(p, "schnell")
        self.assertEqual(full["pruefen"], 0)
        self.assertGreater(full["kamera"], 0)
        self.assertGreater(r.estimate(p, "gruendlich")["gesamt"], full["gesamt"])

    def test_keys_invalidate_later_steps(self):
        p = pl.Project.create(self.root, self.video)
        r = pl.Runner(self.root / "_leistung.json")
        s, a = pl.PRESETS["schnell"], pl.PRESETS["ausgewogen"]
        self.assertEqual(r._key(p, "pruefen", s), r._key(p, "pruefen", a))
        self.assertNotEqual(r._key(p, "bilder", s), r._key(p, "bilder", a))
        self.assertNotEqual(r._key(p, "training", s), r._key(p, "training", a))

    def test_ply_count(self):
        path = self.root / "a.ply"
        path.write_bytes(b"ply\nformat binary_little_endian 1.0\nelement vertex 1234\nproperty float x\nend_header\n"
                         + struct.pack("<f", 0) * 1234)
        self.assertEqual(pl._ply_count(path), 1234)


class FlatTest(unittest.TestCase):
    """Normale Videos (Handy): eine Ansicht je Bild, mehr Bilder, eigene Größe."""

    def test_effective_settings(self):
        for k, p in pl.PRESETS.items():
            e = pl.effective(p, "flach")
            self.assertEqual(e["views"], [(0, 0)])
            self.assertEqual(e["bilder"], p["flach"]["bilder"])
            self.assertEqual(pl.effective(p, "360")["views"], p["views"])

    def test_kind_changes_keys(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        (root / "v.mp4").write_bytes(b"x")
        p = pl.Project.create(root, root / "v.mp4")
        r = pl.Runner(root / "_l.json")
        k360 = r._key(p, "ansichten", pl.effective(pl.PRESETS["schnell"], "360"))
        kflat = r._key(p, "ansichten", pl.effective(pl.PRESETS["schnell"], "flach"))
        self.assertNotEqual(k360, kflat)
        p.update("pruefen", status="done", result={"kind": "flach", "duration": 20, "width": 1920, "height": 1080, "fps": 30})
        self.assertEqual(pl.kind_of(p), "flach")
        self.assertGreater(r.estimate(p, "schnell")["kamera"], 0)
        tmp.cleanup()

    def test_frame_selection_stays_shallow(self):
        # ffmpeg scheitert an langen Ketten a+b+c+… (echte Aufnahme mit 120 Bildern)
        e = pl._any_of([f"eq(n\\,{i})" for i in range(300)])
        self.assertEqual(e.count("eq("), 300)
        depth = deepest = 0
        for ch in e:
            depth += ch == "("
            depth -= ch == ")"
            deepest = max(deepest, depth)
        self.assertLess(deepest, 30)

    def test_tonemap_only_for_hdr(self):
        self.assertEqual(pl.tonemap(False), "")
        self.assertIn("tonemap", pl.tonemap(True))


def fake_model(folder: Path, names: list[str]):
    """images.bin wie von COLMAP: je Bild 64 Bytes Lage, Name mit 0-Byte, Punktzahl, 24 Bytes je Punkt."""
    folder.mkdir(parents=True)
    out = len(names).to_bytes(8, "little")
    for i, n in enumerate(names):
        out += bytes(64) + n.encode() + b"\0" + (i % 3).to_bytes(8, "little") + b"\xff" * (24 * (i % 3))
    (folder / "images.bin").write_bytes(out)


class PiecesTest(unittest.TestCase):
    """Zerfallene Aufnahmen: welche Stücke es gibt und wann im Video sie liegen."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sparse = self.dir / "sparse"
        fake_model(self.sparse / "0", [f"v0/f{i:04d}.jpg" for i in range(30, 40)])
        fake_model(self.sparse / "1", [f"v0/f{i:04d}.jpg" for i in (3, 1, 2)])
        fake_model(self.sparse / "2", ["v0/f0050.jpg", "v0/f0051.jpg"])
        self.selection = self.dir / "auswahl.json"
        self.selection.write_text(json.dumps([{"datei": f"f{i:04d}.jpg", "zeit": i / 2} for i in range(1, 60)]))

    def test_names_with_points_between(self):
        self.assertEqual(pl.Runner._names(self.sparse / "1"), ["v0/f0003.jpg", "v0/f0001.jpg", "v0/f0002.jpg"])

    def test_pieces(self):
        got = pl.Runner._pieces(self.sparse, self.sparse / "0", self.selection)
        self.assertEqual([p["bilder"] for p in got], [10, 3])  # zwei Bilder sind kein Stück
        self.assertEqual([p["genutzt"] for p in got], [True, False])
        self.assertEqual((got[1]["von"], got[1]["bis"], got[1]["zeit"]), (1, 3, [0.5, 1.5]))

    def test_renumber_keeps_the_rest(self):
        f = self.sparse / "1" / "images.bin"
        before = f.read_bytes()
        pl._renumber(f, {f"v0/f{i:04d}.jpg": f"v0/f{i + 60:04d}.jpg" for i in (1, 2, 3)})
        self.assertEqual(pl.Runner._names(self.sparse / "1"), ["v0/f0063.jpg", "v0/f0061.jpg", "v0/f0062.jpg"])
        pl._renumber(f, {f"v0/f{i + 60:04d}.jpg": f"v0/f{i:04d}.jpg" for i in (1, 2, 3)})
        self.assertEqual(f.read_bytes(), before)

    def test_preview_has_view_direction(self):
        txt = self.dir / "colmap" / "txt"
        txt.mkdir(parents=True)
        (txt / "points3D.txt").write_text("1 1 2 3 10 20 30 0.5\n")
        # eine Kamera ohne Drehung bei (0, 0, -2): schaut entlang +z, oben ist -y
        (txt / "images.txt").write_text("1 1 0 0 0 0 0 2 1 v0/f0001.jpg\n\n")
        (txt / "cameras.txt").write_text("1 PINHOLE 1280 720 900 900 640 360\n")
        r = pl.write_preview(self.dir, True, 2)
        self.assertEqual((r["registered"], r["share"], r["blickwinkel"]), (1, 0.5, 70.8))
        d = json.loads((self.dir / "vorschau_punkte.json").read_text())
        self.assertEqual(d["kameras"][0]["v"], [0, 0, 1])
        self.assertEqual([abs(v) for v in d["kameras"][0]["c"]], [0, 0, 2])
        self.assertEqual((d["oben"], d["objektiv"], d["flach"]), ([0, -1, 0], [900.0, 1280, 720], True))


class CaptureTest(unittest.TestCase):
    """Live-Aufnahme: Bilder nur während der Aufnahme speichern, gleiche Größe erzwingen."""

    @staticmethod
    def jpeg(w, h):
        # kleinster gültiger JPEG-Kopf mit SOF0 (Größe), reicht für jpeg_size
        sof = b"\xff\xc0\x00\x11\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
        return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + sof + b"\xff\xd9"

    def test_jpeg_size(self):
        import capture
        self.assertEqual(capture.jpeg_size(self.jpeg(1920, 1080)), (1920, 1080))
        self.assertIsNone(capture.jpeg_size(b"kein bild"))

    def test_frames_only_while_recording(self):
        import capture
        with tempfile.TemporaryDirectory() as d:
            c = capture.Capture(Path(d))
            self.assertTrue(c.frame(self.jpeg(1280, 720), "a")["ok"])
            self.assertEqual(c.frames, 0)                      # nur Vorschau
            c.start("a")
            c.frame(self.jpeg(1280, 720), "a")
            c.frame(self.jpeg(1280, 720), "b")                 # andere Quelle: nur Vorschau
            r = c.frame(self.jpeg(720, 1280), "a")             # gedreht: abgelehnt
            self.assertEqual((c.frames, r.get("fehler")), (1, "drehung"))
            self.assertEqual(c.latest(0, wait=0)[0], 4)
            c.discard()
            self.assertFalse(c.active)

    def test_key_is_stable(self):
        import capture
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(capture.Capture(Path(d)).key, capture.Capture(Path(d)).key)


class ServerTest(unittest.TestCase):
    """Die App liefert Zustand und Dateien aus und lässt keine Pfade außerhalb der Projekte zu."""

    @classmethod
    def setUpClass(cls):
        import kugel_app as app
        cls.tmp = tempfile.TemporaryDirectory()
        cls.app = app
        app.DATA = Path(cls.tmp.name)
        video = app.DATA / "v.mp4"
        video.write_bytes(b"x")
        p = pl.Project.create(app.DATA, video, "Testraum")
        (p.dir / "titelbild.jpg").write_bytes(b"jpg")
        app.load_projects()
        app.runner = pl.Runner(app.DATA / "_leistung.json")
        import capture
        app.cap = capture.Capture(app.DATA)
        cls.pid = p.id
        cls.srv = app.Server(("127.0.0.1", 0), app.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_state(self):
        code, body = self.get("/api/zustand")
        z = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual([p["name"] for p in z["projects"]], ["Testraum"])
        self.assertIn("schnell", z["presets"])

    def test_project_has_estimates(self):
        code, body = self.get(f"/api/projekt/{self.pid}")
        self.assertEqual(set(json.loads(body)["estimates"]), set(pl.PRESETS))

    def test_unknown_piece_is_refused(self):
        req = urllib.request.Request(f"{self.base}/api/stueck/{self.pid}", data=b'{"nr": 1}',
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 409)
        self.assertIn("nicht bekannt", json.loads(e.exception.read())["fehler"])
        e.exception.close()

    def test_files_and_traversal(self):
        self.assertEqual(self.get(f"/dateien/{self.pid}/titelbild.jpg"), (200, b"jpg"))
        self.assertIn(self.get(f"/dateien/{self.pid}/..%2F..%2Fkugel_app.py")[0], (403, 404))
        self.assertIn(self.get("/web/..%2Fkugel_app.py")[0], (403, 404))

    def test_page(self):
        code, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"importmap", body)


if __name__ == "__main__":
    unittest.main()
