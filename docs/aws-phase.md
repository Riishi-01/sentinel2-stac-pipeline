# AWS phase — built locally, not deployed

No AWS account, credentials, bucket, or Function URL were used. Everything below was built and tested
offline (unit tests, fake S3 client, arm64 package build); `deploy/deploy.py` is written but has not
been run against AWS.

## What was added

- `S3Backend` in `src/stacpipe/storage.py`: same `exists/get/put/list/delete` interface as `LocalBackend`,
  bucket + prefix aware, paginated listing, keys stay prefix-relative so every stage works unchanged.
  `make_storage("s3://bucket/prefix")` builds it for the CLI, pipeline, and Lambda handler.
  boto3 is imported lazily (only the `cloud` extra installs it).
- `lambda/handler.py`: event is a RunConfig JSON object plus optional `max_items` (default 10,
  max 100; env fallback `STACPIPE_MAX_ITEMS`). `STACPIPE_OUTPUT_PREFIX` supplies `s3://bucket/prefix`
  when the event omits `output_prefix`. Calls `pipeline.run(..., mode="lambda", max_items=...)` and
  returns the JSON summary.
- **Resumable batches without cursor state** (`pipeline.run(max_items=...)`): cached items do not
  consume the batch budget, so each invocation processes the next pending items and reports
  `remaining`. Invoke again until `remaining == 0`; the ledger skips everything already terminal.
  A 10-item batch stays well inside the 600 s Lambda timeout for these chips (≈8–15 s/item).
- `deploy/package.py`: builds `dist/stacpipe-lambda.zip` by cross-installing `manylinux_2_28_aarch64`
  wheels with `uv` (Python 3.12), adding `handler.py`, and zipping. Fails if the unzipped size reaches
  the 250 MB Lambda limit (container fallback would then apply).
- `deploy/deploy.py`: idempotent boto3 script — private bucket (public access blocked), IAM role with
  scoped S3 access + basic Lambda logs, arm64 function (python3.12, 1024 MB, 600 s), reserved
  concurrency 1, Function URL with `AuthType=NONE` plus the required public
  `lambda:InvokeFunctionUrl` resource-policy statement, prints the URL. Zips over 50 MB are uploaded
  to S3 first (`_deploy/...`) because direct upload is capped at 50 MB.
  Optional `--prefix` is used as the S3 output prefix. Caller credentials also need
  `iam:PassRole` and `lambda:AddPermission`.

## Verified locally

| Check | Result |
|---|---|
| Unit suite (`uv run pytest`) | 117 passed (includes cloud mask, S3 backend, handler validation, max_items batching, deploy helper paths) |
| S3Backend with fake client | prefix mapping, exists/get/put/delete, paginated list (2 per page), missing → FileNotFoundError |
| Handler tests | event validation, max_items bounds, env fallback for prefix and batch size, mode `lambda` |
| max_items batching | run 1: 1 done, remaining 1; run 2: 1 done + 1 cached, remaining 0; run 3: 2 cached, remaining 0 |
| `uv run python deploy/package.py` | zip **71.59 MB**, unzipped **202.04 MB** (4,617 files, includes `stacpipe/mask.py`) — inside the 250 MB unzipped limit; zip > 50 MB so deploy uses the S3 code path |
| `deploy.py` helper tests (fake clients) | public Function URL `add_permission` (`lambda:InvokeFunctionUrl`, `NONE`), idempotent second deploy, update path omits create-only `Architectures` |

Not verified: live AWS deploy/invoke, S3 network behavior, Function URL, reserved concurrency, IAM
policy acceptance. Those need an AWS account and bucket name.

## Demo configuration for the first live invocation

Use `config/airflow_demo.json` (Warangal South, single tile 44QLE, 5 candidates, 2024-12-18 →
2025-01-07). Local and Airflow runs of it are recorded in the README Before/After table:
4 `done` + 1 `skipped_cloud`, ≈14.3 MB estimated read vs 4.49 GB full-scene baseline, ≈43.6 s Airflow
run. Each `done` item now writes a data COG, a `uint8` mask COG, and a STAC item with a `mask` asset.
Package artifact must be rebuilt before live deploy so `mask.py` is included (no new dependency; size
change negligible).

## Planned invocation flow

```bash
uv run python deploy/package.py
uv run --extra cloud python deploy/deploy.py --bucket <globally-unique-bucket> --prefix ard
# then POST a RunConfig JSON (plus "max_items") to the printed Function URL; repeat while "remaining" > 0
```

Environment for the function: `STACPIPE_OUTPUT_PREFIX=s3://<bucket>/<prefix>`, `STACPIPE_MAX_ITEMS=10`.
Public Function URL is mitigated by reserved concurrency 1; add an AWS Budget alarm before sharing the URL.
