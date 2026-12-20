"""Airflow DAG: thin wrappers over stacpipe stage functions.

Tasks share one run directory (mounted at /opt/airflow/runs) and pass file paths via XCom.
Only lightweight imports live at module level; the geospatial stack is imported inside tasks.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.exceptions import AirflowException
from airflow.providers.standard.operators.python import PythonOperator

log = logging.getLogger(__name__)

DEFAULT_CONFIG = os.environ.get("STACPIPE_CONFIG", "/opt/airflow/config/airflow_demo.json")
RUNS_ROOT = Path(os.environ.get("STACPIPE_RUNS_DIR", "/opt/airflow/runs"))
OUTPUT_ROOT = Path(os.environ.get("STACPIPE_OUTPUT_ROOT", "/opt/airflow"))
CONF_KEYS = {"config", "overrides", "run_id"}


def _run_name(context) -> str:
    conf = context["dag_run"].conf or {}
    raw = conf.get("run_id") or context["run_id"]
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)


def _run_dir(context) -> Path:
    path = RUNS_ROOT / _run_name(context)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_config(conf: dict):
    from stacpipe.config import RunConfig

    if not conf or set(conf) <= CONF_KEYS:
        return RunConfig.load(conf.get("config", DEFAULT_CONFIG), conf.get("overrides"))
    data = {key: value for key, value in conf.items() if key != "run_id"}
    return RunConfig.model_validate(data)


def _storage(cfg):
    from stacpipe.storage import LocalBackend

    if cfg.output_prefix.startswith("s3://"):
        raise AirflowException("S3 output is not enabled in the local Airflow stack")
    path = Path(cfg.output_prefix)
    if not path.is_absolute():
        path = OUTPUT_ROOT / path
    return LocalBackend(path)


def _write_json(path: Path, data) -> str:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return str(path)


def _counts(records: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for record in records:
        key = record["status"].split(":", 1)[0]
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def t_search(**context) -> str:
    from stacpipe import pipeline

    cfg = _load_config(context["dag_run"].conf or {})
    found = pipeline.stage_search(cfg)
    path = _write_json(_run_dir(context) / "items.json", found["items"])
    log.info(
        "stage=search matched=%s collected=%s pages=%s dropped_baselines=%s config=%s output=%s",
        found["matched"],
        found["collected"],
        found["pages"],
        found["dropped_baseline_ids"],
        {"aoi": cfg.aoi, "start": cfg.start, "end": cfg.end, "bands": cfg.bands},
        cfg.output_prefix,
    )
    log.info("stage=search items=%s", [(item["id"], item["datetime"], item["tile"]) for item in found["items"]])
    return path


def t_preflight(**context) -> str:
    from stacpipe import pipeline

    cfg = _load_config(context["dag_run"].conf or {})
    items_path = context["ti"].xcom_pull(task_ids="t_search")
    items = json.loads(Path(items_path).read_text())
    records = pipeline.stage_preflight(cfg, items, _storage(cfg))
    path = _write_json(_run_dir(context) / "preflight.json", records)
    log.info("stage=preflight counts=%s", _counts(records))
    for record in records:
        log.info(
            "stage=preflight item=%s status=%s reason=%s valid_fraction=%s scl_bytes=%s preflight_s=%s",
            record["item"]["id"],
            record["status"],
            record["reason"],
            record["valid_fraction"],
            record["scl_preflight_bytes_est"],
            record["preflight_s"],
        )
    failed = [record["item"]["id"] for record in records if record["status"] == "failed_retryable"]
    if failed:
        raise AirflowException(f"preflight left retryable failures: {failed}")
    return path


def t_build(**context) -> str:
    from stacpipe import metrics, pipeline
    from stacpipe.state import utc_now

    cfg = _load_config(context["dag_run"].conf or {})
    preflight_path = context["ti"].xcom_pull(task_ids="t_preflight")
    records = json.loads(Path(preflight_path).read_text())
    storage = _storage(cfg)
    run_name = _run_name(context)
    built = pipeline.stage_build(cfg, records, storage, run_id=run_name, mode="airflow", ts_utc=utc_now())
    metrics.append_rows(storage, built["rows"])
    path = _write_json(_run_dir(context) / "build.json", built["records"])
    log.info("stage=build counts=%s stage_s=%s", _counts(built["rows"]), built["stage_s"])
    for row in built["rows"]:
        log.info(
            "stage=build item=%s status=%s reason=%s masked_fraction=%s scl_bytes=%s mask_bytes=%s "
            "spectral_bytes=%s latency_s=%s notes=%s",
            row["source_item_id"],
            row["status"],
            row["reason"],
            row["masked_fraction"],
            row["scl_preflight_bytes_est"],
            row["mask_bytes_est"],
            row["spectral_bytes_est"],
            row["latency_s"],
            row["notes"],
        )
    failed = [row["source_item_id"] for row in built["rows"] if row["status"] == "failed_retryable"]
    if failed:
        raise AirflowException(f"build left retryable failures: {failed}")
    return path


def t_report(**context) -> str:
    from stacpipe import pipeline

    cfg = _load_config(context["dag_run"].conf or {})
    storage = _storage(cfg)
    report = pipeline.stage_report(storage)
    summary = report["summary"]
    path = _write_json(_run_dir(context) / "report.json", report)
    log.info("stage=report catalog=%s collection=%s items=%s", report["catalog"], report["collection"], report["items"])
    log.info("stage=report counts=%s skip_percent=%s", summary["counts"], summary["skip_percent"])
    log.info(
        "stage=report before_after before_full_download_bytes=%s before_scene_uncompressed_bytes=%s "
        "after_total_est_bytes=%s after_mask_est_bytes=%s saved_ratio=%s median_latency_s=%s",
        summary["bytes"]["full_download_bytes"],
        summary["bytes"]["scene_uncompressed_bytes"],
        summary["bytes"]["total_est"],
        summary["bytes"]["mask_est"],
        summary["bytes"]["saved_ratio"],
        summary["median_latency_s"],
    )
    return path


with DAG(
    dag_id="stac_pipeline",
    description="QA-first Sentinel-2 chip ingestion: search -> preflight -> build -> report",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(seconds=30)},
    tags=["stacpipe", "sentinel-2"],
) as dag:
    search = PythonOperator(task_id="t_search", python_callable=t_search)
    preflight = PythonOperator(task_id="t_preflight", python_callable=t_preflight)
    build = PythonOperator(task_id="t_build", python_callable=t_build)
    report = PythonOperator(task_id="t_report", python_callable=t_report)

    search >> preflight >> build >> report
