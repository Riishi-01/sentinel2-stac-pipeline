from types import SimpleNamespace

from affine import Affine

from stacpipe.config import RunConfig
from stacpipe.grid import (
    aoi_bounds_in_crs,
    chip_grid,
    derive_band_grid,
    same_transform,
    window_from_bounds,
)
from tests.fixtures.make_fixtures import AOI_BBOX, AOI_UTM, ORIGIN_X, ORIGIN_Y

BAND_TRANSFORM = Affine(10, 0, ORIGIN_X, 0, -10, ORIGIN_Y)
SCL_TRANSFORM = Affine(20, 0, ORIGIN_X, 0, -20, ORIGIN_Y)


def test_window_from_bounds_snaps_outward():
    window, clipped = window_from_bounds((ORIGIN_X + 15, ORIGIN_Y - 45, ORIGIN_X + 42, ORIGIN_Y - 8), BAND_TRANSFORM, 64, 64)
    assert (window.col_off, window.row_off, window.width, window.height) == (1, 0, 4, 5)
    assert clipped is False


def test_window_from_bounds_clips_and_flags():
    window, clipped = window_from_bounds((ORIGIN_X - 100, ORIGIN_Y - 30, ORIGIN_X + 25, ORIGIN_Y + 50), BAND_TRANSFORM, 64, 64)
    assert (window.col_off, window.row_off) == (0, 0)
    assert clipped is True


def test_window_from_bounds_disjoint_returns_none():
    assert window_from_bounds((ORIGIN_X + 1000, ORIGIN_Y - 100, ORIGIN_X + 2000, ORIGIN_Y), BAND_TRANSFORM, 64, 64) is None


def test_derive_band_grid_from_scl_grid():
    derived = derive_band_grid(SCL_TRANSFORM, 32, 32, 20.0, 10.0)
    assert derived is not None
    transform, width, height = derived
    assert same_transform(transform, BAND_TRANSFORM)
    assert (width, height) == (64, 64)


def test_derive_band_grid_rejects_non_integer_ratio():
    assert derive_band_grid(SCL_TRANSFORM, 32, 32, 20.0, 15.0) is None


def test_chip_grid_from_fixture_aoi():
    cfg = RunConfig.model_validate({"aoi": AOI_BBOX, "start": "2024-01-01", "end": "2024-01-31"})
    chip, reason = chip_grid(cfg, 32644, BAND_TRANSFORM, 64, 64)
    assert reason is None
    # WGS84 bbox quantization + outward snapping can add at most one pixel per side
    assert 32 <= chip.width <= 34 and 30 <= chip.height <= 32
    assert chip.transform.a == 10 and chip.transform.e == -10
    assert chip.transform.c % 10 == 0 and chip.transform.f % 10 == 0
    assert chip.geometry["type"] == "Polygon"
    assert chip.bbox[0] < chip.bbox[2] and chip.bbox[1] < chip.bbox[3]
    # AOI fully covered by the snapped window
    left, bottom, right, top = aoi_bounds_in_crs(cfg.aoi, 32644)
    window = chip.window
    assert chip.transform.c <= left + 1e-6
    assert chip.transform.f >= top - 1e-6
    assert chip.transform.c + window.width * 10 >= right - 1e-6
    assert chip.transform.f - window.height * 10 <= bottom + 1e-6


def test_chip_grid_cap_failure_returns_contract_reason():
    fake_cfg = SimpleNamespace(aoi=AOI_BBOX, max_chip_px=8)
    chip, reason = chip_grid(fake_cfg, 32644, BAND_TRANSFORM, 64, 64)
    assert chip is None
    assert reason == "rejected_contract:aoi_too_large"


def test_chip_grid_disjoint_aoi_returns_no_overlap():
    fake_cfg = SimpleNamespace(aoi=AOI_BBOX, max_chip_px=1024)
    far_transform = Affine(10, 0, ORIGIN_X + 100000, 0, -10, ORIGIN_Y)
    chip, reason = chip_grid(fake_cfg, 32644, far_transform, 64, 64)
    assert chip is None
    assert reason == "skipped_no_overlap"


def test_t6_same_aoi_on_two_shifted_grids_has_equal_shape_and_10m_pixels():
    cfg = RunConfig.model_validate({"aoi": AOI_BBOX, "start": "2024-01-01", "end": "2024-01-31"})
    first, _ = chip_grid(cfg, 32644, Affine(10, 0, 499000, 0, -10, 1901000), 200, 200)
    second, _ = chip_grid(cfg, 32644, Affine(10, 0, 500000, 0, -10, 1900000), 200, 200)
    assert (first.width, first.height) == (second.width, second.height) == (34, 31)
    assert first.transform.a == second.transform.a == 10
    assert first.transform.e == second.transform.e == -10
