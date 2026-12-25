// Brake Bias Lab page. Every number that decides the verdict comes from the WebAssembly core (pad_wasm.js); this
// file only picks inputs, draws, and explains. State lives in the URL hash, so a setup can be bookmarked.
import { loadPad } from './pad_wasm.js';

const $ = (id) => document.getElementById(id);
const FITMENT_PADS = { 'fitment/ebc-rpx.json': 'ebc/rp-x' };
const MARGIN_MILLI_G = 200;
const KIND_TEXT = {
  1: 'The rear never reaches its limit first anywhere in these ranges.',
  2: 'The front never reaches its limit first anywhere in these ranges; the rear does somewhere in them.',
  3: 'Either axle can reach its limit first, depending on where in these ranges you are.',
};

const state = { data: null, pad: null, receipts: null, wasmSha: null, defaults: null };

// ---------------------------------------------------------------- loading

// Pages lets browsers reuse files for 10 minutes; revalidating keeps receipts.json and the module from one deploy.
async function json(path) {
  const r = await fetch(path, { cache: 'no-cache' });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}

async function load() {
  const index = await json('data/index.json');
  const [pads, cars, fitment, telemetry] = await Promise.all([
    Promise.all(index.pads.filter((p) => !p.endsWith('snapshots.json')).map(async (p) => ({ id: p.replace(/^pads\//, '').replace(/\.json$/, ''), ...(await json(`data/${p}`)) }))),
    Promise.all(index.cars.map((p) => json(`data/${p}`))),
    Promise.all(index.fitment.map(async (p) => ({ file: p, ...(await json(`data/${p}`)) }))),
    Promise.all(index.telemetry.map((p) => json(`data/${p}`))),
  ]);
  state.data = { pads, cars, fitment, telemetry: telemetry[0] };
  const wasm = await fetch('wasm/pad_core.wasm', { cache: 'no-cache' });
  if (!wasm.ok) throw new Error(`wasm/pad_core.wasm: HTTP ${wasm.status}`);
  const bytes = new Uint8Array(await wasm.arrayBuffer());
  state.wasmSha = hex(await crypto.subtle.digest('SHA-256', bytes));
  state.pad = await loadPad(bytes);
  try { state.receipts = await json('receipts.json'); } catch { state.receipts = null; }
}

const hex = (buf) => Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, '0')).join('');

const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
/** Data text for innerHTML. */
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (ch) => ESC[ch]);
/** A link to a data URL; anything but http(s) renders as plain text. */
const link = (url, text) => (/^https?:\/\//i.test(url ?? '') ? `<a href="${esc(url)}">${esc(text)}</a>` : esc(text));

// ---------------------------------------------------------------- car

function carValues(car) {
  const f = Object.fromEntries(Object.entries(car.fields).map(([k, v]) => [k, v.value]));
  const d2 = (ds, caliper) => (caliper === 'opposed' ? ds.slice(0, ds.length / 2) : ds).reduce((s, d) => s + d * d, 0);
  return {
    kf: d2(f.front_piston_diameters, f.front_caliper_type) * f.front_r_eff,
    kr: d2(f.rear_piston_diameters, f.rear_caliper_type) * f.rear_r_eff,
    wf: Math.round(f.front_weight_fraction * 1000),
    l: f.wheelbase,
    cg: [f.cg_height_min, f.cg_height_max],
  };
}

const carLabel = (c) => `${c.make} ${c.model} ${c.years[0]}–${c.years[1]} (${c.market})`;

/** The fitment rule (spec Format): make equal ignoring case, every word of the car's model among the row's model
 * words, and year ranges overlapping. Years are `YYYY-YYYY`, open-ended `YYYY-`, or `YY-YY` read as 19YY. */
function fitsCar(row, car) {
  if (!row.make || row.make.toLowerCase() !== car.make.toLowerCase() || !row.model || !row.years) return false;
  const words = car.model.toLowerCase().split(/\s+/);
  if (!words.every((w) => row.model.toLowerCase().split(/\s+/).includes(w))) return false;
  let y0, y1;
  let m = /^(\d{4})-(\d{4})?$/.exec(row.years);
  if (m) { y0 = Number(m[1]); y1 = m[2] ? Number(m[2]) : Infinity; } else {
    m = /^(\d{2})-(\d{2})$/.exec(row.years);
    if (!m) return false;
    y0 = 1900 + Number(m[1]); y1 = 1900 + Number(m[2]);
  }
  return y0 <= car.years[1] && car.years[0] <= y1;
}

function fitmentFor(car) {
  const out = {};
  for (const f of state.data.fitment) {
    const pad = FITMENT_PADS[f.file];
    const rows = f.rows.filter((r) => fitsCar(r, car));
    if (pad && rows.length) out[pad] = { rows, url: f.source_url };
  }
  return out;
}

// ---------------------------------------------------------------- pads

const padById = (id) => state.data.pads.find((p) => p.id === id);
const padName = (p) => esc(`${p.brand} ${p.compound}`);

const unpublishedText = (p) => `${esc(p.brand)} publishes no friction-vs-temperature figure`;
const quoteList = (p) => (p.claims || []).map((c) => `“${esc(c.quote)}” ${link(c.url, 'source')}`).join('; ');

function fillPads(select, selected, onlyFit) {
  select.innerHTML = '';
  const brands = [...new Set(state.data.pads.map((p) => p.brand))].sort();
  for (const brand of brands) {
    const group = document.createElement('optgroup');
    group.label = brand;
    for (const p of state.data.pads.filter((q) => q.brand === brand).sort((a, b) => a.compound.localeCompare(b.compound))) {
      const fit = state.fit[p.id];
      if (onlyFit && !fit) continue;
      const o = document.createElement('option');
      o.value = p.id;
      let label = p.compound;
      if (p.kind === 'range_only') label += ' (range only)';
      if (p.kind === 'unpublished') { label += ` (${unpublishedText(p)})`; o.disabled = true; }
      if (fit) label += ` · fits: ${fit.rows.map((r) => r.part_number).join(', ')}`;
      o.textContent = label;
      group.appendChild(o);
    }
    if (group.children.length) select.appendChild(group);
  }
  const usable = [...select.options].filter((o) => !o.disabled);
  select.value = usable.some((o) => o.value === selected) ? selected : (usable[0]?.value ?? '');
}

/** A pad's span in °C: its own for °C curves, narrowed inward by the core for °F curves. */
function spanC(p) {
  if (p.temp_unit === 'F') { const s = state.pad.fSpanToCInward(p.span[0], p.span[1]); return [s.lo, s.hi]; }
  return [p.span[0], p.span[1]];
}

/** A °C range in the curve's own unit: widened outward to whole °F by the core for °F curves. */
function query(p, c0, c1) {
  if (p.temp_unit === 'F') { const s = state.pad.cToFOutward(c0, c1); return [s.lo, s.hi]; }
  return [c0, c1];
}

function padNote(p) {
  const bits = [];
  const src = p.source?.url ? link(p.source.url, 'source') : '';
  if (p.kind === 'curve') bits.push(`curve ${p.span[0]}–${p.span[1]} °${p.temp_unit}, ±${(p.uncertainty_milli / 1000).toFixed(3)} μ (${esc(p.source.method)})`);
  if (p.kind === 'range_only') bits.push(`<span class="flag range-only">range only</span> μ ${(p.points[0][1] / 1000).toFixed(2)} ± ${(p.uncertainty_milli / 1000).toFixed(2)} (estimate band), ${p.span[0]}–${p.span[1]} °${p.temp_unit}`);
  if (p.third_party) bits.push('<span class="flag third-party">third-party figure</span>');
  if (p.span_estimate) bits.push(`<span class="flag estimate">estimated temperature limit</span> ${p.span_estimate.end === 'min' ? 'lower' : 'upper'} end ${p.span_estimate.value} °${p.temp_unit} for "${esc(p.span_estimate.quote)}"`);
  if (p.temp_unit === 'F') bits.push('stored in °F as published');
  if (src) bits.push(src);
  return bits.join(' · ');
}

// ---------------------------------------------------------------- inputs and URL state

const FIELDS = ['tf0', 'tf1', 'tr0', 'tr1', 'a0', 'a1', 'h0', 'h1'];

function defaultsFor(car, front, rear) {
  const cv = carValues(car);
  const sf = spanC(front), sr = spanC(rear);
  const lo = Math.max(sf[0], sr[0]), hi = Math.min(sf[1], sr[1]);
  const aTop = state.data.telemetry.measured_max_milli_g + MARGIN_MILLI_G;
  return { overlap: lo <= hi, tf0: lo, tf1: hi, tr0: lo, tr1: hi, a0: 0, a1: aTop, h0: cv.cg[0], h1: cv.cg[1] };
}

function readInputs() {
  const v = {};
  for (const k of FIELDS) {
    const raw = Number($(k).value);
    v[k] = k.startsWith('a') ? Math.round(raw * 1000) : Math.round(raw);
  }
  return v;
}

function writeInputs(v) {
  for (const k of FIELDS) $(k).value = k.startsWith('a') ? (v[k] / 1000).toFixed(2) : v[k];
}

function saveHash() {
  const v = readInputs();
  const p = new URLSearchParams({ car: state.car.id, front: $('front-pad').value, rear: $('rear-pad').value,
    fit: $('fitment').checked ? '1' : '0', ...Object.fromEntries(FIELDS.map((k) => [k, v[k]])) });
  history.replaceState(null, '', `#${p}`);
}

function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  return Object.fromEntries(p.entries());
}

// ---------------------------------------------------------------- compute

function curveArgs(p) {
  return { ts: p.points.map((x) => x[0]), ms: p.points.map((x) => x[1]), u: p.uncertainty_milli };
}

function computeVerdict(cv, front, rear, v) {
  const f = curveArgs(front), r = curveArgs(rear);
  const nf = state.pad.setCurve('front', f.ts, f.ms);
  const nr = state.pad.setCurve('rear', r.ts, r.ms);
  const [tf0, tf1] = query(front, v.tf0, v.tf1);
  const [tr0, tr1] = query(rear, v.tr0, v.tr1);
  return state.pad.verdict({ kf: cv.kf, kr: cv.kr, nf, uf: f.u, nr, ur: r.u, wf: cv.wf, l: cv.l,
    a0: v.a0, a1: v.a1, h0: v.h0, h1: v.h1, tf0, tf1, tr0, tr1 });
}

/** Nominal mu (rounded down to thousandths by the core) of a pad at a whole °C, or null outside its span.
 * `pad_interp` reads only the front curve slots, so every pad is loaded there; `computeVerdict` reloads both slots. */
function muAt(p, c) {
  const { ts, ms } = curveArgs(p);
  const n = state.pad.setCurve('front', ts, ms);
  const t = p.temp_unit === 'F' ? state.pad.cToFOutward(c, c).lo : c;
  const r = state.pad.interp(n, t);
  return r ? r.value : null;
}

// ---------------------------------------------------------------- rendering

function fmtTemp(p, t, c0, c1) {
  if (p.temp_unit !== 'F') return `${t} °C`;
  const c = state.pad.fToCDisplay(t);
  const exact = (t - 32) * 5 / 9;
  const outside = exact < c0 || exact > c1;
  return `${t} °F (about ${c} °C)${outside ? ' <span class="flag estimate">just outside your °C range: the range was widened to whole °F</span>' : ''}`;
}

function witnessHtml(w, cls, title, cv, front, rear, v) {
  const muF = w.x / w.y / 1000, muR = w.v / w.w / 1000;
  const phi = (cv.kf * muF) / (cv.kf * muF + cv.kr * muR);
  const psi = (cv.wf * cv.l + w.h * w.a) / (1000 * cv.l);
  return `<div class="witness ${cls}"><strong>${title}</strong><br>
    Front pad ${fmtTemp(front, w.tf, v.tf0, v.tf1)}, μ ${muF.toFixed(3)} · rear pad ${fmtTemp(rear, w.tr, v.tr0, v.tr1)}, μ ${muR.toFixed(3)}<br>
    Deceleration ${(w.a / 1000).toFixed(2)} g, CG height ${w.h} mm: front bias ${(phi * 100).toFixed(1)}% against an ideal
    ${(psi * 100).toFixed(1)}%.</div>`;
}

function renderVerdict(cv, front, rear, v, defaults) {
  const el = $('verdict');
  if (state.noOverlap) {
    el.innerHTML = `<p class="message">These pads' published temperature ranges don't overlap (front ${spanC(front).join('–')} °C,
      rear ${spanC(rear).join('–')} °C). Set the front and rear ranges yourself to compare them.</p>`;
    return null;
  }
  let result;
  try { result = computeVerdict(cv, front, rear, v); } catch (err) {
    el.innerHTML = `<p class="message error">${esc(err.message)}. Check that each range runs from low to high, deceleration is at
      most 10 g and CG height at most 5000 mm.</p>`;
    return null;
  }
  const flags = [];
  for (const p of [front, rear]) {
    if (p.kind === 'range_only') flags.push(`<span class="flag range-only">range only: ${padName(p)}</span>`);
    if (p.third_party) flags.push(`<span class="flag third-party">third-party figure: ${padName(p)}</span>`);
    if (p.span_estimate) flags.push(`<span class="flag estimate">estimated temperature limit: ${padName(p)}</span>`);
  }
  flags.push('<span class="flag estimate">CG height estimated</span>');
  if (result.kind === 0) {
    el.innerHTML = `<p class="message">No data: a temperature range goes outside a pad's published span (front
      ${spanC(front).join('–')} °C, rear ${spanC(rear).join('–')} °C). Curves are never extrapolated.</p>`;
    return result;
  }
  let html = `<p class="verdict-text">${KIND_TEXT[result.kind]}</p>
    <p class="verdict-sub">Mechanical bias, without EBD intervention, over every temperature, deceleration, CG height and
    friction value within each pad's band in your ranges. ${flags.join(' ')}</p>`;
  if (result.kind === 3) html += witnessHtml(result.front, 'front', 'The front can go first, for example here:', cv, front, rear, v);
  if (result.kind >= 2) html += witnessHtml(result.rear, 'rear', 'The rear can go first, for example here:', cv, front, rear, v);
  if (result.kind === 3) html += '<p class="hint">The rear going first is the unstable case: at those points a lockup or ABS intervention starts at the rear.</p>';
  el.innerHTML = html;
  return result;
}

const svgNS = 'http://www.w3.org/2000/svg';
function svgEl(tag, attrs, text) {
  const e = document.createElementNS(svgNS, tag);
  for (const [k, val] of Object.entries(attrs)) e.setAttribute(k, val);
  if (text !== undefined) e.textContent = text;
  return e;
}

function axes(svg, x0, x1, y0, y1, xLabel, yLabel, xTicks, yTicks, xFmt, yFmt) {
  const W = 640, H = 300, L = 52, R = 14, T = 14, B = 40;
  const sx = (x) => L + ((x - x0) / (x1 - x0 || 1)) * (W - L - R);
  const sy = (y) => H - B - ((y - y0) / (y1 - y0 || 1)) * (H - T - B);
  svg.innerHTML = '';
  for (const t of yTicks) {
    svg.appendChild(svgEl('line', { x1: L, x2: W - R, y1: sy(t), y2: sy(t), stroke: '#e3e7ea' }));
    svg.appendChild(svgEl('text', { x: L - 6, y: sy(t) + 4, 'text-anchor': 'end' }, yFmt(t)));
  }
  for (const t of xTicks) svg.appendChild(svgEl('text', { x: sx(t), y: H - B + 16, 'text-anchor': 'middle' }, xFmt(t)));
  svg.appendChild(svgEl('text', { x: (L + W - R) / 2, y: H - 6, 'text-anchor': 'middle' }, xLabel));
  svg.appendChild(svgEl('text', { x: 12, y: (T + H - B) / 2, transform: `rotate(-90 12 ${(T + H - B) / 2})`, 'text-anchor': 'middle' }, yLabel));
  return { sx, sy, L, R, T, B, W, H };
}

const ticks = (a, b, n) => { const step = (b - a) / n; return Array.from({ length: n + 1 }, (_, i) => a + i * step); };
const path = (pts) => pts.map(([x, y], i) => `${i ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`).join('');

function renderCharts(cv, front, rear, v) {
  const lo = Math.max(Math.min(v.tf0, v.tr0), 0), hi = Math.max(v.tf1, v.tr1);
  const psiLo = state.pad.ideal(cv.wf, v.h0, v.a0, cv.l) / 1000;
  const psiHi = state.pad.ideal(cv.wf, v.h1, v.a1, cv.l) / 1000;
  const nominal = [], low = [], high = [];
  const step = Math.max(1, Math.round((hi - lo) / 160));
  for (let c = lo; c <= hi; c += step) {
    const mf = muAt(front, c), mr = muAt(rear, c);
    if (mf === null || mr === null) continue;
    const uf = front.uncertainty_milli, ur = rear.uncertainty_milli;
    nominal.push([c, state.pad.bias(cv.kf, cv.kr, mf, mr) / 1000]);
    low.push([c, state.pad.bias(cv.kf, cv.kr, Math.max(0, mf - uf), mr + ur) / 1000]);
    high.push([c, state.pad.bias(cv.kf, cv.kr, mf + uf, Math.max(0, mr - ur)) / 1000]);
  }
  const ys = [...low, ...high].map((p) => p[1]).concat([psiLo, psiHi]);
  const y0 = Math.floor((Math.min(...ys) - 0.02) * 20) / 20, y1 = Math.ceil((Math.max(...ys) + 0.02) * 20) / 20;
  const pct = (y) => `${Math.round(y * 100)}%`;
  const svg = $('chart-temp');
  const ax = axes(svg, lo, hi || lo + 1, y0, y1, 'Pad temperature (°C), front and rear equal', 'Front bias', ticks(lo, hi, 8).map(Math.round), ticks(y0, y1, 5), (t) => t, pct);
  svg.appendChild(svgEl('rect', { x: ax.L, width: ax.W - ax.L - ax.R, y: ax.sy(Math.min(psiHi, y1)), height: Math.max(0, ax.sy(Math.max(psiLo, y0)) - ax.sy(Math.min(psiHi, y1))), fill: 'var(--ideal)', opacity: 0.25 }));
  svg.appendChild(svgEl('text', { x: ax.W - ax.R - 4, y: ax.sy(Math.min(psiHi, y1)) + 12, 'text-anchor': 'end' }, `ideal ${pct(psiLo)}–${pct(psiHi)}`));
  if (nominal.length) {
    const band = [...low.map(([x, y]) => [ax.sx(x), ax.sy(y)]), ...high.reverse().map(([x, y]) => [ax.sx(x), ax.sy(y)])];
    svg.appendChild(svgEl('path', { d: path(band) + 'Z', fill: 'var(--front)', opacity: 0.18 }));
    svg.appendChild(svgEl('path', { d: path(nominal.map(([x, y]) => [ax.sx(x), ax.sy(y)])), fill: 'none', stroke: 'var(--front)', 'stroke-width': 2 }));
  } else {
    svg.appendChild(svgEl('text', { x: 320, y: 150, 'text-anchor': 'middle' }, 'No temperature where both pads have data'));
  }

  // Ideal share against deceleration, with the bias band and the measured zones
  const aMax = Math.max(v.a1, 100);
  const svg2 = $('chart-decel');
  const biasLo = Math.min(...low.map((p) => p[1]), Infinity), biasHi = Math.max(...high.map((p) => p[1]), -Infinity);
  const psiAt = (h, a) => (cv.wf * cv.l + h * a) / (1000 * cv.l);
  const ys2 = [psiAt(v.h0, 0), psiAt(v.h1, aMax)].concat(Number.isFinite(biasLo) ? [biasLo, biasHi] : []);
  const z0 = Math.floor((Math.min(...ys2) - 0.02) * 20) / 20, z1 = Math.ceil((Math.max(...ys2) + 0.02) * 20) / 20;
  const ax2 = axes(svg2, 0, aMax, z0, z1, 'Deceleration (g)', 'Front share', ticks(0, aMax, 6), ticks(z0, z1, 5), (t) => (t / 1000).toFixed(2), pct);
  if (Number.isFinite(biasLo)) {
    svg2.appendChild(svgEl('rect', { x: ax2.L, width: ax2.W - ax2.L - ax2.R, y: ax2.sy(biasHi), height: Math.max(1, ax2.sy(biasLo) - ax2.sy(biasHi)), fill: 'var(--front)', opacity: 0.2 }));
    svg2.appendChild(svgEl('text', { x: ax2.L + 6, y: ax2.sy(biasHi) - 4 }, `actual bias ${pct(biasLo)}–${pct(biasHi)}`));
  }
  for (const [h, dash] of [[v.h0, ''], [v.h1, '5 4']]) {
    svg2.appendChild(svgEl('path', { d: path([[ax2.sx(0), ax2.sy(psiAt(h, 0))], [ax2.sx(aMax), ax2.sy(psiAt(h, aMax))]]), stroke: '#b7791f', 'stroke-width': 2, fill: 'none', 'stroke-dasharray': dash }));
  }
  svg2.appendChild(svgEl('text', { x: ax2.W - ax2.R - 4, y: ax2.sy(psiAt(v.h1, aMax)) - 6, 'text-anchor': 'end' }, `ideal, CG ${v.h0}–${v.h1} mm`));
  for (const z of state.data.telemetry.zones) {
    if (z.peak_decel_milli_g > aMax) continue;
    const x = ax2.sx(z.peak_decel_milli_g);
    svg2.appendChild(svgEl('line', { x1: x, x2: x, y1: ax2.H - ax2.B, y2: ax2.H - ax2.B - 10, stroke: 'var(--rear)', 'stroke-width': 2 }));
  }
  svg2.appendChild(svgEl('text', { x: ax2.L + 6, y: ax2.H - ax2.B - 14 }, 'measured braking zones (peak)'));
}

function renderZones() {
  const t = state.data.telemetry;
  const rows = t.zones.map((z) => `<tr><td class="num">${z.n}</td><td class="num">${z.entry_kph}</td><td class="num">${z.exit_kph}</td>
    <td class="num">${(z.peak_decel_milli_g / 1000).toFixed(2)}</td><td class="num">${(z.sustained_decel_milli_g / 1000).toFixed(2)}</td><td class="num">${z.duration_s}</td></tr>`).join('');
  $('zones').innerHTML = `<p class="hint">${t.zones.length} braking zones from Liam's Focus RS lapping Mission Raceway, measured maximum
    ${(t.measured_max_milli_g / 1000).toFixed(2)} g. The default deceleration range is that maximum plus
    ${(MARGIN_MILLI_G / 1000).toFixed(1)} g <span class="flag estimate">estimate</span>, because 1 Hz data understates short peaks.</p>
    <p class="hint">${esc(t.note)}</p>
    <details><summary>All zones</summary><table><thead><tr><th class="num">#</th><th class="num">Entry km/h</th><th class="num">Exit km/h</th>
    <th class="num">Peak g</th><th class="num">Sustained g</th><th class="num">Seconds</th></tr></thead><tbody>${rows}</tbody></table></details>`;
}

function radarTable(scored) {
  const axes = [['cold_bite', 'Cold bite'], ['average_mu', 'Average mu'], ['fade', 'Fade resistance (once bedded)'],
    ['wear_life', 'Wear life'], ['bed_in', 'Bed-in speed'], ['noise', 'Low noise'], ['dust', 'Low dust']];
  return `<table><thead><tr><th>Manufacturer opinion: ${esc(scored[0].brand)}'s 1–10 scores, higher is better</th>${scored.map((p) => `<th class="num">${padName(p)}</th>`).join('')}</tr></thead><tbody>
    ${axes.map(([k, label]) => `<tr><td>${label}</td>${scored.map((p) => `<td class="num">${esc(p.radar[k] ?? '–')}</td>`).join('')}</tr>`).join('')}</tbody></table>
    <p class="hint">Read off ${scored.map((p) => link(p.radar.url, `${p.brand} ${p.compound}'s chart`)).join(', ')}. Never used in the bias maths.</p>`;
}

function renderCompare(front, rear) {
  const pads = front === rear ? [front] : [front, rear];
  const scored = pads.filter((p) => p.radar);
  const unscored = pads.filter((p) => !p.radar);
  const claims = (p) => (p.claims || []).map((c) => `<li>“${esc(c.quote)}” ${link(c.url, 'source')}</li>`).join('') || '<li>No published claims recorded.</li>';
  let radar = '<p class="hint">Manufacturer opinion: no 1–10 scores (cold bite, average grip, fade, wear life, bed-in, noise, dust) are recorded for these pads in this snapshot. Scores, when present, are never used in the bias maths. EBC\'s scores for compounds without a friction curve are under the pad pickers.</p>';
  if (scored.length) {
    radar = `${radarTable(scored)}${unscored.map((p) => `<p class="hint">No 1–10 scores recorded for ${padName(p)}.</p>`).join('')}`;
  }
  $('compare').innerHTML = `${radar}<div class="grid"><div><h3>${padName(front)} (front)</h3><ul>${claims(front)}</ul></div>
    <div><h3>${padName(rear)} (rear)</h3><ul>${claims(rear)}</ul></div></div>`;
}

function renderCarFields(car) {
  const label = { verified: 'Verified', derived: 'Derived', estimate: 'Estimate' };
  const rows = Object.entries(car.fields).map(([k, f]) => {
    const val = Array.isArray(f.value) ? f.value.join(', ') : f.value;
    const how = f.source_url ? `${link(f.source_url, 'source')}${f.quote ? `: “${esc(f.quote)}”` : ''}` : esc(f.derivation || '');
    return `<tr><td>${esc(k.replace(/_/g, ' '))}</td><td class="num">${esc(val)} ${esc(f.unit || '')}</td><td><span class="flag ${f.status === 'estimate' ? 'estimate' : ''}">${esc(label[f.status])}</span></td><td>${how}</td></tr>`;
  }).join('');
  $('car-fields').innerHTML = `<h3>${esc(carLabel(car))}: stock brakes</h3><table><thead><tr><th>Field</th><th class="num">Value</th><th>Status</th><th>Source or derivation</th></tr></thead><tbody>${rows}</tbody></table>`;
}

function renderReceipts() {
  const r = state.receipts;
  if (!r) {
    $('receipts').innerHTML = '<p class="message error">No receipts.json: unverified build.</p>';
    return;
  }
  const match = state.wasmSha === r.wasm_sha256 && r.wasm_commit === r.commit && r.wasm_compiler_sha256 === r.compiler_sha256;
  const status = r.proved === true && match
    ? '<span class="flag proved">proved</span>'
    : `<span class="flag unverified">unverified build</span>${!match ? ' The loaded WebAssembly module does not match these receipts.' : ''}${!r.proved ? ' This build was not proved.' : ''}`;
  const statusClass = (s) => (s === 'proved' || s === 'tested' ? s : 'unverified');
  const rows = r.contracts.map((c) => `<tr><td><code>${esc(c.name)}</code></td><td><span class="flag ${statusClass(c.status)}">${esc(c.status)}</span></td></tr>`).join('');
  $('receipts').innerHTML = `<p>Status: ${status}</p>
    <table><tbody>
      <tr><th>Compiler SHA-256</th><td><code>${esc(r.compiler_sha256)}</code></td></tr>
      <tr><th>Compiler image digest</th><td><code>ghcr.io/nwnuyhs/rattle:full@${esc(r.compiler_image_digest)}</code></td></tr>
      <tr><th>Commit</th><td>${/^[0-9a-f]{40}$/.test(r.commit) ? `<a href="https://github.com/lstod/pad-data/commit/${r.commit}"><code>${r.commit}</code></a>` : `<code>${esc(r.commit)}</code>`}</td></tr>
      <tr><th>CI run</th><td>${link(r.run_url, r.run_url)}</td></tr>
      <tr><th>Proved</th><td>${r.proved === true ? 'true' : 'false'}</td></tr>
      <tr><th>WebAssembly module SHA-256</th><td><code>${state.wasmSha}</code> ${state.wasmSha === r.wasm_sha256 ? '(matches receipts)' : `<span class="flag unverified">receipts say ${esc(r.wasm_sha256)}</span>`}</td></tr>
      <tr><th>WebAssembly commit, compiler</th><td><code>${esc(r.wasm_commit)}</code>, <code>${esc(r.wasm_compiler_sha256)}</code></td></tr>
      <tr><th>WebAssembly backend</th><td>WebAssembly backend: unverified (<code>${esc(r.wasm_backend)}</code>). The proofs cover the program down to MIR; the module's machine code is tested by the golden cases, not proved.</td></tr>
      <tr><th>Built</th><td>${esc(r.built_at)}</td></tr>
    </tbody></table>
    <h3>Contracts</h3><table><tbody>${rows}</tbody></table>`;
}

// ---------------------------------------------------------------- wiring

function update({ resetRanges = false } = {}) {
  const car = state.car;
  const front = padById($('front-pad').value), rear = padById($('rear-pad').value);
  if (!front || !rear) return;
  $('front-note').innerHTML = padNote(front);
  $('rear-note').innerHTML = padNote(rear);
  const defaults = defaultsFor(car, front, rear);
  state.defaults = defaults;
  if (resetRanges) {
    state.noOverlap = !defaults.overlap;
    writeInputs(defaults.overlap ? defaults : { ...defaults, tf0: spanC(front)[0], tf1: spanC(front)[1], tr0: spanC(rear)[0], tr1: spanC(rear)[1] });
  }
  $('decel-note').textContent = `Default: 0 to the measured ${(state.data.telemetry.measured_max_milli_g / 1000).toFixed(2)} g plus ${(MARGIN_MILLI_G / 1000).toFixed(1)} g.`;
  const cv = carValues(car);
  const v = readInputs();
  renderVerdict(cv, front, rear, v, defaults);
  renderCharts(cv, front, rear, v);
  renderCompare(front, rear);
  saveHash();
}

function refillPads() {
  const onlyFit = $('fitment').checked;
  fillPads($('front-pad'), $('front-pad').value || 'ebc/rp-x', onlyFit);
  fillPads($('rear-pad'), $('rear-pad').value || 'ebc/rp-x', onlyFit);
  const unpublished = state.data.pads.filter((p) => p.kind === 'unpublished');
  $('unpublished').innerHTML = `<summary>${unpublished.length} compounds are listed but can't be selected</summary><ul>${unpublished
    .map((p) => `<li><strong>${padName(p)}</strong>: ${unpublishedText(p)}.${p.claims?.length ? ` ${quoteList(p)}` : ` ${link(p.source?.url, 'source')}`}</li>`).join('')}</ul>${
    unpublished.some((p) => p.radar) ? radarTable(unpublished.filter((p) => p.radar)) : ''}`;
  const fits = Object.entries(state.fit);
  $('fitment-note').hidden = !onlyFit;
  $('fitment-note').innerHTML = onlyFit
    ? `Published fitment for this car: ${fits.map(([id, f]) => `${padName(padById(id))} ${esc(f.rows.map((r) => `${r.part_number} (${r.model} ${r.years})`).join(', '))} ${link(f.url, 'source')}`).join('; ') || 'none'}. Only EBC RP-X publishes a fitment table in this release.`
    : '';
}

async function main() {
  try { await load(); } catch (err) {
    $('verdict').innerHTML = `<p class="message error">The page could not load its data or WebAssembly module: ${esc(err.message)}</p>`;
    return;
  }
  const h = readHash();
  const cars = state.data.cars;
  $('car-list').replaceChildren(...cars.map((c) => Object.assign(document.createElement('option'), { value: carLabel(c) })));
  state.car = cars.find((c) => c.id === h.car) || cars.find((c) => c.id === 'ford-focus-rs-2016') || cars[0];
  $('car-search').value = carLabel(state.car);
  $('car-note').textContent = 'Stock brakes. One car in this release.';
  state.fit = fitmentFor(state.car);
  $('fitment').checked = h.fit === '1';
  fillPads($('front-pad'), h.front || 'ebc/rp-x', $('fitment').checked);
  fillPads($('rear-pad'), h.rear || 'ebc/rp-x', $('fitment').checked);
  refillPads();
  renderZones();
  renderCarFields(state.car);
  renderReceipts();
  const fromHash = FIELDS.every((k) => h[k] !== undefined && h[k] !== '');
  if (fromHash) {
    update({ resetRanges: true });
    const saved = Object.fromEntries(FIELDS.map((k) => [k, Number(h[k])]));
    const auto = readInputs();
    if (FIELDS.some((k) => saved[k] !== auto[k])) state.noOverlap = false;
    writeInputs(saved);
    update();
  } else {
    update({ resetRanges: true });
  }

  $('car-search').addEventListener('change', () => {
    const c = cars.find((x) => carLabel(x) === $('car-search').value);
    if (!c) { $('car-search').value = carLabel(state.car); return; }
    state.car = c;
    state.fit = fitmentFor(c);
    refillPads();
    renderCarFields(c);
    update({ resetRanges: true });
  });
  $('fitment').addEventListener('change', () => { refillPads(); update({ resetRanges: true }); });
  $('front-pad').addEventListener('change', () => update({ resetRanges: true }));
  $('rear-pad').addEventListener('change', () => update({ resetRanges: true }));
  for (const k of FIELDS) $(k).addEventListener('change', () => { state.noOverlap = false; update(); });
  $('reset').addEventListener('click', () => update({ resetRanges: true }));
}

main();
