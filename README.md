# pad-data

Front/rear brake bias across real pad temperatures, and which axle reaches its limit first, with the core maths written and proved in [Rattle](https://github.com/anthropics/rattle).

**Brake Bias Lab:** [lstod.github.io/pad-data](https://lstod.github.io/pad-data/). Pick a car (a stock 2016 Ford Focus RS for now), a front and a rear pad compound, and the temperature, deceleration and CG height ranges you run. The page shows bias across temperature, the ideal bias across deceleration, your measured braking zones from Mission Raceway, and a verdict on which axle reaches its limit first anywhere in those ranges.

Built through [Tollpoint](https://github.com/lstod/Tollpoint) gates (intent, spec, plan, review).

## What is proved, and what isn't

- `core/src/pad.rt` is the whole calculation: curve interpolation, each curve's exact minimum and maximum over a temperature range, bias, ideal bias, °C/°F conversions and the verdict. Integers only, `#![total]`.
- Its contracts (listed in `core/contracts.json`) are proved in CI by the upstream Rattle compiler, pinned by image digest and binary hash. The headline one: if the verdict says the rear never goes first, then at every temperature, deceleration, CG height and friction value within each pad's uncertainty band in your ranges, the front reaches its limit first or at the same time. A negative control in CI checks that a false contract fails.
- The page runs the same source compiled to WebAssembly by [midagedev/rattle-wasm-llvm](https://github.com/midagedev/rattle-wasm-llvm). That backend is unverified, so the module is checked against 400+ golden cases from an exact-rational reference (`scripts/reference.py`, `scripts/golden.py`) instead of proved. The page's receipts panel shows the proof status, and it shows "proved" only when the module it loaded matches the receipts.
- The model is quasi-static mechanical bias: equal line pressure, no EBD, ABS or proportioning, an open rear drive unit, equal tyre grip front and rear.

## What is committed

Numbers and links only. Pad friction curves are stored as extracted values with the source URL, the date read and the method. Manufacturer chart images and raw `.fit` telemetry stay local and are gitignored. `scripts/check_committed.py` enforces this in CI.

| Path | What |
|---|---|
| `data/pads/<brand>/*.json` | EBC, Hawk (°F, as published), Ferodo DS and G-LOC compounds: curve points, uncertainty band, source and claims |
| `data/cars/` | Car specs, each field verified, derived or estimated, with its source and quote |
| `data/fitment/` | EBC RP-X fitment table, verbatim |
| `data/telemetry/` | Braking zones derived from a Mission Raceway recording: numbers only, no GPS or timestamps |
| `core/` | The Rattle core, its specs and proofs, and the WebAssembly export wrappers |
| `web/` | The page |

## Local work

- `scripts/rattle prove-core` proves the core with the native Apple Silicon fork [xymoxy/rattle](https://github.com/xymoxy/rattle) (unpacked into the gitignored `tools/`; the script prints how). CI's pinned compiler is the source of truth.
- `python3 scripts/golden.py --run local` builds and runs the golden test program with the fork.
- `python3 scripts/check_data.py`, `python3 scripts/check_committed.py` and `python3 scripts/reference.py --selftest` need only the Python standard library.
- Re-extracting charts (`scripts/fetch_fixtures.sh`, `scripts/extract.py`) and telemetry (`scripts/telemetry.py`) need the packages in `requirements.txt`.
- For page work without a local WebAssembly toolchain, `python3 scripts/site.py --out build/site --from-pages` assembles the site with the last module CI published; serve `build/site` with any static server.
