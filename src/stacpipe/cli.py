"""argparse CLI: search, preflight, build, run, report. JSON on stdout, logs on stderr."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from pydantic import ValidationError

from stacpipe import metrics, pipeline
from stacpipe.config import RunConfig
from stacpipe.search import SearchError
from stacpipe.state import utc_now
from stacpipe.storage import LocalBackend

LOG = logging.getLogger("stacpipe")


class UsageError(Exception):
    """Bad configuration, arguments, or input files (exit code 1)."""


class CliParser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse defaults to exit code 2, which means retryable failure here
        raise UsageError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = CliParser(prog="stacpipe", description="QA-first STAC ingestion pipeline")
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=CliParser)

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--config", help="path to RunConfig JSON")
        sub.add_argument("--aoi", help="bbox 'minx,miny,maxx,maxy' or GeoJSON Polygon/MultiPolygon JSON")
        sub.add_argument("--start", help="ISO date/datetime")
        sub.add_argument("--end", help="ISO date/datetime")
        sub.add_argument("--bands", help="comma-separated band list, e.g. red,green,blue,nir")
        sub.add_argument("--output-prefix", help="local output directory (s3:// in cloud deployment)")
        sub.add_argument("--force", action="store_true", help="ignore cached ledger entries")
        sub.add_argument("--dry-run", action="store_true", help="search + preflight only, no writes")

    search_cmd = subparsers.add_parser("search", help="query Earth Search and print item summaries")
    add_common(search_cmd)
    search_cmd.add_argument("--out", help="write full item stubs to this JSON file")
    search_cmd.set_defaults(handler=_cmd_search)

    preflight_cmd = subparsers.add_parser("preflight", help="run contract, grid, and SCL gate per item")
    add_common(preflight_cmd)
    preflight_cmd.add_argument("--items", required=True, help="items.json from the search stage")
    preflight_cmd.add_argument("--out", help="write preflight records to this JSON file")
    preflight_cmd.set_defaults(handler=_cmd_preflight)

    build_cmd = subparsers.add_parser("build", help="read bands and publish COG, item, ledger")
    add_common(build_cmd)
    build_cmd.add_argument("--preflight", required=True, help="preflight.json from the preflight stage")
    build_cmd.add_argument("--out", help="write build results to this JSON file")
    build_cmd.set_defaults(handler=_cmd_build)

    run_cmd = subparsers.add_parser("run", help="search, preflight, build, report")
    add_common(run_cmd)
    run_cmd.set_defaults(handler=_cmd_run)

    report_cmd = subparsers.add_parser("report", help="regenerate catalog and metrics summary")
    add_common(report_cmd)
    report_cmd.set_defaults(handler=_cmd_report)
    return parser


def _parse_aoi_arg(value: str):
    text = value.strip()
    if text.startswith("{"):
        return json.loads(text)
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != 4:
        raise UsageError("--aoi must be four comma-separated numbers or a GeoJSON geometry")
    try:
        return [float(part) for part in parts]
    except ValueError as exc:
        raise UsageError("--aoi contains non-numeric values") from exc


def _load_config(args) -> RunConfig:
    overrides: dict = {}
    if getattr(args, "aoi", None) is not None:
        overrides["aoi"] = _parse_aoi_arg(args.aoi)
    if getattr(args, "start", None):
        overrides["start"] = args.start
    if getattr(args, "end", None):
        overrides["end"] = args.end
    if getattr(args, "bands", None):
        overrides["bands"] = [band.strip() for band in args.bands.split(",") if band.strip()]
    if getattr(args, "output_prefix", None):
        overrides["output_prefix"] = args.output_prefix
    if getattr(args, "force", False):
        overrides["force"] = True
    if getattr(args, "dry_run", False):
        overrides["dry_run"] = True
    try:
        return RunConfig.load(getattr(args, "config", None), overrides)
    except ValidationError as exc:
        raise UsageError(f"invalid config: {exc}") from exc
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise UsageError(f"cannot load config: {exc}") from exc


def _make_storage(cfg: RunConfig) -> LocalBackend:
    if cfg.output_prefix.startswith("s3://"):
        raise UsageError("s3:// output prefixes need the cloud deployment (not part of the local build)")
    return LocalBackend(cfg.output_prefix)


def _read_json(path: str):
    try:
        return json.loads(Path(path).read_text())
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UsageError(f"{path} is not valid JSON: {exc}") from exc


def _write_json(path: str, data) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def _counts_from_records(records: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for record in records:
        key = record["status"].split(":", 1)[0]
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _cmd_search(args) -> tuple[dict, int]:
    cfg = _load_config(args)
    found = pipeline.stage_search(cfg)
    if args.out:
        _write_json(args.out, found["items"])
    summary = {
        "command": "search",
        "matched": found["matched"],
        "collected": found["collected"],
        "pages": found["pages"],
        "dropped_baseline_ids": found["dropped_baseline_ids"],
        "items": [
            {
                "id": item["id"],
                "datetime": item["datetime"],
                "cloud_cover": item["cloud_cover"],
                "processing_baseline": item["processing_baseline"],
                "epsg": item["epsg"],
                "tile": item["tile"],
            }
            for item in found["items"]
        ],
    }
    if args.out:
        summary["items_file"] = args.out
    return summary, 0


def _cmd_preflight(args) -> tuple[dict, int]:
    cfg = _load_config(args)
    storage = _make_storage(cfg)
    items = _read_json(args.items)
    if not isinstance(items, list):
        raise UsageError("--items file must contain a JSON list")
    records = pipeline.stage_preflight(cfg, items, storage)
    if args.out:
        _write_json(args.out, records)
    counts = _counts_from_records(records)
    summary = {
        "command": "preflight",
        "counts": counts,
        "items": [
            {
                "id": record["item"]["id"],
                "status": record["status"],
                "reason": record["reason"],
                "valid_fraction": record["valid_fraction"],
                "scl_preflight_bytes_est": record["scl_preflight_bytes_est"],
            }
            for record in records
        ],
    }
    if args.out:
        summary["preflight_file"] = args.out
    return summary, 2 if counts.get("failed_retryable") else 0


def _cmd_build(args) -> tuple[dict, int]:
    cfg = _load_config(args)
    storage = _make_storage(cfg)
    records = _read_json(args.preflight)
    if not isinstance(records, list):
        raise UsageError("--preflight file must contain a JSON list")
    run_id = pipeline.new_run_id()
    built = pipeline.stage_build(cfg, records, storage, run_id=run_id, mode="cli", ts_utc=utc_now())
    metrics.append_rows(storage, built["rows"])
    if args.out:
        _write_json(args.out, built["records"])
    counts = _counts_from_records([{"status": row["status"]} for row in built["rows"]])
    summary = {
        "command": "build",
        "run_id": run_id,
        "counts": counts,
        "records": built["records"],
        "stage_latency_s": built["stage_s"],
    }
    if args.out:
        summary["build_file"] = args.out
    return summary, 2 if counts.get("failed_retryable") else 0


def _cmd_run(args) -> tuple[dict, int]:
    cfg = _load_config(args)
    storage = _make_storage(cfg)
    summary = pipeline.run(cfg, storage, mode="cli")
    return summary, summary["exit_code"]


def _cmd_report(args) -> tuple[dict, int]:
    cfg = _load_config(args)
    storage = _make_storage(cfg)
    report = pipeline.stage_report(storage)
    summary = {
        "command": "report",
        "catalog": report["catalog"],
        "collection": report["collection"],
        "items": report["items"],
        "summary": report["summary"],
    }
    return summary, 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(message)s", force=True)
    for noisy in ("httpx", "rasterio", "botocore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        summary, exit_code = args.handler(args)
    except UsageError as exc:
        LOG.error("%s", exc)
        print(json.dumps({"error": str(exc), "exit_code": 1}))
        return 1
    except SearchError as exc:
        LOG.error("search failed: %s", exc)
        print(json.dumps({"error": str(exc), "exit_code": 2}))
        return 2
    except Exception as exc:  # unexpected I/O or raster failure: still print a JSON summary
        LOG.exception("run failed")
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}", "exit_code": 2}))
        return 2
    print(json.dumps(summary, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
