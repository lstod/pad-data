#!/usr/bin/env python3
"""Read pad friction curves off manufacturer charts (local step, not CI).

Reads the charts that scripts/fetch_fixtures.sh downloads into the gitignored
fixtures/ folder and writes numbers only:

  data/pads/ebc/*.json      vector, EBC 2025 racing catalogue pages 4-6
  data/pads/ferodo/*.json   vector, Gieffe Racing PDF printed page 41
  data/pads/hawk/*.json     colour, Hawk combined chart Rev-3 (deg F)
  tests/reference/rpx-colour.json    colour, EBC RP-X web chart (AC-3)
  tests/reference/dtc60-single.json  colour, Hawk DTC-60 single chart (AC-3)
  data/pads/{ebc,g-loc}/*.json  range_only / unpublished entries from quoted claims
  data/pads/snapshots.json      EBC and G-LOC compound lists, 2026-12-24

Band rule (spec, Format > Data): uncertainty_milli = ceil(line width in mu / 2),
line width taken from the stroke width (vector) or the measured pixel width
(colour), converted through the axis calibration.

Usage:
  .venv/bin/python scripts/extract.py            extract everything, write files
  .venv/bin/python scripts/extract.py --dry-run  extract and print, write nothing
  .venv/bin/python scripts/extract.py --selftest synthetic charts in a temp dir
"""

import argparse
import json
import math
import re
import sys
import tempfile
from pathlib import Path

import numpy as np
import pymupdf
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "fixtures"
RETRIEVED = "2026-12-24"

EBC_PDF_URL = "https://www.ebcbrakes.com/wp-content/uploads/2025/02/EBC_RACING_CAT_ISSUE_902_2025_WEB.pdf"
GIEFFE_URL = "https://www.giefferacing.com/admin/public/allegato/2019/09/17/mescole_pastiglie_2020_ENG_pad_compounds.pdf"
RPX_JPG_URL = "https://www.ebcbrakes.com/wp-content/uploads/2021/06/RP-x-Race-Compound-mu-chart-1-scaled.jpg"
HAWK_URL = "https://s3.us-east-1.amazonaws.com/hawkperformance.staging.assets/public/uploads/vehicles/All-Motorsports-Mu-v.-Temp-Rev-3.jpg"
DTC60_URL = "https://s3.us-east-1.amazonaws.com/hawkperformance.staging.assets/public/uploads/spiderGraphs/DTC_60_TEMP_GRAPH.jpg"
HAWK_PAGE = "https://www.hawkperformance.com/compounds/motorsports"


# ---------------------------------------------------------------- calibration

class Axis:
    """Piecewise-linear map between a pixel/point coordinate and a value."""

    def __init__(self, pairs):
        pairs = sorted((float(p), float(v)) for p, v in pairs)
        if len(pairs) < 2:
            raise ValueError("axis needs at least two ticks")
        self.p = [p for p, _ in pairs]
        self.v = [v for _, v in pairs]

    def _seg(self, xs, x):
        for i in range(len(xs) - 2):
            if x < xs[i + 1]:
                return i
        return len(xs) - 2

    def value(self, p):
        p0 = self.p
        i = self._seg(p0, p) if p0[1] > p0[0] else 0
        return self.v[i] + (p - p0[i]) * (self.v[i + 1] - self.v[i]) / (p0[i + 1] - p0[i])

    def pixel(self, v):
        pairs = sorted(zip(self.v, self.p))
        vs = [a for a, _ in pairs]
        ps = [b for _, b in pairs]
        i = self._seg(vs, v)
        return ps[i] + (v - vs[i]) * (ps[i + 1] - ps[i]) / (vs[i + 1] - vs[i])

    def scale_at(self, p):
        """|d value / d pixel| at pixel p."""
        i = self._seg(self.p, p)
        return abs((self.v[i + 1] - self.v[i]) / (self.p[i + 1] - self.p[i]))

    def residuals(self, pairs):
        return [round(self.value(p) - v, 3) for p, v in pairs]


def interp(xs, ys, x):
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    for i in range(len(xs) - 1):
        if xs[i] <= x <= xs[i + 1]:
            if xs[i + 1] == xs[i]:
                return ys[i]
            return ys[i] + (x - xs[i]) * (ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i])
    return ys[-1]


# ------------------------------------------------------------ curve -> points

class Trace:
    """A curve read off a chart: dense centreline in (temperature, mu)."""

    def __init__(self, ts, mus, width_mu, snap_tol, notes=None):
        order = np.argsort(ts)
        self.ts = [float(ts[i]) for i in order]
        self.mus = [float(mus[i]) for i in order]
        self.width_mu = float(width_mu)
        self.snap_tol = float(snap_tol)
        self.notes = notes or {}

    @property
    def t0(self):
        return self.ts[0]

    @property
    def t1(self):
        return self.ts[-1]

    def mu(self, t):
        return interp(self.ts, self.mus, t)


def snap_span(t0, t1, step, tol):
    """Snap the drawn ends to the sampling grid when within tol, else round inward."""
    def snap(t, inward):
        g = round(t / step) * step
        if abs(g - t) <= tol:
            return int(g)
        return math.ceil(t) if inward == "up" else math.floor(t)
    return snap(t0, "up"), snap(t1, "down")


def sample(trace, temps_or_step, simplify_to=None):
    """Points at the given temperatures (or every `step`) inside the snapped span,
    plus the span ends. Returns (points, span)."""
    if isinstance(temps_or_step, (int, float)):
        step = temps_or_step
        a, b = snap_span(trace.t0, trace.t1, step, trace.snap_tol)
        grid = list(range(math.ceil(a / step) * step, b + 1, step))
    else:
        temps = sorted(temps_or_step)
        step = min(temps[i + 1] - temps[i] for i in range(len(temps) - 1))
        a, b = snap_span(trace.t0, trace.t1, step, trace.snap_tol)
        grid = [t for t in temps if a <= t <= b]
    ts = sorted(set([a, b] + [t for t in grid if a < t < b]))
    pts = [[t, int(round(trace.mu(min(max(t, trace.t0), trace.t1)) * 1000))] for t in ts]
    if simplify_to and len(pts) > simplify_to:
        pts = simplify(pts, simplify_to)
    return pts, [a, b]


def refine(trace, pts, cap=32, tol_milli=2.0, grid=5):
    """Keep the regular samples; where the piecewise-linear points miss the
    traced line by more than tol_milli, add the worst traced point (at a
    multiple of `grid` degrees), up to `cap` points in all."""
    pts = [list(p) for p in pts]
    if len(pts) > cap - 4:
        pts = simplify(pts, cap - 4)
    while len(pts) < cap:
        xs = [p[0] for p in pts]
        ys = [p[1] / 1000 for p in pts]
        worst, wt = 0.0, None
        for t, m in zip(trace.ts, trace.mus):
            if xs[0] < t < xs[-1]:
                d = abs(interp(xs, ys, t) - m)
                if d > worst:
                    worst, wt = d, t
        if worst * 1000 <= tol_milli or wt is None:
            break
        tn = int(round(wt / grid) * grid)
        if tn in xs or not (xs[0] < tn < xs[-1]):
            break
        pts.append([tn, int(round(trace.mu(tn) * 1000))])
        pts.sort()
    return pts


def simplify(pts, n):
    """Drop interior points with the smallest vertical error until n remain."""
    pts = [list(p) for p in pts]
    while len(pts) > n:
        best, bi = None, None
        for i in range(1, len(pts) - 1):
            (t0, m0), (t1, m1), (t2, m2) = pts[i - 1], pts[i], pts[i + 1]
            err = abs(m1 - (m0 + (t1 - t0) * (m2 - m0) / (t2 - t0)))
            if best is None or err < best:
                best, bi = err, i
        del pts[bi]
    return pts


def max_linear_dev(trace, pts):
    """Largest |dense centreline - piecewise-linear points| in milli over the span."""
    xs = [p[0] for p in pts]
    ys = [p[1] / 1000 for p in pts]
    dev = 0.0
    for t, m in zip(trace.ts, trace.mus):
        if xs[0] <= t <= xs[-1]:
            dev = max(dev, abs(interp(xs, ys, t) - m))
    return round(dev * 1000, 1)


# --------------------------------------------------------- vector: EBC style

def _spans(page):
    out = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                t = s["text"].strip()
                if t:
                    out.append((t, pymupdf.Rect(s["bbox"])))
    return out


def ebc_vector_chart(page, title_prefix, curve_rgb, grid_rgb, tol=0.01):
    """Read one stroked mu-vs-temperature chart from a vector PDF page.

    The chart is located by its title text. Y values come from the tick labels
    (text) matched to the nearest horizontal gridline, whose position is the
    calibration point; x values come from the tick label centres.
    """
    spans = _spans(page)
    titles = [r for t, r in spans if t.startswith(title_prefix)]
    if len(titles) != 1:
        raise RuntimeError(f"chart title {title_prefix!r} found {len(titles)} times")
    T = titles[0]
    region = pymupdf.Rect(T.x0 - 30, T.y0, T.x0 + 250, T.y0 + 140)

    nums = [(t, r) for t, r in spans if region.contains(r) and re.fullmatch(r"\d+(\.\d+)?", t)]
    xrow_y = max(r.y0 for t, r in nums if re.fullmatch(r"\d+", t) and t != "0" and r.y0 > T.y1 + 90)
    xlabels = [(float(t), (r.x0 + r.x1) / 2) for t, r in nums if abs(r.y0 - xrow_y) < 1.0]
    ylabels = [(float(t), (r.y0 + r.y1) / 2, r) for t, r in nums
               if abs(r.y0 - xrow_y) >= 1.0 and r.x1 < min(x for _, x in xlabels)]

    def close(c, ref):
        return c is not None and all(abs(a - b) < tol for a, b in zip(c, ref))

    grid_ys, curves = [], []
    for d in page.get_drawings():
        r = d["rect"]
        if not (r.x0 < region.x1 and r.x1 > region.x0 and r.y0 <= region.y1 and r.y1 >= region.y0):
            continue
        if d["type"] in ("s", "fs") and close(d["color"], grid_rgb):
            for it in d["items"]:
                if it[0] == "l" and abs(it[1].y - it[2].y) < 1e-3 and abs(it[2].x - it[1].x) > 100:
                    grid_ys.append(it[1].y)
        if d["type"] in ("s", "fs") and close(d["color"], curve_rgb):
            curves.append(d)
    if not curves:
        raise RuntimeError(f"no curve stroke in chart {title_prefix!r}")

    ypairs = []
    for v, yc, _ in ylabels:
        g = min(grid_ys, key=lambda y: abs(y - yc))
        if abs(g - yc) > 3:
            raise RuntimeError(f"label {v} has no gridline near y={yc:.2f}")
        ypairs.append((g, v))
    yaxis = Axis(ypairs)
    xaxis = Axis([(x, v) for v, x in xlabels])

    segs, widths = [], []
    for d in curves:
        widths.append(d["width"])
        for it in d["items"]:
            if it[0] != "l":
                raise RuntimeError("unexpected non-line item in curve path")
            segs.append((it[1], it[2]))
    verts = {}
    for p, q in segs:
        for pt in (p, q):
            verts[round(pt.x, 3)] = pt.y
    xs = sorted(verts)
    ts = [xaxis.value(x) for x in xs]
    mus = [yaxis.value(verts[x]) for x in xs]
    w_pt = max(widths)
    mu_per_pt = yaxis.scale_at(sum(verts.values()) / len(verts))
    t_per_pt = xaxis.scale_at(sum(xs) / len(xs))
    return Trace(ts, mus, w_pt * mu_per_pt, snap_tol=w_pt / 2 * t_per_pt, notes={
        "x_labels": sorted(v for v, _ in xlabels),
        "y_gridlines": len(ypairs),
        "stroke_pt": round(w_pt, 3),
        "vertex_temps": [round(t, 1) for t in ts],
    })


# ------------------------------------------------------- vector: Gieffe style

def _flatten(d):
    pts = []
    for it in d["items"]:
        if it[0] == "l":
            pts += [it[1], it[2]]
        elif it[0] == "c":
            pts += [it[1], it[4]]
        else:
            raise RuntimeError(f"unexpected item {it[0]}")
    return [(p.x, p.y) for p in pts]


def _slice(poly, x):
    ys = []
    n = len(poly)
    for i in range(n):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % n]
        if (x0 <= x < x1) or (x1 <= x < x0):
            ys.append(y0 + (x - x0) * (y1 - y0) / (x1 - x0))
    return ys


def gieffe_axes(page, axis_rgb, xvals, yvals, tol=0.01):
    """Gridlines and x ticks are one filled outline in the axis colour: thin
    horizontal bars (gridlines) and short vertical bars under the x axis (ticks).
    Their positions are paired, in order, with the label values printed on the
    chart (the labels are glyph outlines, so their values are given; their
    count and positions are checked against the geometry)."""
    axis = [d for d in page.get_drawings()
            if d["type"] == "f" and d["fill"] and all(abs(a - b) < tol for a, b in zip(d["fill"], axis_rgb))
            and len(d["items"]) > 50]
    if len(axis) != 1:
        raise RuntimeError(f"expected one axis outline, found {len(axis)}")
    items = axis[0]["items"]
    hlen, vx = {}, []
    for it in items:
        if it[0] != "l":
            continue
        p, q = it[1], it[2]
        if abs(p.y - q.y) < 1e-3 and abs(p.x - q.x) > 10:
            y = round(p.y, 2)
            hlen[y] = max(hlen.get(y, 0), abs(p.x - q.x))
        if abs(p.x - q.x) < 1e-3 and 1.0 < abs(p.y - q.y) < 3.0:
            vx.append(p.x)
    # a gridline is a thin bar: two edges < 0.6 pt apart, one spanning the plot
    hy = sorted(hlen)
    bars = []
    i = 0
    while i < len(hy) - 1:
        if hy[i + 1] - hy[i] < 0.6 and max(hlen[hy[i]], hlen[hy[i + 1]]) > 200:
            bars.append((hy[i] + hy[i + 1]) / 2)
            i += 2
        else:
            i += 1
    vx = sorted(set(round(x, 2) for x in vx))
    ticks = []
    i = 0
    while i < len(vx) - 1:
        if vx[i + 1] - vx[i] < 0.6:
            ticks.append((vx[i] + vx[i + 1]) / 2)
            i += 2
        else:
            i += 1
    if len(bars) != len(yvals) or len(ticks) != len(xvals):
        raise RuntimeError(f"axis geometry: {len(bars)} gridlines for {len(yvals)} y labels, "
                           f"{len(ticks)} ticks for {len(xvals)} x labels")
    yaxis = Axis(zip(bars, sorted(yvals, reverse=True)))
    xaxis = Axis(zip(ticks, sorted(xvals)))
    return xaxis, yaxis, bars, ticks


def gieffe_label_groups(page, glyph_rgb, ticks, bars, tol=0.01):
    """Count glyph groups under the ticks and left of the gridlines."""
    glyphs = [d["rect"] for d in page.get_drawings()
              if d["type"] == "f" and d["fill"] and all(abs(a - b) < tol for a, b in zip(d["fill"], glyph_rgb))
              and d["rect"].width < 6]
    below = [r for r in glyphs if bars[-1] + 3 < r.y0 < bars[-1] + 12 and ticks[0] - 15 < r.x0 < ticks[-1] + 15]
    left = [r for r in glyphs if ticks[0] - 25 < r.x0 < ticks[0] - 2 and bars[0] - 6 < r.y0 < bars[-1] + 6]
    xg = [min(abs((r.x0 + r.x1) / 2 - t) for t in ticks) for r in below]
    xcent = []
    for t in ticks:
        g = [r for r in below if abs((r.x0 + r.x1) / 2 - t) < 10]
        if g:
            xcent.append((min(r.x0 for r in g) + max(r.x1 for r in g)) / 2 - t)
    ycent = []
    for b in bars:
        g = [r for r in left if abs((r.y0 + r.y1) / 2 - b) < 6]
        if g:
            ycent.append((min(r.y0 for r in g) + max(r.y1 for r in g)) / 2 - b)
    return len(xcent), len(ycent), xcent, ycent, len(xg)


def gieffe_curve(page, fill_rgb, xaxis, yaxis, tol=0.004):
    """One curve drawn as the filled outline of a stroked line with butt caps."""
    cands = [d for d in page.get_drawings()
             if d["type"] == "f" and d["fill"] and all(abs(a - b) < tol for a, b in zip(d["fill"], fill_rgb))
             and len(d["items"]) > 20]
    if len(cands) != 1:
        raise RuntimeError(f"curve colour {fill_rgb}: {len(cands)} outlines")
    d = cands[0]
    items = d["items"]
    # butt caps: the first item and the item at the far end are short segments
    # across the stroke; their midpoints are the centreline's ends.
    first = items[0]
    caps = [(i, it) for i, it in enumerate(items) if it[0] == "l"
            and math.dist((it[1].x, it[1].y), (it[2].x, it[2].y)) < 3.0
            and abs(it[1].x - it[2].x) < 1.5]
    left_cap = min(caps, key=lambda c: c[1][1].x)[1]
    right_cap = max(caps, key=lambda c: c[1][1].x)[1]
    del first
    w = [math.dist((c[1].x, c[1].y), (c[2].x, c[2].y)) for c in (left_cap, right_cap)]
    l_mid = ((left_cap[1].x + left_cap[2].x) / 2, (left_cap[1].y + left_cap[2].y) / 2)
    r_mid = ((right_cap[1].x + right_cap[2].x) / 2, (right_cap[1].y + right_cap[2].y) / 2)
    poly = _flatten(d)
    xs, ys = [l_mid[0]], [l_mid[1]]
    x = l_mid[0] + 1.5
    while x < r_mid[0] - 1.5:
        hits = _slice(poly, x)
        if len(hits) >= 2:
            xs.append(x)
            ys.append((min(hits) + max(hits)) / 2)
        x += 0.25
    xs.append(r_mid[0])
    ys.append(r_mid[1])
    ts = [xaxis.value(x) for x in xs]
    mus = [yaxis.value(y) for y in ys]
    w_pt = sum(w) / 2
    mu_per_pt = yaxis.scale_at(sum(ys) / len(ys))
    t_per_pt = xaxis.scale_at(sum(xs) / len(xs))
    return Trace(ts, mus, w_pt * mu_per_pt, snap_tol=w_pt / 2 * t_per_pt, notes={
        "stroke_pt": round(w_pt, 3), "drawn_span": [round(ts[0], 1), round(ts[-1], 1)]})


# ------------------------------------------------------------- raster colour

def load_rgb(path):
    return np.asarray(Image.open(path).convert("RGB")).astype(np.float64)


def gridline_rows(img, x0, x1, y0, y1, lo=45, hi=140, frac=0.15):
    """Rows (intensity-weighted centres) where neutral grey pixels fill a
    fraction of the plot width: solid or dotted gridlines."""
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    grey = (np.abs(r - g) < 10) & (np.abs(g - b) < 10) & (r > lo) & (r < hi)
    f = grey[y0:y1, x0:x1].mean(1)
    rows = [y0 + i for i in range(len(f)) if f[i] > frac]
    groups, cur = [], []
    for y in rows:
        if cur and y - cur[-1] > 2:
            groups.append(cur)
            cur = []
        cur.append(y)
    if cur:
        groups.append(cur)
    return [float(np.average(gp, weights=[f[y - y0] for y in gp])) for gp in groups]


def plot_bg(img, plot):
    x0, y0, x1, y1 = plot
    return tuple(float(v) for v in np.median(img[y0:y1, x0:x1].reshape(-1, 3), 0))


def label_blobs(img, axis, band0, band1, lim0, lim1, gap, thresh=200):
    """Centres of bright text blobs in a band (axis 'x': columns, 'y': rows)."""
    white = (img[..., 0] > thresh) & (img[..., 1] > thresh) & (img[..., 2] > thresh)
    if axis == "x":
        m = white[band0:band1, lim0:lim1].any(0)
    else:
        m = white[lim0:lim1, band0:band1].any(1)
    idx = np.where(m)[0] + lim0
    blobs, cur = [], []
    for i in idx:
        if cur and i - cur[-1] > gap:
            blobs.append(cur)
            cur = []
        cur.append(int(i))
    if cur:
        blobs.append(cur)
    return [((b[0] + b[-1]) / 2, b[0], b[-1]) for b in blobs]


def _runs(mask_col, min_len):
    ys = np.where(mask_col)[0]
    out = []
    if len(ys):
        start = prev = ys[0]
        for y in ys[1:]:
            if y - prev > 2:
                out.append((start, prev))
                start = y
            prev = y
        out.append((start, prev))
    return [r for r in out if r[1] - r[0] + 1 >= min_len]


def colour_track(img, rgb, plot, xaxis, yaxis, tol, exclude=(), bg=(6, 7, 9),
                 seed=None, max_hidden=450):
    """Trace one coloured line through a raster chart, column by column.

    The mask is every pixel within `tol` (RGB distance) of the line colour.
    The largest 8-connected piece of the mask (or the one nearest `seed`)
    starts the trace; from each of its ends the trace steps one column at a
    time, predicting the centre from the slope of the last 20 traced columns
    and taking the mask run nearest the prediction. Where another line is
    drawn on top, the visible run is thinner than the line: its centre is read
    from the free edge (the one bordering the background) and the line's
    width. Columns with no run are hidden and interpolated; a trace that finds
    nothing for `max_hidden` columns has ended, at its last traced column.
    The line width is the distance between the two 50% crossings of the line
    colour (each pixel projected on the background-to-line colour axis, edges
    interpolated to a sub-pixel), on near-flat columns whose both edges fade
    into background, converted to the perpendicular width.
    """
    from scipy import ndimage

    x0, y0, x1, y1 = plot
    sub = img[y0:y1, x0:x1]
    line = np.array(rgb, dtype=float)
    bgc = np.array(bg, dtype=float)
    mask = np.sqrt(((sub - line) ** 2).sum(2)) < tol
    for ex0, ey0, ex1, ey1 in exclude:
        mask[max(ey0 - y0, 0):max(ey1 - y0, 0), max(ex0 - x0, 0):max(ex1 - x0, 0)] = False
    near_bg = np.sqrt(((sub - bgc) ** 2).sum(2)) < 45
    Hs, Ws = mask.shape

    lab, n = ndimage.label(mask, structure=np.ones((3, 3)))
    if n == 0:
        raise RuntimeError(f"colour {rgb}: no pixels")
    sizes = ndimage.sum(mask, lab, range(1, n + 1))
    if seed is not None:
        ys, xs = np.nonzero(lab)
        j = np.argmin(np.hypot(xs - (seed[0] - x0), ys - (seed[1] - y0)))
        start = lab[ys[j], xs[j]]
    else:
        start = int(np.argmax(sizes)) + 1
    comp = lab == start
    ccols = np.where(comp.any(0))[0]

    # line thickness in mask pixels, from the seed piece's flat columns
    runs0 = {c: _runs(comp[:, c], 2) for c in ccols}
    lens = [r[0][1] - r[0][0] + 1 for c, r in runs0.items() if len(r) == 1]
    w_mask = float(np.median(lens))
    min_run = max(3, int(0.3 * w_mask))

    track = {}
    for c, rs in runs0.items():
        if len(rs) == 1:
            track[c] = (rs[0][0] + rs[0][1]) / 2
    if len(track) < 20:
        raise RuntimeError(f"colour {rgb}: seed piece too small")

    def centre_of(c, run, slope):
        a, b = run
        ext = w_mask / math.cos(math.atan(slope))
        if b - a + 1 >= 0.75 * ext:
            return (a + b) / 2, "full"
        top_free = a - 3 >= 0 and near_bg[a - 3, c]
        bot_free = b + 3 < Hs and near_bg[b + 3, c]
        if top_free and not bot_free:
            return a + (ext - 1) / 2, "partial"
        if bot_free and not top_free:
            return b - (ext - 1) / 2, "partial"
        return (a + b) / 2, "partial"

    partial = 0
    for direction in (1, -1):
        cols_done = sorted(track)
        c = cols_done[-1] if direction > 0 else cols_done[0]
        hidden = 0
        while 0 <= c + direction < Ws:
            c += direction
            recent = sorted(track)[-20:] if direction > 0 else sorted(track)[:20]
            if len(recent) >= 2:
                xs_r = np.array(recent, float)
                ys_r = np.array([track[k] for k in recent])
                slope, icpt = np.polyfit(xs_r, ys_r, 1)
                pred = slope * c + icpt
            else:
                slope, pred = 0.0, track[recent[0]]
            ext = w_mask / math.cos(math.atan(slope))
            win = ext / 2 + 4 + abs(slope) * 2 + min(hidden * 0.3, 60)
            cands = [r for r in _runs(mask[:, c], min_run) if r[0] - win <= pred <= r[1] + win]
            if not cands:
                hidden += 1
                if hidden > max_hidden:
                    break
                continue
            if abs(slope) > 1:
                # steep: lines crossing on top cut the column's run into
                # pieces; the line spans all of them
                run = (min(r[0] for r in cands), max(r[1] for r in cands))
            else:
                run = min(cands, key=lambda r: abs((r[0] + r[1]) / 2 - pred))
            y, kind = centre_of(c, run, slope)
            track[c] = y
            partial += kind == "partial"
            hidden = 0

    cols = np.array(sorted(track))
    centres = np.array([track[c] for c in cols])
    full = np.arange(cols[0], cols[-1] + 1)
    cfull = np.interp(full, cols, centres)
    k = 12
    slope = np.gradient(np.convolve(np.pad(cfull, k, mode="edge"), np.ones(2 * k + 1) / (2 * k + 1), "valid"))

    core = sub[mask]
    line_est = np.median(core, 0) if len(core) > 50 else line
    dv = line_est - bgc
    widths = []
    present = set(cols.tolist())
    for i, c in enumerate(full):
        if c not in present or abs(slope[i]) > 0.5:
            continue
        cy = int(round(cfull[i]))
        lo, hi = max(cy - 40, 0), min(cy + 41, Hs)
        px = sub[lo:hi, c]
        a = ((px - bgc) @ dv) / (dv @ dv)
        mid = cy - lo
        if a[mid] < 0.5:
            continue
        t = mid
        while t - 1 >= 0 and a[t - 1] >= 0.5:
            t -= 1
        bb = mid
        while bb + 1 < len(a) and a[bb + 1] >= 0.5:
            bb += 1
        if t < 3 or bb > len(a) - 4:
            continue
        # both edges must fade into background, not into another line
        if not (near_bg[lo + t - 3, c] and near_bg[lo + bb + 3, c]):
            continue
        top = (t - 1) + (0.5 - a[t - 1]) / (a[t] - a[t - 1])
        bot = bb + (a[bb] - 0.5) / (a[bb] - a[bb + 1])
        widths.append((bot - top) * math.cos(math.atan(slope[i])))
    if len(widths) < 20:
        raise RuntimeError(f"colour {rgb}: only {len(widths)} clean columns for the width")
    width_px = float(np.median(widths))

    # the drawn ends include the line cap, half a width along the line
    half = width_px / 2
    lo_trim = half * math.cos(math.atan(slope[0]))
    hi_trim = half * math.cos(math.atan(slope[-1]))
    keep = (full >= full[0] + lo_trim) & (full <= full[-1] - hi_trim)
    xs = full[keep] + x0
    ys = cfull[keep] + y0
    ts = [xaxis.value(x) for x in xs]
    mus = [yaxis.value(y) for y in ys]
    mu_per_px = yaxis.scale_at((y0 + y1) / 2)
    t_per_px = xaxis.scale_at((x0 + x1) / 2)
    gaps = []
    prev = None
    for c in cols:
        if prev is not None and c - prev > 4:
            gaps.append((round(xaxis.value(prev + x0)), round(xaxis.value(c + x0))))
        prev = c
    return Trace(ts, mus, width_px * mu_per_px, snap_tol=width_px * t_per_px, notes={
        "width_px": round(width_px, 2),
        "width_cols": len(widths),
        "mask_px": round(w_mask, 1),
        "partial_cols": partial,
        "drawn_px": [int(full[0] + x0), int(full[-1] + x0)],
        "drawn_span": [round(float(xaxis.value(full[0] + x0)), 1), round(float(xaxis.value(full[-1] + x0)), 1)],
        "gaps": gaps,
        "joined": 0,
    })


def overlay(src, traces, xaxis, yaxis, out, scale=0.4):
    """Draw the committed points over the chart (local check, written to fixtures/)."""
    im = Image.open(src).convert("RGB")
    dr = ImageDraw.Draw(im)
    for pts in traces:
        xy = [(xaxis.pixel(t), yaxis.pixel(m / 1000)) for t, m in pts]
        dr.line(xy, fill=(255, 255, 255), width=3)
        for x, y in xy:
            dr.ellipse([x - 6, y - 6, x + 6, y + 6], outline=(255, 255, 255), width=2)
    im = im.resize((int(im.width * scale), int(im.height * scale)))
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)


# ------------------------------------------------------------------ outputs

def pad_json(brand, compound, unit, trace, pts, span, src, claims, method):
    lw = math.ceil(round(trace.width_mu * 1000, 6))
    out = {
        "brand": brand,
        "compound": compound,
        "kind": "curve",
        "temp_unit": unit,
        "points": pts,
        "uncertainty_milli": math.ceil(lw / 2),
        "uncertainty_status": "measured",
        "span": span,
        "claims": claims,
        "source": dict(src, retrieved=RETRIEVED, method=method, line_width_milli=lw),
    }
    return out


def slug(name):
    s = name.lower().replace("+", "-plus").replace(".", "-")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    # keep [t, mu] pairs on one line
    text = re.sub(r"\[\s+(-?\d+),\s+(-?\d+)\s+\]", r"[\1, \2]", text)
    path.write_text(text + "\n")


# ------------------------------------------------------------------- claims

EBC_PRODUCT = "https://www.ebcbrakes.com/products/"
EBC_PDF_P = EBC_PDF_URL + "#page="
GIEFFE_P41 = GIEFFE_URL + "#page=2"   # printed page 41 is the PDF's second page


def _q(quote, url):
    return {"quote": quote, "url": url}


# Quotes copied verbatim from the pages and PDFs on 2026-12-24.
EBC_CLAIMS = {
    "RP-1": [
        _q("RP-1™ possesses a moderately high friction level of 0.45 between 100 – 750 ° C (200 – 1400°F).",
           EBC_PRODUCT + "rp-1-racing-brake-pads/"),
        _q("RP-1™ boasts a flat friction response averaging 0.45Mμ and is capable of operating at "
           "temperatures of up to 750°C/1382°F without brake fade.", EBC_PDF_P + "5"),
    ],
    "RP-X": [
        _q("RP-X™ possesses a high friction level of 0.55 between 0 – 750°C (Ambient – 1400°F) and "
           "achieves a 100% brake effect from cold.", EBC_PRODUCT + "rp-x-racing-brake-pads/"),
        _q("The pad possesses a high and stable friction level of 0.55Mμ between 0-850°C/1562°F and beyond, "
           "whilst achieving 100% brake effect from cold.", EBC_PDF_P + "5"),
    ],
    "SR-11": [
        _q("SR-11TM Features High 0.55mu stable friction Extremely fast bed in, works from cold "
           "Heat range: 0° to 900°C/1652°F", EBC_PDF_P + "4"),
    ],
    "SR-21": [
        _q("SR-21TM Features High 0.65mu stable friction Extremely fast bed in, works from cold "
           "Heat range 0° to 925°C/1697°F", EBC_PDF_P + "4"),
    ],
    "Bluestuff NDX": [
        _q("Medium torque BlueStuffTM NDX at 0.52Mμ Fast bed in trackday and race pad with medium lifetime "
           "Excellent wear life when operated at temperatures 0-600°C /1112°F", EBC_PDF_P + "6"),
    ],
    "Bluestuff B": [
        _q("This multi use race material is street legal to ECE R90 testing and showing a 0.42Mμ stable "
           "friction once bedded stable up to 550°C/1022°F.", EBC_PDF_P + "6"),
    ],
}

FERODO_CLAIMS = {
    "DS Performance": [_q("Average friction coefficient of 0.40 over working temperature range of 0° - 460°C", GIEFFE_P41)],
    "DS2500": [_q("Average friction coefficient of 0,41 over working temperature range of 0° - 500°C", GIEFFE_P41)],
    "DS3000": [_q("Everage friction coefficient of 0,48 over working temperature range of 200° - 650°C", GIEFFE_P41)],
    "FER4003": [_q("Average friction coefficient of 0.46 over working temperature range of 100° - 550°C", GIEFFE_P41)],
    "DS1.11": [_q("Average friction coefficient of 0.46 over working temperature range of 200° - 750°C", GIEFFE_P41)],
    "DSUNO": [_q("Average friction coefficient of 0.48 over working temperature range of 200° - 750°C", GIEFFE_P41)],
    "DS3.12": [_q("Highest friction coefficient and bite in the Ferodo Racing range • Reproducible and stable "
                  "performance up to 850°C under all pressure and speed conditions", GIEFFE_P41)],
}

HAWK_CLAIMS = {}     # Hawk's compound page states no friction numbers


def load_claims():
    pass


# ------------------------------------------------- listed (no chart) entries

FITEBC_URL = "https://fitebc.au/brake-pads"
GLOC_LIST_URL = "https://www.g-locbrakes.com/products/brake-compounds/"
GLOC_FAQ_URL = "https://www.g-locbrakes.com/faqwd/what-is-coefficient-of-friction-2/"
TRACKPREP_URL = "https://trackprepperformance.com/products/16-mazda-mx-5-g-loc-front-brake-pads"
GLOC_PAGE = {
    "GS-1": GLOC_LIST_URL + "compounds-gs-1/",
    "R6": GLOC_LIST_URL + "compunds-r6/",
    "R8": GLOC_LIST_URL + "compunds-r8/",
    "R10": GLOC_LIST_URL + "g-loc-r10/",
    "R12": GLOC_LIST_URL + "compounds-r12/",
    "R14": GLOC_LIST_URL + "compounds-r14/",
    "R16": GLOC_LIST_URL + "compunds-r16/",
    "R18": GLOC_LIST_URL + "compounds-r18/",
}

# G-LOC: official range (deg C as G-LOC prints it in brackets; None where G-LOC
# gives no number) and the retailer's single mu figure (None where it has none).
GLOC = [
    ("GS-1", None, 426, "G-LOC™ GS-1 operating range starts at ambient up to 800°F (426°C).",
     "0.47", "GS-1 – Street / Autocross ... Temp Range: Ambient–800°F | Friction: ~0.47"),
    ("R6", 0, 537, "An ultra-high cold torque compound delivering consistent performance from dead cold (0°F) "
     "up to 1000°F+ (0°C to 537°C+).", "0.50", "R6 – Autocross ... Temp Range: 150–1000°F | Friction: ~0.50"),
    ("R8", 23, 676, "A high torque brake compound with a wide operating temperature range of 74°F-1250°F+ "
     "(23°C to 676°C+).", "0.56", "R8 – Autocross / Track Day / Enduro ... Temp Range: 200–1250°F | Friction: ~0.56"),
    ("R10", 47, 801, "The R10™ has a broad temperature range that begins at 118°F and a fade resistance is in "
     "excess of 1475°F (47°C – 801°C).", "0.60",
     "R10 – Autocross / Track Day / Enduro ... Temp Range: 250–1475°F | Friction: ~0.60"),
    ("R12", 78, 1015, "R12 has a temperature range of 173°F to 1860°F (78°C to 1015°C).", "0.65",
     "R12 – Track Day / Race ... Temp Range: 250–1850°F | Friction: ~0.65"),
    ("R14", 98, 760, "R14 has great fade resistance with a temperature range of 210°F to 1400°F (98°C to 760°C).",
     None, None),
    ("R16", 123, 1093, "R16 has a temperature range of 255°F to 2000°F (123°C to 1093°C).", "0.67",
     "R16 – Track Day / Race ... Temp Range: 255–2000°F | Friction: ~0.67"),
    ("R18", 321, 1149, "R18 has a temperature range of 610°F to 2100°F+ (321°C to 1149°C+).", "0.70",
     "R18 – Track Day / Race / Endurance ... Temp Range: 400–2000°F | Friction: ~0.70"),
]

# Span ends G-LOC gives only in words: an estimate, flagged in the pad file
# (ruling R2: GS-1's 'ambient' taken as 20 C).
GLOC_SPAN_ESTIMATE = {
    "GS-1": {"end": "min", "value": 20, "quote": "ambient",
             "derivation": "G-LOC and the retailer give the lower end only as 'ambient'; taken as 20 °C, "
                           "a standard reference ambient. Not a published figure."},
}

EBC_UNPUBLISHED = [
    ("Redstuff", EBC_PRODUCT + "ebc-redstuff-ceramic-brake-pads/",
     ["Nominal friction coefficient 0.5 with approx. 50% dust reduction."]),
    ("Greenstuff", EBC_PRODUCT + "ebc-greenstuff-brake-pads/", ["Nominal friction coefficient 0.55."]),
    ("Ultimax2", EBC_PRODUCT + "ebc-ultimax2-brake-pads/",
     ["Nominal friction co-efficient 0.46 with minimal rotor damage and similar dust to original parts."]),
    ("Extra Duty", EBC_PRODUCT + "ebc-extra-duty-light-truck-jeep-and-suv-brake-pads/",
     ["These pads are super grippy, high-friction, and designed for the extra braking demands of towing, "
      "heavy loads, or trucks with lifted suspension and oversized tires."]),
    ("Orangestuff", EBC_PRODUCT + "orangestuff-pad-and-line-kit/",
     ["Orangestuff™ high performance pads offer extreme fade resistance"]),
    ("Super Ceramic", "https://www.ebcbrakes.com/new-product/ebc-brakes-set-to-launch-new-super-ceramic-brake-pad/",
     ["EBC Brakes is set to launch its new Super Ceramic brake pad range at this year’s SEMA Show"]),
]


def range_only(brand, compound, unit, t0, t1, mu_lo, mu_hi, claims, src_url, note):
    """Flat at the claimed mu (midpoint of a range); band per the spec's range_only rule."""
    mid = (mu_lo + mu_hi) / 2
    u = max(50, math.ceil((mu_hi - mu_lo) / 2))
    return {
        "brand": brand, "compound": compound, "kind": "range_only", "temp_unit": unit,
        "points": [[t0, round(mid)], [t1, round(mid)]],
        "uncertainty_milli": u, "uncertainty_status": "estimate",
        "span": [t0, t1], "third_party": True, "claimed_mu_milli": [mu_lo, mu_hi], "claims": claims,
        "source": {"url": src_url, "retrieved": RETRIEVED, "method": "third-party-claim"},
        "note": note,
    }


def unpublished(brand, compound, url, claims, note, span=None, unit="C"):
    return {
        "brand": brand, "compound": compound, "kind": "unpublished", "temp_unit": unit,
        "points": [], "uncertainty_milli": None, "uncertainty_status": None,
        "span": span, "claims": claims,
        "source": {"url": url, "retrieved": RETRIEVED, "method": "none"},
        "note": note,
    }


def listed_files():
    files = {}
    files[ROOT / "data/pads/ebc/yellowstuff.json"] = range_only(
        "EBC", "Yellowstuff", "C", 0, 550, 420, 420,
        [_q("YellowStuff has a stable friction coefficient of 0.42 over a broad temperature working range "
            "of 0 - 550°C", FITEBC_URL),
         _q("Yellow has a green fade threshold of 400°C (750°F)", EBC_PRODUCT + "ebc-yellowstuff-fast-street-pads/")],
        FITEBC_URL, "Distributor figure (fitebc.au); EBC's own Yellowstuff page gives no friction coefficient.")
    for name, url, quotes in EBC_UNPUBLISHED:
        files[ROOT / "data/pads/ebc" / f"{slug(name)}.json"] = unpublished(
            "EBC", name, url, [_q(s, url) for s in quotes],
            "No friction-vs-temperature curve or temperature span published; listed, not selectable.")
    for name, t0, t1, range_quote, mu, mu_quote in GLOC:
        claims = [_q(range_quote, GLOC_PAGE[name])]
        if mu is not None:
            claims.append(_q(mu_quote, TRACKPREP_URL))
        path = ROOT / "data/pads/g-loc" / f"{slug(name)}.json"
        est = GLOC_SPAN_ESTIMATE.get(name)
        if mu is not None:
            if est:
                t0 = est["value"] if est["end"] == "min" else t0
                t1 = est["value"] if est["end"] == "max" else t1
            if t0 is None or t1 is None:
                raise RuntimeError(f"G-LOC {name}: span end missing and no estimate")
            m = int(round(float(mu) * 1000))
            span_note = ("span is G-LOC's official range in deg C as printed on " + GLOC_PAGE[name])
            if est:
                span_note += (f", except the {est['end']} end, {est['value']} C, an estimate for "
                              f"'{est['quote']}' (see span_estimate)")
            d = range_only(
                "G-LOC", name, "C", t0, t1, m, m, claims, TRACKPREP_URL,
                "Retailer mu figure (G-LOC publishes none: " + GLOC_FAQ_URL + "); " + span_note + ".")
            if est:
                note = d.pop("note")
                d["span_estimate"] = dict(est)
                d["note"] = note
            files[path] = d
        else:
            files[path] = unpublished(
                "G-LOC", name, GLOC_PAGE[name], claims, "Unpublished: no third-party mu figure found.",
                span=None if t0 is None else [t0, t1])
    files[ROOT / "data/pads/snapshots.json"] = {
        "retrieved": RETRIEVED,
        "EBC": {
            "url": EBC_PRODUCT,
            "catalogue_url": EBC_PDF_URL,
            "compounds": {
                **{n: EBC_PRODUCT + p for n, p in [
                    ("RP-1", "rp-1-racing-brake-pads/"), ("RP-X", "rp-x-racing-brake-pads/"),
                    ("Yellowstuff", "ebc-yellowstuff-fast-street-pads/")]},
                **{n: EBC_PDF_P + p for n, p in [
                    ("SR-11", "4"), ("SR-21", "4"), ("Bluestuff NDX", "6"), ("Bluestuff B", "6")]},
                **{n: u for n, u, _ in EBC_UNPUBLISHED},
            },
        },
        "G-LOC": {
            "url": GLOC_LIST_URL,
            "compounds": dict(GLOC_PAGE),
        },
    }
    return files


# ------------------------------------------------------------------ charts

EBC_CHARTS = [
    # compound, page index (0-based), title prefix
    ("SR-11", 3, "SR-11 Friction Coefficient"),
    ("SR-21", 3, "SR-21 Friction Coefficient"),
    ("RP-1", 4, "RP-1 Friction Coefficient"),
    ("RP-X", 4, "RP-X Friction Coefficient"),
    ("Bluestuff NDX", 5, "Bluestuff NDX Coefficient"),
    ("Bluestuff B", 5, "Bluestuff B Coefficient"),
]
EBC_RED = (0.93, 0.111, 0.141)
EBC_GRID = (0.427, 0.433, 0.442)

FERODO_PAGE_LABEL = "41"
FERODO_AXIS = (0.527, 0.527, 0.527)
FERODO_GLYPH = (0.103, 0.092, 0.112)
FERODO_X = [100, 200, 300, 400, 500, 600, 700, 800]
FERODO_Y = [0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60]
FERODO_CURVES = [
    # compound, fill colour of the curve outline (matches its legend swatch)
    ("DS3.12", (0.955, 0.582, 0.022)),
    ("DSUNO", (0.894, 0.166, 0.137)),
    ("DS1.11", (0.264, 0.683, 0.352)),
    ("DS3000", (0.007, 0.008, 0.011)),
    ("FER4003", (0.084, 0.44, 0.716)),
    ("DS2500", (0.405, 0.229, 0.553)),
    ("DS Performance", (0.654, 0.649, 0.65)),
]

HAWK_COMPOUNDS = ["Black", "Blue 9012", "DR-97", "DTC-30", "DTC-50", "DTC-60",
                  "DTC-70", "DTC-80", "ER-1", "HT-10", "HPX", "HP+"]


def extract_ebc(report):
    doc = pymupdf.open(FIX / "ebc-racing-2025.pdf")
    out = {}
    for name, pidx, title in EBC_CHARTS:
        tr = ebc_vector_chart(doc[pidx], title, EBC_RED, EBC_GRID)
        labels = tr.notes["x_labels"]
        pts, span = sample(tr, [int(v) for v in labels])
        report.append(f"EBC {name}: page {pidx + 1}, stroke {tr.notes['stroke_pt']} pt = "
                      f"{tr.width_mu * 1000:.2f} milli, drawn {tr.t0:.1f}..{tr.t1:.1f} C, "
                      f"vertices at {tr.notes['vertex_temps']}, lin.dev {max_linear_dev(tr, pts)}")
        out[name] = (tr, pts, span, pidx + 1)
    return out


def extract_ferodo(report):
    doc = pymupdf.open(FIX / "gieffe-ferodo-2020.pdf")
    page = [p for p in doc if p.get_label() == FERODO_PAGE_LABEL][0]
    xaxis, yaxis, bars, ticks = gieffe_axes(page, FERODO_AXIS, FERODO_X, FERODO_Y)
    nx, ny, xoff, yoff, _ = gieffe_label_groups(page, FERODO_GLYPH, ticks, bars)
    if nx != len(FERODO_X) or ny != len(FERODO_Y):
        raise RuntimeError(f"Ferodo label groups {nx}/{ny} do not match ticks/gridlines")
    report.append(f"Ferodo axes: {len(ticks)} x ticks {[round(t, 2) for t in ticks]}, "
                  f"{len(bars)} gridlines; label-group offsets x {max(map(abs, xoff)):.2f} pt, "
                  f"y {max(map(abs, yoff)):.2f} pt")
    out = {}
    for name, rgb in FERODO_CURVES:
        tr = gieffe_curve(page, rgb, xaxis, yaxis)
        pts, span = sample(tr, 25)
        report.append(f"Ferodo {name}: stroke {tr.notes['stroke_pt']} pt = {tr.width_mu * 1000:.2f} milli, "
                      f"drawn {tr.notes['drawn_span']} C, {len(pts)} pts, lin.dev {max_linear_dev(tr, pts)}")
        out[name] = (tr, pts, span)
    return out


def raster_axes_rpx(img):
    H, W, _ = img.shape
    rows = gridline_rows(img, 350, 2380, 200, 1400, lo=45, hi=140, frac=0.5)
    if len(rows) != 8:
        raise RuntimeError(f"RP-X chart: {len(rows)} gridlines, expected 8 (0..0.7)")
    yvals = [0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0]
    yres = Axis([(rows[0], 0.7), (rows[-1], 0.0)]).residuals(zip(rows, yvals))
    # each value is read between its two neighbouring gridlines (the top
    # gridline is not evenly spaced, as in the vector chart)
    yaxis = Axis(zip(rows, yvals))
    blobs = label_blobs(img, "x", 1335, 1395, 300, 2400, gap=20)
    if len(blobs) != 9:
        raise RuntimeError(f"RP-X chart: {len(blobs)} x labels, expected 9 (0..800)")
    cx = [b[0] for b in blobs]
    xaxis = Axis([(cx[0], 0), (cx[-1], 800)])
    xres = xaxis.residuals(zip(cx, range(0, 900, 100)))
    return xaxis, yaxis, rows, cx, xres, yres


def extract_rpx_colour(report):
    img = load_rgb(FIX / "ebc-rpx-chart.jpg")
    xaxis, yaxis, rows, cx, xres, yres = raster_axes_rpx(img)
    plot = (int(cx[0]) - 60, int(rows[0]) - 20, int(cx[-1]) + 60, int(rows[-1]) - 3)
    tr = colour_track(img, (237, 28, 36), plot, xaxis, yaxis, tol=90, bg=plot_bg(img, plot))
    pts, span = sample(tr, 100)
    report.append(f"RP-X colour: width {tr.notes['width_px']} px = {tr.width_mu * 1000:.2f} milli, "
                  f"drawn {tr.notes['drawn_span']} C, x residuals {xres}, y residuals {yres}")
    return tr, pts, span


def hawk_axes(img, which):
    H, W, _ = img.shape
    sc = W / 1024
    if which == "combined":
        rows = gridline_rows(img, int(110 * sc), int(940 * sc), int(120 * sc), int(640 * sc))
        lab = label_blobs(img, "y", int(55 * sc), int(100 * sc), int(120 * sc), int(640 * sc), gap=int(5 * sc))
        xl = label_blobs(img, "x", int(645 * sc), int(670 * sc), int(100 * sc), int(960 * sc), gap=int(8 * sc))
    else:
        rows = gridline_rows(img, int(110 * sc), int(940 * sc), int(120 * sc), int(640 * sc))
        lab = label_blobs(img, "y", int(55 * sc), int(100 * sc), int(150 * sc), int(600 * sc), gap=int(5 * sc))
        xl = label_blobs(img, "x", int(618 * sc), int(642 * sc), int(100 * sc), int(960 * sc), gap=int(8 * sc))
    ylab = [b[0] for b in lab]
    yvals = [0.75, 0.65, 0.55, 0.45, 0.35, 0.25, 0.15, 0.05]
    if len(ylab) != len(yvals):
        raise RuntimeError(f"Hawk {which}: {len(ylab)} y labels {ylab}")
    # each label's gridline is the nearest detected row; use it when one is close
    ypairs = []
    for y, v in zip(ylab, yvals):
        near = [r for r in rows if abs(r - y) < 6 * sc / 5]
        ypairs.append((near[0] if near else y, v))
    xcent = [b[0] for b in xl]
    xvals = list(range(100, 1800, 100))
    if len(xcent) != len(xvals):
        raise RuntimeError(f"Hawk {which}: {len(xcent)} x labels")
    return ypairs, list(zip(xcent, xvals)), rows


HAWK_BG = (18, 18, 18)


def hawk_legend_colours(img):
    H, W, _ = img.shape
    sc = W / 1024
    cols = {}
    for i, name in enumerate(HAWK_COMPOUNDS):
        ysm = 368 + i * 21.9
        y0, y1 = int((ysm - 8) * sc), int((ysm + 8) * sc)
        x0, x1 = int(782 * sc), int(832 * sc)
        sub = img[y0:y1, x0:x1]
        rowm = (sub.max(2) > 70).mean(1)
        rows = np.where(rowm > 0.8)[0]
        if len(rows) < 6:
            raise RuntimeError(f"legend swatch for {name} not found")
        core = sub[rows[2:-2]].reshape(-1, 3)
        cols[name] = tuple(float(v) for v in np.median(core, 0))
    return cols


def extract_hawk(report, xcal):
    img = load_rgb(FIX / "hawk-motorsports-rev3.jpg")
    H, W, _ = img.shape
    sc = W / 1024
    ypairs, xpairs, rows = hawk_axes(img, "combined")
    yaxis = Axis([ypairs[0], ypairs[-1]])
    if xcal == "two":
        xaxis = Axis([xpairs[0], xpairs[-1]])
    else:
        xaxis = Axis(xpairs)
    report.append(f"Hawk axes ({xcal}): y residuals {yaxis.residuals(ypairs)}, "
                  f"x label residuals vs two-tick line {Axis([xpairs[0], xpairs[-1]]).residuals(xpairs)}")
    colours = hawk_legend_colours(img)
    legend_box = (int(758 * sc), int(352 * sc), int(980 * sc), int(595 * sc))
    plot = (int(xpairs[0][0]) - 40, int(rows[0]) - 10, int(xpairs[-1][0]) + 60, int(3142 - 4))
    bg = plot_bg(img, plot)
    out = {}
    for name in HAWK_COMPOUNDS:
        rgb = colours[name]
        others = [np.array(colours[o]) for o in HAWK_COMPOUNDS if o != name]
        sep = min(float(np.linalg.norm(np.array(rgb) - o)) for o in others)
        tol = HAWK_TOL.get(name, min(40.0, 0.45 * sep))
        tr = colour_track(img, rgb, plot, xaxis, yaxis, tol=tol, exclude=[legend_box],
                          bg=bg, seed=HAWK_SEEDS.get(name))
        pts, span = sample(tr, 50)
        pts = refine(tr, pts)
        report.append(f"Hawk {name}: rgb {tuple(round(c) for c in rgb)} width {tr.notes['width_px']} px = "
                      f"{tr.width_mu * 1000:.2f} milli, drawn {tr.notes['drawn_span']} F, gaps {tr.notes['gaps']}, "
                      f"tol {tol:.0f}, partial {tr.notes['partial_cols']}, {len(pts)} pts, lin.dev {max_linear_dev(tr, pts)}")
        out[name] = (tr, pts, span)
    overlay(FIX / "hawk-motorsports-rev3.jpg", [v[1] for v in out.values()], xaxis, yaxis,
            FIX / "render" / "overlay-hawk.png")
    return out


# Seeds (full-res pixel on the line, read from the chart) pick the right
# component where a colour also appears elsewhere; tolerances separate the
# close colour pairs (two greys, two blues, two greens, orange/yellow).
HAWK_SEEDS = {}
HAWK_TOL = {}


def extract_dtc60_single(report):
    img = load_rgb(FIX / "hawk-dtc60-single.jpg")
    ypairs, xpairs, rows = hawk_axes(img, "single")
    yaxis = Axis(ypairs)
    xaxis = Axis([xpairs[0], xpairs[-1]])
    report.append(f"DTC-60 single axes: y residuals {yaxis.residuals(ypairs)}, "
                  f"x residuals {xaxis.residuals(xpairs)}")
    H, W, _ = img.shape
    sc = W / 1024
    plot = (int(xpairs[0][0]) - 20, int(140 * sc), int(xpairs[-1][0]) + 20, int(560 * sc))
    legend = (int(740 * sc), int(550 * sc), int(900 * sc), int(585 * sc))
    tr = colour_track(img, DTC60_SINGLE_RGB, plot, xaxis, yaxis, tol=DTC60_SINGLE_TOL,
                      exclude=[legend], bg=plot_bg(img, plot))
    pts, span = sample(tr, 100)
    report.append(f"DTC-60 single: width {tr.notes['width_px']} px = {tr.width_mu * 1000:.2f} milli, "
                  f"drawn {tr.notes['drawn_span']} F")
    return tr, pts, span


DTC60_SINGLE_RGB = (110, 220, 40)
DTC60_SINGLE_TOL = 70


# --------------------------------------------------------------- spidergrams

SPIDER_URL = "https://www.ebcbrakes.com/wp-content/uploads/2021/06/"
# Axes clockwise from the top, as printed on every EBC web spidergram (names
# read off the charts; the same seven on all of them).
RADAR_AXES = [("Cold Bite", "cold_bite"), ("Average Mu", "average_mu"),
              ("Fade Resistance (Once Bedded)", "fade"), ("Low Noise", "noise"),
              ("Bed in Speed", "bed_in"), ("Wear Life", "wear_life"), ("Low Dust", "dust")]
RADAR_KEYS = ("cold_bite", "average_mu", "fade", "wear_life", "bed_in", "noise", "dust")
SPIDER_BADGE = (93, 94, 96)
SPIDER_RINGS = 10
# compound, fixture, chart file on EBC's site, chart title as printed (a logo,
# read by eye). A chart is used only if its title names the compound.
EBC_SPIDERS = [
    ("RP-X", "rp-x.jpg", "Spidergrams_2023_RPX.jpg", "RP-X Series"),
    ("RP-1", "rp-1.jpg", "Spidergrams_2023_RP1.jpg", "RP-1 Series"),
    ("Redstuff", "redstuff.jpg", "Spidergrams_November_2022_Redstuff.jpg", "Red Stuff"),
    ("Greenstuff", "greenstuff.jpg", "Spidergrams_November_2022_Green-stuff-1.jpg", "Green Stuff"),
    ("Yellowstuff", "yellowstuff.jpg", "Spidergrams_November_2022_Yellowstuff.jpg", "Yellow Stuff"),
    ("Ultimax2", "ultimax2.jpg", "Spidergrams_2023_Ultimax.jpg", "Ultimax 2"),
    ("Extra Duty", "extra-duty-elite.jpg", "Spidergrams_November_2022_Elite.jpg", "Elite by EBC Brakes"),
]
# Catalogue page 7 spidergrams, by the series logo above each (read by eye).
EBC_CAT_SPIDER_PAGE = 7
EBC_CAT_SPIDERS = ["SR-11", "SR-21", "RP-1", "RP-X", "Bluestuff NDX", "Bluestuff B"]


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def spider_calibrate(img, badge=SPIDER_BADGE, tol=20):
    """Centre and ring spacing from the numbered badges 1..10 on the Cold Bite
    axis: badge n is centred on ring n, so a line through the badge centres
    gives ring 0 (the centre) and the px per ring."""
    from scipy import ndimage

    m = np.sqrt(((img - np.array(badge, float)) ** 2).sum(2)) < tol
    m = ndimage.binary_fill_holes(m)
    raw_lab, _ = ndimage.label(m)
    m = ndimage.binary_erosion(m, np.ones((3, 3)), iterations=3)
    lab, n = ndimage.label(m)
    if n == 0:
        raise RuntimeError("spidergram: no badge-coloured pixels")
    idx = range(1, n + 1)
    sizes = ndimage.sum(m, lab, idx)
    cents = ndimage.center_of_mass(m, lab, idx)
    blobs = [(c[1], c[0], i + 1) for i, (c, s) in enumerate(zip(cents, sizes)) if 40 <= s <= 1500]
    best = []
    for x, _, _ in blobs:
        col = [b for b in blobs if abs(b[0] - x) < 2]
        if len(col) > len(best):
            best = col
    if len(best) != SPIDER_RINGS:
        raise RuntimeError(f"spidergram: {len(best)} badges in a column, expected {SPIDER_RINGS}")
    best.sort(key=lambda b: -b[1])               # ring 1 is the lowest badge
    ys = np.array([b[1] for b in best])
    rings = np.arange(1, SPIDER_RINGS + 1)
    slope, y0 = np.polyfit(rings, ys, 1)
    res = ys - (y0 + slope * rings)
    cx = float(np.mean([b[0] for b in best]))
    # badge half-width from its un-eroded outline, to keep edge reads clear of it
    b1 = best[0]
    ys1, xs1 = np.nonzero(raw_lab == raw_lab[int(round(b1[1])), int(round(b1[0]))])
    half_w = (xs1.max() - xs1.min() + 1) / 2
    return cx, float(y0), float(-slope), float(np.abs(res).max()), float(half_w)


def spider_angles(n=len(RADAR_AXES)):
    """Screen angles (y down) of the axes, clockwise from straight up."""
    return [-math.pi / 2 + i * 2 * math.pi / n for i in range(n)]


SPIDER_SOLID = (2, 4, 6, 8, 10)     # the solid rings; odd rings are dashed


def _tls_line(P, tols=(4.0, 2.0, 1.0)):
    """Total-least-squares line through points, dropping outliers with a
    shrinking tolerance. Returns (point, unit direction, rms, kept)."""
    P = np.asarray(P, float)
    keep = np.ones(len(P), bool)
    for tol in tols:
        for _ in range(5):
            if keep.sum() < 6:
                raise RuntimeError("too few points on a ring edge")
            m = P[keep].mean(0)
            d = np.linalg.svd(P[keep] - m)[2][0]
            dist = np.abs((P - m) @ np.array([-d[1], d[0]]))
            new = dist <= tol
            if (new == keep).all():
                break
            keep = new
    return m, d, float(np.sqrt(np.mean(dist[keep] ** 2))), int(keep.sum())


def spider_ring_corners(img, c0, k0, n, lo=0.3, hi=0.7):
    """Corners of ring n: each of its seven edges is located on rays from the
    rough centre (the darkest point of the ring line on each ray, to a
    sub-pixel), a line is fitted to each edge, and neighbouring edges are
    intersected. Corners hidden under a badge or the fill are found too."""
    from scipy import ndimage

    val = img.max(2)
    angs = spider_angles()
    N, D = len(angs), 2 * math.pi / len(angs)
    step, side = 0.25, 12                    # samples; a line is darker than both sides 3 px away
    lines, rms = [], []
    for a0 in angs:
        mid = a0 + D / 2
        pts = []
        for phi in np.arange(a0 + lo * D, a0 + hi * D, math.radians(0.4)):
            rexp = n * k0 * math.cos(math.pi / N) / math.cos(phi - mid)
            rs = np.arange(rexp - 0.4 * k0 - side * step, rexp + 0.4 * k0 + side * step, step)
            v = ndimage.map_coordinates(val, [c0[1] + rs * math.sin(phi), c0[0] + rs * math.cos(phi)], order=1)
            dark = np.clip(np.minimum(v[:-2 * side], v[2 * side:]) - v[side:-side], 0, None)
            rs = rs[side:-side]
            i = int(np.argmax(dark))
            if dark[i] < 40:
                continue
            a, b = i, i
            while a > 0 and dark[a - 1] > dark[i] / 2:
                a -= 1
            while b < len(dark) - 1 and dark[b + 1] > dark[i] / 2:
                b += 1
            w = slice(a, b + 1)
            r = float((rs[w] * dark[w]).sum() / dark[w].sum())
            pts.append((c0[0] + r * math.cos(phi), c0[1] + r * math.sin(phi)))
        m, d, e, _ = _tls_line(pts)
        lines.append((m, d))
        rms.append(e)
    out = []
    for i in range(N):
        (m1, d1), (m2, d2) = lines[(i - 1) % N], lines[i]
        t = np.linalg.solve(np.array([d1, -d2]).T, m2 - m1)
        out.append(m1 + t[0] * d1)
    return np.array(out), max(rms)


def spider_axes(img, c0, k0, max_resid=1.0, max_turn=2.0):
    """Per-axis calibration: the corners of the solid rings on each axis lie on
    a straight line at even spacing, ring n at origin + n * step. Each axis
    gets its own origin and step (the chart's rings are not exactly concentric,
    so one centre for all axes is off by up to a few px)."""
    C, edge_rms = {}, 0.0
    for n in SPIDER_SOLID:
        C[n], e = spider_ring_corners(img, c0, k0, n)
        edge_rms = max(edge_rms, e)
    ns = np.array(SPIDER_SOLID, float)
    A = np.vstack([np.ones_like(ns), ns]).T
    axes = []
    for i, a in enumerate(spider_angles()):
        P = np.array([C[n][i] for n in SPIDER_SOLID])
        (p0, s), *_ = np.linalg.lstsq(A, P, rcond=None)
        resid = float(np.hypot(*(P - A @ np.array([p0, s])).T).max())
        k = float(np.hypot(*s))
        turn = math.degrees(abs((math.atan2(s[1], s[0]) - a + math.pi) % (2 * math.pi) - math.pi))
        if resid > max_resid or turn > max_turn or abs(k / k0 - 1) > 0.03:
            raise RuntimeError(f"spidergram axis {RADAR_AXES[i][0]}: ring corners off a straight even "
                               f"scale (resid {resid:.2f} px, {turn:.2f} deg off, {k:.2f} px/ring vs {k0:.2f})")
        axes.append({"origin": p0, "unit": s / k, "k": k, "resid": resid})
    return axes, edge_rms


def spider_fill(img, cx, cy, k, badge=SPIDER_BADGE):
    """The polygon's fill colour: the commonest colour inside ring 10 that is
    not white, not a dark line and not a badge."""
    H, W, _ = img.shape
    yy, xx = np.mgrid[0:H, 0:W]
    disc = np.hypot(xx - cx, yy - cy) < SPIDER_RINGS * k
    px = img[disc]
    keep = (px.min(1) < 235) & (px.max(1) > 70) & (np.sqrt(((px - np.array(badge, float)) ** 2).sum(1)) > 25)
    px = px[keep]
    q = (px // 8).astype(int)
    vals, counts = np.unique(q, axis=0, return_counts=True)
    mode = vals[np.argmax(counts)] * 8 + 4
    near = px[np.sqrt(((px - mode) ** 2).sum(1)) < 16]
    return tuple(float(v) for v in np.median(near, 0))


def spider_mask(img, fill, tol=30):
    """Fill-coloured pixels, with the chart's lines drawn over the fill closed
    up and thin line antialiasing outside it opened away; the largest piece,
    holes (badges, digits) filled."""
    from scipy import ndimage

    m = np.sqrt(((img - np.array(fill, float)) ** 2).sum(2)) < tol
    m = ndimage.binary_closing(m, np.ones((3, 3)), iterations=2)
    m = ndimage.binary_opening(m, np.ones((3, 3)), iterations=2)
    lab, n = ndimage.label(m)
    if n == 0:
        raise RuntimeError(f"spidergram: no fill of colour {fill}")
    sizes = ndimage.sum(m, lab, range(1, n + 1))
    return ndimage.binary_fill_holes(lab == int(np.argmax(sizes)) + 1)


def _outermost(mask, ox, oy, ux, uy, vx, vy, v, umax, step=0.25):
    """Largest u with the mask set at origin + u*(ux, uy) + v*(vx, vy)."""
    H, W = mask.shape
    us = np.arange(0, umax, step)
    xs = np.rint(ox + us * ux + v * vx).astype(int)
    ys = np.rint(oy + us * uy + v * vy).astype(int)
    ok = (xs >= 0) & (xs < W) & (ys >= 0) & (ys < H)
    hit = np.zeros(len(us), bool)
    hit[ok] = mask[ys[ok], xs[ok]]
    if not hit.any():
        return None
    return float(us[np.nonzero(hit)[0][-1]])


def _robust_line(vs, us, drop=1.5):
    vs, us = np.array(vs, float), np.array(us, float)
    keep = np.ones(len(vs), bool)
    for _ in range(3):
        if keep.sum() < 4:
            raise RuntimeError("too few edge points")
        b, a = np.polyfit(vs[keep], us[keep], 1)
        r = np.abs(us - (a + b * vs))
        new = r <= drop
        if (new == keep).all():
            break
        keep = new
    return a, b, float(np.sqrt(np.mean(r[keep] ** 2))), int(keep.sum())


def spider_read(img):
    """Read the seven vertices of an EBC spidergram, in rings (not rounded).

    Calibration: the badges give a rough centre and ring spacing, then each
    axis is calibrated from its own solid-ring corners (spider_axes). Reading:
    for each axis, the fill's outer edge is found on lines parallel to the
    axis at small offsets either side of it; a straight line is fitted to the
    edge on each side (the polygon edges to the two neighbouring vertices)
    and evaluated on the axis. That reads a vertex even where a badge or a
    ring line is drawn on top of it. Returns (scores, info)."""
    cx, cy, k0, badge_res, half_w = spider_calibrate(img)
    axes, edge_rms = spider_axes(img, (cx, cy), k0)
    fill = spider_fill(img, cx, cy, k0)
    mask = spider_mask(img, fill)
    frames = []
    for ax in axes:
        (ox, oy), (ux, uy) = ax["origin"], ax["unit"]
        frames.append((ox, oy, ux, uy, -uy, ux, ax["k"]))
    on_axis = []
    for ox, oy, ux, uy, vx, vy, k in frames:
        u = _outermost(mask, ox, oy, ux, uy, vx, vy, 0, (SPIDER_RINGS + 0.6) * k)
        on_axis.append((u or k) / k)
    n = len(frames)
    scores, fits = [], []
    for i, (ox, oy, ux, uy, vx, vy, k) in enumerate(frames):
        nb = min(on_axis[(i - 1) % n], on_axis[(i + 1) % n])
        # stay well inside the edges to the neighbouring vertices
        vmax = min(30.0, max(8.0, 0.3 * math.sin(2 * math.pi / n) * nb * k))
        v0 = half_w + 3 if i == 0 else 3.0
        vmax = max(vmax, v0 + 5)
        side = {}
        for sgn in (-1, 1):
            vs, us = [], []
            for v in np.arange(v0, vmax + 0.01, 0.5):
                u = _outermost(mask, ox, oy, ux, uy, vx, vy, sgn * v, (SPIDER_RINGS + 0.6) * k)
                if u is not None:
                    vs.append(sgn * v)
                    us.append(u)
            side[sgn] = _robust_line(vs, us)
        a1, a2 = side[-1][0], side[1][0]
        scores.append((a1 + a2) / 2 / k)
        fits.append({"axis": RADAR_AXES[i][0], "sides_px": round(abs(a1 - a2), 2),
                     "rms_px": round(max(side[-1][2], side[1][2]), 2),
                     "on_axis": round(on_axis[i], 2)})
    info = {"centre": (round(cx, 2), round(cy, 2)), "px_per_ring": round(k0, 3),
            "badge_res_px": round(badge_res, 2), "ring_resid_px": round(max(a["resid"] for a in axes), 2),
            "edge_rms_px": round(edge_rms, 2), "fill": tuple(round(c) for c in fill), "fits": fits,
            "frames": frames}
    return scores, info


def spider_radar(scores, url, tol=0.25):
    """Integer scores when every vertex is within `tol` of an integer ring
    1..10, else (None, reason). Never rounds a vertex that is off a ring."""
    off = []
    for (name, _), s in zip(RADAR_AXES, scores):
        r = round(s)
        if abs(s - r) > tol or not 1 <= r <= SPIDER_RINGS:
            off.append(f"{name} at {s:.2f} rings")
    if off:
        return None, ("vertex not within a quarter ring of an integer ring 1-10: " + ", ".join(off))
    by_key = {key: int(round(s)) for (_, key), s in zip(RADAR_AXES, scores)}
    out = {key: by_key[key] for key in RADAR_KEYS}
    out["url"] = url
    return out, None


def spider_overlay(src, img_scores, info, out):
    im = Image.open(src).convert("RGB")
    dr = ImageDraw.Draw(im)
    for (ox, oy, ux, uy, _, _, k), s in zip(info["frames"], img_scores):
        x, y = ox + s * k * ux, oy + s * k * uy
        dr.ellipse([x - 5, y - 5, x + 5, y + 5], outline=(0, 160, 255), width=2)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)


def catalogue_spider_axes():
    """Axis names printed on catalogue page 7's spidergrams (text layer)."""
    page = pymupdf.open(FIX / "ebc-racing-2025.pdf")[EBC_CAT_SPIDER_PAGE - 1]
    words = [t for t, _ in _spans(page)]
    return {name for name in ("Cold Bite", "Average Mu", "Fade", "Low Noise", "Bed in Speed",
                              "Wear Life", "Low Dust", "Control") if name in words}


def extract_radar(report):
    """(compound, radar or None, note or None) for every EBC spidergram."""
    out = []
    for name, fixture, chart, title in EBC_SPIDERS:
        url = SPIDER_URL + chart
        if _norm(name) not in _norm(title):
            note = (f"EBC's {name} page shows a spidergram titled '{title}' ({url}), not {name}, "
                    "so no radar is recorded.")
            report.append(f"radar {name}: skipped, chart title {title!r}")
            out.append((name, None, note))
            continue
        img = load_rgb(FIX / "spider" / fixture)
        scores, info = spider_read(img)
        radar, why = spider_radar(scores, url)
        spider_overlay(FIX / "spider" / fixture, scores, info, FIX / "render" / f"spider-{slug(name)}.png")
        dev = max(abs(s - round(s)) for s in scores)
        report.append(f"radar {name}: badges {info['px_per_ring']} px/ring (residual {info['badge_res_px']} px), "
                      f"ring corners off-line {info['ring_resid_px']} px, ring edge rms {info['edge_rms_px']} px, "
                      f"fill {info['fill']}, rings "
                      + " ".join(f"{f['axis'].split(' (')[0]}={s:.2f}" for f, s in zip(info["fits"], scores))
                      + f", max side gap {max(f['sides_px'] for f in info['fits'])} px, "
                      f"max rms {max(f['rms_px'] for f in info['fits'])} px")
        if radar:
            out.append((name, radar, (
                f"Radar scores read off EBC's spidergram titled '{title}' by scripts/extract.py from the "
                f"chart's ring corners and fill edges (every vertex within {math.ceil(dev * 100) / 100:.2f} "
                "ring of a whole ring); the title was matched by eye.")))
        else:
            report.append(f"radar {name}: left out, {why}")
            out.append((name, None, f"No radar recorded: EBC's spidergram ({url}) has a {why}."))
    axes = catalogue_spider_axes()
    if "Low Dust" not in axes:
        page_url = EBC_PDF_P + str(EBC_CAT_SPIDER_PAGE)
        web = {n for n, _, _, _ in EBC_SPIDERS}
        for name in EBC_CAT_SPIDERS:
            if name in web:
                continue
            note = (f"EBC's only spidergram for {name} (racing catalogue page {EBC_CAT_SPIDER_PAGE}, {page_url}) "
                    "has a 'Control' axis in place of 'Low Dust', so no radar is recorded.")
            report.append(f"radar {name}: catalogue page {EBC_CAT_SPIDER_PAGE} axes {sorted(axes)}, no Low Dust; left out")
            out.append((name, None, note))
    return out


def add_note(obj, text):
    note = obj.get("note")
    if not note:
        obj["note"] = text
    elif text not in note:
        obj["note"] = note + " " + text


def run(dry, xcal="labels", only=None):
    load_claims()
    report = []
    files = {}
    if not only or "ebc" in only:
        for name, (tr, pts, span, page) in extract_ebc(report).items():
            src = {"url": EBC_PDF_URL, "page": page, "chart_version": "Racing catalogue issue 902, 2025"}
            files[ROOT / "data/pads/ebc" / f"{slug(name)}.json"] = pad_json(
                "EBC", name, "C", tr, pts, span, src, EBC_CLAIMS.get(name, []), "vector")
    if not only or "ferodo" in only:
        for name, (tr, pts, span) in extract_ferodo(report).items():
            src = {"url": GIEFFE_URL, "page": 41, "chart_version": "Gieffe Racing pad compounds 2020, Mu Vs Temperature"}
            files[ROOT / "data/pads/ferodo" / f"{slug(name)}.json"] = pad_json(
                "Ferodo", name, "C", tr, pts, span, src, FERODO_CLAIMS.get(name, []), "vector")
    if not only or "rpx" in only:
        tr, pts, span = extract_rpx_colour(report)
        files[ROOT / "tests/reference/rpx-colour.json"] = {
            "compound": "RP-X", "brand": "EBC", "temp_unit": "C", "method": "colour",
            "url": RPX_JPG_URL, "retrieved": RETRIEVED, "span": span,
            "line_width_milli": math.ceil(round(tr.width_mu * 1000, 6)),
            "points": pts,
            "note": "RP-X read by colour from EBC's raster web chart, independently of the "
                    "2025 catalogue vector chart; sampled every 100 C over the drawn span.",
        }
    if not only or "hawk" in only:
        for name, (tr, pts, span) in extract_hawk(report, xcal).items():
            src = {"url": HAWK_URL, "chart_version": "Rev-3", "page_url": HAWK_PAGE}
            files[ROOT / "data/pads/hawk" / f"{slug(name)}.json"] = pad_json(
                "Hawk", name, "F", tr, pts, span, src, HAWK_CLAIMS.get(name, []), "colour")
    if not only or "dtc60" in only:
        tr, pts, span = extract_dtc60_single(report)
        files[ROOT / "tests/reference/dtc60-single.json"] = {
            "compound": "DTC-60", "brand": "Hawk", "temp_unit": "F", "method": "colour",
            "url": DTC60_URL, "retrieved": RETRIEVED, "span": span,
            "line_width_milli": math.ceil(round(tr.width_mu * 1000, 6)),
            "points": pts,
            "note": "DTC-60 read by colour from Hawk's single-compound chart, sampled every 100 F.",
        }
    if not only or "listed" in only:
        files.update(listed_files())
    if not only or "radar" in only:
        listed = None
        for name, radar, note in extract_radar(report):
            path = ROOT / "data/pads/ebc" / f"{slug(name)}.json"
            obj = files.get(path)
            if obj is None:
                # start from the generator's note, not one a previous radar run extended
                obj = json.loads(path.read_text())
                listed = listed or listed_files()
                obj.pop("note", None)
                if path in listed and listed[path].get("note"):
                    obj["note"] = listed[path]["note"]
            obj.pop("radar", None)
            if radar:
                obj["radar"] = radar
                report.append(f"radar {name}: " + ", ".join(f"{k} {radar[k]}" for k in RADAR_KEYS))
            if note:
                add_note(obj, note)
            files[path] = obj
    for line in report:
        print(line)
    for path, obj in files.items():
        if dry:
            print(path.relative_to(ROOT), json.dumps(obj.get("points")), obj.get("span"),
                  obj.get("uncertainty_milli", obj.get("line_width_milli")))
        else:
            write_json(path, obj)
            print("wrote", path.relative_to(ROOT))
    return 0


# ----------------------------------------------------------------- selftest

def selftest():
    tmp = Path(tempfile.mkdtemp(prefix="extract-selftest-"))
    ok = True

    # 1. raster: a known polyline on a dark chart with gridlines and labels
    W, H = 1200, 800
    im = Image.new("RGB", (W, H), (18, 18, 18))
    dr = ImageDraw.Draw(im)
    x_of = lambda t: 100 + t * 1.0          # 0..1000 deg -> x 100..1100
    y_of = lambda m: 700 - m * 1000.0       # mu 0..0.6 -> y 700..100
    for m in [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6]:
        dr.line([(80, y_of(m)), (1120, y_of(m))], fill=(77, 77, 77), width=3)
    truth = [(100, 0.42), (300, 0.50), (500, 0.55), (700, 0.53), (850, 0.47)]
    width = 9
    dr.line([(x_of(t), y_of(m)) for t, m in truth], fill=(237, 28, 36), width=width, joint="curve")
    path = tmp / "chart.png"
    im.save(path)
    img = load_rgb(path)
    rows = gridline_rows(img, 120, 1080, 50, 750, frac=0.5)
    yaxis = Axis([(rows[0], 0.6), (rows[-1], 0.0)])
    xaxis = Axis([(x_of(0), 0), (x_of(1000), 1000)])
    tr = colour_track(img, (237, 28, 36), (60, 60, 1140, 760), xaxis, yaxis, tol=60, bg=(18, 18, 18))
    pts, span = sample(tr, 50)
    errs = []
    for t, m in pts:
        errs.append(abs(m / 1000 - interp([a for a, _ in truth], [b for _, b in truth], t)))
    width_mu = tr.width_mu
    good = (max(errs) <= 0.003 and span == [100, 850]
            and abs(width_mu - width / 1000) <= 0.002)
    print(f"selftest raster: span {span}, max err {max(errs) * 1000:.1f} milli, "
          f"width {width_mu * 1000:.2f} milli (drawn {width}) -> {'ok' if good else 'FAIL'}")
    ok &= good

    # 2. vector: a stroked polyline with text tick labels and gridlines
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=300)
    title = "TEST Friction Coefficient vs. Temperature"
    page.insert_text((60, 40), title, fontsize=7)
    px = lambda t: 60 + t * 0.25            # 0..800 -> 60..260
    py = lambda m: 158 - m * 160.0          # 0..0.7 -> 158..46
    for i in range(8):
        m = i / 10
        page.draw_line((55, py(m)), (270, py(m)), color=EBC_GRID, width=0.45)
        page.insert_text((40, py(m) + 1.2), "0" if i == 0 else f"0.{i}", fontsize=3.6)
    for t in range(0, 900, 100):
        s = str(t)
        w = pymupdf.get_text_length(s, fontsize=3.6)
        page.insert_text((px(t) - w / 2, 165), s, fontsize=3.6)
    vtruth = [(0, 0.51), (100, 0.52), (200, 0.535), (300, 0.55), (400, 0.56), (500, 0.553), (600, 0.54)]
    shape = page.new_shape()
    shape.draw_polyline([(px(t), py(m)) for t, m in vtruth])
    shape.finish(color=EBC_RED, width=1.35, closePath=False)
    shape.commit()
    pdfp = tmp / "chart.pdf"
    doc.save(pdfp)
    page = pymupdf.open(pdfp)[0]
    tr = ebc_vector_chart(page, "TEST Friction", EBC_RED, EBC_GRID)
    pts, span = sample(tr, [int(v) for v in tr.notes["x_labels"]])
    verr = max(abs(m / 1000 - dict(vtruth)[t]) for t, m in pts)
    exp_w = 1.35 / 16.0 * 0.1
    good = span == [0, 600] and verr <= 0.0015 and abs(tr.width_mu - exp_w) < 1e-4
    print(f"selftest vector: span {span}, max err {verr * 1000:.1f} milli, "
          f"width {tr.width_mu * 1000:.2f} milli (expected {exp_w * 1000:.2f}) -> {'ok' if good else 'FAIL'}")
    ok &= good

    # 3. an early stop is kept: the raster curve above ends at 850, not 1000
    good = span != [0, 800]
    ok &= good

    # 4. spidergram: known scores on a synthetic EBC-style chart; a half-ring
    #    vertex must be left out, not rounded
    def spider_chart(scores, path, fill=(239, 57, 53)):
        cx, cy, k = 384.0, 450.0, 27.1
        angs = spider_angles()
        at = lambda r, a: (cx + r * k * math.cos(a), cy + r * k * math.sin(a))
        im = Image.new("RGB", (768, 768), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        dr.polygon([at(s, a) for s, a in zip(scores, angs)], fill=fill)
        for n in range(1, SPIDER_RINGS + 1):
            ring = [at(n, a) for a in angs] + [at(n, angs[0])]
            for p, q in zip(ring, ring[1:]):
                if n % 2 == 0:
                    dr.line([p, q], fill=(40, 40, 40), width=1)
                else:
                    L = math.dist(p, q)
                    for t in np.arange(0, L, 12):
                        t1 = min(t + 6, L)
                        dr.line([(p[0] + (q[0] - p[0]) * t / L, p[1] + (q[1] - p[1]) * t / L),
                                 (p[0] + (q[0] - p[0]) * t1 / L, p[1] + (q[1] - p[1]) * t1 / L)],
                                fill=(40, 40, 40), width=1)
        for n in range(1, SPIDER_RINGS + 1):
            bx, by = cx, cy - n * k + 2.5
            dr.polygon([(bx + 12 * math.cos(math.pi / 8 + j * math.pi / 4), by + 12 * math.sin(math.pi / 8 + j * math.pi / 4))
                        for j in range(8)], fill=SPIDER_BADGE)
            dr.rectangle([bx - 3, by - 5, bx + 3, by + 5], fill=(255, 255, 255))
        im.save(path)
        return load_rgb(path)

    truth = [8, 6, 9, 3, 10, 5, 7]
    got, _ = spider_read(spider_chart(truth, tmp / "spider.png"))
    radar, why = spider_radar(got, "https://example.com/s.jpg")
    want = dict(zip([key for _, key in RADAR_AXES], truth))
    serr = max(abs(g - t) for g, t in zip(got, truth))
    good = radar is not None and all(radar[key] == want[key] for key in RADAR_KEYS) and serr <= 0.1
    print(f"selftest spidergram: read {[round(float(g), 2) for g in got]}, truth {truth}, max err {serr:.2f} ring "
          f"-> {'ok' if good else 'FAIL'}")
    ok &= good
    half = [8, 6, 6.5, 3, 10, 5, 7]
    got, _ = spider_read(spider_chart(half, tmp / "spider-half.png", fill=(128, 129, 133)))
    radar, why = spider_radar(got, "https://example.com/s.jpg")
    good = radar is None and "Fade Resistance" in (why or "")
    print(f"selftest spidergram half ring: read {[round(float(g), 2) for g in got]} -> "
          f"{'left out' if radar is None else 'ACCEPTED'} ({why}) -> {'ok' if good else 'FAIL'}")
    ok &= good
    print("selftest:", "ok" if ok else "FAIL", f"(fixtures in {tmp})")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="", help="comma list of ebc,ferodo,rpx,hawk,dtc60,listed,radar")
    ap.add_argument("--hawk-x", default="labels", choices=["labels", "two"],
                    help="Hawk combined chart x calibration: every label centre, or the 100/1700 labels only")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    only = set(x for x in a.only.split(",") if x)
    return run(a.dry_run, a.hawk_x, only)


if __name__ == "__main__":
    sys.exit(main())
