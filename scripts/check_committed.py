#!/usr/bin/env python3
"""Checks that the repo commits numbers and links only (spec AC-1).

No tracked file may be an image, PDF or track file, and no JSON under data/ may carry GPS or time keys.

usage: check_committed.py [--root DIR] [--selftest]
"""
import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

BANNED_EXTENSIONS = [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".heic", ".tif", ".tiff", ".bmp",
                     ".pdf", ".fit", ".gpx", ".tcx", ".kml", ".kmz", ".csv"]
BANNED_KEYS = ["lat", "lon", "lng", "latitude", "longitude", "timestamp", "time"]


def tracked_files(root):
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    return [p for p in out.stdout.decode().split("\0") if p]


def keys_in(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from keys_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from keys_in(v)


def problems(root):
    found = []
    for rel in tracked_files(root):
        path = Path(rel)
        if path.suffix.lower() in BANNED_EXTENSIONS:
            found.append(f"{rel}: banned file type {path.suffix.lower()}")
        if path.parts[:1] == ("data",) and path.suffix.lower() == ".json":
            try:
                doc = json.loads((root / rel).read_text())
            except (OSError, ValueError) as e:
                found.append(f"{rel}: unreadable JSON ({e})")
                continue
            for key in sorted({k for k in keys_in(doc) if k.lower() in BANNED_KEYS}):
                found.append(f"{rel}: banned key {key!r}")
    return found


def check(root):
    found = problems(root)
    for line in found:
        print(line)
    print(f"check_committed: {'ok' if not found else f'{len(found)} problem(s)'} "
          f"({len(tracked_files(root))} tracked files)")
    return 0 if not found else 1


def fixture_repo(base, name, files):
    repo = base / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content if isinstance(content, bytes) else content.encode())
        subprocess.run(["git", "-C", str(repo), "add", "-f", rel], check=True)
    return repo


def selftest():
    good = {"README.md": "ok\n", "data/pads/x.json": json.dumps({"points": [[0, 500]], "source": {"url": "u"}})}
    failures = 0
    with tempfile.TemporaryDirectory(prefix="check-committed-selftest-") as tmp:
        base = Path(tmp)
        if problems(fixture_repo(base, "good", good)):
            print("selftest: clean fixture was rejected")
            failures += 1
        cases = [(f"ext{ext}", {**good, f"assets/chart{ext}": b"\x00"}) for ext in BANNED_EXTENSIONS]
        cases.append(("ext.JPG-uppercase", {**good, "assets/CHART.JPG": b"\x00"}))
        for key in BANNED_KEYS:
            cases.append((f"key-{key}", {**good, "data/telemetry/t.json": json.dumps({"zones": [{key: 1}]})}))
        for name, files in cases:
            caught = problems(fixture_repo(base, name, files))
            print(f"selftest: {name}: {'caught' if caught else 'MISSED'}")
            failures += not caught
        print(f"selftest: {'ok' if not failures else f'{failures} failure(s)'} "
              f"({len(cases)} banned fixtures, built in {base})")
    return 0 if not failures else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    sys.exit(selftest() if args.selftest else check(args.root))
