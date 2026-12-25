#!/usr/bin/env python3
"""Braking zones from Liam's Mission Raceway FIT recording (spec AC-5, plan T21, ruling R1).

Usage:
    GPFORGE_PYTHON=/path/to/python python3 scripts/telemetry.py data/raw/Mission.fit
    python3 scripts/telemetry.py --selftest

Deceleration comes from 1 Hz finite differences of the FIT record `enhanced_speed`
channel, which must first agree with the speed between consecutive raw fixes.
gpforge runs as a recorded cross-check only: its smoothed speed is compared with the
same fixes and the figures are written out, pass or fail. This method is fixed for
this release; using gpforge output for deceleration needs a new ruling.

gpforge is private and is never copied here: this script runs the CLI scripts of a
local clone as subprocesses. The clone is $GPFORGE_DIR, or ../gpforge next to this
repo. Its Python dependencies (requirements.txt, with filterpy 1.x) must be importable
by $GPFORGE_PYTHON, or by .venv/bin/python in this repo, or by the interpreter running
this script. That interpreter also reads the FIT speed channel (fitparse).

Only data/telemetry/mission-raceway.json is meant to be committed. It holds no
coordinates and no timestamps; the smoothed trace goes to gitignored data/smoothed/.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Mission Raceway Park, 49.125455, -122.324996, from Wikipedia (MediaWiki coordinates API).
TRACK_SOURCE_URL = "https://en.wikipedia.org/wiki/Mission_Raceway_Park"
TRACK_LAT, TRACK_LON = 49.125455, -122.324996
LAT_BOX = (49.115455, 49.135455)  # +/- 0.010 deg
LON_BOX = (-122.339996, -122.309996)  # +/- 0.015 deg

# Spec Context: the copy of Liam's recording at data/raw/Mission.fit.
MISSION_FIT_SIZE = 59727
MISSION_FIT_HEADER = bytes.fromhex("0e20ce523fe900002e464954")

MAX_SPEED_SETTING_MS = 80
# gpforge's runner.ts uses 2.5 m for Garmin and watch devices; Mission.fit is from a Garmin watch.
DEVICE_ACCURACY_M = 2.5

G = 9.80665
ZONE_MIN_DECEL_MILLI_G = 300
ZONE_MIN_DURATION_S = 1.5
ZONE_MIN_LOSS_KPH = 20.0
MIN_ZONES = 3
MAX_ZONE_INTERVAL_S = 2.0
MEASURED_MAX_RANGE_MILLI_G = (300, 2000)

METHOD = "fit_speed_channel_1hz"

# A speed series vs the speed between consecutive 1 s fixes.
SPEED_MEDIAN_TOL_MS = 2.0
SPEED_TOL_MS = 5.0
SPEED_MAX_OVER_FRACTION = 0.05

READ_FIT_SPEED = """
import calendar, json, sys
from fitparse import FitFile
out = []
for r in FitFile(sys.argv[1]).get_messages("record"):
    ts, v = r.get_value("timestamp"), r.get_value("enhanced_speed")
    if ts is not None and v is not None:
        out.append([calendar.timegm(ts.utctimetuple()), float(v)])
print(json.dumps(out))
"""

BANNED_KEYS = frozenset({"lat", "lon", "lng", "latitude", "longitude", "timestamp", "time"})

EXIT_GUARD = 3


class Fail(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def gpforge_dir() -> Path:
    return Path(os.environ.get("GPFORGE_DIR") or REPO.parent / "gpforge").resolve()


def gpforge_python() -> str:
    explicit = os.environ.get("GPFORGE_PYTHON")
    if explicit:
        return explicit
    venv = REPO / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def check_gpforge_python() -> str:
    """filterpy 2.x breaks gpforge's UKF (non-positive-definite sigma-point Cholesky; its own tests fail)."""
    py = gpforge_python()
    proc = subprocess.run(
        [py, "-c", "import filterpy, numpy, fitparse; print(filterpy.__version__)"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if proc.returncode != 0:
        raise Fail(f"{py} lacks gpforge's requirements (python/requirements.txt); set GPFORGE_PYTHON: {proc.stderr.strip()}")
    version = proc.stdout.strip()
    if int(version.split(".")[0]) >= 2:
        raise Fail(f"{py} has filterpy {version}; gpforge needs filterpy 1.x (pip install filterpy==1.4.5, or set GPFORGE_PYTHON)")
    return version


def read_fit_speed(src: Path) -> list[tuple[float, float]]:
    """(UTC epoch seconds, enhanced_speed m/s) for every FIT record that has both."""
    proc = subprocess.run(
        [gpforge_python(), "-c", READ_FIT_SPEED, str(src)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if proc.returncode != 0:
        raise Fail(f"cannot read the FIT enhanced_speed channel: {proc.stderr.strip()}")
    return [(float(t), float(v)) for t, v in json.loads(proc.stdout)]


def run_gpforge(script: str, stdin: bytes, *args: str) -> dict:
    gp = gpforge_dir()
    path = gp / "python" / script
    if not path.is_file():
        raise Fail(f"gpforge script not found: {path} (set GPFORGE_DIR)")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(
        [gpforge_python(), str(path), *args],
        input=stdin,
        capture_output=True,
        cwd=str(gp / "python"),
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise Fail(f"gpforge {script} failed ({proc.returncode}): {proc.stderr.decode(errors='replace').strip()}")
    return json.loads(proc.stdout)


def gpforge_commit() -> str:
    gp = gpforge_dir()
    head = subprocess.run(["git", "-C", str(gp), "rev-parse", "HEAD"], capture_output=True, text=True)
    if head.returncode != 0:
        raise Fail(f"cannot read gpforge commit in {gp}: {head.stderr.strip()}")
    dirty = subprocess.run(
        ["git", "-C", str(gp), "status", "--porcelain", "--untracked-files=no", "--", "python"],
        capture_output=True,
        text=True,
    )
    if dirty.stdout.strip():
        raise Fail(f"gpforge python/ has local changes, so its commit would not describe the code run:\n{dirty.stdout}")
    return head.stdout.strip()


def find_banned_keys(obj, path: str = "$") -> list[str]:
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in BANNED_KEYS:
                hits.append(f"{path}.{k}")
            hits.extend(find_banned_keys(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.extend(find_banned_keys(v, f"{path}[{i}]"))
    return hits


def median_fix(fixes: list[tuple[float, float]]) -> tuple[float, float]:
    if not fixes:
        raise Fail("no GPS fixes in input", EXIT_GUARD)
    return statistics.median(f[0] for f in fixes), statistics.median(f[1] for f in fixes)


def check_gps_box(fixes: list[tuple[float, float]]) -> tuple[float, float]:
    lat, lon = median_fix(fixes)
    if not (LAT_BOX[0] <= lat <= LAT_BOX[1] and LON_BOX[0] <= lon <= LON_BOX[1]):
        raise Fail(
            f"GPS guard: median fix {lat:.6f}, {lon:.6f} is outside the Mission Raceway box "
            f"lat {LAT_BOX[0]}..{LAT_BOX[1]}, lon {LON_BOX[0]}..{LON_BOX[1]} ({TRACK_SOURCE_URL})",
            EXIT_GUARD,
        )
    return lat, lon


def copy_check(path: Path, data: bytes) -> None:
    if path.suffix.lower() != ".fit":
        return
    if data[8:12] != b".FIT":
        raise Fail(f"{path} is not a FIT file (no .FIT signature)")
    if path.name == "Mission.fit" and (len(data) != MISSION_FIT_SIZE or data[:12] != MISSION_FIT_HEADER):
        raise Fail(f"{path}: {len(data)} bytes, header {data[:12].hex()}; spec records {MISSION_FIT_SIZE} bytes, header {MISSION_FIT_HEADER.hex()}")


def to_seconds(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def ground_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def interpolate(times: list[float], values: list[float], t: float) -> float | None:
    if not times or t < times[0] or t > times[-1]:
        return None
    j = bisect.bisect_left(times, t)
    if times[j] == t:
        return values[j]
    t0, t1 = times[j - 1], times[j]
    return values[j - 1] + (values[j] - values[j - 1]) * (t - t0) / (t1 - t0)


def speed_agreement(times: list[float], speeds: list[float], fixes: list[tuple[float, float, float]]) -> dict:
    """Compare a speed series with the speed between consecutive 1 s fixes (t, lat, lon), at each pair's midpoint."""
    errors = []
    for (t0, la0, lo0), (t1, la1, lo1) in zip(fixes, fixes[1:]):
        if abs(t1 - t0 - 1.0) > 0.01:
            continue
        v = interpolate(times, speeds, (t0 + t1) / 2)
        if v is not None:
            errors.append(abs(v - ground_distance_m(la0, lo0, la1, lo1) / (t1 - t0)))
    if not errors:
        raise Fail("no 1 s fix pairs to check speed against")
    over = sum(e > SPEED_TOL_MS for e in errors)
    median = statistics.median(errors)
    return {
        "passed": median <= SPEED_MEDIAN_TOL_MS and over <= SPEED_MAX_OVER_FRACTION * len(errors),
        "median_error_ms": round(median, 2),
        "pairs_over_5_ms": over,
        "pairs_total": len(errors),
        "worst_error_ms": round(max(errors), 2),
    }


def describe(fig: dict) -> str:
    return (
        f"median error {fig['median_error_ms']} m/s, {fig['pairs_over_5_ms']} of {fig['pairs_total']} pairs "
        f"over {SPEED_TOL_MS:g} m/s, worst {fig['worst_error_ms']} m/s"
    )


def finite_differences(series: list[tuple[float, float]]) -> list[dict]:
    """1 Hz samples with accel over the interval to the previous sample; None across intervals > 2 s."""
    samples = [{"t": series[0][0], "speed": series[0][1], "accel": None}]
    for (t0, v0), (t1, v1) in zip(series, series[1:]):
        dt = t1 - t0
        samples.append({"t": t1, "speed": v1, "accel": (v1 - v0) / dt if dt <= MAX_ZONE_INTERVAL_S else None})
    return samples


def find_zones(samples: list[dict]) -> list[dict]:
    """Sample i's accel spans t[i-1]..t[i]; a None accel (long input interval) splits a run."""
    decel = [None if s["accel"] is None else -s["accel"] / G * 1000.0 for s in samples]

    def braking(k: int) -> bool:
        return decel[k] is not None and decel[k] >= ZONE_MIN_DECEL_MILLI_G

    zones = []
    i = 1
    while i < len(samples):
        if not braking(i):
            i += 1
            continue
        j = i
        while j + 1 < len(samples) and braking(j + 1):
            j += 1
        entry_kph = samples[i - 1]["speed"] * 3.6
        exit_kph = samples[j]["speed"] * 3.6
        duration = samples[j]["t"] - samples[i - 1]["t"]
        if duration >= ZONE_MIN_DURATION_S and entry_kph - exit_kph >= ZONE_MIN_LOSS_KPH:
            run = decel[i : j + 1]
            zones.append(
                {
                    "n": len(zones) + 1,
                    "entry_kph": round(entry_kph, 1),
                    "exit_kph": round(exit_kph, 1),
                    "peak_decel_milli_g": int(round(max(run))),
                    "sustained_decel_milli_g": int(round(statistics.median(run))),
                    "duration_s": round(duration, 1),
                }
            )
        i = j + 1
    return zones


def process(src: Path, out_dir: Path, smoothed_dir: Path) -> dict:
    data = src.read_bytes()
    copy_check(src, data)
    sha = hashlib.sha256(data).hexdigest()

    parsed = run_gpforge("parse_gps_cli.py", data, src.suffix.lower())
    raw = [p for p in parsed["points"] if p.get("timestamp")]
    check_gps_box([(p["lat"], p["lon"]) for p in raw])
    filterpy_version = check_gpforge_python()

    t_abs = [to_seconds(p["timestamp"]) for p in raw]
    if any(b <= a for a, b in zip(t_abs, t_abs[1:])):
        raise Fail("input timestamps are not strictly increasing")
    fixes = [(t, p["lat"], p["lon"]) for t, p in zip(t_abs, raw)]

    # Deceleration source: the FIT enhanced_speed channel, checked against the raw fixes.
    channel = read_fit_speed(src)
    if len(channel) < 2 or any(b[0] <= a[0] for a, b in zip(channel, channel[1:])):
        raise Fail("FIT enhanced_speed channel is missing or its times are not strictly increasing")
    ch_times, ch_speeds = [c[0] for c in channel], [c[1] for c in channel]
    channel_check = speed_agreement(ch_times, ch_speeds, fixes)
    if not channel_check["passed"]:
        raise Fail(f"FIT enhanced_speed disagrees with the raw fixes: {describe(channel_check)}")
    intervals = [b - a for a, b in zip(ch_times, ch_times[1:])]
    sample_rate_hz = round(1.0 / statistics.median(intervals), 3)
    long_intervals = sum(iv > MAX_ZONE_INTERVAL_S for iv in intervals)
    recorded_max = max(ch_speeds)

    # gpforge cross-check: recorded, never used for deceleration.
    commit = gpforge_commit()
    settings = {"maxSpeedMs": MAX_SPEED_SETTING_MS}
    payload = {
        "name": src.stem,
        "devices": [
            {
                "id": "dev-1",
                "device": "garmin",
                "name": src.name,
                "accuracy": DEVICE_ACCURACY_M,
                "points": [
                    {"t": t - t_abs[0], "lat": p["lat"], "lon": p["lon"], "ele": float(p.get("elevation") or 0)}
                    for t, p in zip(t_abs, raw)
                ],
            }
        ],
        "settings": settings,
    }
    fused = run_gpforge("fusion_cli.py", json.dumps(payload).encode())
    samples = fused["points"]

    smoothed_dir.mkdir(parents=True, exist_ok=True)
    smoothed_path = smoothed_dir / f"{src.stem.lower()}.gpforge.json"
    smoothed_path.write_text(
        json.dumps({"gpforge_commit": commit, "settings": settings, "stats": fused["stats"], "points": samples})
    )

    gp_times = [t_abs[0] + s["t"] for s in samples]
    crosscheck = speed_agreement(gp_times, [s["speed"] for s in samples], fixes)
    crosscheck["smoothed_max_speed_ms"] = round(max(s["speed"] for s in samples), 2)
    crosscheck["recorded_max_speed_ms"] = round(recorded_max, 2)
    crosscheck["filterpy_version"] = filterpy_version
    print(f"gpforge cross-check ({'pass' if crosscheck['passed'] else 'FAIL'}): {describe(crosscheck)}", file=sys.stderr)
    print(f"FIT enhanced_speed check (pass): {describe(channel_check)}", file=sys.stderr)

    zones = find_zones(finite_differences(channel))
    for z in zones:
        print(
            f"zone {z['n']}: {z['entry_kph']}->{z['exit_kph']} kph, peak {z['peak_decel_milli_g']} mg, "
            f"median {z['sustained_decel_milli_g']} mg, {z['duration_s']} s",
            file=sys.stderr,
        )
    if len(zones) < MIN_ZONES:
        raise Fail(f"only {len(zones)} braking zones found; at least {MIN_ZONES} required")
    measured_max = max(z["peak_decel_milli_g"] for z in zones)
    lo, hi = MEASURED_MAX_RANGE_MILLI_G
    if not lo <= measured_max <= hi:
        raise Fail(f"measured max {measured_max} milli-g is implausible for a road car; investigate before shipping")

    gp_verdict = "failed" if not crosscheck["passed"] else "passed"
    note = (
        f"Deceleration is the 1 Hz finite difference of the Garmin watch's own speed channel (FIT "
        f"enhanced_speed). That channel agrees with the speed between consecutive GPS fixes ({describe(channel_check)}). "
        f"gpforge's smoothed speed {gp_verdict} the same cross-check against the raw fixes (figures in "
        f"gpforge_crosscheck) and was not used for deceleration. Peaks from 1 Hz data are approximate and "
        f"understated. Zones split at any input interval over {MAX_ZONE_INTERVAL_S:g} s ({long_intervals} in this "
        f"file). A zone is >= {ZONE_MIN_DECEL_MILLI_G} milli-g for >= {ZONE_MIN_DURATION_S:g} s losing "
        f">= {ZONE_MIN_LOSS_KPH:g} km/h."
    )
    result = {
        "source_file_sha256": sha,
        "sample_rate_hz": sample_rate_hz,
        "method": METHOD,
        "smoothing": "none: deceleration is finite differences of the FIT enhanced_speed channel at 1 Hz, without gpforge smoothing",
        "max_speed_setting_ms": MAX_SPEED_SETTING_MS,
        "gpforge_commit": commit,
        "gpforge_crosscheck": crosscheck,
        "zones": zones,
        "measured_max_milli_g": measured_max,
        "note": note,
    }
    hits = find_banned_keys(result)
    if hits:
        raise Fail(f"output has banned keys: {hits}")

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "mission-raceway.json"
    out_path.write_text(json.dumps(result, indent=2) + "\n")
    print(f"wrote {out_path} ({len(zones)} zones, max {measured_max} milli-g); smoothed trace in {smoothed_path}", file=sys.stderr)
    return result


def selftest() -> int:
    failures = []

    def expect(cond: bool, label: str) -> None:
        print(("ok   " if cond else "FAIL ") + label)
        if not cond:
            failures.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="telemetry-selftest-"))
    gpx = tmp / "outside.gpx"
    pts = "\n".join(
        f'<trkpt lat="{51.5007 + k * 1e-5:.7f}" lon="{-0.1246:.7f}"><time>2026-01-01T00:00:{k:02d}Z</time></trkpt>'
        for k in range(5)
    )
    gpx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="selftest" '
        f'xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>\n{pts}\n</trkseg></trk></gpx>\n'
    )
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(gpx), "--out-dir", str(tmp / "out"), "--smoothed-dir", str(tmp / "smoothed")],
        capture_output=True,
        text=True,
    )
    expect(
        proc.returncode == EXIT_GUARD and "GPS guard" in proc.stderr,
        f"guard rejects a synthetic fix outside the box (exit {proc.returncode}: {proc.stderr.strip()[:160]})",
    )
    expect(not (tmp / "out").exists(), "nothing written after a guard rejection")

    try:
        check_gps_box([(TRACK_LAT, TRACK_LON)])
        expect(True, "guard accepts the Wikipedia centre")
    except Fail:
        expect(False, "guard accepts the Wikipedia centre")
    try:
        check_gps_box([(LAT_BOX[1] + 0.001, TRACK_LON)])
        expect(False, "guard rejects a fix just north of the box")
    except Fail as e:
        expect(e.code == EXIT_GUARD, "guard rejects a fix just north of the box")

    for key in sorted(BANNED_KEYS):
        bad = {"zones": [{"n": 1, "nested": {key: 1}}]}
        expect(bool(find_banned_keys(bad)), f"key check catches nested '{key}'")
    clean = {"zones": [{"n": 1, "entry_kph": 100.0}], "note": "lat lon time in text is fine"}
    expect(find_banned_keys(clean) == [], "key check passes a clean dict")

    steady = [(0.0, 40.0), (1.0, 35.0), (2.0, 30.0), (3.0, 25.0), (4.0, 25.0)]
    expect(len(find_zones(finite_differences(steady))) == 1, "a 3 s, 0.51 g, 54 km/h run is one zone")
    gapped = [(0.0, 40.0), (1.0, 40.0), (5.0, 20.0), (6.0, 20.0)]
    expect(find_zones(finite_differences(gapped)) == [], "no zone across a 4 s input interval")

    print(f"selftest dir: {tmp}")
    print("selftest: " + ("PASS" if not failures else f"{len(failures)} FAILED"))
    return 0 if not failures else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?", help="FIT (or GPX) recording, e.g. data/raw/Mission.fit")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--out-dir", default=str(REPO / "data" / "telemetry"))
    ap.add_argument("--smoothed-dir", default=str(REPO / "data" / "smoothed"))
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.input:
        ap.error("input file required")
    try:
        result = process(Path(args.input), Path(args.out_dir), Path(args.smoothed_dir))
    except Fail as e:
        print(f"telemetry: {e}", file=sys.stderr)
        return e.code
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
