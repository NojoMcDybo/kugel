// 3D-Ansicht für Punktwolke (COLMAP) und Gaussian Splat (Spark), eine gemeinsame Bühne.
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { SparkRenderer, SplatMesh, dyno } from "spark";
import { schattenModifier } from "/web/person.js";

// Tasten beim freien Fliegen: rechts, hoch, zurück
const FLUG = { KeyW: [0, 0, -1], KeyS: [0, 0, 1], KeyA: [-1, 0, 0], KeyD: [1, 0, 0], KeyE: [0, 1, 0], KeyQ: [0, -1, 0] };
const START = ["KeyW", "KeyA", "KeyS", "KeyD"];
const WEG = 24; // so viele Aufnahmeorte kennt der Nebel-Regler auf der Grafikkarte

/**
 * Trennt „Nebel“ vom Raum. Nebel ist, was keine Kamera im Bild hatte (nur beim Handy, 360 sieht alles) oder was
 * viel weiter weg liegt als die echten Punkte. Die Größe taugt nicht: glatte Wände bestehen auch aus großen Splats.
 * Regler 0 = ausgeblendet (sauber), 0,5 = wie trainiert, 1 = als Stil betont (länger, weicher, blasser).
 */
function nebelModifier(regler, mass, weg, blick, cos) {
  const liste = (l) => l.map((p) => `vec3(${p.map((v) => v.toFixed(4)).join(",")})`).join(",");
  return dyno.dynoBlock({ gsplat: dyno.Gsplat }, { gsplat: dyno.Gsplat }, ({ gsplat }) => new dyno.Dyno({
    inTypes: { gsplat: dyno.Gsplat, regler: "float", mass: "float" },
    outTypes: { gsplat: dyno.Gsplat },
    inputs: { gsplat, regler, mass },
    globals: () => [`const vec3 KUGEL_WEG[${WEG}] = vec3[${WEG}](${liste(weg)});`,
      ...(blick ? [`const vec3 KUGEL_BLICK[${WEG}] = vec3[${WEG}](${liste(blick)});`] : [])],
    statements: ({ inputs, outputs }) => dyno.unindentLines(`
      ${outputs.gsplat} = ${inputs.gsplat};
      float abstand = 1e9;
      float gesehen = ${blick ? "0.0" : "1.0"};
      for (int i = 0; i < ${WEG}; i++) {
        vec3 hin = ${inputs.gsplat}.center - KUGEL_WEG[i];
        float weit = max(length(hin), 1e-6);
        abstand = min(abstand, weit);
        ${blick ? `gesehen = max(gesehen, smoothstep(${(cos - 0.06).toFixed(4)}, ${cos.toFixed(4)}, dot(hin / weit, KUGEL_BLICK[i])));` : ""}
      }
      float nebel = max(1.0 - gesehen, smoothstep(1.2, 2.0, abstand / ${inputs.mass}));
      float weniger = clamp(${inputs.regler} * 2.0, 0.0, 1.0);
      float mehr = clamp(${inputs.regler} * 2.0 - 1.0, 0.0, 1.0);
      vec4 farbe = ${inputs.gsplat}.rgba;
      farbe.a *= mix(1.0, weniger, nebel) * mix(1.0, 0.8, nebel * mehr);
      farbe.rgb = mix(farbe.rgb, vec3(dot(farbe.rgb, vec3(0.299, 0.587, 0.114))), 0.35 * nebel * mehr);
      ${outputs.gsplat}.rgba = farbe;
      ${outputs.gsplat}.scales = ${inputs.gsplat}.scales * (1.0 + 1.6 * nebel * mehr);
    `),
  }).outputs);
}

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
    this.fly = null; // frei fliegen mit WASD und Maus
    this.onFly = null;
    this.onTempo = null;
    this.tempo = 1; // vom Mausrad, bleibt bis zum Neuladen
    this.nebel = dyno.dynoFloat(0.5);
    this.schatten = { ort: dyno.dynoVec3(new THREE.Vector3()), oben: dyno.dynoVec3(new THREE.Vector3(0, -1, 0)), weite: dyno.dynoFloat(1), kraft: dyno.dynoFloat(0) };
    this.person = null; // bewegte Person im Splat (person.js)
    new ResizeObserver(() => this.resize()).observe(this.host);
    this.controls.addEventListener("start", () => this.stopFlight());
    this.renderer.setAnimationLoop((t) => this.frame(t));
    this.listenFly();
  }

  attach(parent) { parent.prepend(this.host); this.resize(); }
  detach() { this.stopFly(); this.stopFlight(); this.host.remove(); }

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
    const kams = meta.kameras || [];
    this.path = kams.map((k) => this.world.localToWorld(new THREE.Vector3(...k.c)));
    // Handy: die Kamera sah nur in eine Richtung, also zählt, wohin sie wirklich geschaut hat
    this.dirs = meta.flach && kams.every((k) => k.v)
      ? kams.map((k) => new THREE.Vector3(...k.v).applyQuaternion(this.world.quaternion).normalize()) : null;
    const last = this.path.length - 1;
    this.isWalk = !this.dirs && last > 6 && this.path[0].distanceTo(this.path[last]) > 0.6 * this.pathLength(); // Weg statt Raum
    this.lens = meta.objektiv || null; // Brennweite, Breite, Höhe in Bildpunkten
    // Stichprobe der echten Punkte (Weltkoordinaten) für Startansicht und Maßstab
    const flat = meta.punkte || [], n = flat.length / 6, step = Math.max(1, Math.floor(n / 3000));
    this.sample = [];
    for (let i = 0; i < n; i += step) this.sample.push(this.world.localToWorld(new THREE.Vector3(flat[i * 6], flat[i * 6 + 1], flat[i * 6 + 2])));
    const near = this.sample.map((p) => Math.min(...this.path.map((q) => q.distanceTo(p)))).sort((a, b) => a - b);
    const at = (q) => (near.length ? near[Math.floor((near.length - 1) * q)] : 1);
    this.mass = at(0.9); // so weit reicht der gut gesehene Raum
    this.weit = at(0.98); // für den Nebel großzügiger: auf glatten Wänden liegen kaum Punkte, sie sollen stehen bleiben
    const wahl = kams.length ? Array.from({ length: WEG }, (_, i) => kams[Math.round(i * (kams.length - 1) / (WEG - 1))]) : null;
    this.weg = wahl?.map((k) => k.c);
    this.blick = this.dirs ? wahl.map((k) => k.v) : null;
    const [f, w, h] = this.lens || [1, 1, 1];
    this.cos = Math.cos(Math.atan(Math.hypot(w, h) / 2 / f)); // halber Blickwinkel über die Bilddiagonale
  }

  pathLength() { return this.path.slice(1).reduce((sum, p, i) => sum + p.distanceTo(this.path[i]), 0); }

  /** Höhe des Weges an dieser Stelle: Mittel der Aufnahmeorte, nahe zählen viel mehr. */
  pathHeight(p) {
    let sum = 0, weight = 0;
    for (const q of this.path) {
      const w = 1 / ((q.x - p.x) ** 2 + (q.z - p.z) ** 2 + (0.05 * this.mass) ** 2) ** 2;
      sum += w * q.y; weight += w;
    }
    return sum / weight;
  }

  /** Regler sauber (0) – wie trainiert (0,5) – Nebel (1). Wirkt sofort, ohne neu zu laden. */
  setNebel(v) {
    this.nebel.value = v;
    this.splat?.updateVersion();
  }

  /** Bewegte Person in den Splat stellen (null: wieder herausnehmen). */
  setPerson(person) {
    if (this.person) { this.world.remove(this.person.mesh); this.person.dispose(); }
    this.person = person;
    this.schatten.kraft.value = 0;
    if (person) { person.schatten = this.schatten; this.world.add(person.mesh); }
    this.splat?.updateVersion();
  }

  /** Dort stehen, wo die Kamera beim Filmen der Person stand. */
  fitPerson() {
    if (!this.person) return;
    this.stopFly();
    this.stopFlight();
    const { ort, mitte, weite, hoch } = this.person.view();
    this.world.localToWorld(ort); this.world.localToWorld(mitte);
    this.camera.position.copy(ort);
    // Der ganze Weg der Person passt ins Bild, und zwar in den Teil, den die Leisten oben und unten frei lassen
    const fern = ort.distanceTo(mitte), halb = Math.max(0.6 * weite / this.camera.aspect, 0.8 * hoch);
    this.camera.fov = Math.min(85, Math.max(45, 2 * Math.atan(halb / fern) * 180 / Math.PI));
    this.controls.target.copy(mitte).setY(mitte.y - 0.2 * fern * Math.tan(this.camera.fov * Math.PI / 360));
    this.camera.updateProjectionMatrix();
    this.controls.update();
  }

  clear(keepSplat = false) {
    if (!keepSplat) this.setPerson(null);
    this.stopFly();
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

  async showSplat(url, onProgress, { refit = false, signal } = {}) {
    const res = await fetch(url, { signal });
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
    const mesh = new SplatMesh({ fileBytes: bytes.buffer, fileName: "splat.ply", objectModifiers: [
      ...(this.weg ? [nebelModifier(this.nebel, dyno.dynoFloat(this.weit), this.weg, this.blick, this.cos)] : []), schattenModifier(this.schatten)] });
    await mesh.initialized;
    if (signal?.aborted) { mesh.dispose?.(); return; } // inzwischen ist etwas anderes zu sehen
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
    this.stopFly();
    this.stopFlight();
    if (inside && this.dirs) {
      this.fitPhone(r);
      return;
    }
    const long = this.pathLength();
    if (inside && this.isWalk) {
      // ein Weg statt eines Raums: auf dem Weg stehen und nach vorne schauen; hinter seinen Enden ist alles unscharf
      const at = (q) => pts[Math.round(q * (pts.length - 1))];
      this.camera.position.copy(at(0.15));
      this.controls.target.copy(at(0.45)).setY(at(0.15).y + 0.3 * (at(0.45).y - at(0.15).y) - 0.04 * long);
      this.camera.fov = 75;
    } else if (inside && this.path.length) {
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

  /** Blickwinkel so, dass das Fenster höchstens das zeigt, was die Handykamera gesehen hat (sonst sieht man Lücken). */
  phoneFov() {
    if (!this.lens) return 55;
    const [f, w, h] = this.lens;
    const v = Math.min(h / 2 / f, w / 2 / f / this.camera.aspect);
    return Math.min(75, Math.max(38, 2 * Math.atan(v) * 180 / Math.PI));
  }

  /** Startansicht beim Handyvideo: an dem echten Aufnahmeort stehen, der am meisten vom Raum im Bild hatte. */
  fitPhone(r) {
    const cos = Math.cos(28 * Math.PI / 180), d = new THREE.Vector3();
    let best = 0, bestScore = -1, bestDepth = this.mass;
    this.path.forEach((p, i) => {
      const depths = [];
      for (const q of this.sample) {
        const len = d.subVectors(q, p).length();
        if (len > 1e-6 && d.dot(this.dirs[i]) / len > cos) depths.push(len);
      }
      depths.sort((a, b) => a - b);
      const mid = depths[depths.length >> 1] || 0;
      // viele Punkte und etwas Abstand; schräg nach oben oder unten gehaltene Bilder zählen weniger
      const score = depths.length * Math.min(1, mid / (0.35 * this.mass)) * (1 - Math.abs(this.dirs[i].y));
      if (score > bestScore) { best = i; bestScore = score; bestDepth = mid || this.mass; }
    });
    this.camera.position.copy(this.path[best]);
    this.controls.target.copy(this.path[best]).addScaledVector(this.dirs[best], bestDepth);
    this.camera.fov = this.phoneFov();
    this.camera.near = 0.01; this.camera.far = 60 * r;
    this.camera.updateProjectionMatrix();
    this.controls.update();
  }

  /**
   * Fährt den Weg der Kamera nach. 360: Blick in Fahrtrichtung, der erste „unmögliche“ Kameraflug.
   * Handy: Blick wie bei der Aufnahme, weil es sonst nichts zu sehen gibt; Weg und Blick werden beruhigt.
   */
  playFlight() {
    if (this.path.length < 3) return false;
    this.stopFly();
    const calm = (list, k) => list.map((_, i) => {
      const part = list.slice(Math.max(0, i - k), i + k + 1);
      return part.reduce((a, p) => a.add(p), new THREE.Vector3()).divideScalar(part.length);
    });
    const phone = !!this.dirs;
    const curve = new THREE.CatmullRomCurve3(calm(this.path, phone ? 2 : 1), false, "centripetal");
    const dur = phone ? Math.min(45000, Math.max(6000, this.path.length * 300)) : Math.max(6000, curve.getLength() / 1.2 * 1000);
    this.flight = { curve, t0: performance.now(), dur, dirs: phone ? calm(this.dirs, 3) : null };
    if (phone) { this.camera.fov = this.phoneFov(); this.camera.updateProjectionMatrix(); }
    this.controls.enabled = false;
    this.onFlight?.(true);
    return true;
  }

  stopFlight() {
    if (!this.flight) return;
    this.flight = null;
    this.release();
    this.onFlight?.(false);
  }

  /** Kamera steht frei im Raum: die Maus dreht danach wieder um einen Punkt kurz vor ihr. */
  release() {
    this.controls.enabled = true;
    const dir = new THREE.Vector3();
    this.camera.getWorldDirection(dir);
    this.controls.target.copy(this.camera.position).add(dir.multiplyScalar(1.5));
  }

  // --- Frei fliegen -----------------------------------------------------------------------------------
  /** Tasten und Maus. Es zählt der Ort der Taste (code), nicht der Buchstabe, damit jede Tastaturbelegung passt. */
  listenFly() {
    const canvas = this.renderer.domElement;
    addEventListener("keydown", (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (!this.fly) { // W, A, S oder D genügt zum Losfliegen, außer beim Tippen
        const typing = e.target.isContentEditable || e.target.matches?.("textarea, select, input:not([type=range])");
        if (START.includes(e.code) && !e.repeat && !typing && this.host.isConnected) { this.startFly(e.code); e.preventDefault(); }
        return;
      }
      if (e.code === "Escape") this.stopFly();
      else if (FLUG[e.code] || e.code.startsWith("Shift")) this.fly.keys.add(e.code);
      else return;
      e.preventDefault();
    });
    addEventListener("keyup", (e) => this.fly?.keys.delete(e.code));
    addEventListener("blur", () => this.fly?.keys.clear()); // sonst fliegt man nach einem Fensterwechsel weiter
    addEventListener("mousemove", (e) => {
      if (!this.fly || !(document.pointerLockElement === canvas || this.fly.drag)) return;
      if (Math.abs(e.movementX) > 300 || Math.abs(e.movementY) > 300) return; // Chrome unter Windows meldet selten wilde Sprünge
      this.fly.yaw -= e.movementX * 0.0022;
      this.fly.pitch = Math.max(-1.5, Math.min(1.5, this.fly.pitch - e.movementY * 0.0022));
    });
    addEventListener("mouseup", () => { if (this.fly) this.fly.drag = false; });
    canvas.addEventListener("mousedown", () => {
      if (!this.fly || document.pointerLockElement === canvas) return;
      this.fly.drag = true; // solange der Browser die Maus nicht hergibt: ziehen zum Umsehen
      this.grab();
    });
    canvas.addEventListener("wheel", (e) => {
      if (!this.fly) return;
      this.tempo = Math.max(0.1, Math.min(10, this.tempo * (e.deltaY < 0 ? 1.2 : 1 / 1.2)));
      this.onTempo?.(this.tempo);
      e.preventDefault();
    }, { passive: false });
    document.addEventListener("pointerlockchange", () => {
      if (document.pointerLockElement === canvas) { if (this.fly) this.fly.held = true; else document.exitPointerLock(); }
      else if (this.fly?.held) this.stopFly(); // Esc gibt die Maus frei und beendet das Fliegen
    });
  }

  /** Maus einfangen. Kurz nach Esc lehnt der Browser das ab; dann bleibt das Ziehen. */
  grab() {
    try { this.renderer.domElement.requestPointerLock()?.catch?.(() => {}); } catch { /* nicht erlaubt */ }
  }

  startFly(code) {
    if (this.fly || !this.path.length) return;
    this.stopFlight();
    const look = new THREE.Euler().setFromQuaternion(this.camera.quaternion, "YXZ");
    this.controls.enabled = false;
    this.fly = { keys: new Set(code ? [code] : []), v: new THREE.Vector3(), yaw: look.y, pitch: look.x, held: false, drag: false };
    this.grab();
    this.onFly?.(true);
  }

  stopFly() {
    if (!this.fly) return;
    this.fly = null;
    if (document.pointerLockElement === this.renderer.domElement) document.exitPointerLock();
    this.release();
    this.onFly?.(false);
  }

  /** Ein Bild weiter: Tempo läuft weich an und aus. Der Maßstab kommt aus der Aufnahme, COLMAP kennt keine Meter. */
  moveFly(dt) {
    const f = this.fly, want = new THREE.Vector3();
    this.camera.rotation.set(f.pitch, f.yaw, 0, "YXZ");
    for (const k of f.keys) want.add(new THREE.Vector3(...(FLUG[k] || [0, 0, 0])));
    want.applyAxisAngle(this.camera.up, f.yaw); // nur die Richtung, nicht die Neigung: Wer zum Boden schaut, taucht nicht ein
    const fast = f.keys.has("ShiftLeft") || f.keys.has("ShiftRight") ? 3 : 1;
    if (want.lengthSq() > 1e-6) want.normalize().multiplyScalar(0.4 * this.mass * this.tempo * fast);
    f.v.lerp(want, 1 - Math.exp(-9 * dt));
    const before = this.isWalk ? this.pathHeight(this.camera.position) : 0;
    this.camera.position.addScaledVector(f.v, dt);
    if (this.isWalk) this.camera.position.y += this.pathHeight(this.camera.position) - before; // bergauf nicht in den Boden
  }

  frame(t) {
    const dt = Math.min(0.1, (t - (this.last ?? t)) / 1000);
    this.last = t;
    if (this.person?.tick(dt, this.camera, this.world)) this.splat?.updateVersion(); // der Schatten wandert mit
    if (this.fly) {
      this.moveFly(dt);
    } else if (this.flight) {
      const f = this.flight;
      const u = Math.min(1, (performance.now() - f.t0) / f.dur);
      const e = u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2; // sanft an- und auslaufen
      if (f.dirs) { // nach Bildern statt nach Strecke, damit Ort und Blick zusammenpassen
        const x = e * (f.dirs.length - 1), i = Math.min(f.dirs.length - 2, Math.floor(x));
        const dir = f.dirs[i].clone().lerp(f.dirs[i + 1], x - i);
        this.camera.position.copy(f.curve.getPoint(e));
        this.camera.lookAt(dir.add(this.camera.position));
      } else {
        const p = f.curve.getPointAt(Math.min(0.999, e));
        const ahead = f.curve.getPointAt(Math.min(1, e + 0.06)); // weit genug voraus, sonst wackelt der Blick mit jedem Schritt
        this.camera.position.copy(p);
        this.camera.lookAt(ahead.x, p.y + (ahead.y - p.y) * 0.3, ahead.z);
      }
      if (u >= 1) this.stopFlight();
    } else {
      this.controls.update();
    }
    if (this.host.isConnected) this.renderer.render(this.scene, this.camera);
  }
}
