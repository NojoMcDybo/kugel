// Kugel – Oberfläche. Liest alle 600 ms den Zustand vom lokalen Server und zeichnet nur, was sich geändert hat.
import { Viewer } from "/web/viewer.js";
import { Person } from "/web/person.js";
import { CaptureView } from "/web/capture.js";

const $ = (s, el = document) => el.querySelector(s);
const STEPS = ["pruefen", "bilder", "ansichten", "kamera", "training"];
const LABEL = { pruefen: "Video", bilder: "Bilder", ansichten: "Ansichten", kamera: "Kamerapositionen", training: "Splat", person: "Person" };
const ABOUT_FLAT = {
  pruefen: "Liest das Video: Auflösung, Bildrate, Drehung und ob es HDR ist (iPhones filmen meist in HDR).",
  ansichten: "Bringt die ausgewählten Bilder auf die Arbeitsgröße der gewählten Qualität.",
  kamera: "COLMAP sucht markante Punkte, ordnet sie über die Bilder zu und berechnet daraus, wo das Handy bei jedem Bild war. Den Blickwinkel des Objektivs schätzt es dabei mit.",
};
const ABOUT = {
  pruefen: "Liest das Video und erkennt, ob es eine 360-Aufnahme oder ein normales Video ist. Liegt es noch auf der Kamera, wird es zuerst auf den PC kopiert.",
  bilder: "Misst die Schärfe vieler Einzelbilder und behält aus jedem Zeitabschnitt das schärfste. Unscharfe Bilder würden den Splat verwischen.",
  ansichten: "Zerlegt jedes 360-Bild in normale Kamerabilder mit 90° Blickwinkel, ringsum wie ein Fächer. Damit kann COLMAP rechnen.",
  kamera: "COLMAP sucht markante Punkte, ordnet sie über die Bilder zu und berechnet daraus, wo die Kamera bei jedem Bild stand. Die Ansichten eines 360-Bildes sind dabei fest miteinander verbunden.",
  training: "Brush trainiert auf der Grafikkarte Millionen kleiner Farbwolken, bis sie aus jeder Kameraposition das Foto ergeben. Zwischenstände erscheinen live.",
};
const nf = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 1 });
const st = {
  z: null, p: null, id: localStorage.getItem("kugel.id"), step: null, manual: false,
  icons: null, viewKey: "", viewer: null, pointsKey: "", splatKey: "", loading: null, capture: null,
};
const clock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const isFlat = (p) => p?.steps?.pruefen?.result?.kind === "flach";
const label = (p, k) => (k === "ansichten" && isFlat(p) ? "Bildgröße" : LABEL[k]);
const about = (p, k) => (isFlat(p) && ABOUT_FLAT[k]) || ABOUT[k];

// ---------- Hilfen ----------
async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.fehler) throw new Error(j.fehler || `Fehler ${r.status}`);
  return j;
}
const rest = (eta) => (eta == null ? "" : eta < 1 ? "gleich fertig" : `noch ${dur(eta)}`);
function dur(s) {
  if (s == null) return "–";
  s = Math.round(s);
  if (s < 1) return "fertig";
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}
function esc(t) { return String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function toast(msg, ms = 4200) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast.h); toast.h = setTimeout(() => (t.hidden = true), ms);
}
function icon(name) {
  const i = st.icons?.icons?.[name];
  if (!i) return "";
  return `<svg viewBox="0 0 24 24" width="16" height="16" ${st.icons.attrs[i.kind] || ""}>${i.body}</svg>`;
}
function hydrateIcons(root = document) {
  root.querySelectorAll("svg[data-icon]").forEach((el) => { el.outerHTML = icon(el.dataset.icon); });
}
const fileUrl = (rel, v = "") => `/dateien/${encodeURIComponent(st.id)}/${rel}${v ? `?v=${v}` : ""}`;

// ---------- Liste ----------
function renderList() {
  const list = $("#list");
  const items = st.z.projects;
  if (!items.length) {
    list.innerHTML = `<div class="list-empty">Noch keine Aufnahmen. Füge ein Video hinzu, nimm mit dem Handy auf oder probiere ein Beispiel.</div>`;
    return;
  }
  list.innerHTML = items.map((p) => {
    let dot = "", txt = "neu";
    if (p.running) { dot = "run"; txt = `${LABEL[p.running]} · ${Math.round((p.progress || 0) * 100)} %`; }
    else if (p.error) { dot = "err"; txt = `Fehler bei ${LABEL[p.error]}`; }
    else if (p.last_done === "training") { dot = "done"; txt = "Splat fertig"; }
    else if (p.last_done) { txt = `bis ${LABEL[p.last_done]}`; }
    const meta = [txt, p.duration ? (p.duration < 60 ? `${Math.round(p.duration)} s` : `${clock(p.duration)} min`) : ""].filter(Boolean).join(" · ");
    const thumb = p.thumb ? `style="background-image:url('/dateien/${encodeURIComponent(p.id)}/titelbild.jpg')"` : "";
    return `<button class="item${p.id === st.id && !st.capture?.open ? " active" : ""}" data-id="${esc(p.id)}" title="${esc(p.name)}">
      <span class="thumb" ${thumb}></span>
      <span class="txt"><div class="name">${p.kind ? `<span class="kind">${p.kind === "flach" ? "HANDY" : "360°"}</span>` : ""}${esc(p.name)}</div><div class="meta"><span class="dot ${dot}"></span><span class="mt">${esc(meta)}</span></div></span>
      ${p.running ? `<span class="run-bar"><i style="width:${(p.progress || 0) * 100}%"></i></span>` : ""}
    </button>`;
  }).join("");
}

function renderInbox() {
  // Videos, die vom iPhone über die Notch gekommen sind (Teilen › Notch, LocalSend)
  const box = $("#inbox");
  const vids = st.z.notch?.videos || [];
  box.hidden = !vids.length;
  const html = vids.length ? `<div class="n-eyebrow">Vom iPhone über die Notch</div>` + vids.map((v) =>
    `<button class="inbox-item" data-pfad="${esc(v.pfad)}" title="Als Aufnahme hinzufügen">${icon("plus")}<span class="nm">${esc(v.name)}</span><span class="mb">${nf.format(v.mb)} MB</span></button>`).join("") : "";
  if (box.dataset.h !== html) { box.innerHTML = html; box.dataset.h = html; }
}

function renderTools() {
  const miss = Object.entries(st.z.tools).filter(([, ok]) => !ok).map(([k]) => k);
  $("#tools").textContent = miss.length ? `Es fehlen Werkzeuge: ${miss.join(", ")} (siehe README).` : "";
}

// ---------- Projekt ----------
function autoStep(p) {
  const s = p.steps;
  return STEPS.find((k) => s[k].status === "running") || STEPS.find((k) => s[k].status === "error")
    || [...STEPS].reverse().find((k) => s[k].status === "done") || "pruefen";
}

function renderProject() {
  if (st.capture?.open) return;
  const p = st.p;
  const has = !!p;
  for (const id of ["#topbar", "#quality", "#steps"]) $(id).hidden = !has;
  if (!has) return renderEmpty();
  if (!st.manual) st.step = autoStep(p);
  renderTopbar(p);
  renderQuality(p);
  renderSteps(p);
  renderView(p);
}

function renderTopbar(p) {
  const t = $("#title");
  if (t.contentEditable !== "true") t.textContent = p.name;
  const i = p.steps.pruefen.result;
  const pills = [];
  if (i) {
    pills.push(`<span class="n-pill">${i.width} × ${i.height}</span>`, `<span class="n-pill">${nf.format(i.fps)} Bilder/s</span>`,
      `<span class="n-pill">${i.duration < 60 ? `${nf.format(i.duration)} s` : `${clock(i.duration)} min`}</span>`);
  }
  if (i?.hdr) pills.push(`<span class="n-pill">HDR</span>`);
  if (p.steps.training.status === "done") pills.push(`<span class="n-pill ok">Splat fertig</span>`);
  const html = pills.join("");
  if ($("#facts").innerHTML !== html) $("#facts").innerHTML = html;
}

function renderQuality(p) {
  const presets = st.z.presets;
  const est = p.estimates;
  const max = Math.max(...Object.values(est).map((e) => e.gesamt), 1);
  const cur = p.preset || "ausgewogen";
  const seg = $("#presets");
  const segHtml = Object.entries(presets).map(([k, v]) =>
    `<button data-k="${k}" class="${k === cur ? "active" : ""}" title="${esc(v.label)}: geschätzt ${dur(est[k].gesamt)}">
      ${esc(v.label)}<span class="t">${est[k].gesamt < 1 ? "fertig" : "~" + dur(est[k].gesamt)}</span>
      <span class="lb"><i style="width:${Math.max(4, (est[k].gesamt / max) * 100)}%"></i></span></button>`).join("");
  if (seg.dataset.h !== segHtml) { seg.innerHTML = segHtml; seg.dataset.h = segHtml; }
  const v = presets[cur];
  $("#q-detail").innerHTML = isFlat(p)
    ? `bis <b>${v.flach.bilder}</b> Bilder · lange Seite <b>${v.flach.size}</b> px<br><b>${nf.format(v.steps)}</b> Trainingsschritte`
    : `<b>${v.bilder}</b> Bilder · <b>${v.views}</b> Ansichten je Bild · <b>${v.size}</b> px<br><b>${nf.format(v.steps)}</b> Trainingsschritte`;
  const e = est[cur];
  const rows = STEPS.map((k) => {
    const s = p.steps[k];
    const val = s.status === "running" ? `läuft · ${rest(s.eta)}` : (e[k] < 1 && s.status === "done" ? "fertig" : `~${dur(e[k])}`);
    return `<span class="k">${label(p, k)}</span><span class="v">${val}</span>`;
  }).join("");
  const running = STEPS.some((k) => p.steps[k].status === "running");
  // Während eines Laufs: Restzeit = laufender Schritt (gemessen) + noch ausstehende Schritte (geschätzt)
  const left = running ? STEPS.reduce((a, k) => a + (p.steps[k].status === "running" ? p.steps[k].eta || 0
    : p.steps[k].status === "done" ? 0 : e[k]), 0) : e.gesamt;
  const totalTxt = left < 1 ? "fertig" : running ? (left < 1 ? "gleich fertig" : `noch ~${dur(left)}`) : `~${dur(left)}`;
  $("#q-estimate").innerHTML = rows + `<span class="k">${running ? "Rest" : "Gesamt"}</span><span class="v total">${totalTxt}</span>` +
    `<span class="hint">Geschätzt aus deinen bisherigen Läufen, wird mit jedem Lauf genauer.</span>`;
  const go = $("#go");
  const mine = st.z.busy && st.z.current === p.id;
  const missing = Object.values(st.z.tools).some((ok) => !ok);
  go.classList.toggle("stop", mine);
  go.disabled = (!mine && (st.z.busy || missing)) || (!mine && e.gesamt < 1);
  const anyDone = STEPS.slice(1).some((k) => p.steps[k].status === "done");
  const person = p.person?.status === "running"; // hat ihren eigenen Knopf zum Abbrechen
  if (person) { go.classList.remove("stop"); go.disabled = true; }
  go.textContent = person ? "Person wird eingesetzt" : mine ? "Abbrechen" : st.z.busy ? "Andere Aufnahme rechnet" : e.gesamt < 1 ? "Fertig in dieser Qualität" : anyDone ? "Weiterbauen" : "Splat bauen";
}

function stepSub(s, k) {
  if (s.status === "running") return `${Math.round((s.progress || 0) * 100)} % · ${rest(s.eta)}`;
  if (s.status === "error") return "Fehler";
  if (s.status === "cancelled") return "abgebrochen";
  if (s.status === "done") {
    const r = s.result || {};
    const what = { pruefen: r.duration ? (r.duration < 60 ? `${nf.format(r.duration)} s Video` : `${clock(r.duration)} min`) : "", bilder: `${r.count} Bilder`,
      ansichten: r.flach ? `${r.width} × ${r.height}` : `${nf.format(r.count || 0)} Ansichten`, kamera: `${Math.round((r.share || 0) * 100)} % verortet`,
      training: `${nf.format(r.splats || 0)} Splats` }[k];
    return `${what} · ${dur(s.seconds)}`;
  }
  return "wartet";
}

function renderSteps(p) {
  const nav = $("#steps");
  if (!nav.children.length) {
    nav.innerHTML = STEPS.map((k, i) => `<button class="step" data-step="${k}"><span class="lbl"><span class="num">${i + 1}</span><span class="name"></span></span><span class="sub"></span><span class="bar"><i></i></span></button>`).join("");
  }
  for (const b of nav.children) {
    const k = b.dataset.step, s = p.steps[k];
    b.className = `step ${s.status || "idle"}${k === st.step ? " sel" : ""}`;
    $(".name", b).textContent = label(p, k);
    $(".sub", b).textContent = stepSub(s, k);
    $(".bar i", b).style.width = `${(s.status === "done" ? 1 : s.progress || 0) * 100}%`;
  }
}

// ---------- Abschnitt des Videos ----------
function sectionHtml(p, r, s) {
  return `<div class="cut"><div class="cut-h"><b>Abschnitt für den Splat</b><span id="cut-t"></span></div>
    <div class="cut-strip" id="cut" style="background-image:url('${fileUrl("streifen.jpg", s.finished)}')">
      <i class="cut-off l"></i><i class="cut-off r"></i>
      <div class="cut-win" tabindex="0" role="slider" aria-label="Abschnitt verschieben" aria-valuemin="0" aria-valuemax="${Math.round(r.duration)}"><b class="h l"></b><b class="h r"></b></div>
    </div>
    <p class="cut-tip">Am besten 20 bis 40 Sekunden, in denen du langsam gehst und niemand durchs Bild läuft. Rahmen ziehen zum Verschieben, Ränder ziehen zum Kürzen.</p></div>`;
}
function sectionInit(p, r) {
  const strip = $("#cut");
  if (!strip) return;
  const D = r.duration, win = $(".cut-win", strip), MIN = Math.min(4, D);
  let [a, b] = p.abschnitt || [0, D];
  const draw = () => {
    win.style.left = `${(a / D) * 100}%`; win.style.width = `${((b - a) / D) * 100}%`;
    $(".cut-off.l", strip).style.width = `${(a / D) * 100}%`; $(".cut-off.r", strip).style.width = `${100 - (b / D) * 100}%`;
    win.setAttribute("aria-valuenow", Math.round(a)); win.setAttribute("aria-valuetext", `${clock(a)} bis ${clock(b)}`);
    $("#cut-t").textContent = b - a > D - 0.1 ? "ganzes Video" : `${clock(a)} – ${clock(b)} · ${Math.round(b - a)} s`;
  };
  const save = async () => {
    try { await api(`/api/abschnitt/${encodeURIComponent(p.id)}`, { von: a, bis: b }); }
    catch (e) { toast(e.message); [a, b] = p.abschnitt || [0, D]; draw(); }
  };
  strip.onpointerdown = (e) => {
    const h = e.target.closest(".h"), box = strip.getBoundingClientRect(), at = (x) => ((x - box.left) / box.width) * D;
    const mode = h ? (h.classList.contains("l") ? "l" : "r") : "m", len = b - a;
    if (mode === "m" && !e.target.closest(".cut-win")) { a = Math.max(0, Math.min(D - len, at(e.clientX) - len / 2)); b = a + len; draw(); }
    const x0 = e.clientX, a0 = a, b0 = b;
    strip.setPointerCapture(e.pointerId);
    strip.onpointermove = (m) => {
      const d = ((m.clientX - x0) / box.width) * D;
      if (mode === "l") a = Math.max(0, Math.min(b - MIN, a0 + d));
      else if (mode === "r") b = Math.min(D, Math.max(a + MIN, b0 + d));
      else { a = Math.max(0, Math.min(D - len, a0 + d)); b = a + len; }
      draw();
    };
    strip.onpointerup = strip.onpointercancel = () => { strip.onpointermove = strip.onpointerup = strip.onpointercancel = null; save(); };
    e.preventDefault(); win.focus();
  };
  win.onkeydown = (e) => {
    const d = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (!d) return;
    if (e.shiftKey) b = Math.min(D, Math.max(a + MIN, b + d));
    else { const len = b - a; a = Math.max(0, Math.min(D - len, a + d)); b = a + len; }
    draw(); e.preventDefault(); clearTimeout(win.h); win.h = setTimeout(save, 400);
  };
  draw();
}

// ---------- Ansicht je Schritt ----------
function busyCard(s, what) {
  return `<div class="busy n-liquid panel"><div class="what">${esc(what)}</div><div class="how">${esc(s.detail || "")}${s.eta != null ? ` · ${rest(s.eta)}` : ""}</div><div class="track"><i style="width:${(s.progress || 0) * 100}%"></i></div></div>`;
}
function updateBusy(view, s) {
  const b = $(".busy", view);
  if (!b) return;
  $(".how", b).textContent = `${s.detail || ""}${s.eta != null ? ` · ${rest(s.eta)}` : ""}`;
  $(".track i", b).style.width = `${(s.progress || 0) * 100}%`;
}

function renderView(p) {
  const view = $("#view");
  const k = st.step, s = p.steps[k];
  const resKey = JSON.stringify([p.id, k, s.status, s.finished || 0, s.preview || "", k === "pruefen" ? p.abschnitt : 0]);
  view.classList.toggle("dim", s.status === "running" && !!s.result);
  if (resKey === st.viewKey) { updateBusy(view, s); if (k === "training") { splatInfo(s, s.result || {}); personCard(p); } return; }
  st.viewKey = resKey;
  if (st.loading && !(k === "training" && st.loading.id === p.id)) st.loading.stop.abort(); // sonst erscheint er später am falschen Ort
  const full = k === "kamera" || k === "training";
  view.classList.toggle("full", full);
  if (!full) st.viewer?.detach();

  if (s.status === "error" || s.status === "cancelled") {
    view.innerHTML = `<div class="v-head"><h2>${label(p, k)}</h2></div><div class="note err"><b>${s.status === "error" ? "Das hat nicht geklappt." : "Abgebrochen."}</b><br>${esc(s.detail)}<div class="log">${esc((p.log_tail || []).join("\n"))}</div></div>`;
    return;
  }
  if (s.status !== "done" && !(k === "training" && s.preview)) {
    view.classList.remove("full");
    view.innerHTML = `<div class="v-head"><h2>${label(p, k)}</h2><span class="sub">${s.status === "running" ? "läuft" : "noch nicht berechnet"}</span></div>
      ${s.status === "running" ? busyCard(s, `${label(p, k)} ${["bilder", "kamera"].includes(k) || (k === "ansichten" && !isFlat(p)) ? "werden" : "wird"} berechnet`) : ""}<p class="lead">${about(p, k)}</p>`;
    return;
  }
  const r = s.result || {};
  if (k === "pruefen") {
    view.innerHTML = `<div class="v-head"><h2>Video</h2><span class="sub path" title="${esc(p.video)}">${esc(p.video.split(/[\\/]/).pop())}</span></div>
      <div class="pano${r.kind === "flach" ? " flat" : ""}" style="background-image:url('${fileUrl("titelbild.jpg", s.finished)}')"></div>
      ${r.duration > 8 ? sectionHtml(p, r, s) : ""}
      <div class="tiles">
        <div class="tile"><div class="k">Auflösung</div><div class="v">${r.width} × ${r.height}</div></div>
        <div class="tile"><div class="k">Bildrate</div><div class="v">${nf.format(r.fps)}<small>Bilder/s</small></div></div>
        <div class="tile"><div class="k">Dauer</div><div class="v">${r.duration < 60 ? `${nf.format(r.duration)}<small>s</small>` : `${clock(r.duration)}<small>min</small>`}</div></div>
        <div class="tile"><div class="k">Art</div><div class="v">${r.kind === "flach" ? `Handy<small>${r.width > r.height ? "quer" : "hochkant"}</small>` : r.kind === "insv" ? `360°<small>zwei Linsen</small>` : `360°<small>2 : 1</small>`}</div></div>
      </div>`;
    sectionInit(p, r);
  } else if (k === "bilder") {
    const fr = r.frames || [];
    const bs = fr.map((f) => f.unschaerfe), lo = Math.min(...bs), hi = Math.max(...bs);
    view.innerHTML = `<div class="v-head"><h2>Bilder</h2><span class="sub">${r.count} von ${r.candidates} geprüften Bildern · je Zeitabschnitt das schärfste</span></div>
      <div class="frames">${fr.map((f) => {
        const sharp = hi > lo ? 1 - (f.unschaerfe - lo) / (hi - lo) : 1;
        return `<div class="frame"><img loading="lazy" src="${fileUrl("vorschau/" + f.datei, s.finished)}" alt=""><div class="cap"><span>${nf.format(f.zeit)} s</span><span>Schärfe</span></div><span class="sharp" title="Unschärfe ${f.unschaerfe}"><i style="width:${Math.round(25 + 75 * sharp)}%"></i></span></div>`;
      }).join("")}</div>`;
  } else if (k === "ansichten" && r.flach) {
    view.innerHTML = `<div class="v-head"><h2>Bildgröße</h2><span class="sub">${nf.format(r.count)} Bilder · ${r.width} × ${r.height} px</span></div>
      <div class="frames">${Array.from({ length: r.count }, (_, i) => `f${String(i + 1).padStart(4, "0")}.jpg`).map((f) =>
        `<div class="frame"><img loading="lazy" src="${fileUrl("colmap/images/v0/" + f, s.finished)}" alt=""></div>`).join("")}</div>`;
  } else if (k === "ansichten") {
    const n = p.steps.bilder.result?.count || 1;
    view.innerHTML = `<div class="v-head"><h2>Ansichten</h2><span class="sub">${r.per_frame} Ansichten je 360-Bild · ${r.size} × ${r.size} px · ${nf.format(r.count)} insgesamt</span></div>
      ${r.maske ? `<p class="lead">Dunkel ist, was mit der Kamera mitgeht, also du selbst. Diese Stellen (${Math.round(r.maske * 100)} % der Linsenbilder) lässt Kugel beim Rechnen weg.</p>` : ""}
      <div class="scrub"><span>Bild</span><input type="range" min="1" max="${n}" value="1" id="scrub"><span id="scrub-v">1 / ${n}</span></div>
      <div class="views-grid" id="views" style="grid-template-columns:repeat(${Math.min(r.per_frame, 6)},1fr)"></div>`;
    const draw = (i) => {
      const f = `f${String(i).padStart(4, "0")}.jpg`;
      $("#views").innerHTML = r.views.map((v, j) => `<figure><div class="shot"><img src="${fileUrl(`colmap/images/v${j}/${f}`, s.finished)}" alt="">${r.maske ? `<img class="mask" src="${fileUrl(`masken/v${j}/${f}.png`, s.finished)}" alt="">` : ""}</div><figcaption>${v.pitch ? (v.pitch > 0 ? "oben" : "unten") + (v.linse === 1 ? " hinten" : "") : `${v.yaw}°`}</figcaption></figure>`).join("");
      $("#scrub-v").textContent = `${i} / ${n}`;
    };
    draw(1);
    $("#scrub").addEventListener("input", (e) => draw(+e.target.value));
  } else if (k === "kamera") {
    showKamera(p, s, r);
  } else if (k === "training") {
    showSplat(p, s, r);
  }
}

const FLY_KEYS = [["W A S D", "fliegen"], ["Maus", "umsehen"], ["E Q", "hoch, runter"], ["Shift", "schneller"], ["Mausrad", "Tempo"], ["Leertaste", "Person anhalten"], ["Esc", "beenden"]]
  .map(([k, t]) => `<span${k === "Leertaste" ? ' class="only-person"' : ""}><kbd>${k}</kbd>${t}</span>`).join("");
/** Kurzer Hinweis unten im Bild während des Fliegens. */
function flyHint(html, ms) {
  const el = $("#fly-hint");
  el.innerHTML = html;
  el.hidden = false;
  clearTimeout(flyHint.h);
  flyHint.h = setTimeout(() => (el.hidden = true), ms);
}

function viewer() {
  if (!st.viewer) {
    st.viewer = new Viewer();
    st.viewer.onFlight = (on) => $("#fly")?.classList.toggle("on", on);
    st.viewer.onFly = (on) => {
      $("#stage").classList.toggle("with-person", !!st.viewer.person);
      $("#stage").classList.toggle("flying", on); // Karten ausblenden, damit das ganze Bild frei ist
      if (on) { document.activeElement?.blur(); flyHint(FLY_KEYS, 7000); } else $("#fly-hint").hidden = true;
    };
    st.viewer.onTempo = (x) => flyHint(`Tempo ${nf.format(Math.round(x * 10) / 10)}×`, 1200);
  }
  return st.viewer;
}

async function meta(p) {
  const key = `${p.id}:${p.steps.kamera.finished}`;
  if (st.metaKey !== key) {
    st.meta = await (await fetch(`/dateien/${encodeURIComponent(p.id)}/vorschau_punkte.json?v=${p.steps.kamera.finished}-2`)).json();
    st.metaKey = key;
  }
  return st.meta;
}

/** Zerfallene Aufnahme: welches Stück Kugel nutzt, und die anderen zum Weiterbauen als eigene Aufnahme. */
function piecesHtml(list) {
  const clock = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  const why = "Meist liegt das an glatten, einfarbigen Wänden oder Türen im Bild oder an einem schnellen Schwenk. Dort langsamer gehen und etwas mit Muster mit ins Bild nehmen.";
  if (typeof list[0] === "number") return `<div class="small warn">Die Aufnahme ist in ${list.length} Stücke zerfallen (${list.join(", ")} Bilder). Kugel nutzt das größte. ${why}</div>`;
  const rows = list.map((s, i) => `<div class="piece"><span>${s.zeit ? `${clock(s.zeit[0])} bis ${clock(s.zeit[1])}` : `Bild ${s.von} bis ${s.bis}`}<em>${nf.format(s.bilder)} Bilder</em></span>
    ${s.genutzt ? `<span class="used">Dieses Stück</span>` : s.modell ? `<button class="n-btn" data-stueck="${i}">Eigene Aufnahme</button>` : `<span class="used">${s.bilder < 8 ? "zu kurz" : "neu berechnen"}</span>`}</div>`).join("");
  return `<div class="small warn">Die Aufnahme ist in ${list.length} Stücke zerfallen. ${why}</div><div class="pieces">${rows}</div>`;
}

async function showKamera(p, s, r) {
  const view = $("#view");
  view.innerHTML = `<div class="overlay-info n-liquid panel"><div class="big">${nf.format(r.registered)} von ${nf.format(r.images)} ${r.blickwinkel ? "Bildern" : "Ansichten"} verortet</div>
    <div class="small">${nf.format(r.points)} Punkte · ${r.frames_on_path} Aufnahmeorte auf dem Weg (blau)${r.spruenge ? ` · <b>${r.spruenge} davon ${r.spruenge > 1 ? "springen" : "springt"} aus dem Weg</b>, der Splat wird dort unscharf` : ""}${r.blickwinkel ? ` · Objektiv ${nf.format(r.blickwinkel)}° breit` : ""}<br>Ziehen: drehen · Rechtsklick ziehen: verschieben · Mausrad: zoomen<br>W A S D und Maus: frei fliegen</div>
    ${r.stuecke ? piecesHtml(r.stuecke) : ""}</div>`;
  view.querySelectorAll("[data-stueck]").forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      b.textContent = "Wird angelegt …";
      try {
        const res = await api(`/api/stueck/${encodeURIComponent(p.id)}`, { nr: Number(b.dataset.stueck) });
        await select(res.id);
      } catch (e) { toast(e.message); b.disabled = false; b.textContent = "Eigene Aufnahme"; }
    };
  });
  const v = viewer(), at = st.viewKey;
  v.attach(view);
  v.clear();
  const m = await meta(p);
  if (at !== st.viewKey) return; // inzwischen weitergeklickt
  v.setScene(m);
  v.showPoints(m);
  st.splatKey = "";
}

function splatInfo(s, r) {
  const el = $("#splat-info");
  if (!el) return;
  const live = s.status === "running";
  const it = live ? `Zwischenstand während des Trainings · ${rest(s.eta)}` : `${nf.format(r.splats)} Splats · ${nf.format(r.megabyte)} MB · ${nf.format(r.steps_per_second)} Schritte/s`;
  const html = `<div class="big">${live ? `Training ${Math.round((s.progress || 0) * 100)} %` : "Splat fertig"}</div><div class="small">${it}<br>Ziehen: drehen · Rechtsklick ziehen: verschieben · Mausrad: zoomen<br>W A S D und Maus: frei fliegen</div>`;
  if (el.innerHTML !== html) el.innerHTML = html;
}

async function showSplat(p, s, r) {
  const view = $("#view");
  const live = s.status === "running";
  const file = live ? `splat/${s.preview}` : r.file;
  const key = `${p.id}:${file}:${s.finished || ""}`;
  if (!view.querySelector(".canvas-host") || !$("#vt")) {
    view.innerHTML = `<div class="infos"><div class="overlay-info n-liquid panel" id="splat-info"></div><div class="overlay-info n-liquid panel" id="person-card" hidden></div></div>
      <div class="play n-liquid panel" id="play" hidden></div>
      <div class="viewer-tools n-liquid panel" id="vt">
        <button class="n-btn" id="fly"><svg data-icon="play"></svg>Kamerafahrt</button>
        <button class="n-btn" id="free" title="Mit W A S D und der Maus durch den Splat fliegen"><svg data-icon="move"></svg>Fliegen</button>
        <button class="n-btn" id="overview" title="Zurück zur Startansicht"><svg data-icon="refresh"></svg>Startansicht</button>
        <button class="n-btn" id="person" title="Jemanden, der sich bewegt, in den Splat stellen"><svg data-icon="user"></svg>Person</button>
        <label class="nebel" title="Links: Schlieren ausblenden. Mitte: wie trainiert. Rechts: Nebel als Stil."><span>Sauber</span><input type="range" id="nebel" min="0" max="1" step="0.01" aria-label="Sauber bis Nebel"><span>Nebel</span></label>
        <button class="n-btn" id="open-folder" title="Datei zeigen" aria-label="Datei zeigen"><svg data-icon="folder"></svg></button>
      </div>`;
    hydrateIcons(view);
    $("#fly").onclick = () => (st.viewer.flight ? st.viewer.stopFlight() : st.viewer.playFlight());
    $("#free").onclick = () => st.viewer.startFly();
    $("#overview").onclick = () => (st.viewer.person ? st.viewer.fitPerson() : st.viewer.fit());
    $("#person").onclick = () => { st.personOpen = !st.personOpen; personCard(st.p); };
    const fog = $("#nebel");
    fog.value = localStorage.getItem("kugel.nebel") ?? "0.5";
    fog.oninput = () => {
      if (Math.abs(fog.value - 0.5) < 0.04) fog.value = 0.5; // Mitte rastet ein
      localStorage.setItem("kugel.nebel", fog.value);
      st.viewer.setNebel(Number(fog.value));
    };
    viewer().setNebel(Number(fog.value));
    $("#open-folder").onclick = () => api(`/api/ordner/${encodeURIComponent(p.id)}`).catch((e) => toast(e.message));
    const v = viewer();
    v.attach(view);
    v.clear();
    st.splatKey = "";
  }
  splatInfo(s, r);
  personCard(p);
  if (key === st.splatKey) return;
  if (st.loading?.id === p.id && !st.loading.stop.signal.aborted) { st.loading.next = [p, s, r]; return; } // erst den laufenden zeigen
  st.loading?.stop.abort();
  const job = st.loading = { id: p.id, stop: new AbortController(), next: null }, signal = job.stop.signal;
  st.splatKey = key;
  const v = viewer();
  if (st.splatId !== p.id) v.clear(); // andere Aufnahme: altes Bild und alten Blickpunkt nicht stehen lassen
  st.splatId = p.id;
  const m = await meta(p);
  if (signal.aborted) return;
  v.setScene(m);
  const card = document.createElement("div");
  card.className = "busy n-liquid panel";
  card.innerHTML = `<div class="what">${live ? "Neuer Zwischenstand" : "Splat wird geladen"}</div><div class="how">0 MB</div><div class="track"><i></i></div>`;
  if (!v.splat) view.append(card);
  try {
    await v.showSplat(fileUrl(file), (f, got) => {
      $(".how", card).textContent = `${nf.format(Math.round(got / 1e5) / 10)} MB${f ? ` · ${Math.round(f * 100)} %` : ""}`;
      $(".track i", card).style.width = `${f * 100}%`;
    }, { signal });
    st.personKey = "";
    personCard(st.p);
  } catch (e) {
    if (!signal.aborted) {
      toast(`Splat ließ sich nicht laden: ${e.message}`);
      st.splatKey = "";
    }
  } finally {
    card.remove();
    if (st.loading === job) st.loading = null;
  }
  if (job.next && !signal.aborted) showSplat(...job.next);
}

// ---------- Bewegte Person ----------
/** Karte links: erklären, was man filmen muss, Fortschritt, Fehler. Ist die Person da, reicht die Leiste unten. */
function personCard(p) {
  const card = $("#person-card");
  if (!card || !p) return;
  const o = p.person, running = o?.status === "running", done = o?.status === "done" && p.steps.training.status === "done";
  $("#person").hidden = p.steps.training.status !== "done";
  $("#person").classList.toggle("on", !!st.personOpen || running);
  if (done) loadPerson(p); else if (st.viewer?.person || st.personKey) { st.personKey = ""; st.viewer?.setPerson(null); $("#play").hidden = true; }
  const open = running || (p.steps.training.status === "done" && (st.personOpen || ["error", "veraltet"].includes(o?.status)));
  card.hidden = !open;
  if (!open) return;
  const other = (st.z.busy && !running) || p.verzerrt;
  const html = running ? `<div class="big">Person wird eingesetzt</div><div class="small how"></div><div class="track"><i></i></div>
      <div class="row"><button class="n-btn" data-do="stop">Abbrechen</button></div>`
    : `<div class="big">Bewegte Person</div>
      ${o?.status === "error" ? `<div class="small warn">${esc(o.detail)}</div>` : o?.status === "veraltet" ? `<div class="small warn">Der Raum wurde neu berechnet. Sobald der Splat fertig ist, setzt Kugel die Person wieder ein.</div>` : ""}
      ${p.verzerrt ? `<div class="small warn">Dieser Raum ist mit einer älteren Fassung von Kugel berechnet und zu hoch geraten. Klick einmal rechts auf „Weiterbauen“, dann passt die Person hinein.</div>` : ""}
      <div class="small">Stell die Kamera am selben Ort auf ein Stativ und filme bis zu 20 Sekunden, wie sich jemand davor bewegt. Die Füße müssen im Bild sein, und Licht und Möbel bleiben, wie sie waren.</div>
      ${done ? `<div class="small">Drin ist: ${esc(o.video.split(/[\\/]/).pop())} · ${nf.format(o.result.dauer)} s</div>` : ""}
      <div class="row"><button class="n-btn primary" data-do="pick"${other ? " disabled" : ""}>${done ? "Anderes Video" : "Video auswählen"}</button>
        ${st.z.figur_beispiel && /^beispielraum/i.test(p.video.split(/[\\/]/).pop()) && !done ? `<button class="n-btn" data-do="example"${other ? " disabled" : ""}>Beispiel</button>` : ""}
        ${o ? `<button class="n-btn" data-do="remove">Entfernen</button>` : ""}</div>`;
  if (card.dataset.h !== html) {
    card.innerHTML = html;
    card.dataset.h = html;
    const url = `/api/person/${encodeURIComponent(p.id)}`;
    const start = async (body) => { try { const r = await api(url, body); if (!r.abgebrochen) await refresh(); } catch (e) { toast(e.message); } };
    const act = { stop: () => api("/api/abbrechen", {}), pick: () => start({}), example: () => start({ beispiel: true }),
      remove: async () => { try { await api(`/api/person-weg/${encodeURIComponent(p.id)}`, {}); st.personOpen = false; await refresh(); } catch (e) { toast(e.message); } } };
    card.querySelectorAll("[data-do]").forEach((b) => { b.onclick = act[b.dataset.do]; });
  }
  if (running) {
    st.personOpen = false;
    $(".how", card).textContent = `${o.detail || ""}${o.eta != null ? ` · ${rest(o.eta)}` : ""}`;
    $(".track i", card).style.width = `${(o.progress || 0) * 100}%`;
  }
}

async function loadPerson(p) {
  const key = `${p.id}:${p.person.finished}`;
  if (st.personKey === key || !st.viewer?.splat || st.splatId !== p.id) return;
  st.personKey = key;
  try {
    const v = p.person.finished;
    const [data, bytes] = await Promise.all([fetch(fileUrl("person/person.json", v)).then((r) => r.json()),
      fetch(fileUrl("person/person.bin", v)).then((r) => r.arrayBuffer())]);
    if (st.personKey !== key) return; // inzwischen etwas anderes geöffnet
    const person = new Person(data, new Uint8Array(bytes));
    st.viewer.setPerson(person);
    st.viewer.fitPerson();
    playBar(person);
  } catch (e) { toast(`Die Person ließ sich nicht laden: ${e.message}`); }
}

/** Leiste zum Abspielen: Pause, Zeit ziehen, Zeitlupe. */
function playBar(person) {
  const bar = $("#play");
  bar.hidden = false;
  bar.innerHTML = `<button class="n-ico" id="pp" title="Abspielen oder anhalten (Leertaste)" aria-label="Abspielen oder anhalten"></button>
    <input type="range" id="zeit" min="0" max="${person.dauer}" step="0.001" value="0" aria-label="Zeitpunkt">
    <span class="t" id="zeit-t"></span>
    <button class="n-btn" id="tempo" title="Geschwindigkeit wechseln"></button>`;
  const pp = $("#pp"), slider = $("#zeit"), text = $("#zeit-t"), tempo = $("#tempo");
  const names = { 1: "1×", 0.5: "½×", 0.25: "¼×" };
  const draw = () => { pp.innerHTML = icon(person.laeuft ? "pause" : "play"); tempo.textContent = names[person.tempo]; tempo.classList.toggle("on", person.tempo < 1); };
  st.togglePlay = () => { person.laeuft = !person.laeuft; draw(); };
  pp.onclick = st.togglePlay;
  tempo.onclick = () => { person.tempo = { 1: 0.5, 0.5: 0.25, 0.25: 1 }[person.tempo]; draw(); };
  slider.oninput = () => { person.laeuft = false; person.spule(+slider.value); draw(); };
  person.onTime = (t) => {
    if (document.activeElement !== slider || person.laeuft) slider.value = t;
    slider.style.setProperty("--at", `${(t / person.dauer) * 100}%`);
    const s = `${nf.format(Math.floor(t * 10) / 10)} s`;
    if (text.textContent !== s) text.textContent = s;
  };
  draw();
}

function renderEmpty() {
  st.viewer?.detach();
  st.viewKey = "";
  const view = $("#view");
  view.classList.remove("full", "dim");
  view.innerHTML = `<div class="empty"><img src="/web/kugel.svg" width="64" height="64" alt="">
    <h1>Vom Video zum begehbaren Raum</h1>
    <p>Lauf langsam durch einen Raum, mit der 360-Kamera oder dem Handy. Kugel macht daraus einen Gaussian Splat, durch den du dich frei bewegen kannst.</p>
    <div class="row"><button class="n-btn primary" id="add2">Video hinzufügen</button><button class="n-btn" id="capture2">Vom Handy aufnehmen</button></div>
    <ol><li>360-Aufnahme direkt von der Insta360 (.insv), ein Handyvideo oder live vom iPhone</li><li>Qualität wählen</li><li>„Splat bauen“: Bilder, Ansichten, Kamerapositionen, Training</li></ol></div>`;
  $("#add2").onclick = addVideo;
  $("#capture2").onclick = openCapture;
}

// ---------- Aktionen ----------
async function select(id) {
  if (id !== st.id) { st.personOpen = false; st.manual = false; st.viewKey = ""; st.splatKey = ""; }
  st.id = id;
  localStorage.setItem("kugel.id", id || "");
  await refresh();
}
async function addVideo() {
  try {
    const r = await api("/api/hinzufuegen", {});
    if (r.id) await select(r.id);
  } catch (e) { toast(e.message); }
}
async function addExample(art) {
  try { const r = await api("/api/beispiel", { art }); await select(r.id); } catch (e) { toast(e.message); }
}
async function addPath(pfad) {
  try { const r = await api("/api/hinzufuegen", { pfad }); await select(r.id); } catch (e) { toast(e.message); }
}

function openCapture() {
  if (st.capture?.open) return;
  st.viewer?.detach();
  st.viewKey = "";
  for (const id of ["#topbar", "#quality", "#steps"]) $(id).hidden = true;
  document.querySelectorAll(".item.active").forEach((el) => el.classList.remove("active"));
  st.capture = new CaptureView({
    api, toast, icon,
    onDone: async (id) => { toast("Aufnahme gespeichert. Jetzt Qualität wählen und „Splat bauen“."); st.capture = null; await select(id); },
    onClose: () => { st.capture = null; st.viewKey = ""; refresh(); },
  });
  st.capture.show($("#view"), $("#cap-panel"));
}

async function refresh() {
  try {
    st.z = await api("/api/zustand");
  } catch { return; }
  if (st.id && !st.z.projects.some((p) => p.id === st.id)) st.id = null;
  if (!st.id && st.z.projects.length) st.id = st.z.projects[0].id;
  renderList();
  renderInbox();
  renderTools();
  if (st.capture?.open) return;
  const prevId = st.p?.id;
  // kurzer Aussetzer beim Abfragen: alten Stand behalten statt kurz die leere Startseite zu zeigen
  st.p = st.id ? await api(`/api/projekt/${encodeURIComponent(st.id)}`).catch(() => (prevId === st.id ? st.p : null)) : null;
  renderProject();
}

function wire() {
  addEventListener("keydown", (e) => { // Leertaste: Person anhalten, auch im Flug
    if (e.code !== "Space" || e.repeat || !st.viewer?.person || !st.viewer.host.isConnected) return;
    if (e.target.isContentEditable || e.target.matches?.("textarea, select, input:not([type=range])")) return;
    e.preventDefault();
    if (e.target.matches?.("button")) e.target.blur(); // sonst drückt die Leertaste den Knopf gleich mit
    st.togglePlay?.();
  });
  $("#add").onclick = addVideo;
  $("#example").onclick = () => addExample("360");
  $("#example-flat").onclick = () => addExample("flach");
  $("#capture").onclick = openCapture;
  $("#inbox").addEventListener("click", (e) => { const b = e.target.closest(".inbox-item"); if (b) addPath(b.dataset.pfad); });
  $("#list").addEventListener("click", (e) => {
    const b = e.target.closest(".item");
    if (!b) return;
    if (st.capture?.open) { if (st.capture.state?.aktiv) return toast("Erst die Aufnahme beenden."); st.capture.close(); }
    select(b.dataset.id);
  });
  $("#steps").addEventListener("click", (e) => {
    const b = e.target.closest(".step");
    if (!b) return;
    st.step = b.dataset.step;
    st.manual = true;
    renderProject();
  });
  $("#presets").addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-k]");
    if (!b || !st.p) return;
    st.p.preset = b.dataset.k;
    renderQuality(st.p);
    await api(`/api/stufe/${encodeURIComponent(st.id)}`, { stufe: b.dataset.k }).catch(() => {});
  });
  $("#go").onclick = async () => {
    try {
      if (st.z.busy && st.z.current === st.id) { await api("/api/abbrechen", {}); toast("Wird abgebrochen …"); }
      else { st.manual = false; await api(`/api/start/${encodeURIComponent(st.id)}`, { stufe: st.p.preset }); }
      await refresh();
    } catch (e) { toast(e.message); }
  };
  $("#folder").onclick = () => api(`/api/ordner/${encodeURIComponent(st.id)}`).catch((e) => toast(e.message));
  $("#remove").onclick = async () => {
    if (!confirm(`„${st.p?.name}“ entfernen? Der Ordner wandert in aufnahmen\\_papierkorb und lässt sich dort wiederholen.`)) return;
    try { await api(`/api/entfernen/${encodeURIComponent(st.id)}`, {}); st.id = null; await refresh(); } catch (e) { toast(e.message); }
  };
  const t = $("#title");
  t.addEventListener("dblclick", () => { t.contentEditable = "true"; t.focus(); document.getSelection().selectAllChildren(t); });
  const done = async () => {
    if (t.contentEditable !== "true") return;
    t.contentEditable = "false";
    const name = t.textContent.trim();
    if (name && name !== st.p?.name) await api(`/api/umbenennen/${encodeURIComponent(st.id)}`, { name }).catch(() => {});
    refresh();
  };
  t.addEventListener("blur", done);
  t.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); t.blur(); } if (e.key === "Escape") { t.textContent = st.p.name; t.blur(); } });
}

async function init() {
  st.icons = await (await fetch("/web/nojo/nojo-icons.json")).json();
  hydrateIcons();
  wire();
  await refresh();
  window.nojo?.glassLight();
  window.nojo?.liquid();
  setInterval(refresh, 600);
}
init();
