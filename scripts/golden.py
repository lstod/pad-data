#!/usr/bin/env python3
"""Golden cases for core/src/pad.rt, from the exact-rational reference in scripts/reference.py (spec AC-7).

Cases are deterministic (seed 20261224, no other randomness) and each is tagged with the contracts it exercises.

usage:
  golden.py --emit                  write build/golden/cases.json and the Rattle test program
                                    build/golden/pad_golden/src/main.rt (core plus embedded cases)
  golden.py --stats                 print the case count per function and per contract; exit 1 below the bars
  golden.py --run local             emit, build the test program with the local fork, run it, check its output
  golden.py --check-output FILE     check a test program's saved output against the cases
                                    (writes build/golden/results.json either way)
"""
from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root / "scripts"))
import reference as ref  # noqa: E402

SEED = 20261224
MIN_CASES = 300
MIN_PER_CONTRACT = 20
CONTRACTS = [c["name"] for c in json.loads((root / "core" / "contracts.json").read_text())["contracts"]]
OUT = root / "build" / "golden"

FN_IDS = {"interp": 0, "curve_min": 1, "curve_max": 2, "bias_milli": 3, "ideal_milli": 4,
          "c_to_f_outward": 5, "f_to_c_display": 6, "f_span_to_c_inward": 7, "verdict": 8}
N_ARGS, N_EXPECT = 16, 21
CURVE_WORDS = 65  # n, then 32 temperatures, then 32 mu values


# ---------------------------------------------------------------- inputs

def library():
    """Every selectable pad curve in data/pads: name -> (ts, ms, u, unit, kind)."""
    pads = {}
    for f in sorted((root / "data" / "pads").glob("*/*.json")):
        d = json.loads(f.read_text())
        if d["kind"] == "unpublished":
            continue
        ts = [p[0] for p in d["points"]]
        ms = [p[1] for p in d["points"]]
        pads[f"{f.parent.name}/{f.stem}"] = (ts, ms, d["uncertainty_milli"], d["temp_unit"], d["kind"])
    return pads


def focus_rs():
    """(kf, kr, wf_milli, l_mm, cg range) for the default car. K = D2 * r_eff; the tyre radius cancels."""
    f = {k: v["value"] for k, v in json.loads((root / "data/cars/ford-focus-rs-2016.json").read_text())["fields"].items()}

    def d2(diameters, caliper):
        face = diameters[: len(diameters) // 2] if caliper == "opposed" else diameters
        return sum(d * d for d in face)

    kf = d2(f["front_piston_diameters"], f["front_caliper_type"]) * f["front_r_eff"]
    kr = d2(f["rear_piston_diameters"], f["rear_caliper_type"]) * f["rear_r_eff"]
    return kf, kr, round(f["front_weight_fraction"] * 1000), f["wheelbase"], (f["cg_height_min"], f["cg_height_max"])


def measured_max():
    return json.loads((root / "data/telemetry/mission-raceway.json").read_text())["measured_max_milli_g"]


# ---------------------------------------------------------------- cases

class Cases:
    def __init__(self):
        self.items = []

    def add(self, fn, args, expect, contracts, note):
        contracts = sorted(set(contracts) | {"no-overflow"}, key=CONTRACTS.index)
        self.items.append({"id": len(self.items), "fn": fn, "note": note, "contracts": contracts,
                           "args": args, "expect": expect})

    def interp(self, ts, ms, t, note):
        r = ref.core_interp(ts, ms, t)
        expect = {"no_data": r is None, "value": 0 if r is None else r[0], "segment": 0 if r is None else r[1]}
        tags = ["interp-span"] + ([] if r is None else ["interp-between"])
        self.add("interp", {"ts": ts, "ms": ms, "t": t}, expect, tags, note)

    def extreme(self, ts, ms, t0, t1, lowest, note):
        r = ref.core_extreme(ts, ms, t0, t1, lowest)
        e = ref.exact_extreme(ts, ms, t0, t1, lowest) if t1 - t0 <= 5000 else None
        if r is not None and e is not None:
            assert ref.F(r[0], r[1]) == e
        x, y, t, i = r if r is not None else (0, 0, 0, 0)
        fn = "curve_min" if lowest else "curve_max"
        expect = {"no_data": r is None, "num": x, "den": y, "t": t, "segment": i}
        self.add(fn, {"ts": ts, "ms": ms, "t0": t0, "t1": t1}, expect, [f"{fn}-exact"], note)

    def bias(self, kf, kr, muf, mur, note):
        r = ref.bias_milli(kf, kr, muf, mur)
        assert r <= 1000 and ref.F(r, 1000) <= ref.phi(kf, kr, muf, mur) < ref.F(r + 1, 1000)
        self.add("bias_milli", {"kf": kf, "kr": kr, "mu_f": muf, "mu_r": mur}, {"result": r}, ["bias-range"], note)

    def ideal(self, wf, h, a, l, note):
        r = ref.ideal_milli(wf, h, a, l)
        self.add("ideal_milli", {"wf_milli": wf, "h_mm": h, "a_milli": a, "l_mm": l}, {"result": r},
                 ["ideal-def"], note)

    def c_to_f(self, c0, c1, note):
        lo, hi = ref.c_to_f_outward(c0, c1)
        ref.check_conversions(c0, c1, 32, 32, 32)
        self.add("c_to_f_outward", {"c0": c0, "c1": c1}, {"lo": lo, "hi": hi}, ["c_to_f-outward"], note)

    def f_to_c(self, f, note):
        ref.check_conversions(0, 0, f, 32, 32)
        self.add("f_to_c_display", {"f": f}, {"result": ref.f_to_c_display(f)}, ["f_to_c-half"], note)

    def f_span(self, f0, f1, note):
        ref.check_conversions(0, 0, 32, f0, f1)
        lo, hi = ref.f_span_to_c_inward(f0, f1)
        self.add("f_span_to_c_inward", {"f0": f0, "f1": f1}, {"lo": lo, "hi": hi}, ["f_span-inward"], note)

    def verdict(self, car, front, rear, box, note, expect_kind=None):
        kind, fw, rw = ref.check_verdict(car, front, rear, box)
        if expect_kind is not None:
            assert kind == expect_kind, (note, kind, expect_kind)
        tags = ["verdict-nodata"] + {0: [], 1: ["verdict-rear-sound", "verdict-rear-complete"],
                                     2: ["verdict-front-sound", "verdict-front-complete"],
                                     3: ["verdict-mixed-witness"]}[kind]
        kf, kr, wf, l = car
        (tsf, msf, uf), (tsr, msr, ur) = front, rear
        a0, a1, h0, h1, tf0, tf1, tr0, tr1 = box
        args = {"kf": kf, "kr": kr, "tsf": tsf, "msf": msf, "uf": uf, "tsr": tsr, "msr": msr, "ur": ur,
                "wf": wf, "l": l, "a0": a0, "a1": a1, "h0": h0, "h1": h1, "tf0": tf0, "tf1": tf1, "tr0": tr0, "tr1": tr1}
        names = ["tf", "tr", "a", "h", "i", "j", "x", "y", "v", "w"]
        expect = {"kind": kind, "front": dict(zip(names, fw)), "rear": dict(zip(names, rw))}
        self.add("verdict", args, expect, tags, note)
        return kind


def random_curve(rng, n=None, flat=False, mu_min=1, t_max=1200):
    return ref.random_curve(rng, n=n, t_max=t_max, flat=flat, mu_min=mu_min)


def build_cases():
    rng = random.Random(SEED)
    c = Cases()
    pads = library()
    kf, kr, wf, l, (cg0, cg1) = focus_rs()
    car = (kf, kr, wf, l)
    a_top = measured_max() + 200
    curves = [(k, v) for k, v in pads.items()]

    # interp: every breakpoint of a few library curves, points between, and both sides of each span
    for name in ["ebc/rp-x", "hawk/dtc-60", "ferodo/ds3000", "g-loc/r12"]:
        ts, ms = pads[name][:2]
        for t in ts[:: max(1, len(ts) // 6)] + [ts[-1]]:
            c.interp(ts, ms, t, f"{name} on a breakpoint")
        c.interp(ts, ms, (ts[0] + ts[1]) // 2 + 1, f"{name} between points")
        if ts[0] > 0:
            c.interp(ts, ms, ts[0] - 1, f"{name} below its span")
        c.interp(ts, ms, ts[-1] + 1, f"{name} above its span")
    for _ in range(24):
        ts, ms = random_curve(rng)
        c.interp(ts, ms, rng.randint(max(0, ts[0] - 30), ts[-1] + 30), "random curve")
    ts, ms = random_curve(rng, n=32, t_max=4000)
    c.interp(ts, ms, ts[-1], "32 points, hottest allowed span")
    c.interp([0, 4000], [1000, 0], 4000, "largest temperature and mu")
    c.interp([10, 20], [500, 500], 15, "flat curve")

    # curve_min / curve_max: library ranges, ranges on breakpoints, zero-width ranges, ranges past the span
    for lowest in (True, False):
        for name, (ts, ms, _, _, _) in curves[:: 3]:
            c.extreme(ts, ms, ts[0], ts[-1], lowest, f"{name} whole span")
        ts, ms = pads["hawk/dr-97"][:2]
        c.extreme(ts, ms, ts[2], ts[5], lowest, "hawk/dr-97 between breakpoints")
        c.extreme(ts, ms, ts[3], ts[3], lowest, "zero-width range on a breakpoint")
        c.extreme(ts, ms, ts[3] + 1, ts[3] + 1, lowest, "zero-width range between breakpoints")
        c.extreme(ts, ms, ts[-1] - 50, ts[-1] + 1, lowest, "range past the end of the span")
        c.extreme([0, 550], [420, 420], 100, 400, lowest, "range-only (flat) curve")
        for _ in range(8):
            ts, ms = random_curve(rng)
            t0 = rng.randint(max(0, ts[0] - 10), ts[-1])
            c.extreme(ts, ms, t0, rng.randint(t0, ts[-1] + 10), lowest, "random range")
        ts, ms = random_curve(rng, n=32, t_max=4000)
        c.extreme(ts, ms, ts[0], ts[-1], lowest, "32 points over 0..4000")

    # bias_milli and ideal_milli
    c.bias(kf, kr, 542, 542, "Focus RS, RP-X both ends at 800 C")
    c.bias(kf, kr, 517, 554, "Focus RS, RP-X cold front, hot rear")
    c.bias(3, 2, 500, 500, "phi exactly 0.6")
    c.bias(1, 1, 0, 1000, "front mu zero")
    c.bias(1, 1, 2000, 0, "rear mu zero, largest mu")
    c.bias(4294967296, 4294967296, 2000, 2000, "largest gains")
    c.bias(4294967296, 1, 1, 2000, "lopsided gains")
    for _ in range(25):
        c.bias(rng.randint(1, 10 ** 6), rng.randint(1, 10 ** 6), rng.randint(1, 1000), rng.randint(0, 1000), "random")
    c.ideal(wf, cg0, 0, l, "Focus RS, static")
    c.ideal(wf, cg1, a_top, l, "Focus RS, top of the default box")
    c.ideal(1000, 5000, 10000, 1, "largest psi")
    c.ideal(0, 0, 0, 10000, "zero")
    c.ideal(600, 550, 1930, 2650, "psi just over 1")
    for _ in range(25):
        c.ideal(rng.randint(0, 1000), rng.randint(0, 5000), rng.randint(0, 10000), rng.randint(1, 10000), "random")

    # temperature conversions: span ends of every Hawk curve, boundaries, and random values
    for name, (ts, _, _, unit, _) in curves:
        if unit == "F":
            c.f_span(ts[0], ts[-1], f"{name} span in C")
            c.f_to_c(ts[-1], f"{name} top of span")
    for v in [32, 33, 41, 212, 8000]:
        c.f_to_c(v, "boundary")
    c.f_span(32, 32, "freezing point, zero width")
    c.f_span(33, 33, "inward rounding crosses")
    c.f_span(8000, 8000, "largest")
    for _ in range(16):
        c.f_to_c(rng.randint(32, 8000), "random")
        f0 = rng.randint(32, 3000)
        c.f_span(f0, rng.randint(f0, 3000), "random")
    for c0, c1 in [(0, 0), (1, 1), (0, 4000), (4000, 4000), (37, 538), (200, 600)]:
        c.c_to_f(c0, c1, "boundary or round number")
    for _ in range(26):
        c0 = rng.randint(0, 2000)
        c.c_to_f(c0, rng.randint(c0, 2000), "random")

    # verdict: the default car with library pads, at the page's default box
    def default_box(front, rear):
        (tsf, _, _, unf, _), (tsr, _, _, unr, _) = front, rear
        spans = []
        for ts, unit in ((tsf, unf), (tsr, unr)):
            spans.append(ref.f_span_to_c_inward(ts[0], ts[-1]) if unit == "F" else (ts[0], ts[-1]))
        lo, hi = max(spans[0][0], spans[1][0]), min(spans[0][1], spans[1][1])
        return (lo, hi) if lo <= hi else None

    def query(ts, unit, c0, c1):
        return ref.c_to_f_outward(c0, c1) if unit == "F" else (c0, c1)

    names = sorted(pads)
    pairs = [("ebc/rp-x", "ebc/rp-x"), ("hawk/dtc-60", "hawk/dtc-60"), ("ebc/yellowstuff", "ebc/yellowstuff"),
             ("g-loc/r12", "g-loc/r8"), ("ferodo/ds2500", "hawk/dtc-30"), ("hawk/dtc-80", "ebc/rp-1")]
    pairs += [(rng.choice(names), rng.choice(names)) for _ in range(40)]
    for fname, rname in pairs:
        fp, rp = pads[fname], pads[rname]
        span = default_box(fp, rp)
        tag = f"Focus RS, {fname} front, {rname} rear"
        if span is None:
            tsf, tsr = fp[0], rp[0]
            lo = min(tsf[0], tsr[0])
            box = (0, a_top, cg0, cg1, *query(tsf, fp[3], lo, lo + 1), *query(tsr, rp[3], lo, lo + 1))
            c.verdict(car, fp[:2] + (fp[2],), rp[:2] + (rp[2],), box, tag + ", spans don't overlap")
            continue
        box = (0, a_top, cg0, cg1, *query(fp[0], fp[3], *span), *query(rp[0], rp[3], *span))
        kind = c.verdict(car, (fp[0], fp[1], fp[2]), (rp[0], rp[1], rp[2]), box, tag + ", default box")
        assert kind != 0, tag + ": a default box must never be NoData"
        mid = (span[0] + span[1]) // 2
        box = (a_top // 2, a_top // 2, cg0, cg0, *query(fp[0], fp[3], mid, mid), *query(rp[0], rp[3], mid, mid))
        c.verdict(car, (fp[0], fp[1], fp[2]), (rp[0], rp[1], rp[2]), box, tag + ", zero-width box")

    # verdict: constructed edge cases
    flat = ([0, 1000], [500, 500], 0)
    c.verdict((3, 2, 600, 2650), flat, flat, (0, 0, 500, 500, 100, 200, 100, 200), "phi = psi exactly, whole box", 1)
    c.verdict((3, 2, 600, 2650), flat, flat, (0, 530, 500, 500, 100, 200, 100, 200), "phi = psi at the low corner", 2)
    c.verdict((3, 2, 500, 2000), flat, flat, (0, 400, 500, 500, 100, 200, 100, 200), "phi = psi at the high corner", 1)
    c.verdict((3, 1, 600, 2650), ([0, 1000], [550, 550], 5), ([0, 1000], [550, 550], 5),
              (0, 1200, 450, 550, 200, 600, 200, 600), "the spec's Example", 3)
    c.verdict((1, 1, 600, 2650), flat, flat, (0, 100, 500, 500, 100, 200, 1000, 1001), "rear range past its span", 0)
    c.verdict((1, 1, 600, 2650), flat, flat, (0, 100, 500, 500, 0, 0, 1000, 1000), "zero-width ranges at span ends")
    c.verdict((4294967296, 4294967296, 1000, 10000), ([0, 4000], [1000, 1], 0), ([0, 4000], [1, 1000], 0),
              (10000, 10000, 5000, 5000, 0, 4000, 0, 4000), "largest values, psi far over 1")
    c.verdict((1, 4294967296, 0, 1), ([0, 4000], [1000, 1000], 999), ([0, 4000], [1000, 1000], 999),
              (0, 10000, 0, 5000, 0, 4000, 0, 4000), "widest bands and box")

    # verdict: random cars and curves until every kind has enough cases
    def count(kind):
        return sum(1 for x in c.items if x["fn"] == "verdict" and x["expect"]["kind"] == kind)

    while min(count(k) for k in range(4)) < MIN_PER_CONTRACT + 5:
        rcar = (rng.randint(1, 10 ** 6), rng.randint(1, 10 ** 6), rng.randint(300, 700), rng.randint(2000, 3000))
        uf, ur = rng.randint(0, 60), rng.randint(0, 60)
        tsf, msf = random_curve(rng, mu_min=uf + 1, flat=rng.random() < 0.1)
        tsr, msr = random_curve(rng, mu_min=ur + 1, flat=rng.random() < 0.1)

        def rng_range(ts):
            if rng.random() < 0.08:
                return tuple(sorted(rng.sample(range(0, 1300), 2)))
            t0 = rng.randint(ts[0], ts[-1])
            return (t0, rng.randint(t0, ts[-1]))

        a0 = rng.randint(0, 800)
        h0 = rng.randint(300, 600)
        box = (a0, rng.randint(a0, 1500), h0, rng.randint(h0, 700), *rng_range(tsf), *rng_range(tsr))
        kind = ref.check_verdict(rcar, (tsf, msf, uf), (tsr, msr, ur), box)[0]
        if count(kind) < MIN_PER_CONTRACT + 5:
            c.verdict(rcar, (tsf, msf, uf), (tsr, msr, ur), box, "random")
    return c.items


# ---------------------------------------------------------------- the Rattle test program

def flatten(cases):
    """The cases as two u32 tables: curves (65 words each) and cases (2 + 16 args + 21 expected)."""
    curves, index = [], {}

    def curve(ts, ms):
        key = (tuple(ts), tuple(ms))
        if key not in index:
            index[key] = len(curves) // CURVE_WORDS
            curves.extend([len(ts), *ts, *([0] * (32 - len(ts))), *ms, *([0] * (32 - len(ms)))])
        return index[key]

    rows = []
    for case in cases:
        a, e, fn = case["args"], case["expect"], case["fn"]
        mask = sum(1 << CONTRACTS.index(n) for n in case["contracts"])
        if fn == "interp":
            args = [curve(a["ts"], a["ms"]), a["t"]]
            exp = [int(e["no_data"]), e["value"], e["segment"]]
        elif fn in ("curve_min", "curve_max"):
            args = [curve(a["ts"], a["ms"]), a["t0"], a["t1"]]
            exp = [int(e["no_data"]), e["num"], e["den"], e["t"], e["segment"]]
        elif fn == "bias_milli":
            args, exp = [a["kf"], a["kr"], a["mu_f"], a["mu_r"]], [e["result"]]
        elif fn == "ideal_milli":
            args, exp = [a["wf_milli"], a["h_mm"], a["a_milli"], a["l_mm"]], [e["result"]]
        elif fn == "c_to_f_outward":
            args, exp = [a["c0"], a["c1"]], [e["lo"], e["hi"]]
        elif fn == "f_to_c_display":
            args, exp = [a["f"]], [e["result"]]
        elif fn == "f_span_to_c_inward":
            args, exp = [a["f0"], a["f1"]], [e["lo"], e["hi"]]
        else:
            args = [a["kf"], a["kr"], curve(a["tsf"], a["msf"]), a["uf"], curve(a["tsr"], a["msr"]), a["ur"],
                    a["wf"], a["l"], a["a0"], a["a1"], a["h0"], a["h1"], a["tf0"], a["tf1"], a["tr0"], a["tr1"]]
            w = ["tf", "tr", "a", "h", "i", "j", "x", "y", "v", "w"]
            exp = [e["kind"], *[e["front"][k] for k in w], *[e["rear"][k] for k in w]]
        rows.append([FN_IDS[fn], mask, *args, *([0] * (N_ARGS - len(args))), *exp, *([0] * (N_EXPECT - len(exp)))])
    return curves, rows


def u64_table(name, values):
    body = ",\n".join("    " + ", ".join(str(v) for v in values[i:i + 16]) for i in range(0, len(values), 16))
    return f"const {name}: [u64; {len(values)}] = [\n{body},\n];\n"


def rattle_program(cases):
    curves, rows = flatten(cases)
    flat = [v for r in rows for v in r]
    names = "\n".join(f'    println!("{n} {{}}", passed[{i}]);' for i, n in enumerate(CONTRACTS))
    width = 2 + N_ARGS + N_EXPECT
    main = f"""
// ---------------------------------------------------------------- golden test program (generated)
// Generated by scripts/golden.py from the exact-rational reference. Not part of the proved core.

const CASE_WIDTH: usize = {width};
const CASE_COUNT: usize = {len(rows)};
{u64_table("CURVES", curves)}
{u64_table("CASES", flat)}

#[unconfined]
fn load(c: usize, ts: &mut [u32; 32], ms: &mut [u32; 32]) -> usize {{
    let base = c * {CURVE_WORDS};
    let mut k: usize = 0;
    while k < 32 {{
        ts[k] = CURVES[base + 1 + k] as u32;
        ms[k] = CURVES[base + 33 + k] as u32;
        k += 1;
    }}
    CURVES[base] as usize
}}

#[unconfined]
fn eq(got: u64, row: usize, k: usize) -> bool {{
    got == CASES[row * CASE_WIDTH + 2 + {N_ARGS} + k]
}}

#[unconfined]
fn input(row: usize, k: usize) -> u64 {{
    CASES[row * CASE_WIDTH + 2 + k]
}}

#[unconfined]
fn run(row: usize) -> bool {{
    let base = row * CASE_WIDTH;
    let mut tsf: [u32; 32] = [0; 32];
    let mut msf: [u32; 32] = [0; 32];
    let mut tsr: [u32; 32] = [0; 32];
    let mut msr: [u32; 32] = [0; 32];
    let f = CASES[base];
    if f == 0 {{
        let n = load(input(row, 0) as usize, &mut tsf, &mut msf);
        match interp(&tsf, &msf, n, input(row, 1) as u32) {{
            Mu::NoData => eq(1, row, 0),
            Mu::Value(v, j) => eq(0, row, 0) && eq(v as u64, row, 1) && eq(j as u64, row, 2),
        }}
    }} else if f == 1 || f == 2 {{
        let n = load(input(row, 0) as usize, &mut tsf, &mut msf);
        let r = if f == 1 {{
            curve_min(&tsf, &msf, n, input(row, 1) as u32, input(row, 2) as u32)
        }} else {{
            curve_max(&tsf, &msf, n, input(row, 1) as u32, input(row, 2) as u32)
        }};
        match r {{
            Exact::NoData => eq(1, row, 0),
            Exact::Frac(x, y, t, i) =>
                eq(0, row, 0) && eq(x, row, 1) && eq(y, row, 2) && eq(t as u64, row, 3) && eq(i as u64, row, 4),
        }}
    }} else if f == 3 {{
        eq(bias_milli(input(row, 0), input(row, 1), input(row, 2) as u32, input(row, 3) as u32) as u64, row, 0)
    }} else if f == 4 {{
        eq(ideal_milli(input(row, 0) as u32, input(row, 1) as u32, input(row, 2) as u32, input(row, 3) as u32) as u64, row, 0)
    }} else if f == 5 {{
        let Span {{ lo, hi }} = c_to_f_outward(input(row, 0) as u32, input(row, 1) as u32);
        eq(lo as u64, row, 0) && eq(hi as u64, row, 1)
    }} else if f == 6 {{
        eq(f_to_c_display(input(row, 0) as u32) as u64, row, 0)
    }} else if f == 7 {{
        let Span {{ lo, hi }} = f_span_to_c_inward(input(row, 0) as u32, input(row, 1) as u32);
        eq(lo as u64, row, 0) && eq(hi as u64, row, 1)
    }} else {{
        let nf = load(input(row, 2) as usize, &mut tsf, &mut msf);
        let nr = load(input(row, 4) as usize, &mut tsr, &mut msr);
        let Verdict {{
            kind, f_tf, f_tr, f_a, f_h, f_i, f_j, f_x, f_y, f_v, f_w,
            r_tf, r_tr, r_a, r_h, r_i, r_j, r_x, r_y, r_v, r_w,
        }} = verdict(
            input(row, 0), input(row, 1), &tsf, &msf, nf, input(row, 3) as u32, &tsr, &msr, nr, input(row, 5) as u32,
            input(row, 6) as u32, input(row, 7) as u32, input(row, 8) as u32, input(row, 9) as u32,
            input(row, 10) as u32, input(row, 11) as u32,
            input(row, 12) as u32, input(row, 13) as u32, input(row, 14) as u32, input(row, 15) as u32,
        );
        eq(kind as u64, row, 0)
            && eq(f_tf as u64, row, 1) && eq(f_tr as u64, row, 2) && eq(f_a as u64, row, 3)
            && eq(f_h as u64, row, 4) && eq(f_i as u64, row, 5) && eq(f_j as u64, row, 6)
            && eq(f_x, row, 7) && eq(f_y, row, 8) && eq(f_v, row, 9) && eq(f_w, row, 10)
            && eq(r_tf as u64, row, 11) && eq(r_tr as u64, row, 12) && eq(r_a as u64, row, 13)
            && eq(r_h as u64, row, 14) && eq(r_i as u64, row, 15) && eq(r_j as u64, row, 16)
            && eq(r_x, row, 17) && eq(r_y, row, 18) && eq(r_v, row, 19) && eq(r_w, row, 20)
    }}
}}

#[unconfined]
fn main() -> u8 {{
    let mut passed: [u32; {len(CONTRACTS)}] = [0; {len(CONTRACTS)}];
    let mut failed: u32 = 0;
    let mut row: usize = 0;
    while row < CASE_COUNT {{
        if run(row) {{
            let mask = CASES[row * CASE_WIDTH + 1];
            let mut b: usize = 0;
            while b < {len(CONTRACTS)} {{
                if (mask >> b) & 1 == 1 {{
                    passed[b] += 1;
                }}
                b += 1;
            }}
        }} else {{
            println!("FAIL case {{}}", row);
            failed += 1;
        }}
        row += 1;
    }}
{names}
    println!("cases {{}} failed {{}}", CASE_COUNT, failed);
    if failed == 0 {{ 0 }} else {{ 1 }}
}}
"""
    return (root / "core/src/pad.rt").read_text() + main


# ---------------------------------------------------------------- commands

def emit():
    cases = build_cases()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "cases.json").write_text(json.dumps({"seed": SEED, "contracts": CONTRACTS, "cases": cases}, indent=1))
    prog = OUT / "pad_golden" / "src" / "main.rt"
    prog.parent.mkdir(parents=True, exist_ok=True)
    prog.write_text(rattle_program(cases))
    print(f"golden: {len(cases)} cases -> {OUT / 'cases.json'}, program -> {prog}")
    return cases


def load_cases():
    return json.loads((OUT / "cases.json").read_text())["cases"]


def expected_counts(cases):
    return {n: sum(1 for c in cases if n in c["contracts"]) for n in CONTRACTS}


def stats():
    cases = load_cases()
    by_fn = {}
    for c in cases:
        by_fn[c["fn"]] = by_fn.get(c["fn"], 0) + 1
    kinds = [sum(1 for c in cases if c["fn"] == "verdict" and c["expect"]["kind"] == k) for k in range(4)]
    print(f"cases: {len(cases)} (bar {MIN_CASES})")
    print("by function: " + ", ".join(f"{k} {v}" for k, v in by_fn.items()))
    print(f"verdict kinds: no data {kinds[0]}, rear never first {kinds[1]}, front never first {kinds[2]}, mixed {kinds[3]}")
    ok = len(cases) >= MIN_CASES
    for name, n in expected_counts(cases).items():
        mark = "ok" if n >= MIN_PER_CONTRACT else f"BELOW {MIN_PER_CONTRACT}"
        ok &= n >= MIN_PER_CONTRACT
        print(f"  {name:24} {n:4}  {mark}")
    print(f"golden stats: {'ok' if ok else 'FAILED'}")
    return 0 if ok else 1


def check_output(text, exit_code, runner):
    """Per-contract passing counts from the program's output, checked against the cases."""
    cases = load_cases()
    expected = expected_counts(cases)
    got, failed, total = {}, None, None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in expected:
            got[parts[0]] = int(parts[1])
        elif line.startswith("cases "):
            total, failed = int(parts[1]), int(parts[3])
        elif line.startswith("FAIL case "):
            c = cases[int(parts[2])]
            print(f"  failed case {c['id']}: {c['fn']}, {c['note']}")
    ok = exit_code == 0 and failed == 0 and total == len(cases) and got == expected
    results = {"runner": runner, "exit_code": exit_code, "cases": total, "failed": failed, "passed": ok,
               "contracts": {n: {"passing": got.get(n, 0), "expected": expected[n]} for n in CONTRACTS}}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(results, indent=1))
    for n in CONTRACTS:
        print(f"  {n:24} {got.get(n, 0):4} / {expected[n]}")
    print(f"golden run ({runner}): {'ok' if ok else 'FAILED'}, {total} cases, {failed} failed, exit {exit_code}")
    return 0 if ok else 1


def run_local():
    emit()
    binary = OUT / "pad_golden.bin"
    build = subprocess.run([str(root / "scripts/rattle"), "build", str(OUT / "pad_golden/src/main.rt"),
                            "-o", str(binary), "--crate-name", "pad_golden", "--profile", "std"])
    if build.returncode != 0:
        print("golden: the test program did not build")
        return 1
    run = subprocess.run([str(binary)], capture_output=True, text=True)
    print(run.stdout, end="")
    return check_output(run.stdout, run.returncode, "local fork xymoxy/rattle")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--emit", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--run", choices=["local"])
    ap.add_argument("--check-output", type=Path)
    ap.add_argument("--exit-code", type=int, default=0)
    ap.add_argument("--runner", default="ci")
    args = ap.parse_args()
    code = 0
    if args.emit:
        emit()
    if args.stats:
        code |= stats()
    if args.run == "local":
        code |= run_local()
    if args.check_output:
        code |= check_output(args.check_output.read_text(), args.exit_code, args.runner)
    if not (args.emit or args.stats or args.run or args.check_output):
        ap.print_help()
        return 2
    return code


if __name__ == "__main__":
    sys.exit(main())
