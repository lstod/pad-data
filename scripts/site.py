#!/usr/bin/env python3
"""Assembles the static site: web/, the committed data under data/, a manifest of it, and the CI-built module.

usage:
  site.py --out _site --wasm FILE --exports FILE --receipts FILE   (CI: the files this run built)
  site.py --out build/site --from-pages                            (local page work: the last module CI published,
                                                                    with its exports.json and receipts.json)
Raw telemetry and smoothed traces (data/raw/, data/smoothed/) are never copied.
"""
import argparse
import json
import shutil
import sys
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parent.parent
PAGES = "https://lstod.github.io/pad-data/"
DATA_DIRS = ["pads", "cars", "fitment", "telemetry"]


def manifest():
    pads = sorted(p.relative_to(root / "data").as_posix() for p in (root / "data/pads").glob("*/*.json"))
    cars = sorted(p.relative_to(root / "data").as_posix() for p in (root / "data/cars").glob("*.json"))
    return {
        "pads": pads,
        "cars": cars,
        "snapshots": "pads/snapshots.json",
        "fitment": sorted(p.relative_to(root / "data").as_posix() for p in (root / "data/fitment").glob("*.json")),
        "telemetry": sorted(p.relative_to(root / "data").as_posix() for p in (root / "data/telemetry").glob("*.json")),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--wasm", type=Path)
    ap.add_argument("--exports", type=Path)
    ap.add_argument("--receipts", type=Path)
    ap.add_argument("--from-pages", action="store_true")
    a = ap.parse_args()
    if not a.from_pages and not (a.wasm and a.exports and a.receipts):
        ap.error("give --wasm, --exports and --receipts, or --from-pages")

    out = a.out
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(root / "web", out, ignore=shutil.ignore_patterns("wasm", "exports.json", "receipts.json"))
    for d in DATA_DIRS:
        shutil.copytree(root / "data" / d, out / "data" / d)
    (out / "data" / "index.json").write_text(json.dumps(manifest(), indent=1) + "\n")
    (out / "wasm").mkdir()
    if a.from_pages:
        for rel in ["wasm/pad_core.wasm", "exports.json", "receipts.json"]:
            with urllib.request.urlopen(PAGES + rel) as r:
                (out / rel).write_bytes(r.read())
            print(f"site: fetched {PAGES + rel}")
    else:
        shutil.copy(a.wasm, out / "wasm" / "pad_core.wasm")
        shutil.copy(a.exports, out / "exports.json")
        shutil.copy(a.receipts, out / "receipts.json")
    (out / ".nojekyll").write_text("")
    print(f"site: {sum(1 for p in out.rglob('*') if p.is_file())} files -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
