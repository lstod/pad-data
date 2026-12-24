// node scripts/wasm_check.mjs web/wasm/pad_core.wasm [--cases build/golden/cases.json] [--exports web/exports.json]
//
// Checks the WebAssembly module against the golden cases (spec AC-8), checks the temperature conversions for every
// integer °C and °F in each °F curve's span (AC-15), checks that every export is on the allowed list with its arity
// and none takes a radar field (AC-14), and writes the export list to web/exports.json. Prints "wasm_check ok".
import { readFile, readdir, writeFile, mkdir } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadPad } from '../web/pad_wasm.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
const opt = (name, fallback) => { const i = args.indexOf(name); return i >= 0 ? args[i + 1] : fallback; };
const wasmPath = args.find((a, i) => !a.startsWith('--') && !args[i - 1]?.startsWith('--'));
if (!wasmPath) { console.error('usage: wasm_check.mjs MODULE.wasm [--cases FILE] [--exports FILE]'); process.exit(2); }
const casesPath = opt('--cases', join(root, 'build/golden/cases.json'));
const exportsPath = opt('--exports', join(root, 'web/exports.json'));

const ALLOWED = {
  pad_new: 0, pad_free: 1, pad_points: 2, pad_out: 1, pad_interp: 3, pad_curve_extreme: 6,
  pad_bias_milli: 4, pad_ideal_milli: 4, pad_c_to_f_outward: 3, pad_f_to_c_display: 1, pad_f_span_to_c_inward: 3,
  pad_verdict: 17,
};
const RADAR = ['radar', 'cold_bite', 'average_mu', 'fade', 'wear_life', 'bed_in', 'noise', 'dust'];

const problems = [];
const fail = (msg) => { problems.push(msg); if (problems.length <= 30) console.error(`  ${msg}`); };

const pad = await loadPad(await readFile(wasmPath));

// Exports: names and arities from the built module
const list = [];
for (const e of WebAssembly.Module.exports(pad.module)) {
  if (e.kind !== 'function') { list.push({ name: e.name, kind: e.kind }); continue; }
  const arity = pad.exports[e.name].length;
  list.push({ name: e.name, kind: 'function', arity });
  if (RADAR.some((r) => e.name.toLowerCase().includes(r))) fail(`export ${e.name} names a radar field`);
  if (!(e.name in ALLOWED)) fail(`unexpected export ${e.name}/${arity}`);
  else if (ALLOWED[e.name] !== arity) fail(`export ${e.name} takes ${arity} arguments, expected ${ALLOWED[e.name]}`);
}
for (const name of Object.keys(ALLOWED)) if (!list.some((e) => e.name === name)) fail(`missing export ${name}`);
await mkdir(dirname(exportsPath), { recursive: true });
await writeFile(exportsPath, JSON.stringify({ module: wasmPath.split('/').pop(), exports: list }, null, 1) + '\n');

// Golden cases
const { cases } = JSON.parse(await readFile(casesPath, 'utf8'));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
let passed = 0;
for (const c of cases) {
  const a = c.args, e = c.expect;
  let got, want;
  try {
    switch (c.fn) {
      case 'interp': {
        const n = pad.setCurve('front', a.ts, a.ms);
        const r = pad.interp(n, a.t);
        got = r ? { no_data: false, value: r.value, segment: r.segment } : { no_data: true, value: 0, segment: 0 };
        want = e;
        break;
      }
      case 'curve_min': case 'curve_max': {
        const n = pad.setCurve('rear', a.ts, a.ms);
        const r = pad.extreme('rear', c.fn === 'curve_min', n, a.t0, a.t1);
        got = r ? { no_data: false, ...r } : { no_data: true, num: 0, den: 0, t: 0, segment: 0 };
        want = { no_data: e.no_data, num: e.num, den: e.den, t: e.t, segment: e.segment };
        break;
      }
      case 'bias_milli': got = pad.bias(a.kf, a.kr, a.mu_f, a.mu_r); want = e.result; break;
      case 'ideal_milli': got = pad.ideal(a.wf_milli, a.h_mm, a.a_milli, a.l_mm); want = e.result; break;
      case 'c_to_f_outward': got = pad.cToFOutward(a.c0, a.c1); want = e; break;
      case 'f_to_c_display': got = pad.fToCDisplay(a.f); want = e.result; break;
      case 'f_span_to_c_inward': got = pad.fSpanToCInward(a.f0, a.f1); want = e; break;
      case 'verdict': {
        const nf = pad.setCurve('front', a.tsf, a.msf);
        const nr = pad.setCurve('rear', a.tsr, a.msr);
        got = pad.verdict({ ...a, nf, nr });
        want = e;
        break;
      }
      default: throw new Error(`unknown function ${c.fn}`);
    }
  } catch (err) {
    fail(`case ${c.id} (${c.fn}, ${c.note}): ${err.message}`);
    continue;
  }
  if (same(got, want)) passed += 1;
  else fail(`case ${c.id} (${c.fn}, ${c.note}): got ${JSON.stringify(got)}, expected ${JSON.stringify(want)}`);
}

// Conversions over every °F curve's span, against integer reference formulas
let conversions = 0;
const floorDiv = (a, b) => Math.floor(a / b);
for (const brand of await readdir(join(root, 'data/pads'), { withFileTypes: true })) {
  if (!brand.isDirectory()) continue;
  for (const file of await readdir(join(root, 'data/pads', brand.name))) {
    const d = JSON.parse(await readFile(join(root, 'data/pads', brand.name, file), 'utf8'));
    if (d.temp_unit !== 'F' || d.kind === 'unpublished') continue;
    const [f0, f1] = d.span;
    for (let f = f0; f <= f1; f++) {
      const want = floorDiv((f - 32) * 10 + 9, 18);
      const got = pad.fToCDisplay(f);
      if (got !== want || Math.abs(5 * (f - 32) - 9 * got) * 2 > 9) fail(`f_to_c_display(${f}) = ${got}, expected ${want}`);
      conversions += 1;
    }
    const span = pad.fSpanToCInward(f0, f1);
    const wantSpan = { lo: floorDiv((f0 - 32) * 5 + 8, 9), hi: floorDiv((f1 - 32) * 5, 9) };
    if (!same(span, wantSpan)) fail(`f_span_to_c_inward(${f0}, ${f1}) = ${JSON.stringify(span)}`);
    for (let c = span.lo; c <= span.hi; c++) {
      const r = pad.cToFOutward(c, c);
      const want = { lo: floorDiv(c * 9, 5) + 32, hi: floorDiv(c * 9 + 4, 5) + 32 };
      if (!same(r, want) || r.lo < f0 || r.hi > f1) fail(`c_to_f_outward(${c}, ${c}) = ${JSON.stringify(r)} in ${file}`);
      conversions += 1;
    }
  }
}

// The wrappers refuse arguments outside the core's requires
const refused = [
  () => pad.bias(0, 1, 500, 500),
  () => pad.bias(1, 1, 0, 0),
  () => pad.ideal(600, 500, 0, 0),
  () => pad.fToCDisplay(31),
  () => { const n = pad.setCurve('front', [0, 100], [500, 400]); return pad.interp(n - 1, 50); },
  () => { const n = pad.setCurve('front', [100, 100], [500, 400]); return pad.interp(n, 100); },
  () => {
    const nf = pad.setCurve('front', [0, 100], [40, 50]);
    const nr = pad.setCurve('rear', [0, 100], [500, 500]);
    return pad.verdict({ kf: 1, kr: 1, nf, uf: 50, nr, ur: 0, wf: 600, l: 2650, a0: 0, a1: 0, h0: 500, h1: 500, tf0: 0, tf1: 0, tr0: 0, tr1: 0 });
  },
];
refused.forEach((call, i) => {
  try { call(); fail(`refusal ${i}: the wrapper accepted arguments outside the requires`); } catch (err) {
    if (!/requires/.test(err.message)) fail(`refusal ${i}: ${err.message}`);
  }
});

console.log(`wasm_check: ${passed}/${cases.length} golden cases, ${conversions} conversions, ${refused.length} refusals, ${list.length} exports -> ${exportsPath}`);
if (problems.length) {
  console.error(`wasm_check FAILED: ${problems.length} problem(s)`);
  process.exit(1);
}
console.log('wasm_check ok');
