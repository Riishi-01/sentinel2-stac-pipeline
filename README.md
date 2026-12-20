# stacpipe — STAC ingestion pipeline (local build)

QA-first, lineage-tracked ingestion of Sentinel-2 L2A chips from Earth Search STAC metadata:
search → preflight QA gate → windowed band read + cloud mask → uint16 COG + uint8 mask COG + STAC item → ledger → metrics → static catalog.

- **QA first:** only the SCL band is read to decide scene usability; spectral bands are read only after the gate passes.
- **Pixel cloud mask:** items that pass the gate get a `uint8` mask COG from native 20 m SCL (nearest-neighbour to 10 m, `1` valid / `0` masked); the data COG stays radiometrically exact and unmasked.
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
│ build      → band reads + SCL mask → temp COGs → contract │
│              → data COG + mask COG + item → ledger (last) │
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
| `mask.py` | native 20 m SCL window over the chip → nearest-neighbour `uint8` mask (1 valid / 0 masked), masked fraction |
| `contract.py` | IC-1…IC-9 input rules and OC-1…OC-9 output rules → reason codes |
| `io_cog.py` | native-resolution band window reads, COG write (uint16 data / uint8 mask), checksum/size |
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
uv run pytest                      # 117 offline tests
uv run pytest -m integration       # live Earth Search + sentinel-cogs (opt-in)

# one-off monsoon cloud stress config (opt-in; not used by the DAG or default runs)
uv run stacpipe run --config config/cloud_stress.json --output-prefix out_stress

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
ard/{output_item_id}_mask.tif   single-band uint8 COG at 10 m: 1 = valid, 0 = masked (cloud/shadow/nodata/saturated)
stac/{output_item_id}.json      STAC 1.0.0 item, extensions: projection, raster, file, processing (v1.1.0)
_state/{lineage_hash}.json      ledger record, written last
metrics/runs.csv                one row per item per run
metrics/summary.json            aggregate over runs.csv
metrics/last_run.json           search stats, stage timings, this run's counts
```

`output_item_id = {source_item_id}-{aoi_hash[:8]}-{params_hash[:6]}`.
Links are relative and resolved by the tests: collection → items `../../stac/{id}.json`, item → collection `../collections/sentinel-2-l2a-chips/collection.json`, item → data `../ard/{id}.tif`, item → mask `../ard/{id}_mask.tif`.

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

Measured on a 2 CPU / 4 GiB Colima VM: clean demo run 43.6 s with the cloud mask (build 33.7 s, 77% of
the run), identical cached rerun 4.1 s with zero asset reads; whole-stack peak was ≈ 1.08 GiB in the
earlier memory runs. The test log, task timings, memory numbers, and the optimization notes
(LocalExecutor parallelism 32 → 2, search early-stop, task retries) are in
[`docs/airflow-run-report.md`](docs/airflow-run-report.md).

## Before / After (Warangal South demo, 2026-12-20)

Source: `config/airflow_demo.json` — Warangal South, Telangana `[79.54, 17.80, 79.60, 17.86]`, 2024-12-18 → 2025-01-07, bands `red, green, blue, nir` (10 m). All 5 candidate items are on **one MGRS tile (44QLE)**; chip 670 × 642 px. Clean Airflow run artifacts: `airflow_out/run-demo-mask/`; clean CLI run: `out_demo_mask/` (both gitignored, regenerable).

| Metric | First run | Identical rerun |
|---|---|---|
| Items | 5 candidates (4 `done`, 1 `skipped_cloud`) | 5 `skipped_cached` |
| Cloudy item (2025-01-02, valid fraction 0.058) | 27 KB SCL overview read, **0 spectral / mask bytes** | cached, no read |
| Masked pixels in passing items | 2024-12-23: 120 px (0.028%); 2025-01-07: 164 px (0.038%) | cached |
| Estimated bytes read (SCL overview + native SCL mask + spectral window, uncompressed) | 14,332,488 B (≈ 14.3 MB) | 0 |
| Full-scene raster bytes, same bands (5 scenes, uncompressed) | 4,822,416,000 B (≈ 4.82 GB) | — |
| Full-scene download size (5 scenes × 4 band COGs, `HEAD`, compressed) | 4,487,397,167 B (≈ 4.49 GB, ≈ 0.90 GB/scene) | — |
| `saved_ratio` (estimate, same units) | 0.997028 | — |
| CLI stage times: search / preflight / build / report | 0.83 / 5.67 / 34.08 / 0.003 s | 0.37 / 0.006 / 0.002 / 0.005 s |
| Airflow DAG run (same config, `out/run-demo-mask` prefix) | 43.6 s (tasks 1.00 / 5.80 / 33.74 / 0.22 s) | 4.1 s cached rerun |
| Median per-item latency | 8.76 s CLI / 8.18 s Airflow | ≈ 0.002 s |
| COG output on disk | 9.6 MB (4 data COGs + 4 mask COGs ≈ 16 KB) | unchanged |

These are **estimates**: byte reads are `rows × cols × dtype size` of the SCL overview window, the native 20 m SCL mask window and the spectral chip window. They exclude HTTP, TIFF headers, STAC JSON and retries, and they are uncompressed, while `full_download_bytes` is the compressed file size. `saved_ratio = 1 − (scl_est + mask_est + spectral_est) / scene_uncompressed_bytes`, so both sides are uncompressed pixel bytes. Cached rows are excluded from byte and latency aggregates. Restricting the date range to one day puts even the naive full-scene baseline below 1 GB.

## Cloud handling and stress test

Two deterministic touchpoints, both using the existing Sentinel-2 SCL band (no ML, no extra dependency):

1. **Preflight gate (`qa.py`)** — reads only the SCL overview (~40 m) over the AOI. `valid_fraction` is the share of pixels whose class is *not* in `invalid_scl_classes`; below `valid_fraction_min` (default 0.80) the item becomes `skipped_cloud`, cached in the ledger, with zero spectral or mask bytes read.
2. **Pixel mask (`mask.py`)** — for items that pass, reads the native 20 m SCL window covering the chip, maps it to the 10 m chip grid with **nearest-neighbour** (each SCL pixel becomes a 2×2 block), and writes `ard/{id}_mask.tif`: `uint8`, `1` = valid, `0` = masked (invalid SCL class or outside scene). The data COG is not modified and remains lossless; consumers apply the mask (`data[:, mask == 0] = nodata`).

Default invalid classes: `{0, 1, 3, 8, 9, 10}` = no data, saturated/defective, cloud shadows, cloud medium/high probability, thin cirrus. **Class 2 (cast/topographic shadows, formerly "dark area pixels") and class 11 (snow/ice) stay valid**; both lists are configurable and gate + mask share the same setting. The item records `stacpipe:masked_fraction` and `stacpipe:scl_invalid_classes`, and the `mask` asset has `raster:bands` (`uint8`, nodata 0, 10 m). Gate estimate (40 m overview) and native mask fraction can differ slightly; both are recorded separately (`valid_fraction` and `masked_fraction`).

**Monsoon stress run (one-time, opt-in)** — `config/cloud_stress.json`, Warangal South, 2024-06-21 → 2024-08-06, `valid_fraction_min` 0.70, CLI `out_stress/` and Airflow `airflow_out/run-stress/`. It is a standalone config only; the DAG default stays `config/airflow_demo.json` and neither schedule nor normal runs use it:

| Item | Gate valid fraction | Result | Native masked fraction | Spectral bytes | Notes |
|---|---|---|---|---|---|
| 2024-06-21, 07-01, 07-11, 07-16, 07-21, 07-26 (6 items) | 0.0 | `skipped_cloud` | — | 0 | SCL overview only (27 KB each) |
| 2024-07-06 | 0.0138 | `skipped_cloud` | — | 0 | |
| 2024-07-31 | 0.2829 | `skipped_cloud` | — | 0 | |
| 2024-06-26 | 0.7902 | `done` | **0.209825** (90,254 px) | 3.44 MB | mask COG 7.2 KB |
| 2024-08-05 | 0.8457 | `done` | **0.153413** (65,989 px) | 3.44 MB | mask COG 7.8 KB |

- Totals: 10 candidates → 2 `done`, 8 `skipped_cloud`; estimated read 7,369,104 B (SCL overview 270,480 + native SCL mask 216,384 + spectral 6,882,240) vs 7.32 GB full-scene download (9.64 GB uncompressed), `saved_ratio` 0.999236; Airflow run success with tasks `t_search` 3.4 s, `t_preflight` 9.6 s, `t_build` 33.0 s, `t_report` 0.22 s.
- Each mask was rechecked pixel-for-pixel against the source SCL native window (exact match) and against the data COG grid (same shape/transform, `670 × 642`); masked pixels still contain the original nonzero source DN in the data COG (unmasked by design).
- Cached reruns (`out_stress/` and `out_demo_mask/`): 10/10 and 5/5 `skipped_cached`, no spectral/mask reads.



## Tests

`uv run pytest`: 117 offline tests, no network. `uv run pytest -m integration`: 2 live tests (pagination/ordering, full run + cached rerun). Includes deploy helper tests for the public Function URL permission and create-vs-update Lambda config.

| ID | Test |
|---|---|
| T1 | Cloudy AOI skips before any band read (`read_bands` is replaced by a raising spy) |
| T2 | Identical rerun is fully cached and performs no asset read or HEAD probe |
| T3 | Data COG is uint16 integer only; mask COG is uint8 `{0,1}` and matches native SCL at 10 m |
| T4 | Missing scale/offset → `rejected_contract:no_scale_offset`, no COG/item/ledger, metrics row still written |
| T5 | Decode(output COG) equals decode(source window), RMSE 0 |
| T6 | Same AOI on two shifted 10 m grids gives equal shape, 10 m pixels, AOI fully covered |
| T7 | Failure before ledger write leaves outputs but no ledger; rerun reprocesses and overwrites |
| T8 | Catalog → collection → item → asset links resolve; collection validates with stac-pydantic |

Also covered: config validation, storage, hashing, pagination, acquisition dedupe, overview tie-break, class-configurable fraction (class 2 valid by default, snow valid), gate boundary (`>=`), mask nearest-neighbour on odd offsets, all 12 SCL classes, partial-cloud pass with masked block and unchanged data, mask self-heal, force rebuild, dry run, CLI exit codes.

## Contracts and statuses

- **Input:** collection/version, EPSG, processing baseline, required assets, scale/offset, uint16 dtype, one 10 m GSD group.
- **Output:** stac-pydantic core validation, pinned extension schema URLs, geometry/bbox, `proj:shape [h, w]`, transform, raster bands, file size + `1220`+sha256 multihash for data and mask assets, mask dtype/values/`masked_fraction`, link shapes, `processing:software.stacpipe` = pipeline version.
- **Statuses:** `done`, `skipped_cached`, `skipped_cloud`, `skipped_no_overlap`, `rejected_contract:{code}`, `failed_retryable`. Only `done` and `skipped_cloud` are cached in the ledger.
- **Force:** bypasses the cache and deletes the old ledger entry before recomputing, so a crash cannot leave a stale "done".

## Provenance and limitations

- Source: Earth Search v1 (`earth-search.aws.element84.com/v1`), Sentinel-2 L2A COGs on AWS Open Data (`sentinel-cogs`, us-west-2). No auth.
- Earth Search publishes no `file:size`/`file:checksum`, so full-download bytes come from `HEAD content-length`. Scale/offset are copied per item from `raster:bands` (e.g. baseline 05.x: scale 0.0001, offset −0.1).
- Same acquisition at two processing baselines: the highest baseline is kept per (MGRS tile, datetime); superseded IDs are listed in the search result.
- AOI is an envelope (bbox), not a polygon mask. Outputs stay in the source UTM grid. Single collection, no reprojection.
- SCL invalid classes default to `{0,1,3,8,9,10}`: class 2 cast/topographic shadows and class 11 snow/ice stay valid; configurable. The 40 m SCL overview gate can blur cloud edges slightly, and the pixel mask inherits SCL's own 20 m classification limits (blocky 2×2 edges by nearest-neighbour; thin clouds may be missed by SCL). Snow/ice can be masked by adding 11 to the invalid list.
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
  Measured: **71.59 MB zip, 202.04 MB unzipped** (limit 250 MB; includes `mask.py`), so direct upload
  would exceed the 50 MB cap and `deploy.py` uploads the zip through S3 first.
- `deploy/deploy.py`: idempotent private-bucket + IAM role + arm64 Lambda (1024 MB, 600 s, reserved
  concurrency 1) + public Function URL with its `lambda:InvokeFunctionUrl` policy statement. Helper
  paths are unit-tested with fake clients; not run against AWS yet.

```bash
uv run python deploy/package.py
uv run --extra cloud python deploy/deploy.py --bucket <globally-unique-bucket> --prefix ard
```

## Not done yet

- Live AWS deployment and invoke (needs an AWS account and bucket name).
- Final Telangana demo AOI and a full-year run for the README table (prototype and Airflow demo windows shown above).
