"""Windowed band reads and multi-band COG encoding."""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import rasterio

from stacpipe.config import RunConfig
from stacpipe.gdal import gdal_env
from stacpipe.grid import ChipGrid, same_transform

BLOCK_LARGE = 512
BLOCK_SMALL = 256


class ReadContractError(Exception):
    """A raster opened for reading does not match the grid or dtype promised by metadata."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def read_bands(stub: dict, chip: ChipGrid, cfg: RunConfig) -> dict:
    """Read each requested band at native resolution inside the chip window (no resampling)."""
    arrays = []
    bytes_read = 0
    with gdal_env():
        for band in cfg.bands:
            href = stub["assets"][band]["href"]
            with rasterio.open(href) as dataset:
                epsg = dataset.crs.to_epsg() if dataset.crs else None
                if epsg != chip.epsg or not same_transform(dataset.transform, chip.source_transform):
                    raise ReadContractError("grid_mismatch")
                if dataset.dtypes[0] != "uint16":
                    raise ReadContractError("bad_dtype")
                data = dataset.read(1, window=chip.window)
                if data.shape != (chip.height, chip.width):
                    raise ReadContractError("grid_mismatch")
                arrays.append(data)
                bytes_read += int(data.size * data.dtype.itemsize)
    return {"arrays": np.stack(arrays), "bytes_read": bytes_read}


def blocksize_for(width: int, height: int) -> int:
    return BLOCK_LARGE if min(width, height) >= BLOCK_LARGE else BLOCK_SMALL


def write_cog(
    path: str | Path,
    arrays: np.ndarray,
    transform,
    epsg: int,
    *,
    dtype: str = "uint16",
    nodata: int | None = 0,
) -> dict:
    """Write one tiled, compressed, overview-free COG to a local path; return size and sha256."""
    count, height, width = arrays.shape
    profile = {
        "driver": "COG",
        "height": height,
        "width": width,
        "count": count,
        "dtype": dtype,
        "crs": f"EPSG:{epsg}",
        "transform": transform,
        "nodata": nodata,
        "compress": "DEFLATE",
        "predictor": 2,
        "blocksize": blocksize_for(width, height),
        "overviews": "NONE",
        "interleave": "PIXEL",
    }
    with rasterio.open(path, "w", **profile) as dataset:
        dataset.write(arrays)

    data = Path(path).read_bytes()
    return {
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": int(width),
        "height": int(height),
        "count": int(count),
    }


def decode_reflectance(arrays: np.ndarray, scale: float, offset: float) -> np.ndarray:
    """Apply source scale/offset to encoded integer DN values."""
    return arrays.astype("float64") * scale + offset
