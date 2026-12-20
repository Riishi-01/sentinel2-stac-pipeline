from stacpipe.config import RunConfig
from stacpipe.state import (
    aoi_hash,
    canonical_json,
    ledger_get,
    ledger_put,
    lineage_hash,
    output_item_id,
    outputs_exist,
    params_hash,
)
from tests.fixtures.make_fixtures import AOI_BBOX


def make_cfg(tmp_path, **overrides):
    data = {"aoi": AOI_BBOX, "start": "2024-01-01", "end": "2024-01-31", "output_prefix": str(tmp_path / "out")}
    data.update(overrides)
    return RunConfig.model_validate(data)


def test_canonical_json_is_order_independent():
    assert canonical_json({"b": 1, "a": {"y": 2, "x": 3}}) == canonical_json({"a": {"x": 3, "y": 2}, "b": 1})


def test_aoi_hash_ignores_unrounded_float_noise(tmp_path):
    first = make_cfg(tmp_path, aoi=[79.36, 17.96, 79.44, 18.04])
    second = make_cfg(tmp_path, aoi=[79.3600000001, 17.96, 79.44, 18.04])
    assert aoi_hash(first) == aoi_hash(second)


def test_params_hash_changes_with_bands_and_threshold(tmp_path):
    base = params_hash(make_cfg(tmp_path))
    assert params_hash(make_cfg(tmp_path, bands=["red"])) != base
    assert params_hash(make_cfg(tmp_path, valid_fraction_min=0.5)) != base
    assert params_hash(make_cfg(tmp_path, force=True)) == base  # runtime switches are not parameters
    assert params_hash(make_cfg(tmp_path)) == base


def test_lineage_and_output_id_depend_on_all_inputs(tmp_path):
    cfg = make_cfg(tmp_path)
    first = lineage_hash("ITEM_A", cfg)
    assert first == lineage_hash("ITEM_A", cfg)
    assert lineage_hash("ITEM_B", cfg) != first
    assert lineage_hash("ITEM_A", make_cfg(tmp_path, bands=["red"])) != first

    output_id = output_item_id("ITEM_A", cfg)
    assert output_id.startswith("ITEM_A-" + aoi_hash(cfg)[:8] + "-" + params_hash(cfg)[:6])
    assert output_item_id("ITEM_A", make_cfg(tmp_path, bands=["red"])) != output_id


def test_ledger_round_trip_and_output_check(tmp_path, storage):
    cfg = make_cfg(tmp_path)
    lineage = lineage_hash("ITEM_A", cfg)
    record = {"lineage_hash": lineage, "status": "done", "outputs": [{"key": "ard/x.tif", "size": 1, "sha256": "aa"}]}
    ledger_put(storage, record)
    assert ledger_get(storage, lineage) == record
    assert outputs_exist(storage, record) is False
    storage.put("ard/x.tif", b"x")
    assert outputs_exist(storage, record) is True
    assert ledger_get(storage, "missing") is None
