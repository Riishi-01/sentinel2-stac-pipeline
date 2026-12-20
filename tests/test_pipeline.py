import json

import numpy as np
import pytest
import rasterio

from stacpipe import pipeline
from stacpipe.config import RunConfig
from stacpipe.grid import chip_from_dict
from stacpipe.io_cog import read_bands
from stacpipe.storage import LocalBackend
from tests.fixtures.make_fixtures import AOI_BBOX, _write_scl


def fake_search(stub):
    return {
        "matched": 1,
        "collected": 1,
        "pages": 1,
        "dropped_baseline_ids": [],
        "items": [stub],
    }


def ledger_files(storage):
    return [key for key in storage.list("_state/") if key.endswith(".json")]


def test_t1_cloudy_item_skips_before_any_band_read(cfg, cloudy_stub, storage, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("spectral bands must not be read for a cloudy item")

    monkeypatch.setattr(pipeline, "read_bands", forbidden)
    records = pipeline.stage_preflight(cfg, [cloudy_stub], storage)
    assert records[0]["status"] == "skipped_cloud"
    built = pipeline.stage_build(cfg, records, storage, run_id="r1")
    assert built["records"][0]["status"] == "skipped_cloud"
    assert built["rows"][0]["spectral_bytes_est"] == 0
    assert built["rows"][0]["scl_preflight_bytes_est"] > 0
    assert storage.list("ard/") == []
    assert storage.list("stac/") == []
    ledger_keys = ledger_files(storage)
    assert len(ledger_keys) == 1
    assert json.loads(storage.get(ledger_keys[0]))["status"] == "skipped_cloud"


def test_t2_rerun_is_fully_cached_with_no_asset_reads(cfg, make_stub, storage, monkeypatch):
    monkeypatch.setattr(pipeline, "stage_search", lambda config, client=None: fake_search(make_stub()))
    first = pipeline.run(cfg, storage)
    assert first["counts"] == {"done": 1}
    built_files = sorted(key for key in storage.list() if not key.startswith("metrics/"))

    calls = {"read": 0}
    real_read = pipeline.read_bands

    def counting_read(*args, **kwargs):
        calls["read"] += 1
        return real_read(*args, **kwargs)

    def forbidden_head(*args, **kwargs):
        raise AssertionError("cached rerun must not probe asset sizes")

    monkeypatch.setattr(pipeline, "read_bands", counting_read)
    monkeypatch.setattr("stacpipe.search.probe_sizes", forbidden_head)

    second = pipeline.run(cfg, storage)
    assert calls["read"] == 0
    assert second["counts"]["skipped_cached"] == 1
    assert second["exit_code"] == 0
    assert sorted(key for key in storage.list() if not key.startswith("metrics/")) == built_files
    rows = pipeline.metrics.read_rows(storage)
    assert [row["status"] for row in rows] == ["done", "skipped_cached"]
    assert rows[1]["spectral_bytes_est"] == "0"
    assert rows[1]["mask_bytes_est"] == "0"
    assert rows[1]["saved_ratio"] == ""


def test_t4_contract_rejection_writes_no_outputs_but_records_metrics(cfg, make_stub, storage):
    stub = make_stub()
    stub["assets"]["red"]["raster_bands"][0]["scale"] = None
    records = pipeline.stage_preflight(cfg, [stub], storage)
    assert records[0]["status"] == "rejected_contract:no_scale_offset"
    built = pipeline.stage_build(cfg, records, storage, run_id="r1")
    pipeline.metrics.append_rows(storage, built["rows"])

    assert built["rows"][0]["status"] == "rejected_contract:no_scale_offset"
    keys = storage.list()
    assert all(key.startswith("metrics/") for key in keys)
    assert not any(key.startswith(("ard/", "stac/", "_state/")) for key in keys)


def test_t7_failure_before_ledger_put_leaves_item_reprocessable(cfg, make_stub, storage, monkeypatch):
    records = pipeline.stage_preflight(cfg, [make_stub()], storage)

    def failing_ledger_put(*args, **kwargs):
        raise RuntimeError("simulated crash before ledger write")

    monkeypatch.setattr(pipeline, "ledger_put", failing_ledger_put)
    with pytest.raises(RuntimeError):
        pipeline.stage_build(cfg, records, storage, run_id="r1")
    assert storage.list("_state/") == []
    assert len(storage.list("ard/")) == 2
    assert len(storage.list("stac/")) == 1

    monkeypatch.undo()
    rerun_records = pipeline.stage_preflight(cfg, [make_stub()], storage)
    assert rerun_records[0]["status"] == "ready"  # not skipped: no ledger entry exists
    built = pipeline.stage_build(cfg, rerun_records, storage, run_id="r2")
    assert built["records"][0]["status"] == "done"
    assert len(ledger_files(storage)) == 1
    ledger = json.loads(storage.get(ledger_files(storage)[0]))
    assert ledger["status"] == "done"
    for output in ledger["outputs"]:
        assert storage.exists(output["key"])


def test_cache_self_heals_when_an_output_is_missing(cfg, make_stub, storage, monkeypatch):
    monkeypatch.setattr(pipeline, "stage_search", lambda config, client=None: fake_search(make_stub()))
    first = pipeline.run(cfg, storage)
    assert first["counts"] == {"done": 1}
    output_id = json.loads(storage.get(storage.list("stac/")[0]))["id"]
    storage.delete(f"ard/{output_id}.tif")

    second = pipeline.run(cfg, storage)
    assert second["counts"] == {"done": 1}  # rebuilt instead of trusting the stale ledger
    assert storage.exists(f"ard/{output_id}.tif")
    assert storage.exists(f"ard/{output_id}_mask.tif")

    storage.delete(f"ard/{output_id}_mask.tif")
    third = pipeline.run(cfg, storage)
    assert third["counts"] == {"done": 1}
    assert storage.exists(f"ard/{output_id}_mask.tif")


def test_partial_cloud_passes_gate_marks_mask_and_leaves_data_untouched(
    cfg, make_stub, fixture_paths, storage, tmp_path
):
    with rasterio.open(fixture_paths["scl"]) as dataset:
        classes = dataset.read(1)
    classes = classes.copy()
    classes[12:14, 8:10] = 9  # 2x2 SCL cloud pixels inside the AOI: 16 of 960 chip pixels
    scl = tmp_path / "scl_partial.tif"
    _write_scl(scl, classes)
    stub = make_stub()
    stub["assets"]["scl"]["href"] = str(scl)

    records = pipeline.stage_preflight(cfg, [stub], storage)
    assert records[0]["status"] == "ready"
    assert 0.9 < records[0]["valid_fraction"] < 1.0
    built = pipeline.stage_build(cfg, records, storage, run_id="r1")

    output_id = records[0]["output_item_id"]
    chip = chip_from_dict(records[0]["chip"])
    row = built["rows"][0]
    assert row["status"] == "done"
    assert row["masked_fraction"] == round(16 / (chip.width * chip.height), 6)
    assert row["mask_bytes_est"] == 16 * 18
    assert row["spectral_bytes_est"] == 4 * chip.width * chip.height * 2

    with rasterio.open(storage._path(f"ard/{output_id}_mask.tif")) as dataset:
        assert dataset.count == 1 and dataset.dtypes == ("uint8",)
        mask = dataset.read(1)
        assert dataset.transform == chip.transform
    expected_mask = np.ones((chip.height, chip.width), dtype=np.uint8)
    expected_mask[5:9, 7:11] = 0
    np.testing.assert_array_equal(mask, expected_mask)

    with rasterio.open(storage._path(f"ard/{output_id}.tif")) as dataset:
        np.testing.assert_array_equal(dataset.read(), read_bands(stub, chip, cfg)["arrays"])

    item = json.loads(storage.get(f"stac/{output_id}.json"))
    assert item["assets"]["mask"]["href"] == f"../ard/{output_id}_mask.tif"
    assert item["properties"]["stacpipe:masked_fraction"] == round(16 / (chip.width * chip.height), 6)
    ledger = json.loads(storage.get(ledger_files(storage)[0]))
    assert {output["key"] for output in ledger["outputs"]} == {
        f"ard/{output_id}.tif", f"ard/{output_id}_mask.tif", f"stac/{output_id}.json"
    }


def test_force_rebuilds_and_marks_notes(cfg, make_stub, storage, monkeypatch):
    monkeypatch.setattr(pipeline, "stage_search", lambda config, client=None: fake_search(make_stub()))
    pipeline.run(cfg, storage)
    calls = {"read": 0}
    real_read = pipeline.read_bands

    def counting_read(*args, **kwargs):
        calls["read"] += 1
        return real_read(*args, **kwargs)

    monkeypatch.setattr(pipeline, "read_bands", counting_read)
    forced_cfg = cfg.model_copy(update={"force": True})
    result = pipeline.run(forced_cfg, storage)
    assert calls["read"] == 1
    assert result["counts"] == {"done": 1}
    rows = pipeline.metrics.read_rows(storage)
    assert rows[-1]["notes"] == "forced"


def test_gate_boundary_is_inclusive(cfg, make_stub, tmp_path):
    from rasterio.warp import transform_bounds

    from stacpipe import qa
    from stacpipe.grid import aoi_bounds_in_crs

    # AOI over the north-west corner of the fixture, where the invalid SCL classes live.
    bbox = list(transform_bounds("EPSG:32644", "EPSG:4326", 500000, 1899700, 500160, 1900000))
    base = RunConfig.model_validate(
        {"aoi": bbox, "start": "2024-01-01", "end": "2024-01-31", "output_prefix": str(tmp_path / "gate-out")}
    )
    bounds = aoi_bounds_in_crs(base.aoi, 32644)
    fraction = qa.preflight_quality(make_stub(), bounds, base)["valid_fraction"]
    assert 0 < fraction < 1
    at_boundary = base.model_copy(update={"valid_fraction_min": fraction})
    above = base.model_copy(update={"valid_fraction_min": round(fraction + 0.01, 6)})

    def status(config):
        storage = LocalBackend(config.output_prefix)
        return pipeline.stage_preflight(config, [make_stub()], storage)[0]["status"]

    assert status(at_boundary) == "ready"
    assert status(above) == "skipped_cloud"


def test_dry_run_writes_nothing(cfg, make_stub, storage, monkeypatch):
    monkeypatch.setattr(pipeline, "stage_search", lambda config, client=None: fake_search(make_stub()))
    dry_cfg = cfg.model_copy(update={"dry_run": True})
    result = pipeline.run(dry_cfg, storage)
    assert result["dry_run"] is True
    assert result["exit_code"] == 0
    assert result["counts"] == {"ready": 1}
    assert storage.list() == []


def test_max_items_processes_pending_and_resumes_through_the_ledger(cfg, make_stub, storage, monkeypatch):
    first_stub = make_stub()
    second_stub = make_stub()
    second_stub["id"] = "TEST_44QLE_20240122_0_L2A"
    second_stub["datetime"] = "2024-01-22T05:20:00Z"
    whole = {
        "matched": 2,
        "collected": 2,
        "pages": 1,
        "dropped_baseline_ids": [],
        "items": [first_stub, second_stub],
    }
    monkeypatch.setattr(pipeline, "stage_search", lambda config, client=None: whole)

    first = pipeline.run(cfg, storage, max_items=1)
    assert first["counts"] == {"done": 1}
    assert first["remaining"] == 1
    assert first["search"]["selected"] == 1 and first["search"]["deferred"] == 1

    second = pipeline.run(cfg, storage, max_items=1)
    assert second["counts"] == {"done": 1, "skipped_cached": 1}  # cached item is free; next pending is built
    assert second["remaining"] == 0

    third = pipeline.run(cfg, storage, max_items=1)
    assert third["counts"] == {"skipped_cached": 2}
    assert third["remaining"] == 0
    rows = pipeline.metrics.read_rows(storage)
    assert [row["status"] for row in rows if row["run_id"] == second["run_id"]] == ["skipped_cached", "done"]


def test_max_items_must_be_positive(cfg, storage):
    with pytest.raises(ValueError):
        pipeline.run(cfg, storage, max_items=0)


def test_full_run_writes_outputs_metrics_and_catalog(cfg, make_stub, storage, monkeypatch):
    monkeypatch.setattr(pipeline, "stage_search", lambda config, client=None: fake_search(make_stub()))
    result = pipeline.run(cfg, storage)
    assert result["exit_code"] == 0
    assert result["counts"] == {"done": 1}
    for key in (
        "catalog.json",
        "collections/sentinel-2-l2a-chips/collection.json",
        "metrics/runs.csv",
        "metrics/summary.json",
        "metrics/last_run.json",
    ):
        assert storage.exists(key), key
    assert len(storage.list("ard/")) == 2
    assert len(storage.list("stac/")) == 1
    assert len(storage.list("_state/")) == 1
    summary = json.loads(storage.get("metrics/summary.json"))
    assert summary["rows"] == 1
    assert summary["bytes"]["total_est"] > 0
    assert summary["bytes"]["saved_ratio"] > 0.7  # a small chip out of a 64x64 scene
    last_run = json.loads(storage.get("metrics/last_run.json"))
    assert last_run["run_id"] == result["run_id"]
    assert set(last_run["stage_latency_s"]) == {"search", "preflight", "build", "report"}
