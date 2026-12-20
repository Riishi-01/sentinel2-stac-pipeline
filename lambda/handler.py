"""AWS Lambda entry point: event is a RunConfig JSON object plus an optional max_items cap.

Each invocation processes at most max_items pending items (default 10). Items already cached in the
ledger do not consume that budget, so invoking again resumes automatically. The S3 output prefix can
come from the event or from STACPIPE_OUTPUT_PREFIX.
"""

from __future__ import annotations

import os

DEFAULT_MAX_ITEMS = 10
MAX_ITEMS_LIMIT = 100


def _parse_max_items(event: dict) -> int:
    raw = event.get("max_items", os.environ.get("STACPIPE_MAX_ITEMS", DEFAULT_MAX_ITEMS))
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_items must be an integer") from exc
    if not 1 <= value <= MAX_ITEMS_LIMIT:
        raise ValueError(f"max_items must be between 1 and {MAX_ITEMS_LIMIT}")
    return value


def handler(event, context):
    from stacpipe.config import RunConfig
    from stacpipe.pipeline import run
    from stacpipe.storage import make_storage

    if not isinstance(event, dict):
        raise ValueError("event must be a JSON object with RunConfig fields")
    payload = dict(event)
    max_items = _parse_max_items(payload)
    payload.pop("max_items", None)
    if "output_prefix" not in payload and os.environ.get("STACPIPE_OUTPUT_PREFIX"):
        payload["output_prefix"] = os.environ["STACPIPE_OUTPUT_PREFIX"]

    cfg = RunConfig.model_validate(payload)
    storage = make_storage(cfg.output_prefix)
    return run(cfg, storage, mode="lambda", max_items=max_items)
