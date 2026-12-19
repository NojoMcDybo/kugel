"""Schnelle Tests ohne ffmpeg/COLMAP/Brush:  .venv\\Scripts\\python -m unittest test_pipeline -v"""
import json
import math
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
