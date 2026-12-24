#!/usr/bin/env python3
"""Proves one Rattle file with the local xymoxy/rattle fork, passing a crate's specs/ and proofs/ folders.

The fork's own `rattle-macos prove` takes proofs only. This runs the same `theorem` and `verdict` steps,
with every specs/*.antt file as `--spec` and every proofs/*.antt file as `--antt`.

usage: prove_local.py SOURCE.rt --crate-name NAME -o OUT [--specs DIR] [--proofs DIR] [--trial] [--only PREFIX]
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent.parent
fork = root / "tools" / "rattle"
sys.path.insert(0, str(fork / "rattle" / "bootstrap" / "macos"))
import prove_macos  # noqa: E402


def antt_files(folder, flag):
    out = []
    if folder and folder.is_dir():
        for f in sorted(folder.rglob("*.antt")):
            out += [flag, f"{f.relative_to(folder).as_posix()}={f.resolve()}"]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", type=Path)
    ap.add_argument("--crate-name", required=True)
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--specs", type=Path)
    ap.add_argument("--proofs", type=Path)
    ap.add_argument("--trial", action="store_true")
    ap.add_argument("--only")
    args = ap.parse_args()

    rattle = fork / "build" / "rattle"
    hashes, checked, libs = prove_macos.ensure_checked_logic(rattle, fork / "build" / "logic-cache", 8)
    logic = ["--checked-logic", str(checked), "--logic-hashes", str(hashes), "--threads", "8"]
    for name, src in libs:
        logic += ["--logic", f"{name}={src}"]

    work = root / "build" / "prove" / args.crate_name
    work.mkdir(parents=True, exist_ok=True)
    theorem = work / f"{args.crate_name}.theorem"
    cmd = [str(rattle), "theorem", "--target", "arm64-macos", "--crate-name", args.crate_name,
           "--output", str(theorem), *logic,
           *antt_files(args.specs, "--spec"), *antt_files(args.proofs, "--antt"), "--untracked"]
    if args.trial:
        cmd.append("--trial")
    if args.only:
        cmd += ["--only", args.only]
    cmd.append(str(args.source.resolve()))
    t0 = time.monotonic()
    print(f"[prove] theorem for `{args.crate_name}` ...", flush=True)
    if subprocess.run(cmd, cwd=fork / "rattle").returncode != 0:
        sys.exit(1)
    if args.trial:
        return
    print(f"[prove] theorem PROVED in {time.monotonic() - t0:.1f}s", flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(rattle), "verdict", "--crate-name", args.crate_name, "--target", "arm64-macos",
           "--output", str(args.output.resolve()), *logic, str(theorem)]
    if subprocess.run(cmd, cwd=fork / "rattle").returncode != 0:
        sys.exit(1)
    print(f"[prove] VERDICT PASSED -> {args.output}", flush=True)


if __name__ == "__main__":
    main()
