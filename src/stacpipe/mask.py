"""Pixel validity mask from the native 20 m SCL band, upsampled to the 10 m chip grid."""

from __future__ import annotations

import numpy as np
import rasterio
from affine import Affine
from rasterio.enums import Resampling
from rasterio.transform import array_bounds
from rasterio.warp import reproject

from stacpipe.config import PIXEL_SIZE_M, RunConfig
from stacpipe.gdal import gdal_env
from stacpipe.grid import ChipGrid, derive_band_grid, same_transform, window_from_bounds
from stacpipe.io_cog import ReadContractError


def read_mask(stub: dict, chip: ChipGrid, cfg: RunConfig) -> dict:
    """Read the SCL window covering the chip and return a uint8 mask (1 valid, 0 masked)."""
    href = stub["assets"]["scl"]["href"]
    with gdal_env(), rasterio.open(href) as dataset:
        epsg = dataset.crs.to_epsg() if dataset.crs else None
        if epsg != chip.epsg:
            raise ReadContractError("mask_grid_mismatch")
        if dataset.dtypes[0] != "uint8":
            raise ReadContractError("mask_dtype")
        derived = derive_band_grid(
            dataset.transform,
            dataset.width,
            dataset.height,
            float(abs(dataset.transform.a)),
            PIXEL_SIZE_M,
        )
        if derived is None or not same_transform(derived[0], chip.source_transform):
            raise ReadContractError("mask_grid_mismatch")

        bounds = array_bounds(chip.height, chip.width, chip.transform)
        result = window_from_bounds(bounds, dataset.transform, dataset.width, dataset.height)
        if result is None:
            raise ReadContractError("mask_grid_mismatch")
        window, _ = result
        classes = dataset.read(1, window=window)
        src_transform = dataset.transform @ Affine.translation(int(window.col_off), int(window.row_off))
        src_crs = dataset.crs

    on_chip = np.zeros((chip.height, chip.width), dtype=np.uint8)
    with gdal_env():
        reproject(
            source=classes,
            destination=on_chip,
            src_transform=src_transform,
            src_crs=src_crs,
            dst_transform=chip.transform,
            dst_crs=f"EPSG:{chip.epsg}",
            resampling=Resampling.nearest,
        )
    masked = np.isin(on_chip, sorted(cfg.invalid_scl_classes))
    mask = (~masked).astype(np.uint8)
    return {
        "mask": mask,
        "masked_fraction": round(float(masked.sum()) / float(masked.size), 6),
        "bytes_read": int(classes.size * classes.dtype.itemsize),
        "scl_window_px": [int(window.height), int(window.width)],
    }
