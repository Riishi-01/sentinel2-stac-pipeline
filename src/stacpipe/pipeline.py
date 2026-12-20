"""Stage functions and run() orchestration. No CLI, HTTP server or storage-provider code lives here."""

from __future__ import annotations

import json
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import rasterio
from affine import Affine

from stacpipe import catalog, metrics, qa, search
from stacpipe.config import RunConfig
from stacpipe.contract import check_input, check_output
from stacpipe.grid import (
    aoi_bounds_in_crs,
    chip_from_dict,
    chip_grid,
    chip_to_dict,
    derive_band_grid,
)
from stacpipe.io_cog import ReadContractError, read_bands, write_cog
from stacpipe.item import build_output_item
from stacpipe.mask import read_mask
from stacpipe.retry import retry_call
from stacpipe.state import (
    TERMINAL_STATUSES,
    aoi_hash,
    ledger_get,
    ledger_key,
    ledger_put,
    lineage_hash,
    output_item_id,
    outputs_exist,
    params_hash,
    sha256_hex,
    utc_now,
)
from stacpipe.storage import Storage
from stacpipe.version import build_info, pipeline_version

RETRYABLE = (
    httpx.TransportError,
    httpx.HTTPStatusError,
    rasterio.errors.RasterioIOError,
    TimeoutError,
    ConnectionError,
)


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(3)}"


def stage_search(cfg: RunConfig, client: httpx.Client | None = None) -> dict:
    return search.search_items(cfg, client=client)


def _lookup_cache(cfg: RunConfig, stub: dict, storage: Storage) -> tuple[str, dict | None]:
    lineage = lineage_hash(stub["id"], cfg)
    if cfg.force:
        return lineage, None
    record = ledger_get(storage, lineage)
    if record and record.get("status") in TERMINAL_STATUSES and outputs_exist(storage, record):
        return lineage, record
    return lineage, None


def _new_record(stub: dict, lineage: str, output_id: str) -> dict:
    return {
        "item": stub,
        "lineage_hash": lineage,
        "output_item_id": output_id,
        "status": None,
        "reason": None,
        "valid_fraction": None,
        "scl_preflight_bytes_est": 0,
        "preflight_s": 0.0,
        "chip": None,
        "notes": [],
    }


def stage_preflight(cfg: RunConfig, items: list[dict], storage: Storage) -> list[dict]:
    """Read-only per-item gate: contract checks, grid, SCL fraction, and cache lookup."""
    records = []
    for stub in items:
        started = time.perf_counter()
        lineage, cached = _lookup_cache(cfg, stub, storage)
        output_id = (cached or {}).get("output_item_id") or output_item_id(stub["id"], cfg)
        record = _new_record(stub, lineage, output_id)

        if cached:
            record.update(
                status="skipped_cached",
                reason=f"ledger_{cached['status']}",
                valid_fraction=cached.get("valid_fraction"),
                notes=["cached"],
            )
            record["preflight_s"] = round(time.perf_counter() - started, 4)
            records.append(record)
            continue

        failure = check_input(stub, cfg)
        if failure:
            record.update(status=failure, reason=failure.split(":", 1)[1])
            record["preflight_s"] = round(time.perf_counter() - started, 4)
            records.append(record)
            continue

        epsg = int(stub["epsg"])
        bounds = aoi_bounds_in_crs(cfg.aoi, epsg)
        try:
            quality = retry_call(lambda: qa.preflight_quality(stub, bounds, cfg), retry_on=RETRYABLE)
        except RETRYABLE as exc:
            record.update(status="failed_retryable", reason=type(exc).__name__)
            record["preflight_s"] = round(time.perf_counter() - started, 4)
            records.append(record)
            continue

        if quality["status"] != "ready":
            record.update(status=quality["status"], reason=quality.get("reason", quality["status"]))
            record["preflight_s"] = round(time.perf_counter() - started, 4)
            records.append(record)
            continue

        scl_grid = quality["scl_grid"]
        band_gsd = float(stub["assets"][cfg.bands[0]]["gsd"])
        derived = derive_band_grid(
            Affine(*scl_grid["transform"]),
            scl_grid["width"],
            scl_grid["height"],
            scl_grid["pixel_size"],
            band_gsd,
        )
        if derived is None:
            record.update(status="rejected_contract:band_gsd_mismatch", reason="band_gsd_mismatch")
            record["preflight_s"] = round(time.perf_counter() - started, 4)
            records.append(record)
            continue

        band_transform, band_width, band_height = derived
        chip, grid_failure = chip_grid(cfg, epsg, band_transform, band_width, band_height)
        if chip is None:
            record.update(status=grid_failure, reason=grid_failure.split(":", 1)[-1])
            record["preflight_s"] = round(time.perf_counter() - started, 4)
            records.append(record)
            continue

        record.update(
            valid_fraction=quality["valid_fraction"],
            scl_preflight_bytes_est=quality["scl_preflight_bytes_est"],
            scl_overview_index=quality.get("scl_overview_index"),
            scl_resolution_m=quality.get("scl_resolution_m"),
            chip=chip_to_dict(chip),
        )
        if quality["valid_fraction"] < cfg.valid_fraction_min:
            record.update(status="skipped_cloud", reason="valid_fraction_below_min")
        else:
            record.update(status="ready", reason=None)
        record["preflight_s"] = round(time.perf_counter() - started, 4)
        records.append(record)
    return records


def _scene_uncompressed_bytes(stub: dict, cfg: RunConfig) -> int | None:
    total = 0
    for band in cfg.bands:
        shape = ((stub.get("assets") or {}).get(band) or {}).get("proj_shape")
        if not shape or len(shape) != 2:
            return None
        total += int(shape[0]) * int(shape[1]) * 2
    return total


def _download_bytes(stub: dict, cfg: RunConfig, client: httpx.Client | None) -> int | None:
    hrefs = []
    for band in cfg.bands:
        href = ((stub.get("assets") or {}).get(band) or {}).get("href")
        if not isinstance(href, str) or not href.startswith(("http://", "https://")):
            return None
        hrefs.append(href)
    sizes = search.probe_sizes(hrefs, client)
    if any(size is None for size in sizes.values()):
        return None
    return int(sum(sizes.values()))


def _ledger_record(
    cfg: RunConfig,
    stub: dict,
    lineage: str,
    status: str,
    outputs: list[dict],
    valid_fraction: float | None,
    masked_fraction: float | None,
    scl_bytes: int,
    mask_bytes: int,
    spectral_bytes: int,
    scene_bytes: int | None,
    full_bytes: int | None,
    latency_s: float,
    created_utc: str,
) -> dict:
    return {
        "lineage_hash": lineage,
        "source_item_id": stub["id"],
        "output_item_id": None,
        "pipeline_version": pipeline_version(),
        "git_sha": build_info()["git_sha"],
        "aoi_hash": aoi_hash(cfg),
        "params_hash": params_hash(cfg),
        "status": status,
        "valid_fraction": valid_fraction,
        "masked_fraction": masked_fraction,
        "created_utc": created_utc,
        "outputs": outputs,
        "bytes": {
            "scl_preflight_est": scl_bytes,
            "mask_est": mask_bytes,
            "spectral_est": spectral_bytes,
            "scene_uncompressed_bytes": scene_bytes,
            "full_download_bytes": full_bytes,
        },
        "latency_s": round(latency_s, 6),
    }


def _notes(record: dict, cfg: RunConfig) -> list[str]:
    notes = []
    chip = record.get("chip") or {}
    if chip.get("clipped"):
        notes.append("clipped")
    if cfg.force:
        notes.append("forced")
    return notes


def stage_build(
    cfg: RunConfig,
    records: list[dict],
    storage: Storage,
    *,
    run_id: str,
    mode: str = "cli",
    ts_utc: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    """Consume preflight records: read bands, write COG -> item -> ledger, and build metric rows."""
    ts = ts_utc or utc_now()
    rows: list[dict] = []
    results: list[dict] = []
    started_all = time.perf_counter()

    for record in records:
        stub = record["item"]
        status = record["status"]
        started = time.perf_counter()
        common = {
            "run_id": run_id,
            "ts_utc": ts,
            "mode": mode,
            "source_item_id": stub["id"],
            "lineage": record["lineage_hash"],
            "valid_fraction": record.get("valid_fraction"),
        }

        if status in ("skipped_cached", "skipped_no_overlap", "failed_retryable") or status.startswith("rejected_contract"):
            notes = ["cached"] if status == "skipped_cached" else []
            row = metrics.make_row(
                **common,
                output_item_id=record.get("output_item_id"),
                status=status,
                reason=record.get("reason"),
                latency_s=record.get("preflight_s", 0.0),
                notes=notes,
            )
            rows.append(row)
            results.append(
                {
                    "source_item_id": stub["id"],
                    "output_item_id": row["output_item_id"],
                    "lineage_hash": record["lineage_hash"],
                    "status": status,
                    "reason": record.get("reason"),
                    "outputs": [],
                    "latency_s": row["latency_s"],
                    "notes": notes,
                }
            )
            continue

        notes = _notes(record, cfg)
        scene_bytes = _scene_uncompressed_bytes(stub, cfg)
        full_bytes = _download_bytes(stub, cfg, client)
        scl_bytes = int(record.get("scl_preflight_bytes_est") or 0)
        lineage = record["lineage_hash"]

        if cfg.force and storage.exists(ledger_key(lineage)):
            storage.delete(ledger_key(lineage))

        if status == "skipped_cloud":
            latency = record.get("preflight_s", 0.0) + (time.perf_counter() - started)
            ledger = _ledger_record(
                cfg, stub, lineage, "skipped_cloud", [], record.get("valid_fraction"), None,
                scl_bytes, 0, 0, scene_bytes, full_bytes, latency, ts,
            )
            ledger_put(storage, ledger)
            row = metrics.make_row(
                **common,
                output_item_id=record.get("output_item_id"),
                status="skipped_cloud",
                reason=record.get("reason"),
                scl_bytes=scl_bytes,
                spectral_bytes=0,
                scene_bytes=scene_bytes,
                full_download_bytes=full_bytes,
                latency_s=latency,
                notes=notes,
            )
            rows.append(row)
            results.append(
                {
                    "source_item_id": stub["id"],
                    "output_item_id": row["output_item_id"],
                    "lineage_hash": lineage,
                    "status": "skipped_cloud",
                    "reason": record.get("reason"),
                    "outputs": [],
                    "latency_s": row["latency_s"],
                    "notes": notes,
                }
            )
            continue

        # status == "ready"
        chip = chip_from_dict(record["chip"])
        output_id = record["output_item_id"]
        try:
            read = retry_call(lambda: read_bands(stub, chip, cfg), retry_on=RETRYABLE)
            mask_read = retry_call(lambda: read_mask(stub, chip, cfg), retry_on=RETRYABLE)
        except ReadContractError as exc:
            row = metrics.make_row(
                **common, output_item_id=output_id, status=f"rejected_contract:{exc.code}",
                reason=exc.code, scl_bytes=scl_bytes, scene_bytes=scene_bytes, notes=notes,
            )
            rows.append(row)
            results.append(
                {
                    "source_item_id": stub["id"], "output_item_id": output_id, "lineage_hash": lineage,
                    "status": row["status"], "reason": exc.code, "outputs": [], "latency_s": row["latency_s"],
                    "notes": notes,
                }
            )
            continue
        except RETRYABLE as exc:
            row = metrics.make_row(
                **common, output_item_id=output_id, status="failed_retryable", reason=type(exc).__name__,
                scl_bytes=scl_bytes, scene_bytes=scene_bytes, notes=notes,
            )
            rows.append(row)
            results.append(
                {
                    "source_item_id": stub["id"], "output_item_id": output_id, "lineage_hash": lineage,
                    "status": "failed_retryable", "reason": type(exc).__name__, "outputs": [],
                    "latency_s": row["latency_s"], "notes": notes,
                }
            )
            continue

        arrays = read["arrays"]
        mask = mask_read["mask"]
        mask_read_bytes = mask_read["bytes_read"]
        with tempfile.TemporaryDirectory(prefix="stacpipe-") as temp_dir:
            cog_path = Path(temp_dir) / "chip.tif"
            mask_path = Path(temp_dir) / "mask.tif"
            cog_meta = write_cog(cog_path, arrays, chip.transform, chip.epsg)
            mask_meta = write_cog(
                mask_path, mask[None, :, :], chip.transform, chip.epsg, dtype="uint8", nodata=0
            )
            cog_bytes = cog_path.read_bytes()
            mask_file_bytes = mask_path.read_bytes()

        item = build_output_item(
            stub, cfg, chip, cog_meta, output_id, pipeline_version(),
            mask_meta=mask_meta, masked_fraction=mask_read["masked_fraction"],
        )
        expected = {
            "size": cog_meta["size"],
            "sha256": cog_meta["sha256"],
            "mask_meta": mask_meta,
            "mask": mask,
            "masked_fraction": mask_read["masked_fraction"],
            "stub": stub,
            "chip": chip,
            "arrays": arrays,
            "pipeline_version": pipeline_version(),
        }
        problems = check_output(item, cfg, expected)
        latency = record.get("preflight_s", 0.0) + (time.perf_counter() - started)
        if problems:
            status = f"rejected_contract:{problems[0]}"
            row = metrics.make_row(
                **common, output_item_id=output_id, status=status, reason=problems[0],
                scl_bytes=scl_bytes, scene_bytes=scene_bytes, latency_s=latency, notes=notes,
            )
            rows.append(row)
            results.append(
                {
                    "source_item_id": stub["id"], "output_item_id": output_id, "lineage_hash": lineage,
                    "status": status, "reason": problems[0], "outputs": [], "latency_s": row["latency_s"],
                    "notes": notes,
                }
            )
            continue

        cog_key = f"ard/{output_id}.tif"
        mask_key = f"ard/{output_id}_mask.tif"
        item_key = f"stac/{output_id}.json"
        item_bytes = json.dumps(item, indent=2, sort_keys=True).encode("utf-8")
        storage.put(cog_key, cog_bytes)
        storage.put(mask_key, mask_file_bytes)
        storage.put(item_key, item_bytes)

        outputs = [
            {"key": cog_key, "size": cog_meta["size"], "sha256": cog_meta["sha256"]},
            {"key": mask_key, "size": mask_meta["size"], "sha256": mask_meta["sha256"]},
            {"key": item_key, "size": len(item_bytes), "sha256": sha256_hex(item_bytes)},
        ]
        ledger = _ledger_record(
            cfg, stub, lineage, "done", outputs, record.get("valid_fraction"),
            mask_read["masked_fraction"], scl_bytes, mask_read_bytes, read["bytes_read"],
            scene_bytes, full_bytes, latency, ts,
        )
        ledger["output_item_id"] = output_id
        ledger_put(storage, ledger)

        row = metrics.make_row(
            **common,
            output_item_id=output_id,
            status="done",
            masked_fraction=mask_read["masked_fraction"],
            scl_bytes=scl_bytes,
            mask_bytes=mask_read_bytes,
            spectral_bytes=read["bytes_read"],
            scene_bytes=scene_bytes,
            full_download_bytes=full_bytes,
            latency_s=latency,
            notes=notes,
        )
        rows.append(row)
        results.append(
            {
                "source_item_id": stub["id"],
                "output_item_id": output_id,
                "lineage_hash": lineage,
                "status": "done",
                "reason": None,
                "outputs": [cog_key, mask_key, item_key],
                "latency_s": row["latency_s"],
                "notes": notes,
            }
        )

    return {"records": results, "rows": rows, "stage_s": round(time.perf_counter() - started_all, 4)}


def stage_report(storage: Storage) -> dict:
    catalog_result = catalog.regenerate_catalog(storage)
    summary = metrics.write_summary(storage)
    return {
        "catalog": catalog_result["catalog"],
        "collection": catalog_result["collection"],
        "items": catalog_result["items"],
        "summary": summary,
    }


def _count_statuses(records: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for record in records:
        key = record["status"].split(":", 1)[0]
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _select_batch(cfg: RunConfig, items: list[dict], storage: Storage, max_items: int | None) -> tuple[list[dict], int]:
    """Keep cached items (free, for reporting) plus at most max_items pending items; count the deferred."""
    if max_items is None:
        return list(items), 0
    selected: list[dict] = []
    deferred = 0
    budget = max_items
    for stub in items:
        _, cached = _lookup_cache(cfg, stub, storage)
        if cached is not None:
            selected.append(stub)
        elif budget > 0:
            selected.append(stub)
            budget -= 1
        else:
            deferred += 1
    return selected, deferred


def run(
    cfg: RunConfig,
    storage: Storage,
    *,
    mode: str = "cli",
    client: httpx.Client | None = None,
    max_items: int | None = None,
) -> dict:
    """Search -> preflight -> build -> report. dry_run stops after preflight without writing.

    max_items bounds the pending items processed in one invocation; cached items do not consume
    the budget, so repeating the call resumes through the ledger without any cursor state.
    """
    if max_items is not None and max_items < 1:
        raise ValueError("max_items must be >= 1")
    run_id = new_run_id()
    ts = utc_now()
    timings: dict[str, float] = {}

    started = time.perf_counter()
    found = stage_search(cfg, client=client)
    timings["search"] = round(time.perf_counter() - started, 4)
    items, deferred = _select_batch(cfg, found["items"], storage, max_items)
    search_summary = {key: found[key] for key in ("matched", "collected", "pages", "dropped_baseline_ids")}
    search_summary.update(selected=len(items), deferred=deferred)

    started = time.perf_counter()
    records = stage_preflight(cfg, items, storage)
    timings["preflight"] = round(time.perf_counter() - started, 4)

    if cfg.dry_run:
        failed = sum(1 for record in records if record["status"] == "failed_retryable")
        exit_code = 2 if failed else 0
        return {
            "command": "run",
            "mode": mode,
            "run_id": run_id,
            "ts_utc": ts,
            "dry_run": True,
            "search": search_summary,
            "counts": _count_statuses(records),
            "remaining": deferred + failed,
            "stage_latency_s": timings,
            "exit_code": exit_code,
        }

    started = time.perf_counter()
    built = stage_build(cfg, records, storage, run_id=run_id, mode=mode, ts_utc=ts, client=client)
    metrics.append_rows(storage, built["rows"])
    timings["build"] = round(time.perf_counter() - started, 4)

    started = time.perf_counter()
    report = stage_report(storage)
    timings["report"] = round(time.perf_counter() - started, 4)

    failed = sum(1 for row in built["rows"] if row["status"] == "failed_retryable")
    exit_code = 2 if failed else 0
    remaining = deferred + failed
    run_counts = _count_statuses(built["rows"])
    last_run = {
        "run_id": run_id,
        "mode": mode,
        "ts_utc": ts,
        "search": search_summary,
        "counts": run_counts,
        "remaining": remaining,
        "bytes": report["summary"]["bytes"],
        "stage_latency_s": timings,
        "exit_code": exit_code,
        "build_info": build_info(),
    }
    storage.put(metrics.LAST_RUN_KEY, json.dumps(last_run, indent=2, sort_keys=True).encode("utf-8"))

    return {
        "command": "run",
        "mode": mode,
        "run_id": run_id,
        "search": search_summary,
        "counts": run_counts,
        "remaining": remaining,
        "bytes": report["summary"]["bytes"],
        "catalog": report["catalog"],
        "collection": report["collection"],
        "metrics": metrics.RUNS_KEY,
        "summary": metrics.SUMMARY_KEY,
        "last_run": metrics.LAST_RUN_KEY,
        "stage_latency_s": timings,
        "exit_code": exit_code,
    }
