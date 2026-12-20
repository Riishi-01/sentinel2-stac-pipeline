# Sentinel-2 STAC Ingestion & Cloud-Masking Pipeline

**`stacpipe` — QA-first, lineage-tracked STAC ingestion for Sentinel-2 L2A chips.**

`stacpipe` discovers Sentinel-2 L2A scenes from Earth Search, screens them with a deterministic SCL cloud gate, reads only the requested AOI windows into analysis-ready COGs, and publishes STAC items, a static catalog, a ledger, and run metrics. No authentication, database, or cloud account is required.

## Architecture

```mermaid
flowchart LR
    subgraph SRC["Data Sources"]
        direction TB
        ES["Earth Search STAC API<br/>sentinel-2-l2a"]
        COGS["Sentinel-2 L2A COGs<br/>red · green · blue · nir · SCL"]
    end

    subgraph RUN["Orchestration"]
        direction TB
        CLI["CLI<br/>stacpipe run"]
        DAG["Airflow DAG · stac_pipeline<br/>search → preflight → build → report"]
    end

    subgraph CORE["stacpipe pipeline"]
        direction LR
        S["1 Search<br/>CQL2 · pagination · dedupe"]
        P["2 Preflight<br/>contract · grid · SCL gate · cache"]
        B["3 Build<br/>windowed reads · cloud mask"]
        R["4 Report<br/>catalog · collection · metrics"]
    end

    subgraph OUT["Artifacts"]
        direction TB
        DATA["ard/{id}.tif<br/>uint16 data COG"]
        MASK["ard/{id}_mask.tif<br/>uint8 cloud mask COG"]
        ITEM["stac/{id}.json<br/>STAC 1.0.0 item"]
        LEDGER[("_state/{lineage}.json<br/>ledger")]
        CAT["catalog.json · collection.json<br/>metrics/summary.json"]
    end

    CLI --> S
    DAG --> S
    ES -->|STAC metadata| S
    COGS -.->|SCL overview| P
    COGS -.->|byte-range band + SCL windows| B
    S --> P
    P -->|ready| B
    P -->|skipped_cloud / cached| R
    B --> DATA
    B --> MASK
    B --> ITEM
    B -->|written last| LEDGER
    LEDGER -.->|cache lookup| P
    R --> CAT

    classDef source fill:#0f172a,stroke:#38bdf8,color:#e2e8f0,stroke-width:1.5px
    classDef runner fill:#1e293b,stroke:#94a3b8,color:#f8fafc,stroke-width:1.2px
    classDef stage fill:#052e16,stroke:#34d399,color:#ecfdf5,stroke-width:1.5px
    classDef artifact fill:#422006,stroke:#fbbf24,color:#fffbeb,stroke-width:1.5px
    class ES,COGS source
    class CLI,DAG runner
    class S,P,B,R stage
    class DATA,MASK,ITEM,LEDGER,CAT artifact
```

| Stage | Responsibility |
|---|---|
| `search` | CQL2-json query, next-token pagination, baseline dedupe, `HEAD` size probes |
| `preflight` | Input contract, pixel grid, 40 m SCL overview gate, ledger lookup (read-only) |
| `build` | Windowed 10 m band reads, native 20 m SCL mask, COG + STAC item, contract check, ledger |
| `report` | Deterministic `catalog.json`, `collection.json`, and metrics summary |

## Features

- **QA first** — cloudy scenes are rejected from a single SCL overview read; spectral bands are never touched.
- **Pixel cloud mask** — passing items get a `uint8` mask COG from native 20 m SCL, upsampled nearest-neighbour to 10 m. The data COG stays lossless and unmasked.
- **Windowed, not full-scene** — byte-range reads fetch only the AOI window; full-scene download size is measured from `HEAD content-length`.
- **Idempotent** — a lineage hash (`source item + AOI + params + pipeline version`) keys a ledger written last; reruns skip completed work after a metadata-only search.
- **Static STAC output** — relative links resolve under any output directory or static host.

## Quick start

Requires Python 3.12 and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest                    # 106 offline tests
uv run pytest -m integration     # 2 live Earth Search + sentinel-cogs tests

# Run the Warangal South demo into out_demo/
uv run stacpipe run --config config/airflow_demo.json --output-prefix out_demo

# Stage by stage
uv run stacpipe search    --config config/airflow_demo.json --out out/items.json
uv run stacpipe preflight --config config/airflow_demo.json --items out/items.json --out out/preflight.json
uv run stacpipe build     --config config/airflow_demo.json --preflight out/preflight.json
uv run stacpipe report    --config config/airflow_demo.json
```

CLI overrides: `--aoi`, `--start`, `--end`, `--bands`, `--output-prefix`, `--force`, `--dry-run`. Every command prints one JSON object to stdout; logs go to stderr. Exit codes: `0` completed, `1` invalid config/usage, `2` retryable failure remains.

## Configuration

`RunConfig` JSON (validated, unknown fields rejected):

| Field | Default | Notes |
|---|---|---|
| `aoi` | required | `[minx, miny, maxx, maxy]` in WGS84 or GeoJSON Polygon/MultiPolygon (bbox envelope) |
| `start`, `end` | required | ISO dates; `end` is inclusive end-of-day |
| `bands` | `["red","green","blue","nir"]` | Allowed: `red`, `green`, `blue`, `nir` (10 m, uint16) |
| `valid_fraction_min` | `0.80` | SCL gate threshold |
| `invalid_scl_classes` | `{0,1,3,8,9,10}` | Shared by gate and mask |
| `max_chip_px` | `1024` | Maximum chip side length in pixels |
| `output_prefix` | `"out"` | Local output directory |
| `force`, `dry_run` | `false` | Bypass cache / stop after preflight |

## Cloud handling

All cloud decisions come from the Sentinel-2 SCL band (deterministic class logic, no ML):

- **Gate:** `valid_fraction` = share of AOI pixels whose SCL class is not in `invalid_scl_classes`. Below `valid_fraction_min` → `skipped_cloud`, cached, zero spectral reads.
- **Mask:** for passing items, `mask = 1` where the native 20 m SCL class is valid and `0` where invalid (or outside the scene), written as `ard/{id}_mask.tif`. Nearest-neighbour preserves class boundaries as 2×2 blocks on the 10 m grid.
- **Apply downstream:** `data[:, mask == 0] = nodata`. Source scale/offset are preserved in the STAC item.

Default invalid classes: `0` no data, `1` saturated/defective, `3` cloud shadows, `8` cloud medium probability, `9` cloud high probability, `10` thin cirrus. Class `2` (cast/topographic shadows) and `11` (snow/ice) stay valid; add either to `invalid_scl_classes` if needed. Items record `stacpipe:masked_fraction` and `stacpipe:scl_invalid_classes`.

A one-off monsoon stress run (2024-06-21 → 2024-08-06, `valid_fraction_min` 0.70) is kept in `config/cloud_stress.json` for manual testing only — it is not the DAG default. It produced 2 partial-cloud items (20.98% and 15.34% masked) and 8 `skipped_cloud` items; masks matched the source SCL pixel-for-pixel.

## Outputs

```
catalog.json
collections/sentinel-2-l2a-chips/collection.json
ard/{output_item_id}.tif        multi-band uint16 COG, DEFLATE + predictor 2, tiled
ard/{output_item_id}_mask.tif   single-band uint8 COG: 1 = valid, 0 = masked
stac/{output_item_id}.json      STAC 1.0.0 item (projection, raster, file, processing)
_state/{lineage_hash}.json      ledger record, written last
metrics/runs.csv                one row per item per run
metrics/summary.json            aggregate over runs.csv
metrics/last_run.json           search stats, stage timings, this run's counts
```

`output_item_id = {source_item_id}-{aoi_hash[:8]}-{params_hash[:6]}`. Links are relative (`../ard/...`, `../collections/...`), so the directory can be served as-is.

## Orchestration

**CLI** — the four stage functions above, usable independently or through `stacpipe run`.

**GitHub Actions + GitHub Pages** — `.github/workflows/stacpipe.yml` is a manual `workflow_dispatch` job (no schedule, no cloud credentials). Each run checks out the repository and the `outputs` branch, runs `stacpipe run` into that worktree, and commits results back to `outputs`, so the ledger persists across runs. GitHub Pages serves the `outputs` branch root at `https://riishi-01.github.io/sentinel2-stac-pipeline/` (landing page `index.html`, `catalog.json`, `stac/`, `ard/`). Trigger from **Actions → Run stacpipe pipeline → Run workflow**; optional inputs: `config`, `aoi`, `start`, `end`, `force`.

**Airflow (local Docker)** — a lightweight Airflow 3.4.1 stack (`LocalExecutor`, `postgres:16-alpine`, no Redis/Celery/triggerer):

```bash
docker compose build && docker compose up -d     # http://localhost:8088, airflow / airflow
# DAG: stac_pipeline — t_search → t_preflight → t_build → t_report, schedule=None
```

Default config is `config/airflow_demo.json`; outputs land in `airflow_out/`, task handoff files in `airflow_runs/`. Measured on a 2 CPU / 4 GiB VM: full demo run 43.6 s, cached rerun 4.1 s, stack peak ≈ 1.08 GiB. See [`docs/airflow-run-report.md`](docs/airflow-run-report.md) for timings, memory, failure-path tests, and optimization notes.

## Results — Warangal South demo

`config/airflow_demo.json`: AOI `[79.54, 17.80, 79.60, 17.86]`, 2024-12-18 → 2025-01-07, 5 candidates on tile 44QLE, chip 670 × 642 px.

| Metric | First run | Cached rerun |
|---|---|---|
| Items | 4 `done`, 1 `skipped_cloud` | 5 `skipped_cached` |
| Cloudy item (2025-01-02, valid fraction 0.058) | 27 KB SCL read, 0 spectral/mask bytes | no read |
| Estimated bytes read (SCL overview + mask + spectral, uncompressed) | 14,332,488 B (≈ 14.3 MB) | 0 |
| Full-scene baseline, same 5 scenes × 4 bands | 4.49 GB compressed / 4.82 GB uncompressed | — |
| `saved_ratio` | 0.997028 | — |
| Airflow DAG run | 43.6 s | 4.1 s |
| Median per-item latency | 8.76 s CLI / 8.18 s Airflow | ≈ 0.002 s |
| Outputs on disk | 9.6 MB (data + mask COGs) | unchanged |

Byte reads are estimates (`rows × cols × dtype size`, uncompressed) and exclude HTTP, headers, STAC JSON, and retries. `saved_ratio = 1 − (scl_est + mask_est + spectral_est) / scene_uncompressed_bytes`.

## Tests

`uv run pytest` → 106 offline tests, no network. `uv run pytest -m integration` → 2 live tests.

Covered: contract and output validation, grid snapping and nesting, SCL gate and class config, mask exactness/nearest-neighbour/partial cloud, COG profiles and radiometric round-trip, ledger caching/self-heal/force, max-items resume, catalog links, CLI exit codes, Airflow DAG helpers. Key IDs:

| ID | Check |
|---|---|
| T1 | Cloudy AOI skips before any band read |
| T2 | Identical rerun is fully cached with no asset read or `HEAD` probe |
| T3 | Data COG uint16 only; mask COG uint8 `{0,1}` matches native SCL |
| T4 | Missing scale/offset rejected with no outputs, metrics row still written |
| T5 | Decode(output COG) == decode(source window), RMSE 0 |
| T7 | Failure before ledger write leaves item reprocessable |
| T8 | Catalog → collection → item → asset links resolve and validate |

## Limits

- Source: Earth Search v1 (`earth-search.aws.element84.com/v1`) and Sentinel-2 L2A COGs on AWS Open Data; public, no auth.
- AOI is an envelope (bbox), not a polygon mask. Outputs stay in the source UTM grid; no reprojection.
- The 40 m SCL overview gate can blur cloud edges slightly; the mask inherits SCL's own 20 m limits (blocky edges, thin clouds may be missed).
- The CLI writes to local directories only; the GitHub Actions workflow publishes outputs to the `outputs` branch for Pages.
- Statuses: `done`, `skipped_cached`, `skipped_cloud`, `skipped_no_overlap`, `rejected_contract:{code}`, `failed_retryable`; only `done` and `skipped_cloud` are cached.
