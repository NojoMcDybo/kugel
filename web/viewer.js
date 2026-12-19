// 3D-Ansicht für Punktwolke (COLMAP) und Gaussian Splat (Spark), eine gemeinsame Bühne.
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { SparkRenderer, SplatMesh } from "spark";

export class Viewer {
  constructor() {
    this.host = document.createElement("div");
    this.host.className = "canvas-host";
    this.renderer = new THREE.WebGLRenderer({ antialias: false, powerPreference: "high-performance" });
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
    this.renderer.setClearColor(0x161618);
    this.host.append(this.renderer.domElement);
    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(70, 1, 0.01, 400);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.08;
    this.spark = new SparkRenderer({ renderer: this.renderer });
    this.scene.add(this.spark);
    this.world = new THREE.Group(); // COLMAP-Koordinaten; wird so gedreht, dass "oben" oben ist
    this.scene.add(this.world);
    this.content = new THREE.Group();
    this.world.add(this.content);
    this.splat = null;
    this.path = [];
    this.flight = null;
    this.onFlight = null;
    new ResizeObserver(() => this.resize()).observe(this.host);
    this.controls.addEventListener("start", () => this.stopFlight());
    this.renderer.setAnimationLoop((t) => this.frame(t));
  }

  attach(parent) { parent.prepend(this.host); this.resize(); }
  detach() { this.stopFlight(); this.host.remove(); }

  resize() {
    const w = this.host.clientWidth || 1, h = this.host.clientHeight || 1;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
  }

  /** Szene ausrichten: up = mittlere Oben-Richtung der Kameras (aus COLMAP), Weg der Kamera merken. */
  setScene(meta) {
    const up = new THREE.Vector3(...(meta.oben || [0, -1, 0])).normalize();
    this.world.quaternion.setFromUnitVectors(up, new THREE.Vector3(0, 1, 0));
    this.world.updateMatrixWorld(true);
    this.path = (meta.kameras || []).map((k) => this.world.localToWorld(new THREE.Vector3(...k.c)));
  }

  clear(keepSplat = false) {
    this.stopFlight();
    for (const obj of [...this.content.children]) {
      if (keepSplat && obj === this.splat) continue;
      this.content.remove(obj);
      obj.geometry?.dispose?.();
      obj.material?.dispose?.();
      if (obj instanceof SplatMesh) obj.dispose?.();
    }
    if (!keepSplat) this.splat = null;
  }

  showPoints(data) {
    this.clear();
    const flat = data.punkte || [];
    const n = flat.length / 6;
    const pos = new Float32Array(n * 3), col = new Float32Array(n * 3);
    for (let i = 0; i < n; i++) {
      pos[i * 3] = flat[i * 6]; pos[i * 3 + 1] = flat[i * 6 + 1]; pos[i * 3 + 2] = flat[i * 6 + 2];
      col[i * 3] = flat[i * 6 + 3] / 255; col[i * 3 + 1] = flat[i * 6 + 4] / 255; col[i * 3 + 2] = flat[i * 6 + 5] / 255;
    }
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    g.setAttribute("color", new THREE.BufferAttribute(col, 3));
    this.content.add(new THREE.Points(g, new THREE.PointsMaterial({ size: 0.04, vertexColors: true, sizeAttenuation: true })));
    this.addPath();
    this.fit();
  }

  /** Kameraweg als Lichtlinie mit Punkten je Aufnahmeort (in Weltkoordinaten, also außerhalb von world). */
  addPath() {
    if (this.path.length < 2) return;
    const inv = this.world.matrixWorld.clone().invert();
    const local = this.path.map((p) => p.clone().applyMatrix4(inv));
    const line = new THREE.Line(new THREE.BufferGeometry().setFromPoints(local),
      new THREE.LineBasicMaterial({ color: 0x75b8ff, transparent: true, opacity: 0.9 }));
    const dots = new THREE.Points(new THREE.BufferGeometry().setFromPoints(local),
      new THREE.PointsMaterial({ color: 0xffffff, size: 6, sizeAttenuation: false }));
    this.content.add(line, dots);
  }

  async showSplat(url, onProgress, { refit = false } = {}) {
    const res = await fetch(url);
    if (!res.ok) throw new Error("Splat-Datei nicht gefunden");
    const total = Number(res.headers.get("Content-Length")) || 0;
    const reader = res.body.getReader();
    const chunks = [];
    let got = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      got += value.length;
      onProgress?.(total ? got / total : 0, got);
    }
    const bytes = new Uint8Array(got);
    let o = 0;
    for (const c of chunks) { bytes.set(c, o); o += c.length; }
    const mesh = new SplatMesh({ fileBytes: bytes.buffer, fileName: "splat.ply" });
    await mesh.initialized;
    const first = !this.splat;
    if (this.splat) { this.content.remove(this.splat); this.splat.dispose?.(); } else this.clear(false);
    this.splat = mesh;
    this.content.add(mesh);
    if (first || refit) this.fit();
  }

  /** Übersicht: von schräg oben auf die Punktwolke. Im Splat: im Raum stehen, am Rand des Weges, Blick zur Mitte. */
  fit(inside = !!this.splat) {
    const pts = this.path.length ? this.path : [new THREE.Vector3()];
    const c = pts.reduce((a, p) => a.add(p), new THREE.Vector3()).divideScalar(pts.length);
    const r = Math.max(1, ...pts.map((p) => p.distanceTo(c)));
    this.stopFlight();
    if (inside && this.path.length) {
      const far = pts.reduce((a, p) => (p.distanceTo(c) > a.distanceTo(c) ? p : a), pts[0]);
      this.camera.position.copy(far).add(far.clone().sub(c).setY(0).normalize().multiplyScalar(0.4 * r));
      this.camera.position.y = c.y + 0.15 * r;
      this.controls.target.copy(c);
      this.camera.fov = 75;
    } else {
      this.controls.target.copy(c);
      this.camera.position.copy(c).add(new THREE.Vector3(0.2 * r, 1.6 * r, 2.1 * r));
      this.camera.fov = 60;
    }
    this.camera.near = 0.01; this.camera.far = 60 * r;
    this.camera.updateProjectionMatrix();
    this.controls.update();
  }

  /** Fährt den Weg der 360-Kamera nach, Blick in Fahrtrichtung: der erste „unmögliche“ Kameraflug. */
  playFlight() {
    if (this.path.length < 3) return false;
    const curve = new THREE.CatmullRomCurve3(this.path, false, "centripetal");
    const len = curve.getLength();
    this.flight = { curve, t0: performance.now(), dur: Math.max(6000, len / 1.2 * 1000) };
    this.controls.enabled = false;
    this.onFlight?.(true);
    return true;
  }

  stopFlight() {
    if (!this.flight) return;
    this.flight = null;
    this.controls.enabled = true;
    const dir = new THREE.Vector3();
    this.camera.getWorldDirection(dir);
    this.controls.target.copy(this.camera.position).add(dir.multiplyScalar(1.5));
    this.onFlight?.(false);
  }

  frame(t) {
    if (this.flight) {
      const f = this.flight;
      const u = Math.min(1, (performance.now() - f.t0) / f.dur);
      const e = u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2; // sanft an- und auslaufen
      const p = f.curve.getPointAt(Math.min(0.999, e));
      const ahead = f.curve.getPointAt(Math.min(1, e + 0.02));
      this.camera.position.copy(p);
      this.camera.lookAt(ahead.x, p.y + (ahead.y - p.y) * 0.3, ahead.z);
      if (u >= 1) this.stopFlight();
    } else {
      this.controls.update();
    }
    if (this.host.isConnected) this.renderer.render(this.scene, this.camera);
  }
}
