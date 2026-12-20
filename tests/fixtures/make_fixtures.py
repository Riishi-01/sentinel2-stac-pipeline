"""Builds tiny synthetic COG fixtures with a known grid and SCL class mix."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import Affine
from rasterio.warp import transform_bounds

CRS = "EPSG:32644"
ORIGIN_X = 500000.0
ORIGIN_Y = 1900000.0
BAND_SIZE = 64
SCL_SIZE = 32
BANDS = ("red", "green", "blue", "nir")

# UTM window fully inside both fixtures (10 m grid): 32 x 30 pixels.
AOI_UTM = (500100.0, 1899500.0, 500420.0, 1899800.0)
AOI_BBOX = list(transform_bounds(CRS, "EPSG:4326", *AOI_UTM))


def _write_band(path: Path, values: np.ndarray, origin_x: float, origin_y: float) -> None:
    height, width = values.shape
    transform = Affine(10, 0, origin_x, 0, -10, origin_y)
    profile = {
        "driver": "GTiff",
        "height": height,
        "width": width,
        "count": 1,
        "dtype": "uint16",
        "crs": CRS,
        "transform": transform,
        "nodata": 0,
        "compress": "deflate",
    }
    with rasterio.open(path, "w", **profile) as dataset:
        dataset.write(values, 1)


def _write_scl(path: Path, values: np.ndarray) -> None:
    height, width = values.shape
    transform = Affine(20, 0, ORIGIN_X, 0, -20, ORIGIN_Y)
    profile = {
        "driver": "GTiff",
        "height": height,
        "width": width,
        "count": 1,
        "dtype": "uint8",
        "crs": CRS,
        "transform": transform,
        "nodata": 0,
        "tiled": True,
        "blockxsize": 16,
        "blockysize": 16,
    }
    with rasterio.open(path, "w", **profile) as dataset:
        dataset.write(values, 1)
    with rasterio.open(path, "r+") as dataset:
        dataset.build_overviews([2, 4], Resampling.nearest)
        dataset.update_tags(ns="rio_overview", resampling="nearest")


def _scl_clear() -> np.ndarray:
    data = np.full((SCL_SIZE, SCL_SIZE), 4, dtype=np.uint8)
    data[0:4, 0:4] = 0       # nodata, invalid
    data[4:8, 0:4] = 2       # dark features, invalid by default
    data[0:2, 4:8] = 11      # snow, valid by default
    return data


def write_fixture_cogs(folder: Path) -> dict:
    """Create four 10 m band rasters and two 20 m SCL rasters (clear and fully cloudy)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    rows, cols = np.mgrid[0:BAND_SIZE, 0:BAND_SIZE]
    base = (rows * BAND_SIZE + cols) % 500 + 1
    paths = {}
    for offset, band in enumerate(BANDS):
        values = (base + offset * 1000).astype(np.uint16)
        path = folder / f"{band}.tif"
        _write_band(path, values, ORIGIN_X, ORIGIN_Y)
        paths[band] = path
    paths["scl"] = folder / "scl.tif"
    _write_scl(paths["scl"], _scl_clear())
    paths["scl_cloudy"] = folder / "scl_cloudy.tif"
    _write_scl(paths["scl_cloudy"], np.full((SCL_SIZE, SCL_SIZE), 9, dtype=np.uint8))
    return paths


def make_stub_payload(paths: dict) -> dict:
    """Return a source item stub pointing at the local fixture files."""
    band_info = {
        "data_type": "uint16",
        "bits_per_sample": 15,
        "spatial_resolution": 10,
        "nodata": 0,
        "scale": 0.0001,
        "offset": -0.1,
    }

    def asset(path: Path, gsd: int, raster_bands: list[dict], shape: list[int]) -> dict:
        return {
            "href": str(path),
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "gsd": gsd,
            "proj_shape": shape,
            "proj_transform": [10.0, 0.0, ORIGIN_X, 0.0, -10.0, ORIGIN_Y] if gsd == 10 else [20.0, 0.0, ORIGIN_X, 0.0, -20.0, ORIGIN_Y],
            "raster_bands": raster_bands,
        }

    return {
        "id": "TEST_44QLE_20240115_0_L2A",
        "collection": "sentinel-2-l2a",
        "stac_version": "1.0.0",
        "datetime": "2024-01-15T05:20:00Z",
        "cloud_cover": 1.5,
        "processing_baseline": "05.11",
        "epsg": 32644,
        "platform": "sentinel-2b",
        "constellation": "sentinel-2",
        "instruments": ["msi"],
        "gsd": 10,
        "tile": "44QLE",
        "boa_offset_applied": True,
        "updated": "2024-01-15T08:00:00Z",
        "source_url": "https://earth-search.aws.element84.com/v1/collections/sentinel-2-l2a/items/TEST_44QLE_20240115_0_L2A",
        "assets": {
            band: asset(paths[band], 10, [dict(band_info)], [BAND_SIZE, BAND_SIZE]) for band in BANDS
        }
        | {
            "scl": asset(
                paths["scl"],
                20,
                [{"data_type": "uint8", "spatial_resolution": 20, "nodata": 0}],
                [SCL_SIZE, SCL_SIZE],
            )
        },
    }
