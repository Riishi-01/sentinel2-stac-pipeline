"""Live network tests; run with: uv run pytest -m integration"""

import pytest

from stacpipe import pipeline
from stacpipe.config import RunConfig
from stacpipe.storage import LocalBackend

pytestmark = pytest.mark.integration


def live_cfg(tmp_path, **overrides):
    data = {
        "aoi": [79.36, 17.96, 79.44, 18.04],
        "start": "2024-12-26",
        "end": "2024-12-29",
        "output_prefix": str(tmp_path / "out"),
    }
    data.update(overrides)
    return RunConfig.model_validate(data)


def test_live_search_is_paginated_deduped_and_ordered(tmp_path):
    found = pipeline.stage_search(live_cfg(tmp_path))
    assert found["collected"] == found["matched"]
    assert found["collected"] > 0
    ids = [item["id"] for item in found["items"]]
    assert len(ids) == len(set(ids))
    moments = [item["datetime"] for item in found["items"]]
    assert moments == sorted(moments)
    assert all(set(item["assets"]) == {"red", "green", "blue", "nir", "scl"} for item in found["items"])


def test_live_run_writes_valid_products_and_rerun_is_cached(tmp_path):
    cfg = live_cfg(tmp_path)
    storage = LocalBackend(cfg.output_prefix)
    first = pipeline.run(cfg, storage)
    assert first["exit_code"] == 0
    assert first["counts"].get("done", 0) + first["counts"].get("skipped_cloud", 0) == first["search"]["collected"]
    assert storage.exists("catalog.json")

    second = pipeline.run(cfg, storage)
    assert second["exit_code"] == 0
    assert second["counts"].get("skipped_cached") == second["search"]["collected"]
