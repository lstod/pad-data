#!/usr/bin/env python3
"""Validate the committed pad and car data (AC-2, AC-3, AC-4, AC-15).

Pure stdlib, no network: it checks committed numbers only.

  python3 scripts/check_data.py                         everything
  python3 scripts/check_data.py --only ebc,hawk         some groups
  python3 scripts/check_data.py --selftest              bad fixtures must be rejected

Groups: ebc, hawk, ferodo, g-loc, snapshots, cars, fitment. Exit status is
non-zero on any failure.
"""

import argparse
import json
import math
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GROUPS = ["ebc", "hawk", "ferodo", "g-loc", "snapshots", "cars", "fitment"]
BRANDS = {"ebc": "EBC", "hawk": "Hawk", "ferodo": "Ferodo", "g-loc": "G-LOC"}
SNAPSHOT_DATE = "2026-12-24"

EBC_PDF_URL = "https://www.ebcbrakes.com/wp-content/uploads/2025/02/EBC_RACING_CAT_ISSUE_902_2025_WEB.pdf"
HAWK_URL = "https://s3.us-east-1.amazonaws.com/hawkperformance.staging.assets/public/uploads/vehicles/All-Motorsports-Mu-v.-Temp-Rev-3.jpg"
RPX_JPG_URL = "https://www.ebcbrakes.com/wp-content/uploads/2021/06/RP-x-Race-Compound-mu-chart-1-scaled.jpg"
DTC60_URL = "https://s3.us-east-1.amazonaws.com/hawkperformance.staging.assets/public/uploads/spiderGraphs/DTC_60_TEMP_GRAPH.jpg"
FITEBC = "https://fitebc.au"
TRACKPREP_URL = "https://trackprepperformance.com/products/16-mazda-mx-5-g-loc-front-brake-pads"
TRACKPREP_SITE = "https://trackprepperformance.com/"
GLOC_SITE = "https://www.g-locbrakes.com/"

# AC-2: exact compound names per brand, and the kinds each may take.
REQUIRED = {
    "ebc": [
        (["RP-1", "RP-X", "SR-11", "SR-21", "Bluestuff NDX", "Bluestuff B"], {"curve"}),
        (["Yellowstuff"], {"range_only"}),
        (["Redstuff", "Greenstuff", "Ultimax2", "Extra Duty", "Orangestuff", "Super Ceramic"], {"unpublished"}),
    ],
    "hawk": [
        (["Black", "Blue 9012", "DR-97", "DTC-30", "DTC-50", "DTC-60", "DTC-70", "DTC-80",
          "ER-1", "HT-10", "HPX", "HP+"], {"curve"}),
    ],
    "ferodo": [
        (["DS Performance", "DS2500", "DS3000", "FER4003", "DS1.11", "DSUNO", "DS3.12"], {"curve"}),
    ],
    # a G-LOC compound with a retailer mu is range_only, without one unpublished
    # (AC-2; check_brand_set holds each entry to that)
    "g-loc": [
        (["GS-1", "R6", "R8", "R10", "R12", "R16", "R18"], {"range_only", "unpublished"}),
        (["R14"], {"unpublished"}),
    ],
}

RADAR_KEYS = ("cold_bite", "average_mu", "fade", "wear_life", "bed_in", "noise", "dust")
FITMENT_YEARS = re.compile(r"^\d{4}-(\d{4})?$|^\d{2}-\d{2}$")
FITMENT_REQUIRED = "DP82274RPX"

CAR_FIELDS = ["curb_weight", "front_weight_fraction", "wheelbase", "cg_height_min", "cg_height_max",
              "front_piston_diameters", "front_caliper_type", "rear_piston_diameters", "rear_caliper_type",
              "front_rotor_diameter", "rear_rotor_diameter", "front_pad_height", "rear_pad_height",
              "front_r_eff", "rear_r_eff", "tyre_size", "tyre_radius"]

RPX_TOL, DTC60_TOL = 10, 15
RPX_MEAN_SPAN, RPX_MEAN_TARGET, RPX_MEAN_TOL = (0, 750), 550, 30

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}$")


def is_url(s):
    return isinstance(s, str) and re.match(r"https?://\S+$", s) is not None


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class Result:
    def __init__(self):
        self.errors = []
        self.lines = []

    def err(self, where, msg):
        self.errors.append(f"{where}: {msg}")

    def say(self, msg):
        self.lines.append(msg)


# ------------------------------------------------------------------ pad files

def check_points(where, pts, res):
    if not isinstance(pts, list) or len(pts) < 2:
        res.err(where, "needs at least two points")
        return False
    ok = True
    for i, p in enumerate(pts):
        if not (isinstance(p, list) and len(p) == 2 and is_int(p[0]) and is_int(p[1])):
            res.err(where, f"point {i} is not [int t, int mu_milli]: {p!r}")
            return False
        if not 0 <= p[1] <= 1000:
            res.err(where, f"point {p} has mu outside 0..1000")
            ok = False
        if i and p[0] <= pts[i - 1][0]:
            res.err(where, f"temperatures not strictly increasing at {pts[i - 1][0]} -> {p[0]}")
            ok = False
    return ok


def mu_decimal(milli):
    """Pattern for a milli mu written as a decimal: 470 matches 0.47, 0.470
    and 0,47; 600 matches 0.6, 0.60 and 0,6."""
    whole, frac = divmod(milli, 1000)
    digits = f"{frac:03d}".rstrip("0")
    body = rf"{whole}[.,]{digits}0*" if digits else rf"{whole}(?:[.,]0+)?"
    return re.compile(rf"(?<![\d.,]){body}(?!\d)")


def check_claimed_mu(where, cm, claims, res):
    quotes = [c["quote"] for c in claims if isinstance(c, dict) and isinstance(c.get("quote"), str)]
    for v in sorted(set(cm)):
        if not any(mu_decimal(v).search(q) for q in quotes):
            res.err(where, f"claimed_mu_milli {v} ({v / 1000:g}) is not in any claim quote")


def check_span_estimate(where, d, res):
    se = d["span_estimate"]
    if not isinstance(se, dict):
        res.err(where, "span_estimate is not an object")
        return
    if not (isinstance(se.get("derivation"), str) and se["derivation"].strip()):
        res.err(where, "span_estimate without derivation")
    q = se.get("quote")
    if not (isinstance(q, str) and q.strip()):
        res.err(where, "span_estimate without quote")
    elif not any(isinstance(c, dict) and q.lower() in str(c.get("quote", "")).lower() for c in d["claims"]):
        res.err(where, f"span_estimate quote {q!r} is not in any claim quote")
    end, span = se.get("end"), d["span"]
    if end not in ("min", "max"):
        res.err(where, f"span_estimate end {end!r} is not 'min' or 'max'")
    elif not (isinstance(span, list) and span):
        res.err(where, "span_estimate on an entry without a span")
    else:
        want = span[0] if end == "min" else span[-1]
        if not is_int(se.get("value")) or se["value"] != want:
            res.err(where, f"span_estimate value {se.get('value')!r} does not equal the span's {end} end {want}")


def check_radar(where, r, res):
    if not isinstance(r, dict) or set(r) != set(RADAR_KEYS) | {"url"}:
        res.err(where, f"radar keys must be exactly {', '.join(RADAR_KEYS)} and url")
        return
    if not is_url(r["url"]):
        res.err(where, "radar url is not a URL")
    bad = [k for k in RADAR_KEYS if not (is_int(r[k]) and 1 <= r[k] <= 10)]
    if bad:
        res.err(where, f"radar scores not integers 1..10: {', '.join(bad)}")


def check_pad(where, d, brand_dir, res):
    """Schema and band checks for one pad entry. Returns the entry's kind or None."""
    if not isinstance(d, dict):
        res.err(where, "not a JSON object")
        return None
    for k in ("brand", "compound", "kind", "temp_unit", "points", "uncertainty_milli",
              "uncertainty_status", "span", "claims", "source"):
        if k not in d:
            res.err(where, f"missing {k}")
            return None
    if d["brand"] != BRANDS[brand_dir]:
        res.err(where, f"brand {d['brand']!r} in folder {brand_dir}/ (expected {BRANDS[brand_dir]!r})")
    kind = d["kind"]
    if kind not in ("curve", "range_only", "unpublished"):
        res.err(where, f"unknown kind {kind!r}")
        return None
    want_unit = "F" if brand_dir == "hawk" else "C"
    if d["temp_unit"] != want_unit:
        res.err(where, f"temp_unit {d['temp_unit']!r}, expected {want_unit!r}")
    src = d["source"]
    if not isinstance(src, dict) or not is_url(src.get("url")):
        res.err(where, "source.url missing or not a URL")
        src = src if isinstance(src, dict) else {}
    if not (isinstance(src.get("retrieved"), str) and DATE_RE.match(src["retrieved"])):
        res.err(where, "source.retrieved is not YYYY-MM-DD")
    if not isinstance(src.get("method"), str) or not src.get("method"):
        res.err(where, "source.method missing")
    claims = d["claims"]
    if not isinstance(claims, list):
        res.err(where, "claims is not a list")
    else:
        for c in claims:
            if not (isinstance(c, dict) and isinstance(c.get("quote"), str) and c["quote"].strip()
                    and is_url(c.get("url"))):
                res.err(where, f"claim without quote and url: {c!r}")
        claims = [c for c in claims if isinstance(c, dict)]
    if "note" in d and not isinstance(d["note"], str):
        res.err(where, "note is not a string")
    if "radar" in d:
        check_radar(where, d["radar"], res)
    if kind != "range_only" and "claimed_mu_milli" in d:
        res.err(where, f"claimed_mu_milli is for range_only entries, not {kind}")
    if "span_estimate" in d:
        check_span_estimate(where, d, res)

    pts, u, span = d["points"], d["uncertainty_milli"], d["span"]
    if kind == "unpublished":
        if pts != []:
            res.err(where, "unpublished entry has points")
        if u is not None:
            res.err(where, "unpublished entry has an uncertainty")
        return kind

    if not check_points(where, pts, res):
        return kind
    if span != [pts[0][0], pts[-1][0]]:
        res.err(where, f"span {span} does not match the point ends [{pts[0][0]}, {pts[-1][0]}]")
    if not is_int(u):
        res.err(where, "uncertainty_milli is not an integer")
        return kind

    if kind == "curve":
        lw = src.get("line_width_milli")
        if not is_int(lw) or lw <= 0:
            res.err(where, "curve without source.line_width_milli")
        elif u < math.ceil(lw / 2):
            res.err(where, f"uncertainty_milli {u} below ceil(line_width_milli / 2) = {math.ceil(lw / 2)}")
        if d["uncertainty_status"] != "measured":
            res.err(where, "curve uncertainty_status must be 'measured'")
        if src.get("method") not in ("vector", "colour"):
            res.err(where, f"curve method {src.get('method')!r} is not vector or colour")
    else:
        if d["uncertainty_status"] != "estimate":
            res.err(where, "range_only uncertainty_status must be 'estimate'")
        if src.get("method") != "third-party-claim":
            res.err(where, "range_only method must be 'third-party-claim'")
        if d.get("third_party") is not True:
            res.err(where, "range_only entry is not flagged third_party")
        if len(pts) != 2:
            res.err(where, "range_only needs exactly two points (the span ends)")
        cm = d.get("claimed_mu_milli")
        if not (isinstance(cm, list) and len(cm) == 2 and all(is_int(v) for v in cm) and cm[0] <= cm[1]):
            res.err(where, "range_only without claimed_mu_milli [lo, hi]")
        else:
            if isinstance(claims, list):
                check_claimed_mu(where, cm, claims, res)
            mid = (cm[0] + cm[1]) / 2
            want_u = max(50, math.ceil((cm[1] - cm[0]) / 2))
            if any(abs(p[1] - mid) > 0.5 for p in pts):
                res.err(where, f"range_only points are not flat at the claimed midpoint {mid}")
            if u != want_u:
                res.err(where, f"range_only band {u} breaks the band rule (expected {want_u})")
    return kind


def load_brand(root, brand_dir, res):
    folder = root / "data" / "pads" / brand_dir
    entries = {}
    if not folder.is_dir():
        res.err(f"data/pads/{brand_dir}", "folder missing")
        return entries
    for path in sorted(folder.glob("*.json")):
        where = str(path.relative_to(root))
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            res.err(where, f"unreadable JSON ({e})")
            continue
        kind = check_pad(where, d, brand_dir, res)
        if kind is None:
            continue
        name = d["compound"]
        if name in entries:
            res.err(where, f"duplicate compound {name!r}")
        entries[name] = (kind, d, where)
    return entries


def check_brand_set(brand_dir, entries, res):
    required = set()
    for names, kinds in REQUIRED[brand_dir]:
        for n in names:
            required.add(n)
            if n not in entries:
                res.err(f"data/pads/{brand_dir}", f"required compound {n!r} missing")
            elif entries[n][0] not in kinds:
                res.err(entries[n][2], f"kind {entries[n][0]!r}, expected {' or '.join(sorted(kinds))}")
    for n, (kind, d, where) in entries.items():
        if n not in required:
            if kind != "unpublished":
                res.err(where, f"{n!r} is not in the AC-2 list and is not unpublished")
            else:
                res.say(f"  note: {BRANDS[brand_dir]} {n} is listed (unpublished) but not in the AC-2 list")
        src = d["source"]
        if brand_dir == "ebc" and kind == "curve" and src.get("url") != EBC_PDF_URL:
            res.err(where, "EBC curve source is not the 2025 racing catalogue")
        if brand_dir == "ebc" and kind == "range_only" and not str(src.get("url", "")).startswith(FITEBC):
            res.err(where, "EBC range_only source is not the distributor fitebc.au")
        if brand_dir == "hawk" and src.get("url") != HAWK_URL:
            res.err(where, "Hawk curve source is not the combined Rev-3 chart")
        if brand_dir == "g-loc":
            urls = [str(c.get("url", "")) for c in d["claims"] if isinstance(c, dict)]
            if not any(u.startswith(GLOC_SITE) for u in urls):
                res.err(where, "no G-LOC official range quote")
            if kind == "range_only" and src.get("url") != TRACKPREP_URL:
                res.err(where, "G-LOC mu source is not the retailer page")
            # AC-2: a retailer mu makes a G-LOC entry range_only; without one it is unpublished
            retail = any(u.startswith(TRACKPREP_SITE) for u in urls)
            if kind == "unpublished" and retail:
                res.err(where, "G-LOC entry is unpublished but carries a retailer claim (trackprepperformance.com)")
            if kind == "range_only" and not retail:
                res.err(where, "G-LOC range_only without a retailer claim (trackprepperformance.com)")
            if kind == "unpublished" and not (isinstance(d["span"], list) and len(d["span"]) == 2
                                              and all(is_int(t) for t in d["span"])):
                res.err(where, "G-LOC unpublished entry without its official range span")


def summarise(brand_dir, entries, res):
    counts = {}
    for kind, d, _ in entries.values():
        counts[kind] = counts.get(kind, 0) + 1
    res.say(f"{BRANDS[brand_dir]}: {len(entries)} entries ("
            + ", ".join(f"{k} {counts[k]}" for k in ("curve", "range_only", "unpublished") if k in counts) + ")")
    for name, (kind, d, _) in sorted(entries.items()):
        src = d["source"]
        if kind == "unpublished":
            span, u = "span none", "u none (no figure published)"
        else:
            span = f"span {d['span']} {d['temp_unit']}"
            u = f"u {d['uncertainty_milli']} ({d['uncertainty_status']})"
        res.say(f"  {name:15s} {kind:12s} {span}, {u}, method {src.get('method')}, "
                f"retrieved {src.get('retrieved')}, {src.get('url')}")


# ----------------------------------------------------------------------- AC-3

def interp(pts, t):
    for (t0, m0), (t1, m1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return m0 + (t - t0) * (m1 - m0) / (t1 - t0)
    raise ValueError(f"{t} outside {pts[0][0]}..{pts[-1][0]}")


def mean_over(pts, a, b):
    """Exact mean of the piecewise-linear curve over [a, b]."""
    area = 0.0
    for (t0, m0), (t1, m1) in zip(pts, pts[1:]):
        lo, hi = max(t0, a), min(t1, b)
        if hi > lo:
            area += (interp(pts, lo) + interp(pts, hi)) / 2 * (hi - lo)
    return area / (b - a)


def compare(where, ref_pts, cur_pts, step, tol, res, label):
    lo = max(ref_pts[0][0], cur_pts[0][0])
    hi = min(ref_pts[-1][0], cur_pts[-1][0])
    temps = list(range(math.ceil(lo / step) * step, hi + 1, step))
    if not temps:
        res.err(where, f"{label}: no common {step}-degree points")
        return
    deltas = []
    for t in temps:
        dlt = interp(ref_pts, t) - interp(cur_pts, t)
        deltas.append((t, round(dlt, 1)))
        if abs(dlt) > tol:
            res.err(where, f"{label}: at {t} reference differs by {dlt:+.1f} milli (limit {tol})")
    worst = max(abs(x) for _, x in deltas)
    res.say(f"AC-3 {label}: max |delta| {worst:.1f} milli (limit {tol}) at {len(temps)} points: "
            + " ".join(f"{t}:{x:+g}" for t, x in deltas))


def load_ref(root, name, url, unit, res):
    path = root / "tests" / "reference" / name
    where = str(path.relative_to(root))
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        res.err(where, f"unreadable ({e})")
        return None
    if d.get("url") != url:
        res.err(where, f"reference url is not {url}")
    if d.get("temp_unit") != unit:
        res.err(where, f"reference temp_unit is not {unit}")
    if not check_points(where, d.get("points"), res):
        return None
    return d


def check_ac3_rpx(root, ebc, res):
    if "RP-X" not in ebc or ebc["RP-X"][0] != "curve":
        res.err("AC-3", "no RP-X curve to check")
        return
    cur = ebc["RP-X"][1]["points"]
    ref = load_ref(root, "rpx-colour.json", RPX_JPG_URL, "C", res)
    if ref:
        compare("tests/reference/rpx-colour.json", ref["points"], cur, 100, RPX_TOL, res,
                "RP-X colour vs vector")
    a, b = RPX_MEAN_SPAN
    if cur[0][0] > a or cur[-1][0] < b:
        res.err("AC-3", f"RP-X curve does not cover {a}..{b} C (needs a ruling)")
        return
    m = mean_over(cur, a, b)
    ok = abs(m - RPX_MEAN_TARGET) <= RPX_MEAN_TOL
    if not ok:
        res.err("AC-3", f"RP-X mean over {a}..{b} C is {m:.2f}, more than {RPX_MEAN_TOL} from {RPX_MEAN_TARGET}")
    res.say(f"AC-3 RP-X mean over {a}..{b} C: {m:.2f} milli, delta {m - RPX_MEAN_TARGET:+.2f} "
            f"(limit {RPX_MEAN_TOL})")


def check_ac3_dtc60(root, hawk, res):
    if "DTC-60" not in hawk or hawk["DTC-60"][0] != "curve":
        res.err("AC-3", "no Hawk DTC-60 curve to check")
        return
    ref = load_ref(root, "dtc60-single.json", DTC60_URL, "F", res)
    if ref:
        compare("tests/reference/dtc60-single.json", ref["points"], hawk["DTC-60"][1]["points"], 100,
                DTC60_TOL, res, "DTC-60 single vs combined")


# ------------------------------------------------------------------ snapshots

def check_snapshots(root, brands, res):
    path = root / "data" / "pads" / "snapshots.json"
    where = "data/pads/snapshots.json"
    try:
        s = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        res.err(where, f"unreadable ({e})")
        return
    if s.get("retrieved") != SNAPSHOT_DATE:
        res.err(where, f"retrieved is not {SNAPSHOT_DATE}")
    for key, brand_dir in (("EBC", "ebc"), ("G-LOC", "g-loc")):
        snap = s.get(key)
        if not isinstance(snap, dict) or not is_url(snap.get("url")) or not isinstance(snap.get("compounds"), dict):
            res.err(where, f"{key}: needs url and a compounds map")
            continue
        comps = snap["compounds"]
        for n, u in comps.items():
            if not is_url(u):
                res.err(where, f"{key} {n}: no URL")
        required = {n for names, _ in REQUIRED[brand_dir] for n in names}
        for n in sorted(required - set(comps)):
            res.err(where, f"{key}: AC-2 compound {n!r} not in the snapshot")
        entries = brands.get(brand_dir)
        if entries is None:
            entries = load_brand(root, brand_dir, Result())
        for n in sorted(set(comps) ^ set(entries)):
            res.err(where, f"{key}: {n!r} is in only one of the snapshot and data/pads/{brand_dir}/")
        res.say(f"snapshot {key} ({SNAPSHOT_DATE}): {len(comps)} compounds, {snap['url']}")


# ----------------------------------------------------------------------- cars

def check_car(where, d, res):
    if not isinstance(d, dict):
        res.err(where, "not a JSON object")
        return
    for k in ("id", "make", "model", "years", "market", "fields"):
        if k not in d:
            res.err(where, f"missing {k}")
    fields = d.get("fields")
    if not isinstance(fields, dict):
        res.err(where, "fields is not an object")
        return
    for k in CAR_FIELDS:
        if k not in fields:
            res.err(where, f"field {k} missing")
    counts = {}
    if "note" in d and not isinstance(d["note"], str):
        res.err(where, "note is not a string")
    for k, f in fields.items():
        w = f"{where} {k}"
        if not isinstance(f, dict) or "value" not in f or "unit" not in f:
            res.err(w, "needs value and unit")
            continue
        if "note" in f and not isinstance(f["note"], str):
            res.err(w, "note is not a string")
        st = f.get("status")
        counts[st] = counts.get(st, 0) + 1
        if st in ("verified", "derived"):
            if not is_url(f.get("source_url")):
                res.err(w, f"{st} without source_url")
            if not (isinstance(f.get("quote"), str) and f["quote"].strip()):
                res.err(w, f"{st} without quote")
        elif st == "estimate":
            if not (isinstance(f.get("derivation"), str) and f["derivation"].strip()):
                res.err(w, "estimate without derivation")
        else:
            res.err(w, f"status {st!r} is not verified, derived or estimate")
    lo, hi = fields.get("cg_height_min"), fields.get("cg_height_max")
    if isinstance(lo, dict) and isinstance(hi, dict):
        if lo.get("status") != "estimate" or hi.get("status") != "estimate":
            res.err(where, "cg_height_min and cg_height_max must be estimate")
        if lo.get("unit") != "mm" or hi.get("unit") != "mm":
            res.err(where, "cg heights must be in mm")
        lv, hv = lo.get("value"), hi.get("value")
        if not (isinstance(lv, (int, float)) and isinstance(hv, (int, float)) and hv - lv == 100):
            res.err(where, f"cg_height_max - cg_height_min is {hv!r} - {lv!r}, not exactly 100 mm")
    res.say(f"car {d.get('id')}: {len(fields)} fields ("
            + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda x: str(x[0]))) + ")")


def check_cars(root, res):
    files = sorted((root / "data" / "cars").glob("*.json"))
    if not files:
        res.err("data/cars", "no car file yet (run with --only excluding cars until it exists)")
        return
    for path in files:
        where = str(path.relative_to(root))
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            res.err(where, f"unreadable ({e})")
            continue
        check_car(where, d, res)


# -------------------------------------------------------------------- fitment

def check_fitment(root, res):
    """Rows are stored verbatim; every row has a part number and every
    non-null years string has a shape the page's parser reads, so an
    unparseable row can only mean null years."""
    files = sorted((root / "data" / "fitment").glob("*.json"))
    if not files:
        res.err("data/fitment", "no fitment file")
        return
    parts = set()
    for path in files:
        where = str(path.relative_to(root))
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            res.err(where, f"unreadable JSON ({e})")
            continue
        rows = d.get("rows") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            res.err(where, "rows is not a list")
            continue
        if not is_url(d.get("source_url")):
            res.err(where, "source_url missing or not a URL")
        dated, undated = 0, 0
        for i, row in enumerate(rows):
            w = f"{where} row {i}"
            if not isinstance(row, dict):
                res.err(w, "not a JSON object")
                continue
            pn = row.get("part_number")
            if not (isinstance(pn, str) and pn.strip()):
                res.err(w, "no part_number")
            else:
                parts.add(pn)
                w = f"{w} ({pn})"
            y = row.get("years")
            if y is None:
                undated += 1
            elif isinstance(y, str) and FITMENT_YEARS.fullmatch(y):
                dated += 1
            else:
                res.err(w, f"years {y!r} is not YYYY-YYYY, YYYY- or YY-YY")
        res.say(f"fitment {where}: {len(rows)} rows ({dated} with years, {undated} null)")
    if FITMENT_REQUIRED not in parts:
        res.err("data/fitment", f"{FITMENT_REQUIRED} missing")


# ----------------------------------------------------------------------- main

def run(root, groups):
    res = Result()
    brands = {}
    for b in ("ebc", "hawk", "ferodo", "g-loc"):
        if b in groups:
            brands[b] = load_brand(root, b, res)
            summarise(b, brands[b], res)
            check_brand_set(b, brands[b], res)
    if "ebc" in groups:
        check_ac3_rpx(root, brands["ebc"], res)
    if "hawk" in groups:
        check_ac3_dtc60(root, brands["hawk"], res)
    if "snapshots" in groups:
        check_snapshots(root, brands, res)
    if "cars" in groups:
        check_cars(root, res)
    if "fitment" in groups:
        check_fitment(root, res)
    return res


def report(res, groups):
    for line in res.lines:
        print(line)
    for e in res.errors:
        print("FAIL", e)
    print(f"check_data ({','.join(groups)}): " + ("ok" if not res.errors else f"{len(res.errors)} failure(s)"))
    return 0 if not res.errors else 1


# ------------------------------------------------------------------- selftest

def _curve(brand, name, unit, url):
    return {"brand": brand, "compound": name, "kind": "curve", "temp_unit": unit,
            "points": [[0, 500], [100, 520], [800, 540]], "uncertainty_milli": 5,
            "uncertainty_status": "measured", "span": [0, 800],
            "claims": [{"quote": "test", "url": url}],
            "source": {"url": url, "retrieved": SNAPSHOT_DATE, "method": "vector", "line_width_milli": 9}}


def _range(brand, name, url, claim_url):
    return {"brand": brand, "compound": name, "kind": "range_only", "temp_unit": "C",
            "points": [[0, 470], [426, 470]], "uncertainty_milli": 50, "uncertainty_status": "estimate",
            "span": [0, 426], "third_party": True, "claimed_mu_milli": [470, 470],
            "claims": [{"quote": "range", "url": claim_url}, {"quote": "~0.47", "url": url}],
            "source": {"url": url, "retrieved": SNAPSHOT_DATE, "method": "third-party-claim"}}


def _unpub(brand, name, url):
    return {"brand": brand, "compound": name, "kind": "unpublished", "temp_unit": "C", "points": [],
            "uncertainty_milli": None, "uncertainty_status": None, "span": None, "claims": [],
            "source": {"url": url, "retrieved": SNAPSHOT_DATE, "method": "none"}}


def _slug(name):
    s = name.lower().replace("+", "-plus").replace(".", "-")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def build_good(root):
    files = {}
    for brand_dir, sets in REQUIRED.items():
        brand = BRANDS[brand_dir]
        for names, kinds in sets:
            for n in names:
                if "curve" in kinds:
                    url = {"ebc": EBC_PDF_URL, "hawk": HAWK_URL}.get(brand_dir, "https://example.com/c.pdf")
                    d = _curve(brand, n, "F" if brand_dir == "hawk" else "C", url)
                elif "range_only" in kinds:
                    if brand_dir == "ebc":
                        d = _range(brand, n, FITEBC + "/brake-pads", FITEBC + "/brake-pads")
                    else:
                        d = _range(brand, n, TRACKPREP_URL, GLOC_SITE + "x/")
                elif brand_dir == "g-loc":
                    d = _unpub(brand, n, GLOC_SITE + "x/")
                    d.update(span=[98, 760], claims=[{"quote": "98°C to 760°C", "url": GLOC_SITE + "x/"}])
                else:
                    d = _unpub(brand, n, "https://www.ebcbrakes.com/products/x/")
                d["note"] = "test note"
                files[f"data/pads/{brand_dir}/{_slug(n)}.json"] = d
    gs1 = files["data/pads/g-loc/gs-1.json"]
    gs1.update(points=[[20, 470], [426, 470]], span=[20, 426],
               span_estimate={"end": "min", "value": 20, "quote": "ambient", "derivation": "ambient taken as 20 C"})
    gs1["claims"][0]["quote"] = "starts at ambient up to 800°F (426°C)"
    files["data/pads/ebc/redstuff.json"]["radar"] = dict(
        {k: 5 for k in RADAR_KEYS}, url="https://www.ebcbrakes.com/wp-content/uploads/2021/06/s.jpg")
    files["data/fitment/t.json"] = {
        "source_url": "https://www.ebcbrakes.com/products/rp-x-racing-brake-pads/", "retrieved": SNAPSHOT_DATE,
        "rows": [{"part_number": FITMENT_REQUIRED, "make": "Ford", "model": "Focus Mk3 RS", "years": "2016-2018"},
                 {"part_number": "DP8001RPX", "make": "Wilwood Conversions", "model": None, "years": None},
                 {"part_number": "DP8002RPX", "make": "Ford", "model": "Escort", "years": "82-97"},
                 {"part_number": "DP8003RPX", "make": "Ford", "model": "Focus", "years": "2019-"}]}
    rpx = files["data/pads/ebc/rp-x.json"]
    rpx["points"] = [[0, 540], [400, 555], [800, 550]]
    files["tests/reference/rpx-colour.json"] = {"url": RPX_JPG_URL, "temp_unit": "C",
                                                "points": [[0, 541], [400, 556], [800, 548]]}
    files["tests/reference/dtc60-single.json"] = {"url": DTC60_URL, "temp_unit": "F",
                                                  "points": [[0, 505], [800, 538]]}
    snap = {"retrieved": SNAPSHOT_DATE}
    for key, bd in (("EBC", "ebc"), ("G-LOC", "g-loc")):
        snap[key] = {"url": "https://example.com/" + bd,
                     "compounds": {n: "https://example.com/" + _slug(n) for names, _ in REQUIRED[bd] for n in names}}
    files["data/pads/snapshots.json"] = snap
    car = {"id": "t", "make": "T", "model": "T", "years": [2016], "market": "NA", "fields": {}}
    for k in CAR_FIELDS:
        car["fields"][k] = {"value": 1, "unit": "mm", "status": "verified",
                            "source_url": "https://example.com/spec", "quote": "1 mm"}
    car["fields"]["cg_height_min"] = {"value": 496, "unit": "mm", "status": "estimate", "derivation": "x - 50"}
    car["fields"]["cg_height_max"] = {"value": 596, "unit": "mm", "status": "estimate", "derivation": "x + 50"}
    car["fields"]["wheelbase"]["note"] = "US spec sheet"
    files["data/cars/t.json"] = car
    for rel, obj in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, indent=1))
    return files


def _edit(rel, fn):
    def apply(root):
        p = root / rel
        d = json.loads(p.read_text())
        fn(d)
        p.write_text(json.dumps(d))
    return apply


def _set(path_keys, value):
    def fn(d):
        for k in path_keys[:-1]:
            d = d[k]
        d[path_keys[-1]] = value
    return fn


def _delete(rel):
    return lambda root: (root / rel).unlink()


def _both(points):
    """Set the RP-X curve and its colour reference to the same points."""
    def apply(root):
        for rel in ("data/pads/ebc/rp-x.json", "tests/reference/rpx-colour.json"):
            p = root / rel
            d = json.loads(p.read_text())
            d["points"] = points
            if "span" in d:
                d["span"] = [points[0][0], points[-1][0]]
            p.write_text(json.dumps(d))
    return apply


# (what is wrong, text the rejection must contain, how to break the good fixture)
BAD = [
    ("curve without line_width_milli", "without source.line_width_milli",
     _edit("data/pads/ferodo/ds3000.json", lambda d: d["source"].pop("line_width_milli"))),
    ("curve band below ceil(width/2)", "below ceil(line_width_milli / 2)",
     _edit("data/pads/ferodo/ds3000.json", _set(["uncertainty_milli"], 4))),
    ("temperatures not increasing", "not strictly increasing",
     _edit("data/pads/ferodo/ds3000.json", _set(["points"], [[0, 500], [100, 520], [100, 530]]))),
    ("mu above 1000", "outside 0..1000",
     _edit("data/pads/ferodo/ds3000.json", _set(["points"], [[0, 500], [100, 1001], [800, 540]]))),
    ("Hawk stored in C", "expected 'F'", _edit("data/pads/hawk/dtc-60.json", _set(["temp_unit"], "C"))),
    ("missing source URL", "source.url", _edit("data/pads/hawk/black.json", _set(["source", "url"], "n/a"))),
    ("bad retrieved date", "YYYY-MM-DD", _edit("data/pads/hawk/black.json", _set(["source", "retrieved"], "24/12/2026"))),
    ("span does not match points", "does not match the point ends",
     _edit("data/pads/hawk/black.json", _set(["span"], [0, 900]))),
    ("range_only band 40", "breaks the band rule", _edit("data/pads/g-loc/r6.json", _set(["uncertainty_milli"], 40))),
    ("range_only off midpoint", "not flat at the claimed midpoint",
     _edit("data/pads/g-loc/r8.json", _set(["points"], [[0, 480], [426, 480]]))),
    ("range_only measured", "must be 'estimate'",
     _edit("data/pads/g-loc/r10.json", _set(["uncertainty_status"], "measured"))),
    ("range_only not third-party", "not flagged third_party",
     _edit("data/pads/ebc/yellowstuff.json", _set(["third_party"], False))),
    ("range quoting a mu range, band too small", "breaks the band rule (expected 70)",
     _edit("data/pads/g-loc/r12.json", _set(["claimed_mu_milli"], [400, 540]))),
    ("unpublished with points", "unpublished entry has points",
     _edit("data/pads/ebc/redstuff.json", _set(["points"], [[0, 500], [100, 500]]))),
    ("required compound missing", "'DSUNO' missing", _delete("data/pads/ferodo/dsuno.json")),
    ("wrong kind for Hawk", "expected curve",
     _edit("data/pads/hawk/hpx.json", lambda d: d.update(_unpub("Hawk", "HPX", HAWK_URL), temp_unit="F"))),
    ("misspelled compound", "'HP+' missing", _edit("data/pads/hawk/hp-plus.json", _set(["compound"], "HP Plus"))),
    ("brand in wrong folder", "in folder ebc/", _edit("data/pads/ebc/rp-1.json", _set(["brand"], "Hawk"))),
    ("claim without url", "claim without quote and url",
     _edit("data/pads/ebc/rp-1.json", _set(["claims"], [{"quote": "0.45"}]))),
    ("RP-X colour off by 11", "differs by +11.0",
     _edit("tests/reference/rpx-colour.json", _set(["points"], [[0, 551], [400, 556], [800, 548]]))),
    ("DTC-60 single off by 16", "DTC-60 single vs combined",
     _edit("tests/reference/dtc60-single.json", _set(["points"], [[0, 521], [800, 538]]))),
    ("RP-X mean too low", "RP-X mean over 0..750", _both([[0, 500], [400, 515], [800, 515]])),
    ("RP-X short of 750 C", "does not cover 0..750", _both([[0, 540], [400, 555], [700, 550]])),
    ("snapshot missing a compound", "'R18' not in the snapshot",
     _edit("data/pads/snapshots.json", lambda d: d["G-LOC"]["compounds"].pop("R18"))),
    ("snapshot disagrees with the data", "in only one of the snapshot",
     _edit("data/pads/snapshots.json", lambda d: d["EBC"]["compounds"].update({"Bluestuff": "https://example.com/b"}))),
    ("snapshot wrong date", "retrieved is not", _edit("data/pads/snapshots.json", _set(["retrieved"], "2026-12-25"))),
    ("car verified without quote", "verified without quote",
     _edit("data/cars/t.json", lambda d: d["fields"]["wheelbase"].pop("quote"))),
    ("car estimate without derivation", "estimate without derivation",
     _edit("data/cars/t.json", _set(["fields", "front_r_eff"], {"value": 1, "unit": "mm", "status": "estimate"}))),
    ("car cg 90 mm apart", "not exactly 100 mm",
     _edit("data/cars/t.json", _set(["fields", "cg_height_max", "value"], 586))),
    ("car cg verified", "must be estimate",
     _edit("data/cars/t.json", _set(["fields", "cg_height_min"], {"value": 496, "unit": "mm", "status": "verified",
                                                                   "source_url": "https://example.com/s", "quote": "496"}))),
    ("car field missing", "field tyre_radius missing", _edit("data/cars/t.json", lambda d: d["fields"].pop("tyre_radius"))),
    ("no car file", "no car file yet", _delete("data/cars/t.json")),
    # ruling R2
    ("G-LOC R14 missing", "'R14' missing", _delete("data/pads/g-loc/r14.json")),
    ("G-LOC unpublished with a retailer claim", "unpublished but carries a retailer claim",
     _edit("data/pads/g-loc/r14.json", lambda d: d["claims"].append({"quote": "~0.62", "url": TRACKPREP_URL}))),
    ("G-LOC range_only without a retailer claim", "range_only without a retailer claim",
     _edit("data/pads/g-loc/r16.json", lambda d: d.update(claims=[{"quote": "range ~0.47", "url": GLOC_SITE + "x/"}]))),
    ("G-LOC unpublished without its range", "without its official range span",
     _edit("data/pads/g-loc/r14.json", _set(["span"], None))),
    ("range_only without claimed_mu_milli", "range_only without claimed_mu_milli",
     _edit("data/pads/g-loc/r18.json", lambda d: d.pop("claimed_mu_milli"))),
    ("claimed_mu_milli on a curve", "claimed_mu_milli is for range_only entries, not curve",
     _edit("data/pads/ferodo/ds3000.json", _set(["claimed_mu_milli"], [480, 480]))),
    ("claimed_mu_milli on unpublished", "claimed_mu_milli is for range_only entries, not unpublished",
     _edit("data/pads/ebc/greenstuff.json", _set(["claimed_mu_milli"], [550, 550]))),
    ("claimed mu not in any quote", "claimed_mu_milli 470 (0.47) is not in any claim quote",
     _edit("data/pads/g-loc/r6.json", lambda d: d["claims"][1].update(quote="Friction: ~0.475"))),
    ("span_estimate without derivation", "span_estimate without derivation",
     _edit("data/pads/g-loc/gs-1.json", lambda d: d["span_estimate"].pop("derivation"))),
    ("span_estimate value off the span end", "does not equal the span's min end",
     _edit("data/pads/g-loc/gs-1.json", _set(["span_estimate", "value"], 0))),
    ("span_estimate bad end", "is not 'min' or 'max'",
     _edit("data/pads/g-loc/gs-1.json", _set(["span_estimate", "end"], "low"))),
    ("span_estimate quote not claimed", "span_estimate quote 'room temperature' is not in any claim quote",
     _edit("data/pads/g-loc/gs-1.json", _set(["span_estimate", "quote"], "room temperature"))),
    ("pad note not a string", "note is not a string", _edit("data/pads/hawk/black.json", _set(["note"], 5))),
    ("car field note not a string", "wheelbase: note is not a string",
     _edit("data/cars/t.json", _set(["fields", "wheelbase", "note"], ["US"]))),
    ("radar missing dust", "radar keys must be exactly",
     _edit("data/pads/ebc/redstuff.json", lambda d: d["radar"].pop("dust"))),
    ("radar score 11", "radar scores not integers 1..10: noise",
     _edit("data/pads/ebc/redstuff.json", _set(["radar", "noise"], 11))),
    ("radar half score", "radar scores not integers 1..10: fade",
     _edit("data/pads/ebc/redstuff.json", _set(["radar", "fade"], 7.5))),
    ("fitment row without part_number", "no part_number",
     _edit("data/fitment/t.json", lambda d: d["rows"][1].pop("part_number"))),
    ("fitment years 2016", "years '2016' is not",
     _edit("data/fitment/t.json", lambda d: d["rows"][2].update(years="2016"))),
    ("fitment years 1982-97", "years '1982-97' is not",
     _edit("data/fitment/t.json", lambda d: d["rows"][2].update(years="1982-97"))),
    ("fitment DP82274RPX missing", "DP82274RPX missing",
     _edit("data/fitment/t.json", lambda d: d["rows"][0].update(part_number="DP82275RPX"))),
    ("no fitment file", "no fitment file", _delete("data/fitment/t.json")),
]


# (milli, quotes that hold it, quotes that do not)
MU_DECIMALS = [
    (470, ["~0.47", "0.470", "0,47", "Friction: ~0.47 |"], ["0.475", "10.47", "0.4", "47"]),
    (600, ["0.6", "0.60", "0,6", "~0.600."], ["0.65", "0.06", "6"]),
    (420, ["of 0.42 over"], ["0.042", "0.421"]),
]


def selftest():
    base = Path(tempfile.mkdtemp(prefix="check-data-selftest-"))
    ok = True
    for v, yes, no in MU_DECIMALS:
        pat = mu_decimal(v)
        wrong = [q for q in yes if not pat.search(q)] + [q for q in no if pat.search(q)]
        if wrong:
            ok = False
            print(f"selftest: mu {v} decimal match wrong for {wrong}")
    print(f"selftest: mu decimal matching {'ok' if ok else 'FAIL'} ({len(MU_DECIMALS)} values)")
    good = base / "good"
    build_good(good)
    r = run(good, GROUPS)
    if r.errors:
        ok = False
        print("selftest: the good fixture was rejected:")
        for e in r.errors:
            print("   ", e)
    else:
        print("selftest: good fixture accepted")
    for i, (label, expect, mutate) in enumerate(BAD):
        root = base / f"bad{i:02d}"
        shutil.copytree(good, root)
        mutate(root)
        r = run(root, GROUPS)
        hit = [e for e in r.errors if expect in e]
        if hit:
            print(f"selftest: rejected {label!r}: {hit[0]}")
        else:
            ok = False
            print(f"selftest: NOT rejected {label!r} for {expect!r} (errors: {r.errors})")
    print(f"selftest: {'ok' if ok else 'FAIL'} ({len(BAD)} bad fixtures, in {base})")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help="comma list of " + ",".join(GROUPS))
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    groups = [g for g in a.only.split(",") if g] or list(GROUPS)
    bad = [g for g in groups if g not in GROUPS]
    if bad:
        ap.error(f"unknown group(s) {bad}; choose from {GROUPS}")
    return report(run(ROOT, groups), groups)


if __name__ == "__main__":
    sys.exit(main())
