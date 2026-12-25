#!/usr/bin/env python3
"""Exact-rational reference for every function in core/src/pad.rt.

Two layers:
- `exact_*` functions state what the contracts promise, by brute force over the integer lattice with
  `fractions.Fraction` (no reduction, no cleverness). They define the expected verdict kind.
- `core_*` functions reproduce the core's own choices (which segment and temperature a minimum is reported
  at, which corner is the witness) so golden cases can compare every output field exactly.

`--selftest` checks the two layers agree on random inputs and that the witnesses satisfy the contracts.
"""
from __future__ import annotations

import random
import sys
from fractions import Fraction as F

NO_DATA = None


# ---------------------------------------------------------------- curves

def value(ts, ms, t):
    """The exact curve value at integer t, or None outside the span."""
    n = len(ts)
    if t < ts[0] or t > ts[n - 1]:
        return None
    for j in range(n - 1):
        if ts[j] <= t <= ts[j + 1]:
            a, b = ts[j], ts[j + 1]
            return F(ms[j] * (b - t) + ms[j + 1] * (t - a), b - a)
    raise AssertionError("unreachable")


def core_interp(ts, ms, t):
    """(floor of the exact value, segment) as interp reports it, or None."""
    n = len(ts)
    if t < ts[0] or ts[n - 1] < t:
        return NO_DATA
    j = 0
    while j + 2 < n and ts[j + 1] < t:
        j += 1
    a, b = ts[j], ts[j + 1]
    num = ms[j] * (b - t) + ms[j + 1] * (t - a)
    return (num // (b - a), j)


def outside(ts, t0, t1):
    return t0 < ts[0] or ts[-1] < t1


def exact_extreme(ts, ms, t0, t1, lowest):
    """The least (greatest) exact value over every integer t in [t0, t1], or None."""
    if outside(ts, t0, t1):
        return None
    vals = [value(ts, ms, t) for t in range(t0, t1 + 1)]
    return min(vals) if lowest else max(vals)


def core_extreme(ts, ms, t0, t1, lowest):
    """(x, y, t, i) as curve_min / curve_max report it, or None."""
    if t0 < ts[0] or ts[-1] < t1:
        return NO_DATA
    found = False
    bx, by, bt, bi = 0, 1, t0, 0
    for j in range(len(ts) - 1):
        a, b = ts[j], ts[j + 1]
        lo = t0 if a < t0 else a
        hi = b if b < t1 else t1
        if lo <= hi:
            d = b - a
            c0, c1 = ms[j], ms[j + 1]
            if lowest:
                at = lo if c0 <= c1 else hi
            else:
                at = lo if c1 <= c0 else hi
            c = c0 * (b - at) + c1 * (at - a)
            better = (c * by < bx * d) if lowest else (bx * d < c * by)
            if not found or better:
                bx, by, bt, bi, found = c, d, at, j, True
    return (bx, by, bt, bi)


# ---------------------------------------------------------------- bias

def bias_milli(kf, kr, mu_f, mu_r):
    return (1000 * kf * mu_f) // (kf * mu_f + kr * mu_r)


def ideal_milli(wf, h, a, l):
    return (wf * l + h * a) // l


def phi(kf, kr, muf, mur):
    return F(kf * muf, kf * muf + kr * mur)


def psi(wf, l, h, a):
    return F(wf * l + h * a, 1000 * l)


# ---------------------------------------------------------------- temperatures

def c_to_f_outward(c0, c1):
    return ((c0 * 9) // 5 + 32, (c1 * 9 + 4) // 5 + 32)


def f_to_c_display(f):
    return ((f - 32) * 10 + 9) // 18


def f_span_to_c_inward(f0, f1):
    return (((f0 - 32) * 5 + 8) // 9, ((f1 - 32) * 5) // 9)


def check_conversions(c0, c1, f, f0, f1):
    """The contract statements, checked exactly."""
    lo, hi = c_to_f_outward(c0, c1)
    assert F(lo) <= F(9 * c0, 5) + 32 < lo + 1 and hi - 1 < F(9 * c1, 5) + 32 <= hi
    c = f_to_c_display(f)
    assert abs(F(5 * (f - 32), 9) - c) <= F(1, 2)
    if f0 >= 32 and f1 >= 32:
        a, b = f_span_to_c_inward(f0, f1)
        assert a - 1 < F(5 * (f0 - 32), 9) <= a and b <= F(5 * (f1 - 32), 9) < b + 1
        assert f0 <= (a * 9) // 5 + 32 and (b * 9 + 4) // 5 + 32 <= f1


# ---------------------------------------------------------------- verdict

KIND_NO_DATA, KIND_REAR_NEVER, KIND_FRONT_NEVER, KIND_MIXED = 0, 1, 2, 3


def exact_kind(car, front, rear, box):
    """The verdict the contracts require, from the lattice: phi rises with front mu and falls with rear mu, and
    psi rises with a and h, so the box's least phi minus greatest psi decides rear-never, and so on."""
    kf, kr, wf, l = car
    tsf, msf, uf = front
    tsr, msr, ur = rear
    a0, a1, h0, h1, tf0, tf1, tr0, tr1 = box
    if outside(tsf, tf0, tf1) or outside(tsr, tr0, tr1):
        return KIND_NO_DATA
    f_vals = [value(tsf, msf, t) for t in range(tf0, tf1 + 1)]
    r_vals = [value(tsr, msr, t) for t in range(tr0, tr1 + 1)]
    phi_min = phi(kf, kr, min(f_vals) - uf, max(r_vals) + ur)
    phi_max = phi(kf, kr, max(f_vals) + uf, min(r_vals) - ur)
    if phi_min >= psi(wf, l, h1, a1):
        return KIND_REAR_NEVER
    if phi_max <= psi(wf, l, h0, a0):
        return KIND_FRONT_NEVER
    return KIND_MIXED


ZERO_WITNESS = (0,) * 10


def core_verdict(car, front, rear, box):
    """(kind, front witness, rear witness) as verdict reports them. A witness is
    (tf, tr, a, h, i, j, x, y, v, w): temperatures, deceleration, CG height, segments, mu_f = x / y, mu_r = v / w."""
    kf, kr, wf, l = car
    tsf, msf, uf = front
    tsr, msr, ur = rear
    a0, a1, h0, h1, tf0, tf1, tr0, tr1 = box
    fmin = core_extreme(tsf, msf, tf0, tf1, True)
    fmax = core_extreme(tsf, msf, tf0, tf1, False)
    rmin = core_extreme(tsr, msr, tr0, tr1, True)
    rmax = core_extreme(tsr, msr, tr0, tr1, False)
    if NO_DATA in (fmin, fmax, rmin, rmax):
        return (KIND_NO_DATA, ZERO_WITNESS, ZERO_WITNESS)
    cx, cy, ct, ci = fmin
    fx, fy, ft, fi = fmax
    rx, ry, rt, ri = rmin
    dx, dy, dt, di = rmax
    x0, v1 = cx - uf * cy, dx + ur * dy
    x1, v0 = fx + uf * fy, rx - ur * ry
    q = 1000 * l
    p1 = wf * l + h1 * a1
    p0 = wf * l + h0 * a0

    def ge(x, y, v, w, p):
        f, r = kf * x * w, kr * v * y
        return p * (f + r) <= q * f

    def le(x, y, v, w, p):
        f, r = kf * x * w, kr * v * y
        return q * f <= p * (f + r)

    rear_w = (ct, dt, a1, h1, ci, di, x0, cy, v1, dy)
    front_w = (ft, rt, a0, h0, fi, ri, x1, fy, v0, ry)
    if ge(x0, cy, v1, dy, p1):
        return (KIND_REAR_NEVER, ZERO_WITNESS, ZERO_WITNESS)
    if le(x1, fy, v0, ry, p0):
        return (KIND_FRONT_NEVER, ZERO_WITNESS, rear_w)
    return (KIND_MIXED, front_w, rear_w)


def check_witness(car, front, rear, box, w, strict_front):
    """A witness is a point of the box with phi > psi (front) or phi < psi (rear)."""
    kf, kr, wf, l = car
    tsf, msf, uf = front
    tsr, msr, ur = rear
    a0, a1, h0, h1, tf0, tf1, tr0, tr1 = box
    tf, tr, a, h, i, j, x, y, v, w_ = w
    assert tf0 <= tf <= tf1 and tr0 <= tr <= tr1 and a0 <= a <= a1 and h0 <= h <= h1
    assert tsf[i] <= tf <= tsf[i + 1] and tsr[j] <= tr <= tsr[j + 1]
    assert y > 0 and w_ > 0
    assert abs(F(x, y) - value(tsf, msf, tf)) <= uf and abs(F(v, w_) - value(tsr, msr, tr)) <= ur
    p, s = phi(kf, kr, F(x, y), F(v, w_)), psi(wf, l, h, a)
    assert (p > s) if strict_front else (p < s)


def check_verdict(car, front, rear, box):
    kind, fw, rw = core_verdict(car, front, rear, box)
    assert kind == exact_kind(car, front, rear, box), (kind, exact_kind(car, front, rear, box))
    if kind == KIND_FRONT_NEVER:
        check_witness(car, front, rear, box, rw, False)
    if kind == KIND_MIXED:
        check_witness(car, front, rear, box, fw, True)
        check_witness(car, front, rear, box, rw, False)
    return kind, fw, rw


# ---------------------------------------------------------------- self-test

def random_curve(rng, n=None, t_max=1200, flat=False, mu_min=1):
    n = n or rng.randint(2, 8)
    ts = sorted(rng.sample(range(0, t_max + 1), n))
    if flat:
        m = rng.randint(mu_min, 1000)
        ms = [m] * n
    else:
        ms = [rng.randint(mu_min, 1000) for _ in range(n)]
    return ts, ms


def selftest():
    rng = random.Random(1)
    for _ in range(400):
        ts, ms = random_curve(rng)
        t = rng.randint(ts[0] - 20, ts[-1] + 20)
        r = core_interp(ts, ms, t)
        v = value(ts, ms, t)
        assert (r is None) == (v is None)
        if v is not None:
            assert r[0] == v.numerator // v.denominator
            assert ts[r[1]] <= t <= ts[r[1] + 1]
        t0 = rng.randint(ts[0] - 10, ts[-1])
        t1 = rng.randint(t0, ts[-1] + 10)
        for lowest in (True, False):
            c = core_extreme(ts, ms, t0, t1, lowest)
            e = exact_extreme(ts, ms, t0, t1, lowest)
            assert (c is None) == (e is None)
            if c is not None:
                x, y, tb, ib = c
                assert F(x, y) == e and F(x, y) == value(ts, ms, tb) and t0 <= tb <= t1
    kinds = [0, 0, 0, 0]
    for _ in range(300):
        car = (rng.randint(1, 10 ** 6), rng.randint(1, 10 ** 6), rng.randint(300, 700), rng.randint(2000, 3000))
        uf, ur = rng.randint(0, 60), rng.randint(0, 60)
        tsf, msf = random_curve(rng, mu_min=uf + 1)
        tsr, msr = random_curve(rng, mu_min=ur + 1)
        a0 = rng.randint(0, 800)
        h0 = rng.randint(300, 600)
        def rng_range(ts):
            if rng.random() < 0.1:
                return tuple(sorted(rng.sample(range(0, 1300), 2)))
            t0 = rng.randint(ts[0], ts[-1])
            return (t0, rng.randint(t0, ts[-1]))
        box = (a0, rng.randint(a0, 1500), h0, rng.randint(h0, 700), *rng_range(tsf), *rng_range(tsr))
        kinds[check_verdict(car, (tsf, msf, uf), (tsr, msr, ur), box)[0]] += 1
    for c in range(0, 1001):
        check_conversions(c, c, 32 + c, 32 + c, 32 + 2 * c)
    for f in range(32, 2001):
        check_conversions(0, 0, f, f, f)
    # The spec's worked example: Kf / Kr = 3, both pads flat at 0.550 +- 0.005, wf 0.600, L 2650 mm.
    flat = ([200, 600], [550, 550], 5)
    k, fw, rw = check_verdict((3, 1, 600, 2650), flat, flat, (0, 1200, 450, 550, 200, 600, 200, 600))
    assert k == KIND_MIXED and fw[2:4] == (0, 450) and rw[2:4] == (1200, 550)
    assert F(fw[6], fw[7]) == F(555, 1) and F(rw[6], rw[7]) == F(545, 1)
    assert min(kinds) > 0, kinds
    print(f"reference selftest: PASS (verdict kinds {kinds})")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    else:
        print("usage: scripts/reference.py --selftest", file=sys.stderr)
        sys.exit(2)
