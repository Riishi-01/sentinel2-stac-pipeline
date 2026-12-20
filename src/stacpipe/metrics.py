"""Metrics CSV rows and the summary derived from them."""

from __future__ import annotations

import csv
import io
import json
import statistics
from datetime import datetime, timezone

from stacpipe.storage import Storage
from stacpipe.version import pipeline_version

RUNS_KEY = "metrics/runs.csv"
SUMMARY_KEY = "metrics/summary.json"
LAST_RUN_KEY = "metrics/last_run.json"

COLUMNS = [
    "run_id",
    "ts_utc",
    "mode",
    "source_item_id",
    "output_item_id",
    "lineage_hash",
    "status",
    "reason",
    "valid_fraction",
    "masked_fraction",
    "scl_preflight_bytes_est",
    "mask_bytes_est",
    "spectral_bytes_est",
    "scene_uncompressed_bytes",
    "full_download_bytes",
    "saved_ratio",
    "latency_s",
    "pipeline_version",
    "notes",
]

# Fixed note vocabulary so notes stay filterable.
NOTES = ("clipped", "forced", "cached")

CACHEABLE_STATUS = ("done", "skipped_cloud")


def _category(status: str) -> str:
    return status.split(":", 1)[0]


def make_row(
    *,
    run_id: str,
    ts_utc: str,
    mode: str,
    source_item_id: str,
    status: str,
    output_item_id: str | None = None,
    lineage: str | None = None,
    reason: str | None = None,
    valid_fraction: float | None = None,
    masked_fraction: float | None = None,
    scl_bytes: int = 0,
    mask_bytes: int = 0,
    spectral_bytes: int = 0,
    scene_bytes: int | None = None,
    full_download_bytes: int | None = None,
    latency_s: float = 0.0,
    notes: list[str] | None = None,
) -> dict:
    ratio: float | str = ""
    if status != "skipped_cached" and scene_bytes:
        ratio = round(1 - (scl_bytes + mask_bytes + spectral_bytes) / scene_bytes, 6)
    return {
        "run_id": run_id,
        "ts_utc": ts_utc,
        "mode": mode,
        "source_item_id": source_item_id,
        "output_item_id": output_item_id or "",
        "lineage_hash": lineage or "",
        "status": status,
        "reason": reason or "",
        "valid_fraction": "" if valid_fraction is None else valid_fraction,
        "masked_fraction": "" if masked_fraction is None else masked_fraction,
        "scl_preflight_bytes_est": scl_bytes,
        "mask_bytes_est": mask_bytes,
        "spectral_bytes_est": spectral_bytes,
        "scene_uncompressed_bytes": "" if scene_bytes is None else scene_bytes,
        "full_download_bytes": "" if full_download_bytes is None else full_download_bytes,
        "saved_ratio": ratio,
        "latency_s": round(latency_s, 6),
        "pipeline_version": pipeline_version(),
        "notes": ";".join(notes or []),
    }


def append_rows(storage: Storage, rows: list[dict]) -> None:
    """Append rows to runs.csv, writing the header only when the file is new."""
    if not rows:
        return
    existing = ""
    if storage.exists(RUNS_KEY):
        existing = storage.get(RUNS_KEY).decode("utf-8")
        if existing and not existing.endswith("\n"):
            existing += "\n"
    buffer = io.StringIO(existing)
    buffer.seek(0, io.SEEK_END)
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n", extrasaction="raise")
    if not existing:
        writer.writeheader()
    for row in rows:
        writer.writerow({column: row.get(column, "") for column in COLUMNS})
    storage.put(RUNS_KEY, buffer.getvalue().encode("utf-8"))


def read_rows(storage: Storage) -> list[dict]:
    if not storage.exists(RUNS_KEY):
        return []
    text = storage.get(RUNS_KEY).decode("utf-8")
    return list(csv.DictReader(io.StringIO(text)))


def _number(value: str) -> float | None:
    return float(value) if value not in ("", None) else None


def summarize_rows(rows: list[dict]) -> dict:
    """Aggregate all rows; cached rows are counted but excluded from byte and latency totals."""
    counts: dict[str, int] = {}
    statuses: dict[str, int] = {}
    for row in rows:
        status = row["status"]
        statuses[status] = statuses.get(status, 0) + 1
        category = _category(status)
        counts[category] = counts.get(category, 0) + 1

    worked = [row for row in rows if row["status"] != "skipped_cached"]
    scl_total = int(sum(int(row["scl_preflight_bytes_est"] or 0) for row in worked))
    mask_total = int(sum(int(row.get("mask_bytes_est") or 0) for row in worked))
    spectral_total = int(sum(int(row["spectral_bytes_est"] or 0) for row in worked))
    scene_total = int(sum(int(row["scene_uncompressed_bytes"] or 0) for row in worked))
    full_total = int(sum(int(row["full_download_bytes"] or 0) for row in worked))
    total_est = scl_total + mask_total + spectral_total

    latencies = [float(row["latency_s"]) for row in worked if row["latency_s"] not in ("", None)]
    skipped = sum(counts.get(status, 0) for status in ("skipped_cached", "skipped_cloud", "skipped_no_overlap"))
    return {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pipeline_version": pipeline_version(),
        "rows": len(rows),
        "runs": len({row["run_id"] for row in rows}),
        "counts": dict(sorted(counts.items())),
        "statuses": dict(sorted(statuses.items())),
        "bytes": {
            "scl_preflight_est": scl_total,
            "mask_est": mask_total,
            "spectral_est": spectral_total,
            "total_est": total_est,
            "scene_uncompressed_bytes": scene_total,
            "full_download_bytes": full_total,
            "saved_ratio": round(1 - total_est / scene_total, 6) if scene_total else None,
        },
        "median_latency_s": round(statistics.median(latencies), 6) if latencies else None,
        "skip_percent": round(100 * skipped / len(rows), 3) if rows else 0.0,
    }


def write_summary(storage: Storage) -> dict:
    summary = summarize_rows(read_rows(storage))
    storage.put(SUMMARY_KEY, json.dumps(summary, indent=2, sort_keys=True).encode("utf-8"))
    return summary
