// Spur: Live-Analyse während der Aufnahme.
//
// Findet markante Punkte (Ecken mit Struktur), verfolgt sie von Bild zu Bild und legt ein Netz darüber.
// Wo das Netz liegt, hat Kugel etwas, woran sich die Rekonstruktion später festhalten kann.
// Zwei Werte steuern die Warnung:
//   struktur  Anteil der Bildfläche mit brauchbaren Ecken (weiße Wand, Tür, Himmel: kaum welche)
//   verfolgt  Anteil der Punkte, die im nächsten Bild wiedergefunden wurden (zu schneller Schwenk: wenige)
// Ohne Abhängigkeiten: läuft im Kugel-Fenster und auf der iPhone-Seite.

const CELL = 6;           // Raster in Analysepixeln: je Zelle höchstens ein Punkt
const SCHWELLE = 200;     // Mindest-Eckenstärke (kleinster Eigenwert des Strukturtensors, 5×5)
const MAXKANTE = 4.5;     // Dreieckskanten länger als so viele Zellen überspannen glatte Flächen: weglassen
const SUCHE = 7;          // Suchradius auf halber Auflösung (Pixel)
const GLEICH = 0.7;       // Mindest-Korrelation der Umgebung, damit ein Punkt als wiedergefunden gilt

export const HINWEIS = {
  start: "",
  gut: "Gut so, Kugel findet genug Halt",
  wenig: "Zu wenig im Bild, woran Kugel sich festhalten kann. Etwas mit Muster mit ins Bild nehmen",
  schnell: "Zu schnell, Kugel verliert den Faden. Langsamer schwenken",
};

export class Spur {
  constructor({ lang = 192 } = {}) {
    this.lang = lang;
    this.cv = document.createElement("canvas");
    this.ctx = this.cv.getContext("2d", { willReadFrequently: true });
    this.reset();
  }

  reset() {
    this.punkte = [];
    this.prev = null; this.prev2 = null;
    this.flow = [0, 0];
    this.tris = [];
    this.struktur = 0.5; this.verfolgt = 1;
    this.rohStruktur = 0; this.rohVerfolgt = 1;
    this.zustand = "start"; this.halt = 0;
    this.seit = 0; this.next = 1;
  }

  // el: <video>, <img> oder <canvas>; sw, sh: seine echte Größe
  analyse(el, sw, sh) {
    if (!sw || !sh) return this;
    const W = sw >= sh ? this.lang : Math.round(this.lang * sw / sh);
    const H = sw >= sh ? Math.round(this.lang * sh / sw) : this.lang;
    if (W !== this.W || H !== this.H) { this.W = W; this.H = H; this.cv.width = W; this.cv.height = H; this.reset(); }
    try { this.ctx.drawImage(el, 0, 0, W, H); } catch { return this; }
    const d = this.ctx.getImageData(0, 0, W, H).data;
    const g = new Float32Array(W * H);
    for (let i = 0, j = 0; i < g.length; i++, j += 4) g[i] = d[j] * 0.299 + d[j + 1] * 0.587 + d[j + 2] * 0.114;
    const W2 = W >> 1, H2 = H >> 1, g2 = new Float32Array(W2 * H2);
    for (let y = 0; y < H2; y++) for (let x = 0; x < W2; x++) {
      const i = 2 * y * W + 2 * x;
      g2[y * W2 + x] = (g[i] + g[i + 1] + g[i + W] + g[i + W + 1]) / 4;
    }

    // 1) Punkte aus dem letzten Bild wiederfinden
    const vorher = this.punkte.length;
    let gefunden = [];
    if (this.prev && vorher) {
      const moves = [];
      for (const p of this.punkte) {
        const m = this._track(p, g, g2);
        if (m) { gefunden.push(m); moves.push([m.x - p.x, m.y - p.y]); }
      }
      if (moves.length) {
        const mx = median(moves.map((m) => m[0])), my = median(moves.map((m) => m[1]));
        const tol = Math.max(5, 0.15 * W);   // Parallaxe beim Gehen erlaubt, Ausreißer nicht
        gefunden = gefunden.filter((m, i) => Math.hypot(moves[i][0] - mx, moves[i][1] - my) < tol);
        this.flow = [mx, my];
      }
    }
    this.rohVerfolgt = vorher >= 8 ? gefunden.length / vorher : (this.prev ? this.rohVerfolgt : 1);

    // 2) Ecken im neuen Bild: Stärke je Zelle
    const cols = Math.floor(W / CELL), rows = Math.floor(H / CELL);
    const best = this._ecken(g, W, H, cols, rows);
    let mitStruktur = 0;
    for (const b of best) if (b.s > SCHWELLE) mitStruktur++;
    this.rohStruktur = mitStruktur / (cols * rows);

    // 3) je Zelle einen Punkt: alte behalten, leere Zellen neu besetzen
    const belegt = new Map();
    for (const p of gefunden.sort((a, b) => b.alter - a.alter)) {
      const k = Math.floor(p.y / CELL) * cols + Math.floor(p.x / CELL);
      if (p.x < CELL * cols && p.y < CELL * rows && !belegt.has(k)) belegt.set(k, p);
    }
    best.forEach((b, k) => {
      if (!belegt.has(k) && b.s > SCHWELLE) belegt.set(k, { x: b.x, y: b.y, alter: 0, id: this.next++ });
    });
    this.punkte = [...belegt.values()];
    this.prev = g; this.prev2 = g2;

    // 4) geglättete Werte und Zustand (kurze Ausreißer sollen nicht flackern)
    const k = 0.3;
    this.struktur += k * (this.rohStruktur - this.struktur);
    this.verfolgt += k * (this.rohVerfolgt - this.verfolgt);
    this.halt = clamp(Math.min(this.struktur / 0.22, (this.verfolgt - 0.25) / 0.45), 0, 1);
    const neu = this.struktur < 0.08 ? "wenig" : this.verfolgt < 0.45 ? "schnell" : "gut";
    if (neu !== this.zustand) { this.seit++; if (this.seit >= 3 || this.zustand === "start") { this.zustand = neu; this.seit = 0; } }
    else this.seit = 0;

    this._netz();
    return this;
  }

  _ecken(g, W, H, cols, rows) {
    // kleinster Eigenwert des Strukturtensors (Shi-Tomasi), Fenster 5×5, nur im Raster ausgewertet
    const ix = new Float32Array(W * H), iy = new Float32Array(W * H);
    for (let y = 1; y < H - 1; y++) for (let x = 1; x < W - 1; x++) {
      const i = y * W + x;
      ix[i] = (g[i + 1] - g[i - 1]) / 2;
      iy[i] = (g[i + W] - g[i - W]) / 2;
    }
    const best = [];
    for (let r = 0; r < rows; r++) for (let c = 0; c < cols; c++) {
      let bs = 0, bx = 0, by = 0;
      for (let y = Math.max(4, r * CELL + 1); y < Math.min(H - 4, (r + 1) * CELL); y += 2) {
        for (let x = Math.max(4, c * CELL + 1); x < Math.min(W - 4, (c + 1) * CELL); x += 2) {
          let a = 0, b = 0, cc = 0;
          for (let v = -2; v <= 2; v++) for (let u = -2; u <= 2; u++) {
            const i = (y + v) * W + x + u, gx = ix[i], gy = iy[i];
            a += gx * gx; b += gx * gy; cc += gy * gy;
          }
          const s = (a + cc) / 2 - Math.sqrt(((a - cc) / 2) ** 2 + b * b);
          if (s > bs) { bs = s; bx = x; by = y; }
        }
      }
      best.push({ s: bs / 25, x: bx, y: by });
    }
    return best;
  }

  _track(p, g, g2) {
    const W = this.W, H = this.H, W2 = W >> 1, H2 = H >> 1;
    // grob auf halber Auflösung, mit der letzten Bewegung als Vorhersage
    const tx = Math.round(p.x / 2), ty = Math.round(p.y / 2);
    const cx = Math.round((p.x + this.flow[0]) / 2), cy = Math.round((p.y + this.flow[1]) / 2);
    let best = sad(this.prev2, g2, W2, H2, tx, ty, 2, cx, cy, SUCHE);
    if (!best) return null;
    // fein auf voller Auflösung
    const grob = best;
    best = sad(this.prev, g, W, H, p.x, p.y, 3, best.x * 2, best.y * 2, 2);
    if (this.debug) this.debug.push([+grob.z.toFixed(2), best && +best.z.toFixed(2), p.x, p.y, best && best.x - p.x, best && best.y - p.y]);
    if (!best || best.z < GLEICH) return null;
    return { x: best.x, y: best.y, alter: p.alter + 1, id: p.id };
  }

  // Kurzform für die Übertragung (das iPhone rechnet, das Kugel-Fenster zeichnet nur)
  daten() {
    return JSON.stringify({ W: this.W, H: this.H, z: this.zustand, h: +this.halt.toFixed(2),
      p: this.punkte.flatMap((p) => [p.x, p.y, Math.min(p.alter, 99)]) });
  }

  uebernehme(text) {
    let d;
    try { d = JSON.parse(text); } catch { return false; }
    if (!d || !d.W || !Array.isArray(d.p)) return false;
    this.W = d.W; this.H = d.H; this.zustand = d.z; this.halt = d.h;
    this.punkte = [];
    for (let i = 0; i + 2 < d.p.length; i += 3) this.punkte.push({ x: d.p[i], y: d.p[i + 1], alter: d.p[i + 2], id: i / 3 + 1 });
    this._netz();
    return true;
  }

  _netz() {
    const P = this.punkte, L = MAXKANTE * CELL;
    this.tris = delaunay(P).filter(([a, b, c]) => dist(P[a], P[b]) < L && dist(P[b], P[c]) < L && dist(P[c], P[a]) < L);
  }

  // Netz in ein Overlay zeichnen. bw, bh: Größe der Fläche in CSS-Pixeln; fit wie object-fit
  zeichne(ctx, bw, bh, fit = "contain") {
    ctx.clearRect(0, 0, bw, bh);
    if (!this.W || this.zustand === "start") return;
    const s = fit === "cover" ? Math.max(bw / this.W, bh / this.H) : Math.min(bw / this.W, bh / this.H);
    const ox = (bw - this.W * s) / 2, oy = (bh - this.H * s) / 2;
    const P = this.punkte;
    const X = (p) => ox + p.x * s, Y = (p) => oy + p.y * s;
    const warm = this.zustand === "gut" ? "117,184,255" : "255,179,64";
    const reif = (p) => clamp(p.alter / 3, 0, 1);
    // Flächen: ganz leicht gefüllt, damit „erkannte“ Bereiche zusammenhängend wirken
    const kanten = new Map();
    for (const [a, b, c] of this.tris) {
      const r = Math.min(reif(P[a]), reif(P[b]), reif(P[c]));
      if (r <= 0) continue;
      ctx.fillStyle = `rgba(${warm},${0.14 * r})`;
      ctx.beginPath(); ctx.moveTo(X(P[a]), Y(P[a])); ctx.lineTo(X(P[b]), Y(P[b])); ctx.lineTo(X(P[c]), Y(P[c])); ctx.closePath(); ctx.fill();
      for (const [u, v] of [[a, b], [b, c], [c, a]]) {
        const key = u < v ? u * 4096 + v : v * 4096 + u;
        kanten.set(key, Math.max(kanten.get(key) || 0, r));
      }
    }
    ctx.lineWidth = 1.2;
    for (const [key, r] of kanten) {
      const u = P[Math.floor(key / 4096)], v = P[key % 4096];
      ctx.strokeStyle = `rgba(255,255,255,${0.85 * r})`;
      ctx.beginPath(); ctx.moveTo(X(u), Y(u)); ctx.lineTo(X(v), Y(v)); ctx.stroke();
    }
    for (const p of P) {
      const r = reif(p);
      ctx.fillStyle = r > 0 ? `rgba(255,255,255,${0.35 + 0.5 * r})` : `rgba(${warm},.55)`;
      ctx.beginPath(); ctx.arc(X(p), Y(p), r > 0 ? 1.6 : 1.1, 0, Math.PI * 2); ctx.fill();
    }
  }
}

// mittelwertbereinigte Summe absoluter Differenzen: Vorlage (tx,ty,r) aus a, Suche um (cx,cy) ±R in b
function sad(a, b, W, H, tx, ty, r, cx, cy, R) {
  if (tx < r || ty < r || tx >= W - r || ty >= H - r) return null;
  const n = (2 * r + 1) ** 2, t = new Float32Array(n);
  let tm = 0, k = 0;
  for (let v = -r; v <= r; v++) for (let u = -r; u <= r; u++) { t[k] = a[(ty + v) * W + tx + u]; tm += t[k++]; }
  tm /= n;
  let be = Infinity, bx = 0, by = 0;
  for (let y = Math.max(r, cy - R); y <= Math.min(H - 1 - r, cy + R); y++) {
    for (let x = Math.max(r, cx - R); x <= Math.min(W - 1 - r, cx + R); x++) {
      let cm = 0;
      for (let v = -r; v <= r; v++) { const o = (y + v) * W + x; for (let u = -r; u <= r; u++) cm += b[o + u]; }
      cm /= n;
      let e = 0; k = 0;
      for (let v = -r; v <= r && e < be; v++) {
        const o = (y + v) * W + x;
        for (let u = -r; u <= r; u++) e += Math.abs(t[k++] - tm - (b[o + u] - cm));
      }
      if (e < be) { be = e; bx = x; by = y; }
    }
  }
  if (be === Infinity) return null;
  // Korrelation an der besten Stelle: unabhängig von Kontrast und Helligkeit, 1 = gleich
  let cm = 0;
  for (let v = -r; v <= r; v++) for (let u = -r; u <= r; u++) cm += b[(by + v) * W + bx + u];
  cm /= n;
  let st = 0, sc = 0, stc = 0; k = 0;
  for (let v = -r; v <= r; v++) for (let u = -r; u <= r; u++) {
    const a1 = t[k++] - tm, b1 = b[(by + v) * W + bx + u] - cm;
    st += a1 * a1; sc += b1 * b1; stc += a1 * b1;
  }
  return { x: bx, y: by, e: be / n, z: st && sc ? stc / Math.sqrt(st * sc) : 0 };
}

// Delaunay-Dreiecke (Bowyer-Watson), reicht für einige hundert Punkte
function delaunay(P) {
  const n = P.length;
  if (n < 3) return [];
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const p of P) { minX = Math.min(minX, p.x); minY = Math.min(minY, p.y); maxX = Math.max(maxX, p.x); maxY = Math.max(maxY, p.y); }
  const dm = Math.max(maxX - minX, maxY - minY) * 20 + 1, mx = (minX + maxX) / 2, my = (minY + maxY) / 2;
  const V = P.map((p) => [p.x + 1e-6 * (p.id % 7), p.y + 1e-6 * (p.id % 5)]);
  V.push([mx - dm, my - dm], [mx, my + dm], [mx + dm, my - dm]);
  const circ = (a, b, c) => {
    const [ax, ay] = V[a], [bx, by] = V[b], [cx, cy] = V[c];
    const d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by)) || 1e-12;
    const ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d;
    const uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d;
    return [a, b, c, ux, uy, (ax - ux) ** 2 + (ay - uy) ** 2];
  };
  let tris = [circ(n, n + 1, n + 2)];
  for (let i = 0; i < n; i++) {
    const [x, y] = V[i], edges = new Map(), keep = [];
    for (const t of tris) {
      if ((x - t[3]) ** 2 + (y - t[4]) ** 2 < t[5]) {
        for (const [u, v] of [[t[0], t[1]], [t[1], t[2]], [t[2], t[0]]]) {
          const key = u < v ? `${u},${v}` : `${v},${u}`;
          edges.set(key, edges.has(key) ? null : [u, v]);
        }
      } else keep.push(t);
    }
    for (const e of edges.values()) if (e) keep.push(circ(e[0], e[1], i));
    tris = keep;
  }
  return tris.filter((t) => t[0] < n && t[1] < n && t[2] < n).map((t) => [t[0], t[1], t[2]]);
}

const median = (a) => { const s = [...a].sort((x, y) => x - y); return s[s.length >> 1]; };
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const dist = (p, q) => Math.hypot(p.x - q.x, p.y - q.y);
