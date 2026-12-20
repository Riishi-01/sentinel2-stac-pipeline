# Airflow local run — test report (2026-12-20)

Environment: Colima VM (2 CPU, 4 GiB RAM, aarch64), Docker 29.5.2, Compose v5.1.3.
Airflow 3.4.1 (`apache/airflow:slim-3.4.1-python3.12`) with `stacpipe` installed from source,
LocalExecutor, `postgres:16-alpine`. API server on `http://localhost:8088`, login `airflow` / `airflow`.

## Demo configuration

`config/airflow_demo.json` — Warangal South, Telangana:

- AOI `[79.54, 17.80, 79.60, 17.86]` → **one MGRS tile (44QLE)**, chip 670 × 642 px @ 10 m (EPSG:32644)
- Dates 2024-12-18 → 2025-01-07 → 5 candidate items, all on tile 44QLE
- Bands `red, green, blue, nir`; `valid_fraction_min` 0.8; output prefix `out` (mounted to host `airflow_out/`)

Download volume actually fetched by the pipeline: **≈ 14.3 MB estimated** (SCL overview windows +
native 20 m SCL mask windows + spectral chip windows), **9.6 MB** of COGs on disk (data + masks ≈ 16 KB).
The full-scene baseline for the same 5 scenes × 4 bands is 4.49 GB compressed (≈ 0.9 GB per scene);
reducing the date range to a single day keeps even that baseline below 1 GB.

## Stack layout

| Service | Image | Memory limit | Typical / peak |
|---|---|---|---|
| postgres | postgres:16-alpine, `shared_buffers=64MB`, fsync off | 256 MB | 26–34 MB |
| airflow-apiserver | `stacpipe-airflow:3.4.1` (`AIRFLOW__API__WORKERS=1`) | 640 MB | 216–278 MB |
| airflow-scheduler | same (LocalExecutor, `PARALLELISM=2`) | 1024 MB | 349 MB idle, 532 MB peak |
| airflow-dag-processor | same | 384 MB | 168–239 MB |
| airflow-init | same, one-shot `db migrate` | 512 MB | exits 0 |

No Redis, no Celery worker, no triggerer (the DAG has no deferrable operators).
Total stack peak during a forced single-item rebuild: **≈ 1.08 GiB**.

## Tests performed

| # | Test | Result |
|---|---|---|
| 1 | `docker compose build`; import check in image | image 1.62 GB; stacpipe 0.1.0, rasterio 1.5.2, httpx 0.28.1 |
| 2 | `docker compose up -d`; health + API token | all 4 services healthy, `/api/v2/monitor/health` → 200, token issued |
| 3 | DAG parse (`airflow dags list`, `list-import-errors`) | `stac_pipeline` active, no import errors |
| 4 | Trigger full run via REST API (`run_id=airflow-demo-1`) | success in **50.5 s**; counts `done: 4, skipped_cloud: 1` |
| 5 | Validate run 1 outputs on host | 4 items pass stac-pydantic; links resolve; checksums/sizes match; COGs uint16 ×4, nodata 0, no overviews |
| 6 | Trigger identical rerun (`run_id=airflow-demo-cached`) | success in **5.1 s**; 5/5 `skipped_cached`; zero asset reads |
| 7 | Trigger direct RunConfig conf with `force=true` | success in **15.1 s**; 1 item `done`, note `forced` |
| 8 | Measure memory, reduce parallelism 32 → 2, rerun force | scheduler container 939 MiB → 349 MiB idle, 532 MiB peak; run success |
| 9 | Add task retries (`retries=2`, 30 s delay), rerun cached | success; 5/5 `skipped_cached` |
| 10 | Failure path: trigger with a missing config path | task `t_search` retried 3× then `failed`; downstream `upstream_failed`; no run directory or metrics row written |

Task durations from the API:

| Run | t_search | t_preflight | t_build | t_report | DAG run |
|---|---|---|---|---|---|
| First run (5 items) | 2.97 s | 5.64 s | 38.41 s | 0.19 s | 50.52 s |
| Cached rerun | 1.07 s | 0.15 s | 0.16 s | 0.18 s | 5.08 s |

Per-item build latency on the first run: 7.6–10.3 s (cold start 15.0 s); the cloudy item
(2025-01-02, valid fraction 0.058) was skipped after a 27 KB SCL overview read with zero spectral read.
`metrics/runs.csv` rows use `mode=airflow`; files are under `airflow_out/` (outputs, catalog, ledger,
metrics) and `airflow_runs/<run_id>/{items,preflight,build,report}.json` (task handoff files).

## Final clean demo run with cloud mask (README table source)

Triggered after the cloud-mask change (image rebuilt), with the demo config and a dedicated output
prefix so the summary contains only this run:

```json
{"config": "/opt/airflow/config/airflow_demo.json",
 "overrides": {"output_prefix": "out/run-demo-mask"},
 "run_id": "airflow-demo-mask"}
```

- Result: DAG run success in **43.6 s**; tasks: `t_search` 1.00 s, `t_preflight` 5.80 s,
  `t_build` 33.74 s, `t_report` 0.22 s. Cached rerun: **4.1 s** (0.63 / 0.21 / 0.15 / 0.16 s).
- Counts: `done: 4, skipped_cloud: 1` (2025-01-02 valid fraction 0.0577, zero spectral/mask bytes).
- Summary (`airflow_out/run-demo-mask/metrics/summary.json`): 5 rows (first run), skip 20%,
  `total_est = 14,332,488 B` (`scl_preflight_est` 135,240 + `mask_est` 432,768 + `spectral_est`
  13,764,480), `scene_uncompressed_bytes = 4,822,416,000 B`, `full_download_bytes = 4,487,397,167 B`,
  `saved_ratio = 0.997028`, median latency 8.18 s.
- All 4 output items re-validated on the host: stac-pydantic, resolving relative links, matching
  file size and sha256 checksum for data and mask assets; data COG 4 × uint16 / nodata 0; mask COG
  1 × uint8 / nodata 0; shapes equal `proj:shape`; 9.6 MB of COGs (masks ≈ 4 KB each).
- Matching clean CLI run into `out_demo_mask/` (same config): first run search 0.83 s, preflight
  5.67 s, build 34.08 s, report 0.003 s, counts 4 done + 1 cloud; cached rerun search 0.37 s,
  preflight 0.006 s, build 0.002 s, report 0.005 s with 5/5 `skipped_cached`.

## Monsoon cloud stress run (Airflow + CLI, one-time opt-in)

`config/cloud_stress.json` is a standalone one-off config (not the DAG default and not used by regular
runs). Warangal South, 2024-06-21 → 2024-08-06, `valid_fraction_min` 0.70:

- Airflow (`airflow_out/run-stress/`, `run_id=airflow-cloud-stress`): success; tasks `t_search` 3.4 s,
  `t_preflight` 9.6 s, `t_build` 33.0 s, `t_report` 0.22 s; counts `done: 2, skipped_cloud: 8`.
- CLI (`out_stress/`): same counts in search 0.40 / preflight 9.81 / build 29.98 / report 0.003 s.
- Partial-cloud items: 2024-06-26 valid 0.790188 → masked 0.209825 (90,254 px, mask 7.2 KB);
  2024-08-05 valid 0.845719 → masked 0.153413 (65,989 px, mask 7.8 KB). 8 cloudy items skipped with
  zero spectral/mask bytes. Masks verified pixel-exact against the source SCL; data COGs unchanged.
- Estimated read 7,369,104 B vs 7.32 GB full-scene download, `saved_ratio` 0.999236. Cached reruns:
  10/10 `skipped_cached`, no asset reads.

## Findings and changes made

1. **Applied — LocalExecutor parallelism.** Airflow's default `[core] parallelism=32` left many
   pre-spawned worker processes in the scheduler container (939 MiB resident). Setting
   `AIRFLOW__CORE__PARALLELISM=2` (the DAG is sequential, `max_active_runs=1`) cut idle scheduler
   memory to 349 MiB and kept peak usage at 532 MiB. Fits comfortably in a 4 GiB VM.
2. **Applied — search early stop.** Earth Search sometimes returns a `next` link after the last
   item. `collect_features` now stops once `context.matched` items are collected. Search went from
   2 HTTP pages / ≈1.5 s to 1 page / ≈0.4 s locally (1.07 s inside Airflow).
3. **Applied — stack trimming.** LocalExecutor (no Redis/Celery), no triggerer, one API server
   worker, `postgres:16-alpine` with small settings, per-service memory limits, slim Airflow image
   with Airflow constraints. The slim image needs `psycopg[binary]` for Postgres; the simple auth
   manager (default in Airflow 3) avoids the extra FAB provider and is configured with
   `AIRFLOW__CORE__SIMPLE_AUTH_MANAGER_USERS=airflow:airflow`.
4. **Applied — task retries.** `default_args={"retries": 2, "retry_delay": 30s}` at the DAG level.
   Per-item network retries already live in `stacpipe.retry`; Airflow retries cover task-level
   crashes, and the ledger makes a retried build safe (completed items are cached). Verified with a
   missing config path: `t_search` ran 3 attempts (try_number 3) before failing; downstream tasks
   became `upstream_failed` and nothing was written to `airflow_out/` or `airflow_runs/`.
5. **Applied — dependency alignment.** `httpx` pinned to `0.28.1` to match the Airflow 3.4.1
   constraints; all other stacpipe pins already matched the Airflow constraints.

## Recommended, not implemented (not needed at this scale)

- **Band read parallelism.** Build is dominated by four sequential remote band reads (~2 s each).
  A small `ThreadPoolExecutor` over bands would cut item latency; keep it opt-in and test GDAL
  thread-safety before relying on it. Sequential is simpler and well inside the Lambda 600 s limit
  for these chip sizes.
- **One SCL open per item.** Preflight opens the SCL COG twice (base for overview discovery, then
  the overview level), and the mask reads the native SCL window in a third open for done items →
  ~0.8 s per item. A small metadata cache per href would save one open.
- **HEAD probes for full-download bytes.** Four sequential HEADs per non-cached item; minor cost,
  skipped on cached runs. Could be batched or parallelized if item volume grows.
- **LocalExecutor memory ceiling.** Task execution shares the scheduler container's memory limit.
  If chips or parallelism grow, raise `airflow-scheduler` `mem_limit` to 1.5 GiB (still far below
  a Celery stack) rather than re-architecting.
- **GDAL cache cap.** Setting `GDAL_CACHEMAX=64` (MB) would bound GDAL's block cache; current peak
  (532 MiB) does not require it.

## Reproduce

```bash
docker compose build
docker compose up -d                      # starts postgres, init, apiserver, scheduler, dag-processor
docker compose ps                         # wait for healthy services
# UI: http://localhost:8088  (airflow / airflow) → trigger stac_pipeline manually
# or via API:
TOKEN=$(curl -s -X POST http://localhost:8088/auth/token \
  -H 'Content-Type: application/json' \
  -d '{"username":"airflow","password":"airflow"}' | jq -r .access_token)
curl -s -X POST http://localhost:8088/api/v2/dags/stac_pipeline/dagRuns \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"logical_date\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"conf\":{\"config\":\"/opt/airflow/config/airflow_demo.json\",\"run_id\":\"airflow-demo\"}}"
```

DAG trigger `conf` accepts either a RunConfig-shaped object directly (e.g.
`{"aoi": [...], "start": "...", "end": "...", "force": true}`) or
`{"config": "/opt/airflow/config/airflow_demo.json", "overrides": {...}, "run_id": "..."}`.
With no conf, `STACPIPE_CONFIG` (default `/opt/airflow/config/airflow_demo.json`) is used.
Rebuild the image when `src/` changes; `dags/` and `config/` are bind-mounted.
