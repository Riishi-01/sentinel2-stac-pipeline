"""GDAL environment flags applied to every remote raster open."""

from __future__ import annotations

from contextlib import contextmanager

import rasterio


@contextmanager
def gdal_env():
    with rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
        GDAL_HTTP_MAX_RETRY="2",
        GDAL_HTTP_RETRY_DELAY="1",
    ):
        yield
