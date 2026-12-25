"""Kette ohne Oberfläche: python kugel_cli.py <video> [--stufe schnell|ausgewogen|gruendlich] [--bis schritt] [--abschnitt 14-38]

--abschnitt nennt Sekunden im Video. Ohne Angabe nimmt Kugel bei Videos über einer Minute 30 Sekunden vom Anfang.
Legt ein Projekt unter aufnahmen/ an (oder nutzt --projekt <ordner>) und zeigt den Fortschritt in der Konsole.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pipeline as pl

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("video", nargs="?")
    ap.add_argument("--stufe", default="schnell", choices=list(pl.PRESETS))
    ap.add_argument("--bis", default="training", choices=pl.STEPS)
    ap.add_argument("--projekt")
    ap.add_argument("--abschnitt", metavar="VON-BIS")
    a = ap.parse_args(argv)
    root = ROOT / "aufnahmen"
    root.mkdir(exist_ok=True)
    proj = pl.Project(Path(a.projekt)) if a.projekt else pl.Project.create(root, Path(a.video).resolve())
    runner = pl.Runner(root / "_leistung.json")
    print("Projekt:", proj.dir)
    if a.abschnitt:
        von, _, bis = a.abschnitt.partition("-")
        runner.start(proj, a.stufe, "pruefen")  # erst danach ist die Länge bekannt
        while runner.busy():
            time.sleep(0.2)
        if proj.step("pruefen").get("status") == "done":
            pl.set_section(proj, float(von), float(bis))
            proj.save()
    print("Schätzung (s):", runner.estimate(proj, a.stufe))
    runner.start(proj, a.stufe, a.bis)
    last = ""
    while runner.busy():
        time.sleep(1)
        for s in pl.STEPS:
            st = proj.step(s)
            if st.get("status") == "running":
                line = f"{pl.STEP_LABELS[s]:<17} {st.get('progress', 0) * 100:5.1f} %  {st.get('detail', '')}  (Rest ~{st.get('eta')} s)"
                if line != last:
                    print(line, flush=True)
                    last = line
    for s in pl.STEPS:
        st = proj.step(s)
        print(f"{pl.STEP_LABELS[s]:<17} {st.get('status'):<10} {st.get('seconds', '')} s  {st.get('detail', '')}")
        res = st.get("result") or {}
        print("   ", {k: v for k, v in res.items() if k not in ("frames",)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
