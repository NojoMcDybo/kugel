"""Schnelle Tests ohne ffmpeg/COLMAP/Brush:  .venv\\Scripts\\python -m unittest test_pipeline -v"""
import json
import math
import shutil
import sqlite3
import struct
import tempfile
import threading
import unittest
import urllib.request
import zlib
from pathlib import Path
from unittest import mock

import numpy as np

import abgleich
import insv
import maske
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
        for key in ("bilder", "size", "steps"):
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

    def test_camera_time_grows_with_pairs(self):
        # gemessen: 72 Handybilder 43 s, 120 Handybilder 69 s; 360°: 216 Ansichten 62 bis etwa 200 s, 432 Ansichten 191 s
        def sec(preset, kind, n):
            p = {**pl.effective(pl.PRESETS[preset], kind), "bilder": n}
            return pl.units("kamera", p, None) * pl.RATE_DEFAULTS["kamera"]
        for got, low, high in ((sec("ausgewogen", "flach", 72), 30, 90), (sec("ausgewogen", "flach", 120), 50, 140),
                               (sec("schnell", "insv", 36), 60, 200), (sec("ausgewogen", "insv", 72), 150, 260)):
            self.assertTrue(low < got < high, got)

    def test_old_rates_are_dropped_when_units_change(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "_l.json"
            f.write_text('{"kamera": 0.8, "training": 0.5}')
            r = pl.Runner(f)
            self.assertEqual((r.rates["kamera"], r.rates["training"]), (pl.RATE_DEFAULTS["kamera"], 0.5))
            r._learn("kamera", 100, 10)
            self.assertAlmostEqual(pl.Runner(f).rates["kamera"], r.rates["kamera"])

    def test_estimate_of_other_level_ignores_present_frames(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "v.mp4").write_bytes(b"x")
            p, r = pl.Project.create(root, root / "v.mp4"), pl.Runner(root / "_l.json")
            p.update("pruefen", status="done", result={"kind": "insv", "duration": 24, "width": 5760, "height": 2880, "fps": 24})
            before = r.estimate(p, "schnell")["kamera"]
            key = r._key(p, "bilder", pl.effective(pl.PRESETS["ausgewogen"], "insv"))
            p.update("bilder", status="done", key=key, result={"count": 72})
            self.assertEqual(r.estimate(p, "schnell")["kamera"], before)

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


class InsvTest(unittest.TestCase):
    """Rohdateien der Insta360: Anhang lesen, Linsen verstehen, beide Dateien finden, von der Karte kopieren."""

    def setUp(self):
        import demo_scene
        self.offset, self.trailer = demo_scene.OFFSET, demo_scene.trailer
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, data=b"video"):
        f = self.root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data + self.trailer(self.offset))
        return f

    def test_reads_camera_and_calibration(self):
        meta = insv.read_meta(self.write("VID_20260101_120000_00_001.insv"))
        self.assertEqual(meta, {"kamera": "Beispielkamera", "offset_v3": self.offset})

    def test_index_table(self):
        # neuere Kameras: Verzeichnis am Ende, die Einträge selbst haben keine Beschreibung
        meta = bytes([2 << 3 | 2, 3]) + b"Neu"
        table = struct.pack("<BBII", 1, 1, len(meta), 4)
        body = b"xxxx" + meta + table + struct.pack("<BBI", 0, 0, len(table))
        f = self.root / "a.insv"
        f.write_bytes(b"video" + body + bytes(32) + struct.pack("<II", len(body) + insv.FOOTER, 3) + insv.MAGIC)
        self.assertEqual(insv.read_meta(f)["kamera"], "Neu")

    def test_damaged_files_give_clear_errors(self):
        good = self.write("VID_20260101_120000_00_001.insv").read_bytes()
        for data in (b"", b"x" * 500, good[:-10], good[:-40] + b"\xff" * 4 + good[-36:]):
            f = self.root / "kaputt.insv"
            f.write_bytes(data)
            with self.assertRaises(insv.InsvError):
                insv.read_meta(f)
        for text in ("", "2_1_2", "abc", "3_" + "_".join(["1"] * 40)):
            with self.assertRaises(insv.InsvError):
                insv.parse_offset(text)

    def test_lenses_look_opposite_ways(self):
        old = "2_1477.1_1447.4_1441.2_0.0_0.0_90.0_1482.5_4326.3_1444.5_-0.3_0.2_90.1_5760_2880_1042"  # Fassung 1
        for text in (old, self.offset):
            front, back = insv.parse_offset(text)
            self.assertAlmostEqual(front.rot[2, 2], 1, places=6)
            self.assertLess(back.rot[2, 2], -0.999)
            self.assertGreater(back.rot[1, 1], 0.999)   # beide stehen aufrecht
            for lens in (front, back):                  # die Blickrichtung trifft die Bildmitte, halbe Größe = halbe Werte
                u, v, seen = lens.project(lens.rot[:, 2], 1440)
                self.assertAlmostEqual(float(u), lens.centre[0] / 2, delta=0.5)
                self.assertAlmostEqual(float(v), lens.centre[1] / 2, delta=0.5)
                self.assertTrue(seen)
                self.assertFalse(lens.project(-lens.rot[:, 2], 1440)[2])

    def test_views_stay_inside_one_lens(self):
        lenses = insv.parse_offset(self.offset)
        for key, preset in pl.PRESETS.items():
            for yaw, pitch in pl.effective(preset, "insv")["views"]:
                which = insv.lens_for(lenses, insv.view_rotation(yaw, pitch)[:, 2])
                self.assertEqual(which, 0 if min(yaw, 360 - yaw) < 90 else 1)
                xm, ym, seen = insv.view_map(lenses, which, yaw, pitch, 64, 2880, 2880)
                self.assertGreater(seen, 0.985, (key, yaw, pitch))
                inside = xm != 65535
                self.assertTrue(((xm[inside] // 2880) == which).all())

    def test_view_directions_match_rig(self):
        """Bild und COLMAP-Rig müssen dieselbe Drehung und denselben Ort der Linse meinen."""
        for yaw, pitch in ((50, 0), (180, 50), (310, 0)):
            cam = pl.Runner._rig_cam(1, {"yaw": yaw, "pitch": pitch, "ort": [0.01, 0.002, -0.03]})
            R = np.array(pl._qrot(*cam["cam_from_rig_rotation"]))
            np.testing.assert_allclose(R.T, insv.view_rotation(yaw, pitch), atol=1e-7)
            np.testing.assert_allclose(-R.T @ cam["cam_from_rig_translation"], [0.01, 0.002, -0.03], atol=1e-7)

    def test_pair_of_files(self):
        a, b = self.write("VID_20260101_120000_00_001.insv"), self.write("VID_20260101_120000_10_001.insv")
        self.assertEqual((insv.first_file(b), insv.first_file(a), insv.second_file(a)), (a, a, b))
        self.assertIsNone(insv.second_file(self.root / "umbenannt.insv"))
        self.assertEqual(insv.title(Path("VID_20261225_140509_00_012.insv")), "360° 25.12. 14:05")
        self.assertIsNone(insv.title(Path("ferien.mp4")))

    def test_copy_from_card(self):
        self.assertTrue(pl.on_card(Path("E:/DCIM/Camera01/VID_20260101_120000_00_001.insv")))
        self.assertFalse(pl.on_card(Path("D:/Videos/DCIM/a.mp4")))
        a, b = self.write("karte/VID_20260101_120000_00_001.insv"), self.write("karte/VID_20260101_120000_10_001.insv", b"hinten")
        p = pl.Project.create(self.root / "ziel", a)
        copy = pl.Runner(self.root / "_l.json")._holen(p, b, "pruefen")  # auch wenn die hintere gewählt wurde
        self.assertEqual(copy.read_bytes(), a.read_bytes())
        self.assertEqual(insv.second_file(copy).read_bytes(), b.read_bytes())
        self.assertEqual(p.data["video"], str(copy))
        self.assertEqual(len(list(copy.parent.iterdir())), 2)

    def test_file_dialog_starts_on_the_camera(self):
        import kugel_app as app
        self.assertIsNone(app.camera_folder([self.root]))
        (self.root / "DCIM" / "Camera01").mkdir(parents=True)
        self.assertEqual(app.camera_folder([self.root / "leer", self.root]), self.root / "DCIM" / "Camera01")


class RealCameraTest(unittest.TestCase):
    """Aufbau wie in einer echten Datei der ONE R (Zahlen verändert): Fassung 1, das Video ist ein Ausschnitt des Vermessungsbildes."""
    OFFSET = "2_1480_1516_1519_-0.1_0.1_-179.5_1480_4554_1519_0.6_0.2_1.3_6080_3040_3105"
    WINDOW = [3040, 3040, 2880, 2880, 0, 0]

    def test_window_is_cut_not_scaled(self):
        lens = insv.parse_offset(self.OFFSET, self.WINDOW)[0]
        self.assertAlmostEqual(lens.centre[0], 1516 - 80, places=6)
        edge = np.array([[np.sin(np.radians(100)), 0, np.cos(np.radians(100))]]) @ lens.rot.T
        u, v, _ = lens.project(edge, 2880)
        self.assertAlmostEqual(float(np.hypot(u - lens.centre[0], v - lens.centre[1])[0]), 1480, delta=1.5)

    def test_picture_lies_on_its_side(self):
        # im Rohbild der vorderen Linse ist der Himmel links, bei der hinteren rechts
        up = np.array([0, -1, 0.0])
        front, back = insv.parse_offset(self.OFFSET, self.WINDOW)
        for lens, sign in ((front, -1), (back, 1)):
            u, _, _ = lens.project(lens.rot[:, 2] + 0.3 * up, 2880)
            self.assertGreater(sign * (float(u) - 1440), 200)

    def test_window_in_file(self):
        def num(tag, v):
            return bytes([tag << 3, v & 0x7F | 0x80, v >> 7])
        window = num(1, 3040) + num(2, 3040) + num(3, 2880) + num(4, 2880)
        meta = bytes([27 << 3 & 0x7F | 2 | 0x80, 27 >> 4, len(window)]) + window
        body = meta + struct.pack("<BBI", 1, 1, len(meta))
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.insv"
            f.write_bytes(body + bytes(32) + struct.pack("<II", len(body) + insv.FOOTER, 3) + insv.MAGIC)
            self.assertEqual(insv.read_meta(f), {"fenster": self.WINDOW})


class MaskTest(unittest.TestCase):
    """Wer die Kamera trägt, wird ausgeblendet; die Umgebung bleibt."""

    @staticmethod
    def scene(body: bool, n=24, size=120):
        rng = np.random.default_rng(1)
        world = np.kron(rng.integers(30, 200, (60, 160, 1)), np.ones((4, 4, 1))) * np.array([0.7, 1.0, 0.5])  # grünlich
        y, x = np.mgrid[0:size, 0:size]
        circle = np.hypot(x - 59.5, y - 59.5) < 57
        frames = np.empty((n, size, size, 3), np.uint8)
        for i in range(n):
            f = world[i:i + size, 7 * i:7 * i + size].copy()
            if body:
                f[(x > 80)] = (230, 60, 20)                     # Jacke
                f[(x > 95) & (y > 50) & (y < 62)] = (20, 20, 25)  # Gurt darauf
                if i % 6 == 0:
                    f[20:40, 50:82] = (230, 60, 20)             # Arm, nur manchmal im Bild
            f[~circle] = 0
            frames[i] = f
        return frames, circle, x

    def test_body_and_arm_are_hidden(self):
        frames, circle, x = self.scene(True)
        (m,), share = maske.find([frames], [circle])
        inside, outside = circle & (x > 86), circle & (x < 45)
        self.assertGreater(m[1][inside].mean(), 0.97)
        self.assertLess(m[1][outside].mean(), 0.02)
        self.assertGreater(m[6][24:36, 54:70].mean(), 0.9)   # Arm im Bild
        self.assertLess(m[7][24:36, 54:70].mean(), 0.1)      # dieselbe Stelle ohne Arm
        self.assertTrue(0.2 < share < 0.45, share)

    def test_nobody_there(self):
        frames, circle, _ = self.scene(False)
        self.assertLess(maske.find([frames], [circle])[1], 0.01)

    def test_camera_standing_still(self):
        frames, circle, _ = self.scene(False)
        still = np.repeat(frames[:1], 24, 0)  # alles steht fest: nichts ausblenden statt alles
        self.assertEqual(maske.find([still], [circle])[1], 0)

    def test_mask_in_view_at_full_size(self):
        lenses = insv.parse_offset(RealCameraTest.OFFSET, RealCameraTest.WINDOW)
        masks = np.zeros((1, 240, 480), bool)
        masks[0, :, 240:] = True  # die ganze hintere Linse ausblenden
        for yaw, lens, hidden in ((0, 0, 0.0), (180, 1, 1.0)):
            xm, ym, _ = insv.view_map(lenses, lens, yaw, 0, 320, 2880, 2880)
            visible = next(maske.in_view(masks, xm, ym, 2880))
            self.assertAlmostEqual(1 - visible.mean(), hidden, delta=0.01)
        masks[:] = False
        masks[0, :120] = True  # obere Hälfte des Rohbildes; das Bild liegt auf der Seite, also eine Seite der Ansicht
        xm, ym, _ = insv.view_map(lenses, 0, 0, 0, 320, 2880, 2880)
        visible = next(maske.in_view(masks, xm, ym, 2880))
        self.assertGreater(abs(visible[:, :120].mean() - visible[:, 200:].mean()), 0.95)

    def test_png(self):
        data = maske.png(np.array([[True, False], [False, True], [True, True]]))
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", data[16:24]), (2, 3))
        start = data.index(b"IDAT") + 4
        self.assertEqual(zlib.decompress(data[start:-16]), b"\0\xff\0\0\0\xff\0\xff\xff")


class PathTest(unittest.TestCase):
    """Verortet heißt nicht richtig verortet: Sprünge im Weg werden gemeldet."""

    def test_spikes(self):
        t = np.linspace(0, 6, 40)
        walk = np.stack([t, 0.05 * np.sin(9 * t), 0.3 * t ** 1.5], 1)
        self.assertEqual(pl.path_spikes(walk.tolist()), [])
        broken = walk.copy()
        broken[12] += (3, 1, 0)
        broken[30] -= (0, 0, 5)
        self.assertEqual(pl.path_spikes(broken.tolist()), [12, 30])
        turn = np.stack([np.cos(t), 0 * t, np.sin(t)], 1)  # im Kreis gehen ist kein Sprung
        self.assertEqual(pl.path_spikes(turn.tolist()), [])
        self.assertEqual(pl.path_spikes(walk[:3].tolist()), [])


    def test_level(self):
        t = np.linspace(0, 10, 40)
        tilt = [0, -math.cos(math.radians(40)), math.sin(math.radians(40))]  # oben = -y, Kamera 40° nach vorne gekippt
        walk = np.stack([0.2 * np.sin(3 * t), 0.05 * np.sin(8 * t), t], 1).tolist()
        up = np.array(pl.level(tilt, walk))
        self.assertLess(math.degrees(math.acos(-up[1])), 4)
        loop = np.stack([3 * np.cos(t), 0.1 * np.sin(5 * t), 2 * np.sin(t)], 1).tolist()  # gerade gehalten: bleibt so
        self.assertLess(math.degrees(math.acos(-pl.level([0, -1, 0], loop)[1])), 2)
        self.assertEqual(pl.level([0, -1, 0], [[1, 1, 1]] * 20), [0, -1, 0])  # Kamera stand still


class MatchTest(unittest.TestCase):
    """abgleich.py: Ersatz für COLMAPs sequential_matcher."""

    @staticmethod
    def features(n, seed):
        d = np.abs(np.random.default_rng(seed).normal(size=(n, 128)))
        return np.round(512 * d / np.linalg.norm(d, axis=1, keepdims=True)).clip(0, 255).astype(np.uint8)

    def test_pairs_like_colmap(self):
        names = {10 * k + n: f"v{k}/f{n:04d}.jpg" for k in (0, 1) for n in range(1, 7)}
        got = abgleich.pairs(names, 3)  # Abstände 1, 2, 4
        self.assertEqual(len(got), len(set(got)))
        self.assertTrue(all(a < b for a, b in got))
        steps = {abs(a % 10 - b % 10) for a, b in got}
        self.assertEqual(steps, {0, 1, 2, 4})
        self.assertEqual(len(got), 6 * 1 + (5 + 4 + 2) * 4)

    def test_match_finds_the_same_points_only(self):
        a = self.features(700, 1)
        order = np.random.default_rng(2).permutation(300)
        b = np.concatenate([a[order], self.features(400, 3)])  # 300 gemeinsame in anderer Reihenfolge, 400 fremde
        m = abgleich.match(abgleich._unit(a), abgleich._unit(b))
        self.assertEqual({tuple(x) for x in m}, {(int(o), i) for i, o in enumerate(order)})
        self.assertEqual(len(abgleich.match(abgleich._unit(a[:1]), abgleich._unit(b))), 0)

    def test_run_writes_matches_and_skips_strangers(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "database.db"
            db = sqlite3.connect(path)
            db.executescript("create table images (image_id integer, name text);"
                             "create table keypoints (image_id integer, rows integer, cols integer, data blob);"
                             "create table descriptors (image_id integer, type integer, rows integer, cols integer, data blob);"
                             "create table matches (pair_id integer, rows integer, cols integer, data blob);"
                             "create table two_view_geometries (pair_id integer);")
            same = self.features(80, 1)
            for i, f in ((1, same), (2, same[::-1]), (3, self.features(80, 2)), (4, same[:0])):
                db.execute("insert into images values (?, ?)", (i, f"v0/f{i:04d}.jpg"))
                k = np.ones((len(f), 6), np.float32)
                db.execute("insert into keypoints values (?, ?, 6, ?)", (i, len(f), k.tobytes()))
                db.execute("insert into descriptors values (?, 1, ?, 128, ?)", (i, len(f), f.tobytes()))
            db.commit()
            seen = []
            out = abgleich.run(str(path), 2, lambda done, total: seen.append((done, total)))
            rows = db.execute("select pair_id, rows, cols, data from matches").fetchall()
            db.close()
            self.assertEqual(out, {"paare": 3, "verglichen": 1, "mit_treffern": 1})
            self.assertEqual(rows[0][:3], (abgleich.MAX_ID + 2, 80, 2))
            m = np.frombuffer(rows[0][3], np.uint32).reshape(-1, 2)
            self.assertTrue((m[:, 0] + m[:, 1] == 79).all())
            self.assertEqual(seen[-1], (1, 1))


class MatcherChoiceTest(unittest.TestCase):
    """Welche Programme laufen: 360° mit eigenem Vergleich, COLMAPs Vergleich nur als Rückfall und beim Handy."""

    def commands(self, flat, broken=""):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "v.mp4").write_bytes(b"x")
            p, r = pl.Project.create(root, root / "v.mp4"), pl.Runner(root / "_l.json")
            views = [{"yaw": 0, "pitch": 0}] if flat else [{"yaw": y, "pitch": 0} for y in (0, 180)]
            p.update("ansichten", status="done", result={"views": views, "size": 640, "count": 8, "flach": flat, "width": 640, "height": 360})
            (p.dir / "colmap").mkdir()
            ran = []

            def fake(cmd, *a, **k):
                name = "abgleich" if "abgleich.py" in cmd[1] else cmd[1]
                ran.append(name)
                return 1 if name == broken else 0
            r._exec = fake
            preset = pl.effective(pl.PRESETS["schnell"], "flach" if flat else "360")
            with mock.patch.object(pl.tools, "tool", lambda name: name), self.assertRaises(pl.StepError):  # ohne Ergebnis
                r._kamera(p, preset, "kamera")
            return ran

    def test_360_uses_own_matcher(self):
        ran = self.commands(False)
        self.assertEqual(ran[2:4], ["abgleich", "geometric_verifier"])
        self.assertNotIn("sequential_matcher", ran)

    def test_falls_back_to_colmap(self):
        self.assertEqual(self.commands(False, "abgleich")[2:4], ["abgleich", "sequential_matcher"])
        self.assertEqual(self.commands(False, "geometric_verifier")[2:5], ["abgleich", "geometric_verifier", "sequential_matcher"])

    def test_phone_keeps_colmap(self):
        self.assertEqual(self.commands(True)[:2], ["feature_extractor", "sequential_matcher"])


class TrainingFolderTest(unittest.TestCase):
    """Brush sucht die Maske zu X/v0/f0001.jpg unter X/masks/f0001.png."""

    def test_masks_lie_where_brush_looks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "v.mp4").write_bytes(b"x")
            p = pl.Project.create(root, root / "v.mp4")
            self.assertEqual(pl.training_folder(p), p.dir / "colmap")  # ohne Masken bleibt alles beim Alten
            for v in ("v0", "v1"):
                for n in ("f0001.jpg", "f0002.jpg"):
                    for f in (p.dir / "colmap" / "images" / v / n, p.dir / "masken" / v / f"{n}.png"):
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_text(f"{f.parent.parent.name} {v} {n}")
            (p.dir / "colmap" / "sparse" / "0").mkdir(parents=True)
            (p.dir / "colmap" / "sparse" / "0" / "images.bin").write_bytes(b"i")
            out = pl.training_folder(p)
            self.assertTrue((out / "sparse" / "0" / "images.bin").exists())
            for v in ("v0", "v1"):
                for n in ("f0001", "f0002"):
                    hits = [f for f in out.rglob("*.jpg") if f.as_posix().endswith(f"{v}/{n}.jpg")]
                    self.assertEqual(len(hits), 1)  # so sucht Brush das Bild
                    mask = hits[0].parent.parent / "masks" / f"{n}.png"
                    self.assertEqual(mask.read_text(), f"masken {v} {n}.jpg")


class SectionTest(unittest.TestCase):
    """Aus langen Videos wird nur ein Abschnitt genutzt."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "v.mp4").write_bytes(b"x")
        self.p = pl.Project.create(root, root / "v.mp4")
        self.p.update("pruefen", status="done", result={"kind": "360", "duration": 394.0, "width": 5760, "height": 2880, "fps": 24})
        self.r = pl.Runner(root / "_l.json")

    def test_choose(self):
        self.assertEqual(pl.section(self.p), (0, 394))
        pl.set_section(self.p, 14, 38)
        self.assertEqual(pl.section(self.p), (14, 24))
        self.assertEqual(pl.used_info(self.p)["duration"], 24)
        pl.set_section(self.p, -5, 999)  # ganzes Video
        self.assertIsNone(self.p.data["abschnitt"])
        for a, b in ((10, 11), (50, 20), (float("nan"), 5)):
            with self.assertRaises(ValueError):
                pl.set_section(self.p, a, b)

    def test_only_later_steps_become_stale(self):
        preset = pl.effective(pl.PRESETS["schnell"], "360")
        before = {s: self.r._key(self.p, s, preset) for s in pl.STEPS}
        pl.set_section(self.p, 14, 38)
        after = {s: self.r._key(self.p, s, preset) for s in pl.STEPS}
        self.assertEqual(before["pruefen"], after["pruefen"])
        for s in pl.STEPS[1:]:
            self.assertNotEqual(before[s], after[s])

    def test_ffmpeg_reads_only_the_section(self):
        info = self.p.step("pruefen")["result"]
        self.assertEqual(pl.source(self.p, info, seek=14, length=24)[0][:4], ["-ss", "14.00", "-t", "24.00"])
        self.assertEqual(pl.source(self.p, info, length=394)[0], ["-i", self.p.data["video"]])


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
