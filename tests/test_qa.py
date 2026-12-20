import rasterio

from stacpipe.qa import pick_overview_index, preflight_quality
from tests.fixtures.make_fixtures import ORIGIN_X, ORIGIN_Y

FULL_SCENE_UTM = (ORIGIN_X, ORIGIN_Y - 640, ORIGIN_X + 640, ORIGIN_Y)


def test_overview_index_tie_prefers_finer_grid(fixture_paths):
    with rasterio.open(fixture_paths["scl"]) as dataset:
        assert dataset.overviews(1) == [2, 4]
        assert pick_overview_index(dataset) == 0  # 40 m and 80 m are both 20 m from 60 m; finer wins


def test_overview_index_without_overviews_is_none(fixture_paths):
    with rasterio.open(fixture_paths["red"]) as dataset:
        assert dataset.overviews(1) == []
        assert pick_overview_index(dataset) is None


def test_clear_scene_valid_fraction_and_bytes(cfg, make_stub):
    result = preflight_quality(make_stub(), FULL_SCENE_UTM, cfg)
    assert result["status"] == "ready"
    assert result["valid_fraction"] == 0.984375  # only the nodata block is invalid; class 2 is valid
    assert result["scl_window_px"] == [16, 16]  # 40 m overview window
    assert result["scl_preflight_bytes_est"] == 16 * 16 * 1  # SCL is uint8
    assert result["scl_overview_index"] == 0
    assert result["scl_grid"]["width"] == 32 and result["scl_grid"]["pixel_size"] == 20.0


def test_cloudy_scene_has_zero_valid_fraction(cfg, cloudy_stub):
    result = preflight_quality(cloudy_stub, FULL_SCENE_UTM, cfg)
    assert result["valid_fraction"] == 0.0


def test_configurable_invalid_classes_change_fraction(cfg, make_stub):
    strict = cfg.model_copy(update={"invalid_scl_classes": {0, 1, 2, 3, 8, 9, 10}})  # class 2 invalid again
    result = preflight_quality(make_stub(), FULL_SCENE_UTM, strict)
    assert result["valid_fraction"] == 0.96875


def test_disjoint_bounds_skip_with_no_overlap(cfg, make_stub):
    far = (ORIGIN_X + 10000, ORIGIN_Y - 100, ORIGIN_X + 10100, ORIGIN_Y)
    result = preflight_quality(make_stub(), far, cfg)
    assert result["status"] == "skipped_no_overlap"
