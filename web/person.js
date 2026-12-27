// Die bewegte Person im Splat: je Bild eine ausgeschnittene Karte (WebP mit Durchsichtigkeit) an ihrem Platz im Raum.
// Unter jeder Karte steckt ein Streifen mit der Wölbung. Daraus entsteht eine Vorder- und eine Rückseite, damit die Person
// auch von der Seite einen Körper hat. Gerechnet wird in den Koordinaten der Aufnahme (wie der Splat).
import * as THREE from "three";
import { dyno } from "spark";

const VORAUS = 14; // so viele Bilder liegen fertig entpackt bereit
const GITTER = [110, 170]; // Stützpunkte der Wölbung, breit und hoch
const LAGEN = [1, 0, -1]; // Vorderseite, Füllung, Rückseite: Die Füllung schließt den schmalen Spalt am Rand

/** Weicher Schatten unter der Person: dunkelt die Splats am Boden rund um die Füße ab. */
export function schattenModifier({ ort, oben, weite, kraft }) {
  return dyno.dynoBlock({ gsplat: dyno.Gsplat }, { gsplat: dyno.Gsplat }, ({ gsplat }) => new dyno.Dyno({
    inTypes: { gsplat: dyno.Gsplat, ort: "vec3", oben: "vec3", weite: "float", kraft: "float" },
    outTypes: { gsplat: dyno.Gsplat },
    inputs: { gsplat, ort, oben, weite, kraft },
    statements: ({ inputs, outputs }) => dyno.unindentLines(`
      ${outputs.gsplat} = ${inputs.gsplat};
      if (${inputs.kraft} > 0.0) {
        vec3 hin = ${inputs.gsplat}.center - ${inputs.ort};
        float hoch = dot(hin, ${inputs.oben});
        float flach = length(hin - hoch * ${inputs.oben}) / ${inputs.weite};
        float am_boden = 1.0 - smoothstep(0.1, 0.3, abs(hoch) / ${inputs.weite});
        ${outputs.gsplat}.rgba.rgb *= 1.0 - ${inputs.kraft} * am_boden * exp(-2.2 * flach * flach);
      }
    `),
  }).outputs);
}

export class Person {
  /** daten: Inhalt von person.json, bytes: person.bin (alle WebP-Bilder hintereinander). */
  constructor(daten, bytes) {
    this.d = daten;
    this.bytes = bytes;
    this.zeit = 0;
    this.laeuft = true;
    this.tempo = 1;
    this.bild = -1;
    this.lager = new Map(); // Bildnummer -> Textur, oder Promise beim Entpacken
    this.schatten = null; // vom Viewer
    this.onTime = null;
    this.oben = new THREE.Vector3(...daten.oben);
    const [w, h] = daten.bild, anteil = h / (h + daten.streifen);
    this.material = new THREE.ShaderMaterial({
      side: THREE.DoubleSide,
      uniforms: { karte: { value: null }, dicke: { value: daten.dicke }, saum: { value: daten.karte[0] / GITTER[0] }, anteil: { value: anteil }, rand: { value: new THREE.Vector2(0.5 / w, 0.5 / (h + daten.streifen)) } },
      vertexShader: `
        uniform sampler2D karte; uniform float dicke, anteil, saum; uniform vec2 rand;
        attribute float seite;
        varying vec2 stelle; varying float hinten;
        void main() {
          stelle = vec2(uv.x, (1.0 - uv.y) * anteil);
          hinten = step(seite, -0.75);
          vec2 s = vec2(clamp(uv.x * 0.25, 2.0 * rand.x, 0.25 - 2.0 * rand.x), clamp(anteil + (1.0 - uv.y) * (1.0 - anteil), anteil + 3.0 * rand.y, 1.0 - rand.y));
          vec3 p = position;
          p.z = seite * max(0.0, texture2D(karte, s).r * dicke - saum); // eine Masche nach innen: Am Umriss treffen sich vorne und hinten
          gl_Position = projectionMatrix * modelViewMatrix * vec4(p, 1.0);
        }`,
      fragmentShader: `
        uniform sampler2D karte;
        varying vec2 stelle; varying float hinten;
        void main() {
          vec4 c = texture2D(karte, stelle);
          if (c.a < 0.5) discard;
          gl_FragColor = vec4(c.rgb * (1.0 - 0.12 * hinten), 1.0); // hinten etwas dunkler
        }`,
    });
    this.mesh = new THREE.Mesh(koerper(...daten.karte), this.material);
    this.mesh.frustumCulled = false;
    this.mesh.matrixAutoUpdate = false;
    this.mesh.visible = false;
    this.hole(0);
  }

  get dauer() { return this.d.bilder / this.d.fps; }

  /** Ein Bild entpacken und als Textur bereitlegen. */
  hole(i) {
    if (this.lager.has(i)) return;
    const blob = new Blob([this.bytes.subarray(this.d.stellen[i], this.d.stellen[i + 1])], { type: "image/webp" });
    this.lager.set(i, createImageBitmap(blob, { premultiplyAlpha: "none", colorSpaceConversion: "none" }).then((b) => {
      if (this.lager.get(i) === undefined) { b.close(); return; } // inzwischen weggeräumt
      const t = new THREE.Texture(b);
      t.flipY = false; t.generateMipmaps = false; t.minFilter = THREE.LinearFilter; t.colorSpace = THREE.NoColorSpace;
      t.needsUpdate = true;
      this.lager.set(i, t);
    }).catch(() => this.lager.delete(i)));
  }

  /** Vorrat rund um das gewünschte Bild halten, alles andere freigeben. */
  vorrat(i) {
    const n = this.d.bilder, brauche = new Set([i, this.bild]);
    for (let k = 1; k <= Math.min(VORAUS, n - 1); k++) brauche.add((i + k) % n);
    for (const [k, t] of this.lager) if (!brauche.has(k)) { this.lager.delete(k); if (t instanceof THREE.Texture) weg(t); }
    for (const k of brauche) if (k >= 0) this.hole(k);
  }

  spule(sekunden) { this.zeit = Math.max(0, Math.min(this.dauer - 1e-3, sekunden)); }

  /** Zeit weiterlaufen lassen und das passende Bild zeigen. Liefert true, wenn sich die Person bewegt hat. */
  tick(dt, kamera, welt) {
    if (this.laeuft) this.zeit = (this.zeit + dt * this.tempo) % this.dauer;
    const i = Math.min(this.d.bilder - 1, Math.floor(this.zeit * this.d.fps));
    this.vorrat(i);
    const t = this.lager.get(i);
    let neu = false;
    if (t instanceof THREE.Texture && i !== this.bild) {
      this.bild = i;
      this.material.uniforms.karte.value = t;
      this.mesh.visible = true;
      neu = true;
    }
    if (this.bild >= 0) this.stelle(kamera, welt);
    this.onTime?.(this.zeit);
    return neu;
  }

  stelle(kamera, welt) {
    const i = this.bild, rechts = new THREE.Vector3(...this.d.rechts[i]), mitte = new THREE.Vector3(...this.d.mitte[i]);
    const vorne = new THREE.Vector3().crossVectors(rechts, this.oben);
    // Etwas zum Betrachter mitdrehen: Schräg gesehen bleibt die Person so breit, wie sie gefilmt wurde
    const hin = welt.worldToLocal(kamera.position.clone()).sub(mitte);
    const winkel = Math.atan2(hin.dot(rechts), hin.dot(vorne));
    this.mesh.matrix.makeBasis(rechts, this.oben, vorne).setPosition(mitte);
    this.mesh.matrix.multiply(new THREE.Matrix4().makeRotationY(0.35 * Math.sin(2 * winkel)));
    this.mesh.matrixWorldNeedsUpdate = true;
    if (this.schatten) {
      const boden = new THREE.Vector3(...this.d.boden[i]), g = this.d.groesse;
      const hoch = Math.max(0, this.unten(i, boden) / g); // im Sprung wird der Schatten weiter und schwächer
      this.schatten.ort.value.copy(boden); this.schatten.oben.value.copy(this.oben);
      this.schatten.weite.value = g * (0.55 + 0.5 * hoch);
      this.schatten.kraft.value = 0.8 / (1 + 4 * hoch);
    }
  }

  /** Abstand der Füße vom Boden, grob aus der Mitte der Karte. */
  unten(i, boden) {
    const mitte = new THREE.Vector3(...this.d.mitte[i]).sub(boden).dot(this.oben);
    return mitte - this.mittel();
  }

  mittel() { // so hoch liegt die Mitte, wenn sie steht oder läuft
    if (this._mittel == null) {
      const alle = this.d.mitte.map((m, i) => m.reduce((s, v, k) => s + (v - this.d.boden[i][k]) * this.d.oben[k], 0)).sort((a, b) => a - b);
      this._mittel = alle[Math.floor(alle.length / 2)];
    }
    return this._mittel;
  }

  /** Ort der filmenden Kamera, Mitte des Weges und wie breit er von dort aussieht (alles in Koordinaten der Aufnahme). */
  view() {
    const m = this.d.mitte, ort = new THREE.Vector3(...this.d.kamera.ort);
    const kasten = new THREE.Box3().setFromPoints(m.map((p) => new THREE.Vector3(...p)));
    return { ort, mitte: kasten.getCenter(new THREE.Vector3()), weite: kasten.getSize(new THREE.Vector3()).length() + this.d.karte[0], hoch: this.d.karte[1] };
  }

  dispose() {
    for (const t of this.lager.values()) if (t instanceof THREE.Texture) weg(t);
    this.lager.clear();
    this.mesh.geometry.dispose();
    this.material.dispose();
  }
}

function weg(t) { t.image?.close?.(); t.dispose(); }

/** Mehrere Gitter übereinander; der Shader wölbt sie zu einem Körper auseinander. */
function koerper(b, h) {
  const eins = new THREE.PlaneGeometry(b, h, ...GITTER), n = eins.attributes.position.count, k = LAGEN.length;
  const alle = (a) => { const o = new Float32Array(a.length * k); for (let i = 0; i < k; i++) o.set(a, i * a.length); return o; };
  const seite = new Float32Array(n * k), index = new Uint32Array(eins.index.count * k);
  LAGEN.forEach((wert, i) => {
    seite.fill(wert, i * n, (i + 1) * n);
    eins.index.array.forEach((v, j) => { index[i * eins.index.count + j] = v + i * n; });
  });
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.BufferAttribute(alle(eins.attributes.position.array), 3));
  g.setAttribute("uv", new THREE.BufferAttribute(alle(eins.attributes.uv.array), 2));
  g.setAttribute("seite", new THREE.BufferAttribute(seite, 1));
  g.setIndex(new THREE.BufferAttribute(index, 1));
  eins.dispose();
  return g;
}
