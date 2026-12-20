# stacpipe — STAC ingestion pipeline (local build)

QA-first, lineage-tracked ingestion of Sentinel-2 L2A chips from Earth Search STAC metadata:
search → preflight QA gate → windowed band read → uint16 COG + STAC item → ledger → metrics → static catalog.

- **QA first:** only the SCL band is read to decide cloud usability; spectral bands are read only after the gate passes.
- **Windowed, not full-scene:** byte-range reads fetch only the AOI window; full-scene download size comes from `HEAD content-length`.
- **Idempotent:** a lineage hash (`source item + AOI + params + pipeline version`) keys a ledger written last; reruns skip cached work after a metadata-only search.

> Status: local core, the lightweight Airflow 3 Docker stack, and the AWS Lambda/S3 pieces are built and
> tested locally. Nothing has been deployed to AWS yet; see "AWS Lambda (built, not deployed)".

## Architecture

```
Earth Search STAC API (sentinel-2-l2a, no auth)
        │  POST /search  (CQL2-json + fields extension, next-token pagination)
        ▼
┌──────────────────────── stacpipe ────────────────────────┐
│ search     → item stubs (properties + plain band assets)  │
│ preflight  → input contract, grid, SCL gate, cache lookup │  read-only
│ build      → band window reads → temp COG → OC contract → │
│              COG → STAC item → ledger (last)              │
│ report     → catalog.json + collection.json + summary    │
└───────────────────────────────────────────────────────────┘
        ▲ CLI (argparse)                         local filesystem root
```

| Module | Responsibility |
|---|---|
| `config.py` | `RunConfig`: AoI bbox/GeoJSON, dates, bands, threshold, invalid classes, cap, prefix, flags |
| `search.py` | CQL2-json query, pagination, ID + acquisition dedupe, HEAD sizes |
| `grid.py` | AOI → item CRS bounds, outward snapping, clipping, chip footprint, band-grid nesting |
| `qa.py` | SCL overview choice (40 m, closest to 60 m; ties → finer), valid fraction, byte estimate |
| `contract.py` | IC-1…IC-9 input rules and OC-1…OC-9 output rules → reason codes |
| `io_cog.py` | native-resolution band window reads, COG write, checksum/size |
| `item.py` | output STAC item with pinned extension schemas and relative links |
| `state.py` | canonical JSON, AOI/params/lineage hashes, ledger get/put, output self-heal |
| `metrics.py` | `runs.csv` rows, `summary.json` |
| `catalog.py` | deterministic `catalog.json` + `collection.json` rewrite |
| `pipeline.py` | stage functions, `run()`, statuses and exit computation |
| `cli.py` | `search`, `preflight`, `build`, `run`, `report`; JSON on stdout |

## Stack

Python 3.12 managed by `uv`; `rasterio` 1.5.2, `numpy` 2.5.5, `httpx` 0.28.1, `pydantic` 2.14.4, `stac-pydantic` 3.7.2, `pytest` 9.2.0 (optional `cloud` extra: `boto3` 1.45.5).
No GDAL CLI, xarray, pystac-client, or database. Storage sits behind `exists/get/put/list/delete` so an S3 backend can slot in later.

## Run it

```bash
uv sync
uv run pytest                      # 110 offline tests
uv run pytest -m integration       # live Earth Search + sentinel-cogs (opt-in)

# full pipeline on the prototype config
uv run stacpipe run --config config/demo.json

# a short window (much faster than a full year)
uv run stacpipe run --config config/demo.json \
  --start 2024-12-27 --end 2024-12-29 --output-prefix out_live

# stage by stage
uv run stacpipe search    --config config/demo.json --start 2024-12-27 --end 2024-12-29 --out out/items.json
uv run stacpipe preflight --config config/demo.json --items out/items.json --out out/preflight.json
uv run stacpipe build     --config config/demo.json --preflight out/preflight.json
uv run stacpipe report    --config config/demo.json

# dry run: search + preflight, writes nothing
uv run stacpipe run --config config/demo.json --dry-run
```

Overrides: `--aoi "minx,miny,maxx,maxy"`, `--start`, `--end`, `--bands red,green`, `--force`, `--dry-run`, `--output-prefix`.
Exit codes: `0` run completed, `1` invalid config/usage, `2` retryable failure remains. Every command prints one JSON object to stdout; logs go to stderr.

`config/demo.json` uses a prototype AOI in Warangal district, Telangana (`[79.36, 17.96, 79.44, 18.04]`, 855 × 893 px at 10 m in EPSG:32644) and 2024 dates. The final demo AOI is a config edit.

## Output layout (`output_prefix`)

```
catalog.json
collections/sentinel-2-l2a-chips/collection.json
ard/{output_item_id}.tif        multi-band uint16 COG, DEFLATE + predictor 2, tiled 512 (256 if chip < 512)
stac/{output_item_id}.json      STAC 1.0.0 item, extensions: projection, raster, file, processing (v1.1.0)
_state/{lineage_hash}.json      ledger record, written last
metrics/runs.csv                one row per item per run
metrics/summary.json            aggregate over runs.csv
metrics/last_run.json           search stats, stage timings, this run's counts
```

`output_item_id = {source_item_id}-{aoi_hash[:8]}-{params_hash[:6]}`.
Links are relative and resolved by the tests: collection → items `../../stac/{id}.json`, item → collection `../collections/sentinel-2-l2a-chips/collection.json`, item → asset `../ard/{id}.tif`.

## Airflow (local Docker)

A lightweight Airflow 3.4.1 stack runs the four stages sequentially on demand (`schedule=None`):
`t_search → t_preflight → t_build → t_report`, with file handoff under `airflow_runs/<run_id>/` and
XCom carrying the paths. Tasks are thin wrappers over the same `stacpipe` stage functions.

- `docker/Dockerfile`: `apache/airflow:slim-3.4.1-python3.12` + `stacpipe` installed against Airflow constraints.
- `docker-compose.yml`: LocalExecutor only — no Redis, no Celery worker, no triggerer; `postgres:16-alpine`,
  one API server worker, per-service memory limits. Look at `dags/stac_pipeline_dag.py` after `docker compose up -d`.
- UI/API: `http://localhost:8088` (`airflow` / `airflow`), DAG `stac_pipeline`.

```bash
docker compose build
docker compose up -d          # postgres, init, apiserver, scheduler, dag-processor
docker compose ps             # wait for healthy
# trigger from the UI, or via the API (see docs/airflow-run-report.md for the curl snippet)
```

`dag_run.conf` can be a RunConfig object directly, or
`{"config": "/opt/airflow/config/airflow_demo.json", "overrides": {"force": true, "output_prefix": "out/run-demo"}, "run_id": "demo-1"}`;
with no conf the DAG uses `config/airflow_demo.json` (Warangal South, single tile 44QLE, 5 items,
4 done + 1 cloudy skipped, ≈14 MB fetched). Outputs land in `airflow_out/` (mounted at `/opt/airflow/out`;
a nested prefix such as `out/run-demo` keeps one run's catalog/metrics separate);
stage logs go to `logs/` and `docker compose logs airflow-scheduler`.

Measured on a 2 CPU / 4 GiB Colima VM: clean demo run 41.6 s (build 31.5 s, 76% of the run), identical
cached rerun 5.1 s with zero asset reads, whole-stack peak ≈ 1.08 GiB. The test log, task timings, memory
numbers, and the optimization notes (LocalExecutor parallelism 32 → 2, search early-stop, task retries)
are in [`docs/airflow-run-report.md`](docs/airflow-run-report.md).

## Before / After (Warangal South demo, 2026-12-20)

Source: `config/airflow_demo.json` — Warangal South, Telangana `[79.54, 17.80, 79.60, 17.86]`, 2024-12-18 → 2025-01-07, bands `red, green, blue, nir` (10 m). All 5 candidate items are on **one MGRS tile (44QLE)**; chip 670 × 642 px. Clean Airflow run artifacts: `airflow_out/run-demo/`; clean CLI run: `out_demo_cli/` (both gitignored, regenerable).

| Metric | First run | Identical rerun |
|---|---|---|
| Items | 5 candidates (4 `done`, 1 `skipped_cloud`) | 5 `skipped_cached` |
| Cloudy item (2025-01-02, valid fraction 0.058) | 27 KB SCL overview read, **0 spectral bytes** | cached, no read |
| Estimated bytes read (SCL overview + spectral window, uncompressed) | 13,899,720 B (≈ 13.9 MB) | 0 |
| Full-scene raster bytes, same bands (5 scenes, uncompressed) | 4,822,416,000 B (≈ 4.82 GB) | — |
| Full-scene download size (5 scenes × 4 band COGs, `HEAD`, compressed) | 4,487,397,167 B (≈ 4.49 GB, ≈ 0.90 GB/scene) | — |
| `saved_ratio` (estimate, same units) | 0.997118 | — |
| CLI stage times: search / preflight / build / report | 0.45 / 5.44 / 33.69 / 0.003 s | 0.40 / 0.006 / 0.003 / 0.005 s |
| Airflow DAG run (same config, `out/run-demo` prefix) | 41.6 s (tasks 1.22 / 5.36 / 31.48 / 0.21 s) | 5.1 s cached rerun (earlier run) |
| Median per-item latency | 9.26 s CLI / 7.98 s Airflow | ≈ 0.002 s |
| COG output on disk | 9.5 MB (4 COGs) | unchanged |

These are **estimates**: byte reads are `rows × cols × dtype size` of the SCL overview window and the spectral chip window. They exclude HTTP, TIFF headers, STAC JSON and retries, and they are uncompressed, while `full_download_bytes` is the compressed file size. `saved_ratio = 1 − (scl_est + spectral_est) / scene_uncompressed_bytes`, so both sides are uncompressed pixel bytes. Cached rows are excluded from byte and latency aggregates. Restricting the date range to one day puts even the naive full-scene baseline below 1 GB.

## Tests

`uv run pytest`: 110 offline tests, no network. `uv run pytest -m integration`: 2 live tests (pagination/ordering, full run + cached rerun).

| ID | Test |
|---|---|
| T1 | Cloudy AOI skips before any band read (`read_bands` is replaced by a raising spy) |
| T2 | Identical rerun is fully cached and performs no asset read or HEAD probe |
| T3 | Output is uint16 integer only; SCL never enters the output |
| T4 | Missing scale/offset → `rejected_contract:no_scale_offset`, no COG/item/ledger, metrics row still written |
| T5 | Decode(output COG) equals decode(source window), RMSE 0 |
| T6 | Same AOI on two shifted 10 m grids gives equal shape, 10 m pixels, AOI fully covered |
| T7 | Failure before ledger write leaves outputs but no ledger; rerun reprocesses and overwrites |
| T8 | Catalog → collection → item → asset links resolve; collection validates with stac-pydantic |

Also covered: config validation, storage, hashing, pagination, acquisition dedupe, overview tie-break, class-configurable fraction, gate boundary (`>=`), self-heal on missing outputs, force rebuild, dry run, CLI exit codes.

## Contracts and statuses

- **Input:** collection/version, EPSG, processing baseline, required assets, scale/offset, uint16 dtype, one 10 m GSD group.
- **Output:** stac-pydantic core validation, pinned extension schema URLs, geometry/bbox, `proj:shape [h, w]`, transform, raster bands, file size + `1220`+sha256 multihash, link shapes, `processing:software.stacpipe` = pipeline version.
- **Statuses:** `done`, `skipped_cached`, `skipped_cloud`, `skipped_no_overlap`, `rejected_contract:{code}`, `failed_retryable`. Only `done` and `skipped_cloud` are cached in the ledger.
- **Force:** bypasses the cache and deletes the old ledger entry before recomputing, so a crash cannot leave a stale "done".

## Provenance and limitations

- Source: Earth Search v1 (`earth-search.aws.element84.com/v1`), Sentinel-2 L2A COGs on AWS Open Data (`sentinel-cogs`, us-west-2). No auth.
- Earth Search publishes no `file:size`/`file:checksum`, so full-download bytes come from `HEAD content-length`. Scale/offset are copied per item from `raster:bands` (e.g. baseline 05.x: scale 0.0001, offset −0.1).
- Same acquisition at two processing baselines: the highest baseline is kept per (MGRS tile, datetime); superseded IDs are listed in the search result.
- AOI is an envelope (bbox), not a polygon mask. Outputs stay in the source UTM grid. Single collection, no reprojection.
- SCL invalid classes default to `{0,1,2,3,8,9,10}` (dark features included; snow kept valid) and are configurable. The 40 m SCL overview can blur cloud edges slightly.
- The `processing:version` property from the early design is not part of the STAC processing extension; the pipeline version lives in `processing:software.stacpipe` and is checked by OC-9.
- `aoi_too_large` is a config error (exit 1), pre-checked with latitude-corrected degrees; the per-item cap check stays as a safety net.

## AWS Lambda (built, not deployed)

No AWS account or credentials were used; this phase is verified offline. Details and evidence:
[`docs/aws-phase.md`](docs/aws-phase.md).

- `S3Backend` in `storage.py`: same interface as the local backend, bucket + prefix aware, used via
  `make_storage("s3://bucket/prefix")` by CLI, pipeline, and Lambda (`cloud` extra installs boto3).
- `lambda/handler.py`: event is a RunConfig plus optional `max_items` (default 10); returns the JSON
  summary including `remaining`. Cached items do not consume the batch budget, so repeating the
  invocation resumes through the ledger — no cursor or queue.
- `deploy/package.py`: cross-builds the arm64 zip with `uv` (`manylinux_2_28_aarch64`, Python 3.12).
  Measured: **71.59 MB zip, 202.04 MB unzipped** (limit 250 MB), so direct upload would exceed the
  50 MB cap and `deploy.py` uploads the zip through S3 first.
- `deploy/deploy.py`: idempotent private-bucket + IAM role + arm64 Lambda (1024 MB, 600 s, reserved
  concurrency 1) + public Function URL. Written and syntax-checked, not run against AWS.

```bash
uv run python deploy/package.py
uv run --extra cloud python deploy/deploy.py --bucket <globally-unique-bucket> --prefix ard
```

## Not done yet

- Live AWS deployment and invoke (needs an AWS account and bucket name).
- Final Telangana demo AOI and a full-year run for the README table (prototype and Airflow demo windows shown above).
