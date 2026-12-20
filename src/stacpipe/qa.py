"""SCL quality gate: read the overview window and compute the valid-pixel fraction."""

from __future__ import annotations

import numpy as np
import rasterio

from stacpipe.config import RunConfig
from stacpipe.gdal import gdal_env
from stacpipe.grid import window_from_bounds

TARGET_SCL_RESOLUTION_M = 60.0


def pick_overview_index(dataset, target_m: float = TARGET_SCL_RESOLUTION_M) -> int | None:
    """Index into dataset.overviews(1) closest to target; ties go to the finer grid."""
    factors = dataset.overviews(1)
    if not factors:
        return None
    native = abs(dataset.transform.a)
    candidates = [(abs(native * factor - target_m), native * factor, index) for index, factor in enumerate(factors)]
    return min(candidates)[2]


def _base_grid(dataset) -> dict:
    return {
        "transform": list(tuple(dataset.transform)[:6]),
        "width": int(dataset.width),
        "height": int(dataset.height),
        "pixel_size": float(abs(dataset.transform.a)),
    }


def _measure(
    dataset,
    bounds: tuple[float, float, float, float],
    cfg: RunConfig,
    index: int | None,
    base_grid: dict,
) -> dict:
    result = window_from_bounds(bounds, dataset.transform, dataset.width, dataset.height)
    if result is None:
        return {"status": "skipped_no_overlap", "reason": "no_overlap"}
    window, _ = result
    data = dataset.read(1, window=window)
    total = int(data.size)
    if total == 0:
        return {"status": "skipped_no_overlap", "reason": "no_overlap"}

    invalid = np.isin(data, sorted(cfg.invalid_scl_classes))
    valid_fraction = float((~invalid).sum()) / total
    bytes_est = total * np.dtype(dataset.dtypes[0]).itemsize
    return {
        "status": "ready",
        "valid_fraction": round(valid_fraction, 6),
        "scl_preflight_bytes_est": int(bytes_est),
        "scl_window_px": [int(window.height), int(window.width)],
        "scl_resolution_m": round(abs(dataset.transform.a), 3),
        "scl_overview_index": index,
        "scl_grid": base_grid,
    }


def preflight_quality(stub: dict, bounds: tuple[float, float, float, float], cfg: RunConfig) -> dict:
    """Open only the SCL asset, choose an overview, and measure valid fraction over the AOI window."""
    href = stub["assets"]["scl"]["href"]
    with gdal_env():
        with rasterio.open(href) as base:
            grid = _base_grid(base)
            index = pick_overview_index(base)
            if index is None:
                return _measure(base, bounds, cfg, None, grid)
            with rasterio.open(href, OVERVIEW_LEVEL=index) as overview:
                return _measure(overview, bounds, cfg, index, grid)
