// Live-Aufnahme im Kugel-Fenster: Vorschau, Quelle (Notch-Kamera oder iPhone direkt), Aufnahmeknopf, Schärfe.
import qrcode from "/web/vendor/qrcode/qrcode.mjs";
import { Spur, HINWEIS } from "/web/spur.js";

const $ = (s, el = document) => el.querySelector(s);
const RATE = 8;            // Bilder je Sekunde aus der Notch-Kamera
const QUALITY = 0.92;
const nf = new Intl.NumberFormat("de-DE");

export class CaptureView {
  constructor({ api, toast, icon, onDone, onClose }) {
    Object.assign(this, { api, toast, icon, onDone, onClose });
    this.src = localStorage.getItem("kugel.quelle") || "notch";
    this.stream = null; this.timer = null; this.inflight = 0; this.lastSend = 0;
    this.state = null; this.seq = 0; this.best = 0; this.open = false; this.lastResult = undefined;
    this.small = document.createElement("canvas"); this.small.width = 160; this.small.height = 90;
    this.canvas = document.createElement("canvas");
    this.spur = new Spur();
    this.lastSpur = 0; this.spurSeq = -1;
    this.netz = localStorage.getItem("kugel.netz") !== "aus";
  }

  show(view, panel) {
    this.open = true;
    this.view = view; this.panel = panel;
    view.className = "view full";
    view.innerHTML = `
      <div class="cap-stage">
        <div class="cap-frame" id="cap-frame">
          <video id="cap-video" playsinline muted autoplay></video>
          <img id="cap-img" alt="" hidden>
          <canvas class="cap-net" id="cap-net"></canvas>
          <div class="cap-warn n-liquid panel" id="cap-warn" hidden></div>
          <button class="n-ico sm cap-net-btn" id="cap-net-btn" title="Netz über erkannten Stellen ein- oder ausblenden">${this.icon("eye")}</button>
          <div class="cap-empty" id="cap-empty"></div>
          <div class="cap-chip n-liquid panel" id="cap-chip"><span class="dot"></span><span id="cap-chip-t">verbindet …</span></div>
          <div class="busy n-liquid panel" id="cap-saving" hidden><div class="what">Aufnahme wird gespeichert</div><div class="how">Bilder werden zu einem Video</div><div class="track"><i></i></div></div>
        </div>
        <div class="cap-bar n-liquid panel">
          <div class="cap-stat"><span class="n-eyebrow">Bilder</span><b id="cap-n">0</b></div>
          <div class="cap-stat"><span class="n-eyebrow">Dauer</span><b id="cap-t">0:00</b></div>
          <button class="cap-rec" id="cap-rec" title="Aufnahme starten"><i></i></button>
          <div class="cap-stat wide"><span class="cap-meters"><span><span class="n-eyebrow">Halt</span><span class="cap-sharp" id="cap-halt" title="Wie gut Kugel das Bild verfolgen kann"><i></i></span></span><span><span class="n-eyebrow">Schärfe</span><span class="cap-sharp" id="cap-sharp"><i></i></span></span></span><span class="cap-hint" id="cap-hint"></span></div>
          <button class="n-ico sm" id="cap-discard" title="Aufnahme verwerfen" hidden>${this.icon("trash")}</button>
        </div>
      </div>`;
    panel.innerHTML = `
      <div class="cap-head"><div class="n-eyebrow">Vom Handy aufnehmen</div><button class="n-ico sm" id="cap-close" title="Schließen">${this.icon("close")}</button></div>
      <div class="n-seg" id="cap-src"><button data-s="notch">Über die Notch</button><button data-s="handy">iPhone direkt</button></div>
      <div id="cap-src-body"></div>
      <div class="cap-tips"><b>So wird es gut</b><br>Langsam gehen, Handy quer und ruhig halten, den Raum in sanften Schwenks abfahren und
        dabei auch nah an Ecken vorbei. Gleiches Licht, keine Bewegung im Bild.</div>`;
    panel.hidden = false;
    $("#cap-close").onclick = () => this.close();
    $("#cap-src").onclick = (e) => { const b = e.target.closest("button[data-s]"); if (b) this.setSource(b.dataset.s); };
    $("#cap-rec").onclick = () => this.toggle();
    $("#cap-discard").onclick = () => this.discard();
    $("#cap-net-btn").onclick = () => {
      this.netz = !this.netz;
      localStorage.setItem("kugel.netz", this.netz ? "an" : "aus");
      $("#cap-net-btn").classList.toggle("active", this.netz);
      if (!this.netz) this.drawNet();
    };
    $("#cap-net-btn").classList.toggle("active", this.netz);
    this.setSource(this.src);
    this.timer = setInterval(() => this.poll(), 400);
    this.poll();
    this.loop();
  }

  close() {
    if (this.state?.aktiv && !confirm("Die Aufnahme läuft noch. Verwerfen und schließen?")) return;
    if (this.state?.aktiv) this.api("/api/aufnahme/verwerfen", {});
    this.open = false;
    clearInterval(this.timer);
    this.stopCam();
    this.panel.hidden = true;
    this.onClose();
  }

  // ---------- Quelle ----------
  async setSource(s) {
    this.src = s;
    this.spur.reset();
    localStorage.setItem("kugel.quelle", s);
    for (const b of $("#cap-src").children) b.classList.toggle("active", b.dataset.s === s);
    const body = $("#cap-src-body");
    $("#cap-video").hidden = s !== "notch";
    $("#cap-img").hidden = s !== "handy";
    if (s === "notch") {
      body.innerHTML = `
        <div class="cap-row"><span class="dot" id="cap-notch-dot"></span><span id="cap-notch-t">Notch wird gesucht …</span></div>
        <label class="cap-label">Kamera<select class="n-input" id="cap-cam"></select></label>
        <p class="cap-note">In der Notch: Einstellungen › iPhone › Webcam an, dann am iPhone die Notch-App oder die Kamera-Seite öffnen.
          Für scharfe Bilder in der Notch die Qualität auf „hoch“ stellen.</p>`;
      $("#cap-cam").onchange = (e) => this.openCam(e.target.value);
      this.api("/api/handy/aus", {}).catch(() => {});
      await this.openCam(localStorage.getItem("kugel.kamera"));
    } else {
      this.stopCam();
      const empty = $("#cap-empty");
      empty.hidden = !!$("#cap-img").getAttribute("src");
      empty.innerHTML = `<b>Noch kein Bild vom iPhone</b><span>QR-Code rechts mit der iPhone-Kamera scannen und auf der Seite „Kamera starten“ tippen.</span>`;
      body.innerHTML = `<div class="cap-qr" id="cap-qr"><span class="cap-note">Verbindung wird vorbereitet …</span></div>
        <div class="cap-url" id="cap-url"></div>
        <p class="cap-note">Mit der iPhone-Kamera scannen (gleiches WLAN). Beim ersten Mal warnt Safari vor der Verbindung:
          Details › Diese Website besuchen. Windows fragt einmal nach der Firewall: „Private Netzwerke“ erlauben.</p>`;
      try {
        const r = await this.api("/api/handy/an", {});
        if (r.handy.fehler) throw new Error(r.handy.fehler);
        const qr = qrcode(0, "M");
        qr.addData(r.handy.url);
        qr.make();
        $("#cap-qr").innerHTML = qr.createSvgTag({ cellSize: 4, margin: 2, scalable: true });
        $("#cap-url").textContent = r.handy.url;
      } catch (e) {
        $("#cap-qr").innerHTML = `<span class="cap-note err">${e.message}</span>`;
      }
      this.pullPreview();
    }
  }

  async openCam(id) {
    this.stopCam();
    this.spur.reset();
    const empty = $("#cap-empty");
    try {
      // erst Erlaubnis, dann sind die Namen der Kameras lesbar und „Notch iPhone“ lässt sich finden
      let s = await navigator.mediaDevices.getUserMedia({ video: id ? { deviceId: { exact: id } } : true, audio: false });
      const cams = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "videoinput");
      const notchCam = cams.find((d) => /notch/i.test(d.label));
      const want = id && cams.some((d) => d.deviceId === id) ? id : (notchCam || cams[0])?.deviceId;
      if (want && s.getVideoTracks()[0].getSettings().deviceId !== want) {
        s.getTracks().forEach((t) => t.stop());
        s = await navigator.mediaDevices.getUserMedia({ video: { deviceId: { exact: want }, width: { ideal: 1920 }, height: { ideal: 1080 } }, audio: false });
      }
      this.stream = s;
      $("#cap-video").srcObject = s;
      const sel = $("#cap-cam");
      if (sel) {
        sel.innerHTML = cams.map((d) => `<option value="${d.deviceId}">${d.label || "Kamera"}</option>`).join("");
        sel.value = want;
      }
      localStorage.setItem("kugel.kamera", want || "");
      empty.hidden = true;
      this.camLabel = cams.find((d) => d.deviceId === want)?.label || "Kamera";
    } catch (e) {
      empty.hidden = false;
      empty.innerHTML = `<b>Keine Kamera</b><span>${e.name === "NotAllowedError" ? "Kamerazugriff wurde abgelehnt. Oben in der Adressleiste wieder erlauben." : "Es wurde keine Kamera gefunden. Läuft die Notch mit eingeschalteter iPhone-Webcam?"}</span>`;
    }
  }

  stopCam() {
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
  }

  async pullPreview() {
    // Bilder vom iPhone: jeweils das neueste holen (der Server wartet kurz auf ein neues)
    while (this.open && this.src === "handy") {
      try {
        const r = await fetch(`/api/aufnahme/vorschau?nach=${this.seq}`);
        if (r.ok) {
          const seq = +r.headers.get("X-Bild");
          if (seq !== this.seq) {
            this.seq = seq;
            this.phoneSpur = r.headers.get("X-Spur");
            const url = URL.createObjectURL(await r.blob());
            const img = $("#cap-img");
            img.onload = () => { URL.revokeObjectURL(url); $("#cap-empty").hidden = true; };
            img.src = url;
          }
        } else await new Promise((res) => setTimeout(res, 400));
      } catch { await new Promise((res) => setTimeout(res, 800)); }
    }
  }

  // ---------- Zustand ----------
  async poll() {
    let s;
    try { s = await this.api("/api/aufnahme"); } catch { return; }
    this.state = s;
    const mine = s.aktiv && (this.src === "notch" ? s.quelle === "fenster" : s.quelle.startsWith("handy:"));
    $("#cap-rec").classList.toggle("on", s.aktiv);
    $("#cap-rec").title = s.aktiv ? "Aufnahme beenden" : "Aufnahme starten";
    $("#cap-discard").hidden = !s.aktiv;
    $("#cap-n").textContent = nf.format(s.aktiv ? s.bilder : 0);
    const sec = s.aktiv ? Math.floor(s.dauer) : 0;
    $("#cap-t").textContent = `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;
    const phones = Object.entries(s.quellen).filter(([k, v]) => k.startsWith("handy:") && v.vor < 3);
    const chip = $("#cap-chip"), chipT = $("#cap-chip-t");
    let text, cls;
    if (s.aktiv) { text = `Aufnahme · ${s.groesse ? s.groesse.join(" × ") : ""}`; cls = "rec"; }
    else if (this.src === "handy") { text = phones.length ? `iPhone verbunden · ${s.groesse ? s.groesse.join(" × ") : ""}` : "Warte auf das iPhone …"; cls = phones.length ? "ok" : ""; }
    else { text = this.stream ? this.camLabel : "keine Kamera"; cls = this.stream ? "ok" : ""; }
    chipT.textContent = text;
    $(".dot", chip).className = `dot ${cls}`;
    if (this.src === "notch") {
      const d = $("#cap-notch-dot"), t = $("#cap-notch-t");
      if (d) { d.className = `dot ${s.notch ? "ok" : ""}`; t.textContent = s.notch ? "Notch läuft" : "Notch läuft nicht (die Kamera geht trotzdem, falls vorhanden)"; }
    }
    if (s.abgelehnt) $("#cap-hint").textContent = "Einige Bilder anders gehalten als beim Start: übersprungen";
    const sv = $("#cap-saving");
    sv.hidden = !s.speichern;
    if (s.speichern) $(".track i", sv).style.width = `${s.speichern.progress * 100}%`;
    // vom iPhone (oder der Notch) beendet: neue Aufnahme öffnen
    const id = s.letzte?.id;
    if (this.lastResult === undefined) this.lastResult = id;
    else if (id && id !== this.lastResult) { this.lastResult = id; this.finish(id); }
    this.mine = mine;
  }

  async toggle() {
    const s = this.state;
    try {
      if (s?.aktiv) {
        $("#cap-saving").hidden = false;
        const r = await this.api("/api/aufnahme/stopp", {});
        this.lastResult = r.id;
        this.finish(r.id);
      } else {
        if (this.src === "notch" && !this.stream) throw new Error("Erst eine Kamera wählen.");
        await this.api("/api/aufnahme/start", { quelle: this.src === "notch" ? "fenster" : "handy" });
        this.best = 0;
      }
      this.poll();
    } catch (e) { $("#cap-saving").hidden = true; this.toast(e.message); }
  }

  async discard() {
    if (!confirm("Aufnahme verwerfen?")) return;
    await this.api("/api/aufnahme/verwerfen", {}).catch(() => {});
    this.poll();
  }

  finish(id) {
    this.open = false;
    clearInterval(this.timer);
    this.stopCam();
    this.panel.hidden = true;
    this.onDone(id);
  }

  // ---------- Schärfe und Bilder senden ----------
  sharpness(el) {
    const c = this.small.getContext("2d", { willReadFrequently: true });
    try { c.drawImage(el, 0, 0, 160, 90); } catch { return 0; }
    const d = c.getImageData(0, 0, 160, 90).data;
    const g = (i) => d[i] * 0.3 + d[i + 1] * 0.59 + d[i + 2] * 0.11;
    let sum = 0, sq = 0, n = 0;
    for (let y = 1; y < 89; y += 2) for (let x = 1; x < 159; x += 2) {
      const i = (y * 160 + x) * 4;
      const l = 4 * g(i) - g(i - 4) - g(i + 4) - g(i - 640) - g(i + 640);
      sum += l; sq += l * l; n++;
    }
    return sq / n - (sum / n) ** 2;
  }

  loop() {
    if (!this.open) return;
    const el = this.src === "notch" ? $("#cap-video") : $("#cap-img");
    const ready = this.src === "notch" ? el?.videoWidth : el?.naturalWidth;
    if (ready) {
      const sh = this.sharpness(el);
      this.best = Math.max(this.best * 0.995, sh);
      const rel = this.best ? Math.min(1, sh / this.best) : 0;
      $("#cap-sharp i").style.width = `${Math.round(rel * 100)}%`;
      $("#cap-sharp").classList.toggle("low", rel < 0.45);
      // Spur: Punkte verfolgen und Netz zeichnen (Video etwa 10-mal je Sekunde, iPhone-Bilder bei jedem neuen)
      const now0 = performance.now();
      const fresh = this.src === "notch" ? now0 - this.lastSpur > 100 : this.seq !== this.spurSeq;
      if (fresh) {
        this.lastSpur = now0; this.spurSeq = this.seq;
        // iPhone direkt: das iPhone sieht jedes Kamerabild und rechnet selbst, hier nur übernehmen
        if (this.src === "notch") this.spur.analyse(el, el.videoWidth, el.videoHeight);
        else if (!(this.phoneSpur && this.spur.uebernehme(this.phoneSpur))) this.spur.analyse(el, el.naturalWidth, el.naturalHeight);
        this.drawNet();
      }
      const z = this.spur.zustand, bad = z === "wenig" || z === "schnell";
      $("#cap-halt i").style.width = `${Math.round(this.spur.halt * 100)}%`;
      $("#cap-halt").classList.toggle("low", bad);
      const warn = $("#cap-warn");
      warn.hidden = !bad;
      if (bad) warn.textContent = HINWEIS[z];
      if (!this.state?.abgelehnt) {
        $("#cap-hint").textContent = bad ? (z === "wenig" ? "Wenig Struktur im Bild" : "Zu schnell")
          : rel < 0.45 ? "Langsamer, die Bilder verwischen" : this.state?.aktiv ? "Gut so" : "";
      }
      // Notch-Kamera: Bilder selbst an Kugel schicken, solange diese Aufnahme läuft
      const now = performance.now();
      if (this.src === "notch" && this.mine && now - this.lastSend > 1000 / RATE && this.inflight < 2) {
        this.lastSend = now;
        this.sendFrame(el);
      }
    }
    requestAnimationFrame(() => this.loop());
  }

  drawNet() {
    const c = $("#cap-net");
    if (!c) return;
    const r = c.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    if (c.width !== Math.round(r.width * dpr) || c.height !== Math.round(r.height * dpr)) {
      c.width = Math.round(r.width * dpr); c.height = Math.round(r.height * dpr);
    }
    const ctx = c.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (this.netz) this.spur.zeichne(ctx, r.width, r.height, "contain");
    else ctx.clearRect(0, 0, r.width, r.height);
  }

  async sendFrame(video) {
    this.canvas.width = video.videoWidth; this.canvas.height = video.videoHeight;
    this.canvas.getContext("2d").drawImage(video, 0, 0);
    this.inflight++;
    try {
      const blob = await new Promise((r) => this.canvas.toBlob(r, "image/jpeg", QUALITY));
      await fetch("/api/aufnahme/bild", { method: "POST", body: blob });
    } catch {} finally { this.inflight--; }
  }
}
