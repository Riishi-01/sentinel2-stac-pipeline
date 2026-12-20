"""Canonical hashing and the lineage ledger (written last for every item)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from stacpipe.config import RunConfig
from stacpipe.storage import Storage
from stacpipe.version import pipeline_version

TERMINAL_STATUSES = ("done", "skipped_cloud")
OUTPUT_PROFILE = {"dtype": "uint16", "compress": "DEFLATE", "predictor": 2, "blocksize": 512}
MASK_PROFILE = {"dtype": "uint8", "nodata": 0, "compress": "DEFLATE", "predictor": 2, "blocksize": 512}


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def aoi_hash(cfg: RunConfig) -> str:
    return sha256_hex(canonical_json({"bbox": cfg.aoi}))


def params_dict(cfg: RunConfig) -> dict:
    return {
        "bands": cfg.bands,
        "valid_fraction_min": cfg.valid_fraction_min,
        "invalid_scl_classes": sorted(cfg.invalid_scl_classes),
        "max_chip_px": cfg.max_chip_px,
        "profile": OUTPUT_PROFILE,
        "mask_profile": MASK_PROFILE,
    }


def params_hash(cfg: RunConfig) -> str:
    return sha256_hex(canonical_json(params_dict(cfg)))


def lineage_hash(source_item_id: str, cfg: RunConfig) -> str:
    payload = {
        "source_item_id": source_item_id,
        "aoi_hash": aoi_hash(cfg),
        "pipeline_version": pipeline_version(),
        "params_hash": params_hash(cfg),
    }
    return sha256_hex(canonical_json(payload))


def output_item_id(source_item_id: str, cfg: RunConfig) -> str:
    return f"{source_item_id}-{aoi_hash(cfg)[:8]}-{params_hash(cfg)[:6]}"


def ledger_key(lineage: str) -> str:
    return f"_state/{lineage}.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ledger_get(storage: Storage, lineage: str) -> dict | None:
    key = ledger_key(lineage)
    if not storage.exists(key):
        return None
    return json.loads(storage.get(key))


def ledger_put(storage: Storage, record: dict) -> str:
    key = ledger_key(record["lineage_hash"])
    storage.put(key, json.dumps(record, indent=2, sort_keys=True).encode("utf-8"))
    return key


def outputs_exist(storage: Storage, record: dict) -> bool:
    """Self-heal guard: a terminal hit is only valid if every recorded output is still stored."""
    return all(storage.exists(output["key"]) for output in record.get("outputs", []))
