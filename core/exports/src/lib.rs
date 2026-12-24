//! WebAssembly exports over the proved core in core/src/pad.rt (crate `pad`).
//!
//! Exported signatures carry integers of up to 64 bits only, so curves and multi-value results go through a
//! `State` in linear memory: the page writes curve points into the arrays that `pad_points` returns and reads
//! results from the array that `pad_out` returns. Every wrapper re-checks the core function's `requires` and
//! returns -1 instead of calling it when one fails. Nothing here is proved; the core's contracts hold only for
//! calls that pass these checks.

#[global_allocator]
static HEAP: std::alloc::Heap = std::alloc::Heap;

const BAD: i32 = -1;

pub struct State {
    ts_front: [u32; 32],
    ms_front: [u32; 32],
    ts_rear: [u32; 32],
    ms_rear: [u32; 32],
    out: [u64; 21],
}

#[unsafe(no_mangle)]
pub extern "C" fn pad_new() -> *mut State {
    Box::into_raw(Box::new(State {
        ts_front: [0; 32],
        ms_front: [0; 32],
        ts_rear: [0; 32],
        ms_rear: [0; 32],
        out: [0; 21],
    }))
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_free(it: *mut State) {
    drop(unsafe { Box::from_raw(it) });
}

/// The 32-entry array for curve `which`: 0 front temperatures, 1 front mu, 2 rear temperatures, 3 rear mu.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_points(it: *mut State, which: u32) -> *mut u32 {
    let it = unsafe { &mut *it };
    match which {
        0 => it.ts_front.as_mut_ptr(),
        1 => it.ms_front.as_mut_ptr(),
        2 => it.ts_rear.as_mut_ptr(),
        3 => it.ms_rear.as_mut_ptr(),
        _ => std::ptr::null_mut(),
    }
}

/// The 21 results of the last call that has more than one.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_out(it: *const State) -> *const u64 {
    unsafe { (*it).out.as_ptr() }
}

/// The `requires` that every curve function shares: 2..=32 points, strictly increasing temperatures up to
/// 4000, mu up to 1000, and every mu above the band `u`.
fn curve_ok(ts: &[u32; 32], ms: &[u32; 32], n: u32, u: u32) -> bool {
    if n < 2 || n > 32 {
        return false;
    }
    let n = n as usize;
    let mut i = 0;
    while i < n {
        if ts[i] > 4000 || ms[i] > 1000 || ms[i] <= u {
            return false;
        }
        if i + 1 < n && ts[i] >= ts[i + 1] {
            return false;
        }
        i += 1;
    }
    true
}

fn plain_curve_ok(ts: &[u32; 32], ms: &[u32; 32], n: u32) -> bool {
    if n < 2 || n > 32 {
        return false;
    }
    let n = n as usize;
    let mut i = 0;
    while i < n {
        if ts[i] > 4000 || ms[i] > 1000 {
            return false;
        }
        if i + 1 < n && ts[i] >= ts[i + 1] {
            return false;
        }
        i += 1;
    }
    true
}

/// The front curve's value at `t`: 0 for no data, 1 with `out` = [value, segment], -1 if `requires` fails.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_interp(it: *mut State, n: u32, t: u32) -> i32 {
    let it = unsafe { &mut *it };
    if !plain_curve_ok(&it.ts_front, &it.ms_front, n) {
        return BAD;
    }
    match pad::interp(&it.ts_front, &it.ms_front, n as usize, t) {
        pad::Mu::NoData => 0,
        pad::Mu::Value(v, j) => {
            it.out[0] = v as u64;
            it.out[1] = j as u64;
            1
        }
    }
}

/// The least (`lowest` = 1) or greatest exact value of curve `rear` (0 front, 1 rear) over [t0, t1]:
/// 0 for no data, 1 with `out` = [numerator, denominator, temperature, segment], -1 if `requires` fails.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_curve_extreme(it: *mut State, rear: u32, lowest: u32, n: u32, t0: u32, t1: u32) -> i32 {
    let it = unsafe { &mut *it };
    let (ts, ms) = if rear == 0 { (&it.ts_front, &it.ms_front) } else { (&it.ts_rear, &it.ms_rear) };
    if rear > 1 || lowest > 1 || t0 > t1 || !plain_curve_ok(ts, ms, n) {
        return BAD;
    }
    let r = if lowest == 1 {
        pad::curve_min(ts, ms, n as usize, t0, t1)
    } else {
        pad::curve_max(ts, ms, n as usize, t0, t1)
    };
    match r {
        pad::Exact::NoData => 0,
        pad::Exact::Frac(x, y, t, i) => {
            it.out[0] = x;
            it.out[1] = y;
            it.out[2] = t as u64;
            it.out[3] = i as u64;
            1
        }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn pad_bias_milli(kf: u64, kr: u64, mu_f: u32, mu_r: u32) -> i32 {
    if kf == 0 || kr == 0 || kf > 4294967296 || kr > 4294967296 || mu_f > 2000 || mu_r > 2000 || mu_f + mu_r == 0 {
        return BAD;
    }
    pad::bias_milli(kf, kr, mu_f, mu_r) as i32
}

#[unsafe(no_mangle)]
pub extern "C" fn pad_ideal_milli(wf_milli: u32, h_mm: u32, a_milli: u32, l_mm: u32) -> i32 {
    if l_mm == 0 || l_mm > 10000 || wf_milli > 1000 || h_mm > 5000 || a_milli > 10000 {
        return BAD;
    }
    pad::ideal_milli(wf_milli, h_mm, a_milli, l_mm) as i32
}

/// [c0, c1] °C widened outward to whole °F: 1 with `out` = [lo, hi], -1 if `requires` fails.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_c_to_f_outward(it: *mut State, c0: u32, c1: u32) -> i32 {
    let it = unsafe { &mut *it };
    if c0 > 4000 || c1 > 4000 {
        return BAD;
    }
    let pad::Span { lo, hi } = pad::c_to_f_outward(c0, c1);
    it.out[0] = lo as u64;
    it.out[1] = hi as u64;
    1
}

#[unsafe(no_mangle)]
pub extern "C" fn pad_f_to_c_display(f: u32) -> i32 {
    if f < 32 || f > 8000 {
        return BAD;
    }
    pad::f_to_c_display(f) as i32
}

/// [f0, f1] °F narrowed inward to whole °C: 1 with `out` = [lo, hi], -1 if `requires` fails.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_f_span_to_c_inward(it: *mut State, f0: u32, f1: u32) -> i32 {
    let it = unsafe { &mut *it };
    if f0 < 32 || f1 < 32 || f0 > 8000 || f1 > 8000 {
        return BAD;
    }
    let pad::Span { lo, hi } = pad::f_span_to_c_inward(f0, f1);
    it.out[0] = lo as u64;
    it.out[1] = hi as u64;
    1
}

/// The verdict over the box: its kind (0 no data, 1 rear never first, 2 front never first, 3 mixed), with
/// `out` = [kind, front witness (tf, tr, a, h, i, j, x, y, v, w), rear witness (same)], or -1 if `requires` fails.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pad_verdict(
    it: *mut State,
    kf: u64, kr: u64, nf: u32, uf: u32, nr: u32, ur: u32,
    wf: u32, l: u32, a0: u32, a1: u32, h0: u32, h1: u32,
    tf0: u32, tf1: u32, tr0: u32, tr1: u32,
) -> i32 {
    let it = unsafe { &mut *it };
    if kf == 0 || kr == 0 || kf > 4294967296 || kr > 4294967296 || uf > 1000 || ur > 1000 {
        return BAD;
    }
    if l == 0 || l > 10000 || wf > 1000 || a0 > a1 || a1 > 10000 || h0 > h1 || h1 > 5000 || tf0 > tf1 || tr0 > tr1 {
        return BAD;
    }
    if !curve_ok(&it.ts_front, &it.ms_front, nf, uf) || !curve_ok(&it.ts_rear, &it.ms_rear, nr, ur) {
        return BAD;
    }
    let pad::Verdict {
        kind, f_tf, f_tr, f_a, f_h, f_i, f_j, f_x, f_y, f_v, f_w,
        r_tf, r_tr, r_a, r_h, r_i, r_j, r_x, r_y, r_v, r_w,
    } = pad::verdict(
        kf, kr, &it.ts_front, &it.ms_front, nf as usize, uf, &it.ts_rear, &it.ms_rear, nr as usize, ur,
        wf, l, a0, a1, h0, h1, tf0, tf1, tr0, tr1,
    );
    it.out = [
        kind as u64, f_tf as u64, f_tr as u64, f_a as u64, f_h as u64, f_i as u64, f_j as u64, f_x, f_y, f_v, f_w,
        r_tf as u64, r_tr as u64, r_a as u64, r_h as u64, r_i as u64, r_j as u64, r_x, r_y, r_v, r_w,
    ];
    kind as i32
}
