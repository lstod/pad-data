// Loads web/wasm/pad_core.wasm (core/src/pad.rt compiled by midagedev/rattle-wasm-llvm, with the wrappers in
// core/exports/src/lib.rs) and gives the core's functions plain JavaScript arguments. Works in a browser and in Node.
//
// The module imports `rattle.panic` and a few helpers, and possibly system calls under `sys`; this library makes
// none, so any system call answers ENOSYS. u64 arguments are BigInts. A wrapper returns -1 when its arguments break
// the core function's `requires`; that becomes an Error here.

const ENOSYS = 38n;
const WITNESS = ['tf', 'tr', 'a', 'h', 'i', 'j', 'x', 'y', 'v', 'w'];

export class PadError extends Error {}

export async function instantiate(source) {
  const module = source instanceof WebAssembly.Module ? source : await WebAssembly.compile(source);
  let memory;
  const text = (at, size) => new TextDecoder().decode(new Uint8Array(memory.buffer, at >>> 0, Number(size)));
  const rattle = {
    panic(at, size) { throw new PadError(`core panicked: ${text(at, size)}`); },
    remainder: (a, b) => a % b,
    fused() { throw new PadError('mul_add is not provided'); },
    fused_single() { throw new PadError('mul_add is not provided'); },
  };
  const sys = {};
  for (const it of WebAssembly.Module.imports(module)) {
    if (it.module === 'sys') sys[it.name] = () => -ENOSYS;
  }
  const instance = await WebAssembly.instantiate(module, { rattle, sys, env: {} });
  memory = instance.exports.memory;
  return { module, instance, memory };
}

export async function loadPad(source) {
  const { module, instance, memory } = await instantiate(source);
  const x = instance.exports;
  const state = x.pad_new();

  const check = (code, what) => {
    if (code < 0) throw new PadError(`${what}: arguments outside the core's requires`);
    return code;
  };
  const out = (count) => Array.from(new BigUint64Array(memory.buffer, x.pad_out(state) >>> 0, count), Number);

  function setCurve(which, ts, ms) {
    if (ts.length !== ms.length || ts.length > 32) throw new PadError('a curve has at most 32 points');
    const base = which === 'rear' ? 2 : 0;
    const t = new Uint32Array(memory.buffer, x.pad_points(state, base) >>> 0, 32);
    t.fill(0); t.set(ts);
    const m = new Uint32Array(memory.buffer, x.pad_points(state, base + 1) >>> 0, 32);
    m.fill(0); m.set(ms);
    return ts.length;
  }

  return {
    module,
    exports: x,
    setCurve,
    /** The front curve at t: null outside its span, else { value, segment }. */
    interp(n, t) {
      return check(x.pad_interp(state, n, t), 'interp') === 0 ? null : (([value, segment]) => ({ value, segment }))(out(2));
    },
    /** Least (lowest) or greatest exact value of the front or rear curve over [t0, t1]: { num, den, t, segment } or null. */
    extreme(which, lowest, n, t0, t1) {
      const code = check(x.pad_curve_extreme(state, which === 'rear' ? 1 : 0, lowest ? 1 : 0, n, t0, t1), 'curve extreme');
      if (code === 0) return null;
      const [num, den, t, segment] = out(4);
      return { num, den, t, segment };
    },
    bias(kf, kr, muF, muR) { return check(x.pad_bias_milli(BigInt(kf), BigInt(kr), muF, muR), 'bias_milli'); },
    ideal(wf, h, a, l) { return check(x.pad_ideal_milli(wf, h, a, l), 'ideal_milli'); },
    cToFOutward(c0, c1) { check(x.pad_c_to_f_outward(state, c0, c1), 'c_to_f_outward'); const [lo, hi] = out(2); return { lo, hi }; },
    fToCDisplay(f) { return check(x.pad_f_to_c_display(f), 'f_to_c_display'); },
    fSpanToCInward(f0, f1) { check(x.pad_f_span_to_c_inward(state, f0, f1), 'f_span_to_c_inward'); const [lo, hi] = out(2); return { lo, hi }; },
    /** The verdict over the box. Curves must be set first. Returns { kind, front, rear }, witnesses as in pad.rt. */
    verdict({ kf, kr, nf, uf, nr, ur, wf, l, a0, a1, h0, h1, tf0, tf1, tr0, tr1 }) {
      check(x.pad_verdict(state, BigInt(kf), BigInt(kr), nf, uf, nr, ur, wf, l, a0, a1, h0, h1, tf0, tf1, tr0, tr1), 'verdict');
      const o = out(21);
      const pick = (from) => Object.fromEntries(WITNESS.map((k, i) => [k, o[from + i]]));
      return { kind: o[0], front: pick(1), rear: pick(11) };
    },
  };
}
