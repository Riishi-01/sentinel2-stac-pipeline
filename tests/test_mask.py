import numpy as np
import pytest
import rasterio
from affine import Affine
from rasterio.windows import Window

from stacpipe.grid import ChipGrid
from stacpipe.io_cog import ReadContractError
from stacpipe.mask import read_mask
from tests.fixtures.make_fixtures import ORIGIN_X, ORIGIN_Y, _write_scl

SOURCE_TRANSFORM = Affine(10, 0, ORIGIN_X, 0, -10, ORIGIN_Y)


def make_chip(window: Window) -> ChipGrid:
    return ChipGrid(
        window=window,
        transform=SOURCE_TRANSFORM @ Affine.translation(window.col_off, window.row_off),
        width=int(window.width),
        height=int(window.height),
        epsg=32644,
        source_transform=SOURCE_TRANSFORM,
        geometry={},
        bbox=[],
        clipped=False,
    )


def test_mask_maps_every_scl_class_and_keeps_class_2_and_11_valid(cfg, make_stub, tmp_path):
    classes = np.tile((np.arange(32) % 12).astype(np.uint8), (32, 1))
    scl = tmp_path / "scl_classes.tif"
    _write_scl(scl, classes)
    stub = make_stub()
    stub["assets"]["scl"]["href"] = str(scl)

    result = read_mask(stub, make_chip(Window(0, 0, 64, 64)), cfg)
    mask = result["mask"]
    assert mask.dtype == np.uint8 and mask.shape == (64, 64)
    assert set(np.unique(mask)) == {0, 1}

    valid = {2, 4, 5, 6, 7, 11}
    expected_cols = [1 if (col // 2) % 12 in valid else 0 for col in range(64)]
    for col, value in enumerate(expected_cols):
        assert mask[0, col] == value, col
    assert result["masked_fraction"] == 0.46875  # 15 of 32 SCL columns are invalid
    assert result["bytes_read"] == 32 * 32


def test_mask_uses_nearest_neighbour_on_an_odd_offset_chip(cfg, make_stub, tmp_path):
    classes = np.tile(np.where(np.arange(32) % 2 == 0, 4, 9).astype(np.uint8), (32, 1))
    scl = tmp_path / "scl_odd.tif"
    _write_scl(scl, classes)
    stub = make_stub()
    stub["assets"]["scl"]["href"] = str(scl)

    result = read_mask(stub, make_chip(Window(1, 1, 5, 5)), cfg)
    mask = result["mask"]
    assert mask.shape == (5, 5)
    for row in range(5):
        assert mask[row].tolist() == [1, 0, 0, 1, 1]
    assert result["scl_window_px"] == [3, 3]
    assert result["bytes_read"] == 9
    assert result["masked_fraction"] == 0.4


def test_mask_rejects_bad_dtype_and_grid(cfg, make_stub, fixture_paths, tmp_path):
    stub = make_stub()
    stub["assets"]["scl"]["href"] = str(fixture_paths["red"])
    with pytest.raises(ReadContractError) as error:
        read_mask(stub, make_chip(Window(0, 0, 64, 64)), cfg)
    assert error.value.code == "mask_dtype"

    shifted = tmp_path / "scl_shifted.tif"
    with rasterio.open(
        shifted, "w", driver="GTiff", width=32, height=32, count=1, dtype="uint8",
        crs="EPSG:32644", transform=Affine(20, 0, ORIGIN_X + 20, 0, -20, ORIGIN_Y),
    ) as dataset:
        dataset.write(np.full((32, 32), 4, dtype=np.uint8), 1)
    stub["assets"]["scl"]["href"] = str(shifted)
    with pytest.raises(ReadContractError) as error:
        read_mask(stub, make_chip(Window(0, 0, 64, 64)), cfg)
    assert error.value.code == "mask_grid_mismatch"
