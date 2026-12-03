# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
uv sync --locked --all-extras                          # .venv from uv.lock (hashes); dev tools in the dev group
uv run pytest -q packages/core/tests/test_closed_forms.py   # fast sanity check (seconds)
uv run pytest packages/core/tests/test_monte_carlo.py::test_heston_mc_matches_fourier   # single test
uv run pytest -m "not slow and not gpu and not lake and not native" -n auto --dist loadfile   # what CI runs (a few minutes)
uv run pytest -n 6 --dist loadfile                     # full suite, 1168 tests in about 19 min (real lake, GPU, node when present)
uv run python tests/golden/golden.py check [--local]   # golden numbers, bit for bit (local: lake, showcase, GPU)
uv run pre-commit install                              # ruff, ruff-format, gitleaks and file checks before each commit
uv run lint-imports                                    # the package layers of ADR-0004
uv run pyright                                         # at zero: any error fails (standard everywhere, strict on the server's core)
```

Tests live beside their package (`packages/<name>/tests`); fixtures shared across packages are in `tests/helpers`
(on pytest's `pythonpath`), the golden recorder in `tests/golden`. `uv sync` builds the native module
(`optlab.native._ext`, CMake through scikit-build-core, CUDA when a toolkit is found: about 80 s here, again only when
`packages/native` changes); `OPTLAB_WITH_CUDA=OFF` or `OPTLAB_CUDA_ARCHS=portable` change that build. Node: `OPTLAB_NODE`
or PATH (pyright's own node in `~/.cache/pyright-python/nodeenv` will do).

- Structured products: `uv run pytest -q packages/structured/tests` (about a minute);
  `uv run optlab structured examples [--quick]` prints the autocall model-risk table, timings and example quotes.
- Desk (API v1; the front is `frontend/`, its principles, spaces and bridges in `docs/ux.md`):
  `uv run optlab users create <name> --roles admin` (password asked twice), then
  `uv run optlab serve [--port 8765] [--workers 6] [--engine auto] [--store FILE] [--market ID] [--open]` serves
  `http://127.0.0.1:8765/api/v1` (127.0.0.1 only; another host needs `OPTLAB_LAN=true`, only on the machine owner's explicit decision, ADR-0002);
  `OPTLAB_DOCS=true` adds the Swagger page `/api/v1/docs`. Conventions in `docs/architecture/api.md`; after changing a
  route, `uv run optlab api export` (writes `api/openapi.json`; `test_openapi.py` fails on drift).
  Jobs run in the api's process unless `OPTLAB_WORKER=external`, then `uv run optlab worker
  [--concurrency 2] [--engine auto]` serves the queue (one worker per database); `optlab jobs list|show|wait|cancel`. Logs: `<data>/logs/api.log`,
  `worker.log` (JSON lines). Tests: `packages/server/tests/test_api_*.py` (one per router, the security checks, the
  authorisation matrix, the parity with `feature-inventory.md`; about 40 s), `test_jobs.py` (the queue),
  `test_worker.py` (a worker process, killed mid-job, and the next one), `test_schedules.py`, `test_desk.py` (the
  services); job kinds for tests in `tests/helpers/_tasks.py`.
- Front (`frontend/`, ADR-0024: Vite, React, TypeScript strict, Mantine, TanStack Query, openapi-fetch; Node 26 in
  `%LOCALAPPDATA%\Programs\nodejs`): `npm ci --ignore-scripts`, then `npm run dev` (Vite on 127.0.0.1:5173, `/api`
  proxied to `OPTLAB_API`, default the desk on 8765), `npm run typecheck` (generates `src/api/schema.d.ts` from
  `api/openapi.json` first; not versioned), `npm run lint` (Biome), `npm test` (Vitest), `npm run build` (`dist/`, served
  by the API when `OPTLAB_FRONTEND` names it; a page path without a file gets `index.html`), and `npm run e2e`
  (Playwright against `optlab serve` on `E2E_DATA`, a folder from `optlab demo data --to DIR --password-stdin`, with
  `E2E_PASSWORD`; `npx playwright install chromium` once). The public demo (`docs/ux.md` §5, GitHub Pages):
  `npm run build:demo` (`dist-demo/`, replaying `demo/recorded/`), `npm run e2e:demo`, and `npm run demo:record` to
  record the sessions again on a fresh demo folder (synthetic numbers only; the recorder refuses a local path). The page CSP has no `'unsafe-inline'`: Mantine's CSS
  variables are built statically (`tooling/mantine-vars.ts`) and Biome refuses the components that write `<style>`;
  every e2e test fails on a console error.
- `packages/core/tests/test_widget_js.py` runs `docs/lab.js` under `node` and compares it to the Python library; it is
  skipped when `node` is not on PATH.
- Calibration pipeline: `optlab calib run --source simulated|spx` writes `results/*.json` (compact JSON, one line per
  key, ADR-0023);
  `optlab calib report` writes `reports/calibration.md` and figures; `optlab demo widget-data`
  regenerates `docs/pricer-data.js` from `results/spx_calibration.json`. `--source spx` needs a snapshot
  from `optlab calib download-spx` in `data/raw/`.
- CUDA engine (`packages/native/cuda/`, needs CUDA 12.x and VS 2022 Build Tools; RTX 2070 Super, `sm_75`), its own
  C++ tests and benchmarks: `cmake -S packages/native/cuda -B build -G "Visual Studio 17 2022" -A x64`,
  `cmake --build build --config Release`,
  `ctest --test-dir build -C Release`. `build\Release\test_prices.exe cpu|gpu|double|closed|qe-bias` runs one suite.
  Benchmarks, from the repo root: `uv run optlab bench numpy` then `build\Release\bench.exe`;
  `build\Release\ablation.exe` (plus `ablation_ieee`, `ablation_fastmath`: same library, other nvcc math flags).
  Time the GPU only after a sustained warm-up (seconds of CPU work drop it to the 300 MHz idle clock).
  `-DOPTLAB_WITH_CUDA=OFF` builds the CPU engines only; `-DOPTLAB_CUDA_ARCHS=portable` targets sm_61 to sm_120.
  `build\Release\test_paths.exe` checks the path engine; `optlab bench accel [--desk standard]` times NumPy against
  the CPU and GPU engines; `packages/native/tests/test_native.py` validates the engine from Python (skipped without the library).
  Profiling: `ncu --set full -k regex:mc_kernel -o build/ncu_profile build\Release\profile.exe` from an
  administrator shell (GPU counters are admin-only on this machine); read it with
  `ncu -i build/ncu_profile.ncu-rep --page raw --csv --metrics ...` (`--page details` fails under the French locale).
- Risk engine (`optlab.risk`): `packages/risk/tests` (about 20 minutes; `test_risk_var`, `test_risk_pnl` and the betas test need the
  lake and skip without it). `optlab risk eod --date D | backfill --from A --to B | pnl --from A --to B | var | ladder` (`--as-job`)
  works on a desk database (default the showcase's) and keeps every run in its risk tables; method and measured numbers in
  `reports/risk.md`. The API serves it under `/api/v1/risk/*` (`optlab.server.risk_api`, router `routers/risk.py`, report
  `/api/v1/risk/report`).
- Data lake (`optlab.marketdata`, needs `duckdb` and `pyarrow`; data in `OPTLAB_DATA`, default `optlab-data` beside the main checkout):
  `optlab lake update` (public sources, yen and sterling rates in the steps `mof`, `boj`, `boe`; `--import-sample zip`, `--dolt default`,
  `--yahoo-chains` during US hours only: Yahoo blanks bid and ask otherwise), `optlab lake derive` (curves, carry, bank, surfaces, correlation, pairs, observed fits),
  `optlab lake fx-check` (FX against H.10 and CME futures, size of the quanto adjustment: `reports/fx_check.md`),
  `optlab lake surface-test` (reconstruction against real chains), `optlab lake regime-test` (the same by level of the VIX, crash held out),
  `optlab lake replay cost|run [--costs]`, `optlab demo seed-showcase` (a dozen trades in their own store, `optlab-data/showcase`; guide in `reports/showcase.md`).
  `packages/server/tests/test_lake_real.py` checks the exit criteria on the real lake and skips without it.
- Lint config: ruff, line length 120, absolute imports only, bandit (S), bugbear (B), pyupgrade (UP) and complexity
  (C901, at most 15) (`pyproject.toml`, ADR-0014). No build step for `docs/` (static, dependency-free JS).
- Types: pyright in standard mode everywhere (tests included) and strict on the server's security and contract core (the
  15 modules listed in `pyproject.toml`); `pandas-stubs` in the dev group, `py.typed` in every package. The rest of
  `optlab.server` stays in standard mode (strict there would mean TypedDicts for every JSON payload; ADR-0014).

## Architecture

The documentation, from the overview down, starts at `docs/README.md`; the architecture at `docs/architecture/README.md`, each
package's internals in `docs/architecture/library.md`, the decisions in `docs/architecture/adr/`.

- **A uv workspace of six distributions** sharing the PEP 420 namespace `optlab` (no `optlab/__init__.py`), each in
  `packages/<name>/src/optlab/<name>` with its own `pyproject.toml` (hatchling) and tests: `optlab.core`, `optlab.native`,
  `optlab.structured`, `optlab.marketdata`, `optlab.risk`, `optlab.server`. Layers, checked by `lint-imports` (imports inside
  functions count): `server > risk > marketdata > structured > core`; `native` beside them sees core and the basket types
  of structured; only `server` imports `optlab.native`, the others ask `optlab.core.engines` for an engine by name
  (ADR-0003, ADR-0004 in `docs/architecture`). Imports are absolute (`from optlab.core.market import Market`).
- **`optlab.core`** is pure NumPy/SciPy, with no I/O and no thread at import (`test_core_alone.py`). `Market` (`market.py`) holds deterministic discount and forward curves;
  every pricer takes `(model, market, ...)`.
- **Simulation core** is `models.simulate`: every model is simulated in the log-forward coordinate
  `x = ln(S_t / F(t))` with a log-Euler step using the instantaneous variance `model.inst_var(t, x, v)` at the
  start of the step, so forwards are matched exactly. Heston variance is full-truncation Euler (not QE).
  The time grid is graded (`time_grid`: step `dt_min + t/60`, capped at `dt_max`) and always contains the
  observation dates; Black-Scholes collapses to exact one-step simulation. Adding a model means implementing
  `inst_var` (and `has_variance` if it carries a variance process).
- **`products.py`** builds the Monte Carlo pricers (European, Asian with geometric control variate, daily
  barrier, Longstaff-Schwartz American) on top of `simulate`. All use antithetic pairs and the standard error
  is computed on pair averages; results are `MCResult(price, stderr)`.
- **Calibration chain** (`pipeline.py`): SSVI surface (`ssvi.py`) → per-slice raw SVI refit (`svi.py`, which
  also provides the Dupire local variance) → Heston (`heston.py`, Lewis Fourier pricing) → SLV leverage by the
  particle method (`slv.py`).
- **`docs/`** is the GitHub Pages demo. `docs/lab.js` is an independent JavaScript re-implementation (closed
  forms, CRR, American PDE, Heston Fourier, Monte Carlo with Andersen's QE scheme for Heston in `simulate`,
  LSM) exposed as `window.PricerWidget`; changes to its pricers should keep `test_widget_js.py` passing.
- **`packages/native/cuda/`** is a C++/CUDA Monte Carlo engine. `include/optlab_cuda/schemes.hpp` holds the path schemes (exact BS
  steps, Andersen QE-M for Heston, in the log-return y = ln(S/S0)) as `__host__ __device__` templates on the real
  type, shared by the double CPU reference (`cpu_mc.cpp`) and the float/double GPU kernels (`gpu_mc.cu`). Philox
  subsequence = pair index, so prices depend only on (seed, N), not on grid, block size or launch chunking.
  Keep path math free of double literals (`R(0.5)`), as FP64 runs at 1/32 rate on this card. Production defaults
  (float, Kahan float sums, `-prec-div=false -prec-sqrt=false -ftz=true`, block 512) come from the measured
  ablation; `__expf`/`__logf` stay off because they bias the Heston barrier by 0.13 SE.
- **`optlab.native._ext`** is the engine seen from Python: a nanobind module (`packages/native/bindings/ext.cpp`) over
  the checked requests of `requests.hpp`/`requests.cpp`, NumPy arrays passed without a copy and size-checked, the GIL
  released while the engine runs, engine errors (C++ exceptions, never `exit`) raised as `optlab.core.engines.EngineError`.
  Its stub `_ext.pyi` is versioned and generated (`uv run python -m nanobind.stubgen -m optlab.native._ext -o
  packages/native/src/optlab/native/_ext.pyi`); `test_stub.py` fails when it drifts.
- **`optlab.native.gpu`** prices the fixed products of the CUDA study on that module and falls back to the NumPy
  pricers without the module, without a GPU, or outside the engine's cases. `test_gpu.py` skips the engine tests when
  the module or the GPU is missing.
- **`optlab.native`** drives the path engine (`paths.hpp`: one header for the CPU in double and the GPU in
  float; `leverage.hpp`: the SLV particle method): `plan()` turns a model or a `Basket` into arrays (local variance and
  squared leverage as uniform rows per step), `run()` simulates a range of pairs. Normals are Philox, a function of
  (seed, pair, stream, rank of the normal), so prices depend on (seed, n_paths) only and the CPU and GPU share their
  draws. Stream 0 holds the spots, stream 1 (`kAuxStream`) a model's extra normals (today SLV's variance residuals), so
  a model of provision keeps the base's spot normals: a model that draws more per step goes on stream 1.
  `engine=` (numpy, cpu, gpu, auto) on `price_many`, `optlab.core.engines.set_default`, or `$OPTLAB_ENGINE` picks the source
  (the registry finds this module through the entry point group `optlab.engines`); the
  default is numpy, so the library's numbers and its bit-for-bit tests are unchanged; `structured/engine.py` falls
  back to NumPy with the reason in `timings["engine_note"]`. On the engine, batches are sized by memory, evaluated on
  several threads while the next one simulates, and daily windows come back as their lowest and highest spot.
  `slv.calibrate_leverage(engine=...)` uses the same switch. The desk starts with `--engine auto`. A field added to a
  request goes into `requests.hpp`, `ext.cpp` (its argument and size check) and the caller here, then the stub is
  regenerated. GPU reductions (fixed products, leverage histograms) use `atomicAdd`: their last bits vary from run to
  run (`WITHIN` in `tests/golden/golden.py`); paths do not.
- **`optlab.structured`** prices structured products in three layers. Engine: a payoff script language
  (`script/`: hand-written lexer and recursive-descent parser, AST in `nodes.py`, printer, `validate`, `timeline`,
  vectorised `evaluator` with float masks: `x = e` under a mask m is `m*e + (1-m)*x`, `pay` adds `m*alive*e`,
  `terminate` multiplies `alive` by `1-m`), `Scenario` batches from `simulate` (one batch = `default_rng(seed)`,
  so scripts reproduce `products.py` bit for bit; several = `SeedSequence(seed).spawn`), `Note`/`Swap` wrappers,
  `dates.py` (Mon-Fri calendar). Builder: `schema.py` (sections, fields with `visible_if`, masks `autocall` and
  `bullet`, `TermSheet`, `describe()` for a front end), `compiler.py` (term sheet → script), `presets.py`.
  Analysis: `profile.py` classifies the AST (european, path_dependent, callable, issuer_callable), `policy.py` maps the class to a base
  (european → `replication.py` on the SVI smile; otherwise local vol Monte Carlo) and to its model reserves (SLV, and local correlation on a basket),
  `solve.py` (coupon affine on common random numbers), `quote.py`, `greeks.py`, `report.py`. `costs.py` is the desk price (results in `reports/pricing.md`): base + model reserves
  floored at zero + overs signed by the trader (overvol, overskew, overcorrel, overdiv, overrepo, delta bid-ask) + digital overhedges as call spreads (`digitals.py`), every line on the base's random numbers, the coupon solved on the client price. `defaults.py`
  holds the table by group of underlyings and size (versioned in the store, edited in Trading › Pricing policy), `reserves.py` what a trade freezes at issue, `localcorr.py` the correlation skew. Independent
  references for the tests are in `tests/_structured_refs.py` (closed forms, autocall backward quadrature).
  On top: `portfolio.py` (`Book` of `Position`s on one shared simulation, book Greeks), `cashflows.FundedSwap`
  (floating funding leg until redemption), `multiasset.py` (`Basket` of correlated names, `BasketContext`, SLV with a leverage per name), and past `fixings` for running products.
  Batches run through `engine.py` (`Evaluation`s on each simulated batch, sequential or `workers=` on a persistent
  spawn process pool, same numbers bit for bit; spot factors scale the paths for the Greeks). Also `trade.py`,
  `calendars.py` (NYSE), `lifecycle.py`, `surfaces.py` (`BumpedSurface`: vol and skew bumps with exact derivatives), `fastmodels.py` and
  `qmc.py` (opt-in, validated within the Monte Carlo error), `units.py`; `optlab.core.config`, `optlab.core.log`, `optlab.core.snapshot` and
  `optlab.marketdata.store` (the storage protocol of snapshots; the server stores them). A script with a NaN condition or a
  non-finite payment on a live path raises `ScriptError` with its line. The issuer's call (`call pay`, `state`; `exercise.py`):
  the script runs uncalled and keeps a record, a policy fitted by regression on a pilot batch (its own seed) is applied out of
  sample and kept by the run's spot bumps; `dual=True` adds the Andersen-Broadie lower bound; the PDE reference is
  `tests/helpers/_callable_refs.py` (Black-Scholes or local vol, memory and knock-in layers, and Hull-White for a note on
  rates). Stochastic rates (ADR-0027): `optlab.core.rates` (Hull-White beside the equity, an exact joint step, deflators;
  `simulate_hybrid`), `core.rates_lv` (local vol recalibrated under the rates by particles); payments are deflated path by
  path when a scenario carries `rates`, the provision `rates` is the gap to local vol, a note on the rates alone is priced
  on the hybrid; its parameters come from `marketdata/derive/rates_model.py`. Local correlation is `localcorr.LambdaShift`
  (Langnau's family anchored at the measured matrix, the base's paths bit for bit at zero), its shape from
  `derive/correl_shape.py`; the risk engine's `Shock.corr_lambda` and `corr_lambda|*|`. The call manager is
  `server/calls_api.py` (Trading › Calls, the job `call_review`) over `risk/calls.py`.
- **`optlab.server`** is the desk's API v1 (ADR-0005, ADR-0020; conventions in `docs/architecture/api.md`). `api.py`
  holds a `Desk` whose methods are the services (JSON-ready dicts in and out, levels as fractions); `app.py` builds the
  FastAPI application (`api_app()` the routes alone, `create_app(settings, desk)` with the desk, the accounts, the
  audit log, `Settings.frontend` served on the same origin, and the guard); `routers/` holds one router per domain
  (`system`, `structuring`, `trading`, `market`, `risk`, `quant`, `admin`), each route declaring its roles with
  `**access(...)`; `schemas.py` the request models (unknown fields refused, costly fields bounded) and the response
  models the server shapes; `web.py` the problem+json handlers, `access()` and `Guard` (Host allow-list, same-origin
  writes, JSON only, body limit, security headers and CSPs); `security.py` accounts (argon2id) and sessions (cookie
  `optlab_session`, `X-CSRF-Token`), `audit.py` the audit log, `openapi.py` the
  versioned document. Jobs (ADR-0006): `jobs.py` the persistent queue (`JobQueue`: submit with idempotency, claim,
  progress, cancel, the sweep of a dead worker's jobs; `Workers`: the one-worker lease), `tasks.py` what a job carries
  (`Frozen`: the market in use by snapshot id, the basket settings, the cost table's version, trades by version, their
  fixings) and the registry of kinds, `worker.py` the loop (claims, runs with a `optlab.core.progress` reporter, beats,
  fires the schedules; embedded in the api or `optlab worker`), `schedules.py` (backup, housekeeping, lake copy,
  lake, EOD), `present.py` the `{value, se}` shape at the API's boundary, `logs.py` the JSON log files. Each `Desk`
  method that submits has a `run_<kind>` twin the worker calls (`risk_api.py` the same); the API's job result is
  `{market, method, result}` (`/api/v1/jobs`, SSE events with progress).
  `persistence/` keeps everything in one SQLite database (WAL, SQLAlchemy Core, Alembic
  migrations; `Settings.database`, default `<data>/store/optlab.sqlite`): `desk.py` trades (versioned), fixings, quotes,
  desk settings and cost defaults, `snapshots.py`, `replays.py`, `risk.py` (the risk engine's records and runs);
  `migrate_v0.py` imports a v0 folder (desk.sqlite, risk.sqlite, market/, replay/) idempotently and checks every row;
  `settings.py` is the one `Settings` object (environment, then `<data>/config/optlab.env`, then the command line);
  the domain packages have no default path and receive theirs from it. `report.py` writes standalone
  HTML reports, `fixings.py` parses pasted or CSV fixings (the client sends the raw text), `netcheck.py` reads what blocks LAN access on Windows (firewall, Public profile; read-only).
  `cli.py` is the `optlab` command line (Typer, ADR-0010) over `tools/` (the bodies of v0's scripts, one function each),
  `backups.py` the copies of the database and of the lake and their checked restoration, `demo.py` the demo data folder
  (synthetic lake, simulated calibration, a small book: `optlab serve --demo-data`); operations in `docs/architecture/operations.md`.
  Every name is on its own market: the one in use for its name, else the lake's at the same date (`marketdata/names.py`), else flat
  inputs (what is typed in the Market screen wins). The book is valued in independent groups (one per single name, the worst-ofs,
  the notes on the rates alone).
  Each job freezes the desk's state when submitted, so a snapshot switch never changes
  a run in progress, and a restart forgets no job (a job a crash interrupted ends `error`, never resumed).
- **`optlab.marketdata`**: `lake.py` (raw manifest, append-only Parquet with `origin` on every row, idempotent and bitemporal loads, DuckDB
  reads), `sources/` (one pure `parse` per source, tested offline), `ingest.py` (loads; the instrument registry itself is `optlab.core.instruments`, which `structured.schema` reads),
  `derive/` (curves, carry, fictitious bank, surfaces in three layers, FX forwards, volatility and correlation, correlation and the stored pseudo CvC/PvP: option on a basket against the same option on its members, whose formulas are in `structured.localcorr`), `quotes.py` (one cleaning chain,
  `optlab.marketdata.chains.clean_chain`, for every source), `pit.py` (`market_at`: only rows dated at or before the date; the forward repeats last year's dividends, `carry.dividend_stream`; `payment` gives the quanto market, `structured/quanto.py`), `replay.py` (a trade's life on
  real closes), `vollab.py` (fits as stored, replayable runs). The model stays at spot 100: real levels cross at the boundary through
  `spot_scale`. Pricing a sheet on another name's market is an error.
- **`optlab.risk`** is the risk engine, one block with JSON-ready dataclasses in and out, reading `structured` and `marketdata`
  only (the desk reaches it through the thin `optlab.server.risk_api`). Principle: a risk is a list of `Shock`s (`shocks.py`: spots, vols
  parallel, relative, per node or per tenor, skew, curves per tenor, dividends, repo, correlation, FX, quanto, roll, and the vol rule
  sticky moneyness / sticky strike / realistic) revalued by one engine (`engine.run_group`) on the base's seed. Shocks that only move
  spots, forwards or discounts ride on one simulation (a factor on the sticky-moneyness paths, exact); vol, correlation and the roll
  resimulate on the same seed; `Measure`s combine revaluations into Greeks with paired SEs. `grid.py` (moneyness x tenors, smooth
  tents: smoothed hats in strike, wider in the wings and with sqrt(T), so that a one-point node bump stays free of butterfly
  arbitrage), `surfaces.TentBumpedSurface` (exact derivatives for Dupire; `local_var_rows` builds the engine's table at once, a
  hook in `native._local_var_rows`), `curves.py`, `greeks.py` (every variant, keys "greek|name|bucket"), `aggregate.py`,
  `ladder.py` (and spot-vol betas from the lake), `scenarios.py` (signed, versioned in the store), `var.py` (historical full
  reval on processes, stressed window searched by delta-gamma-vega then frozen), `pnl.py` (EOD runs, backfill, the cascade
  time, spot, vol, skew, rates, dividends, corr, fx on the seeds of the day before, the Greeks' prediction), `store.py`
  (SQLite: versioned records and runs keyed by what determines them), `report.py`. Tests compare with closed forms and
  `tests/_risk_refs.py`.
- **`deploy/`** runs the desk in containers in WSL (ADR-0009): `api.Dockerfile` (no CUDA), `worker.Dockerfile` (CUDA's devel
  image builds the engine for sm_61 to sm_120, its base image runs it), `compose.yaml` (ports on 127.0.0.1, read-only roots, no
  capability, uid 10001, named volumes: the lake and the database never on `/mnt/c`, ADR-0022; Caddy in the `lan` profile),
  `wsl/` (Docker's install, the volumes' first fill, the Windows task that keeps WSL up, the lake timing). Every `docker` command
  runs in Ubuntu as root (`wsl -d Ubuntu -u root -- ...`); CI builds and scans the images (`.github/workflows/images.yml`).

## Conventions

- Tests validate every stochastic pricer against an independent reference within 4 standard errors
  (`within` helper in `packages/core/tests/test_monte_carlo.py`); keep fixed seeds.
- Market data from Yahoo is personal-use only: `data/` and the lake are never committed; only
  calibrated parameters, outputs and charts are versioned. Results hold performances, not levels; screens show the `origin`. `.gitignore` also ignores `*.csv` and `build/`.
- A `noqa` or a `# pyright: ignore[rule]` says why, in parentheses after it: `# noqa: S101 (narrows the type for
  pyright: ...)`, `# pyright: ignore[reportOptionalOperand] (the pairs exist with the base's)`. A narrowing `assert` is
  only for an invariant that already holds. External programs run by their absolute path (`optlab.core.programs`).
- Refactors keep the numbers bit for bit: the same operations in the same order, checked by the goldens
  (`tests/golden/golden.py check --local`) or by comparing a function's outputs before and after.
- In the tests, `some(x)` and `desk_of(q)` (`tests/helpers/_quotes.py`) read the optional results a test arranged;
  `tests/helpers/_desk.py` waits for a desk job; `_paths.spx_lake()` is the real lake or a skip.
- README and code are in English; commit messages are short English sentences in the style
  `"Demo page: ..."` (see `git log`).
