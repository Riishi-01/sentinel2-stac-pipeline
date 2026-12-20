"""All CRS and pixel-grid math for turning an AOI into a snapped chip window."""

from __future__ import annotations

import math
from dataclasses import dataclass

from affine import Affine
from rasterio.transform import array_bounds
from rasterio.warp import transform_bounds
from rasterio.windows import Window

from stacpipe.config import RunConfig

TRANSFORM_TOLERANCE = 1e-6


@dataclass(frozen=True)
class ChipGrid:
    window: Window
    transform: Affine
    width: int
    height: int
    epsg: int
    source_transform: Affine
    geometry: dict
    bbox: list[float]
    clipped: bool


def aoi_bounds_in_crs(aoi: list[float], epsg: int) -> tuple[float, float, float, float]:
    """Transform the AOI envelope from EPSG:4326 to the item CRS."""
    return tuple(transform_bounds("EPSG:4326", f"EPSG:{epsg}", *aoi, densify_pts=21))


def window_from_bounds(
    bounds: tuple[float, float, float, float],
    transform: Affine,
    width: int,
    height: int,
) -> tuple[Window, bool] | None:
    """Snap bounds outward to whole pixels, clip to the raster, or return None when disjoint."""
    left, bottom, right, top = bounds
    inverse = ~transform
    col_start, row_start = inverse @ (left, top)
    col_stop, row_stop = inverse @ (right, bottom)

    raw_col_off = math.floor(min(col_start, col_stop))
    raw_col_end = math.ceil(max(col_start, col_stop))
    raw_row_off = math.floor(min(row_start, row_stop))
    raw_row_end = math.ceil(max(row_start, row_stop))

    col_off = max(0, raw_col_off)
    col_end = min(width, raw_col_end)
    row_off = max(0, raw_row_off)
    row_end = min(height, raw_row_end)
    if col_end <= col_off or row_end <= row_off:
        return None

    clipped = (col_off, row_off, col_end, row_end) != (raw_col_off, raw_row_off, raw_col_end, raw_row_end)
    return Window(col_off, row_off, col_end - col_off, row_end - row_off), clipped


def derive_band_grid(
    scl_transform: Affine,
    scl_width: int,
    scl_height: int,
    scl_pixel_size: float,
    band_pixel_size: float,
) -> tuple[Affine, int, int] | None:
    """Sentinel-2 COGs nest grids: the 10 m grid is an exact multiple of the 20 m SCL grid."""
    ratio = scl_pixel_size / band_pixel_size
    factor = int(round(ratio))
    if factor < 1 or abs(ratio - factor) > TRANSFORM_TOLERANCE:
        return None
    transform = scl_transform @ Affine.scale(1 / factor, 1 / factor)
    return transform, scl_width * factor, scl_height * factor


def same_transform(first: Affine, second: Affine, tolerance: float = TRANSFORM_TOLERANCE) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(tuple(first)[:6], tuple(second)[:6]))


def chip_to_dict(chip: ChipGrid) -> dict:
    """Plain JSON form used in the preflight handoff file."""
    return {
        "window": [int(chip.window.col_off), int(chip.window.row_off), chip.width, chip.height],
        "transform": list(tuple(chip.transform)[:6]),
        "width": chip.width,
        "height": chip.height,
        "epsg": chip.epsg,
        "source_transform": list(tuple(chip.source_transform)[:6]),
        "geometry": chip.geometry,
        "bbox": chip.bbox,
        "clipped": chip.clipped,
    }


def chip_from_dict(data: dict) -> ChipGrid:
    col_off, row_off, width, height = data["window"]
    return ChipGrid(
        window=Window(col_off, row_off, width, height),
        transform=Affine(*data["transform"]),
        width=int(data["width"]),
        height=int(data["height"]),
        epsg=int(data["epsg"]),
        source_transform=Affine(*data["source_transform"]),
        geometry=data["geometry"],
        bbox=data["bbox"],
        clipped=bool(data["clipped"]),
    )


def _footprint(epsg: int, transform: Affine, width: int, height: int) -> tuple[dict, list[float]]:
    left, bottom, right, top = array_bounds(height, width, transform)
    minx, miny, maxx, maxy = transform_bounds(
        f"EPSG:{epsg}", "EPSG:4326", left, bottom, right, top, densify_pts=21
    )
    ring = [
        [round(minx, 6), round(miny, 6)],
        [round(maxx, 6), round(miny, 6)],
        [round(maxx, 6), round(maxy, 6)],
        [round(minx, 6), round(maxy, 6)],
        [round(minx, 6), round(miny, 6)],
    ]
    geometry = {"type": "Polygon", "coordinates": [ring]}
    bbox = [ring[0][0], ring[0][1], ring[2][0], ring[2][1]]
    return geometry, bbox


def chip_grid(
    cfg: RunConfig,
    epsg: int,
    band_transform: Affine,
    band_width: int,
    band_height: int,
) -> tuple[ChipGrid | None, str | None]:
    """Return the snapped chip grid, or (None, reason) for skipped_no_overlap / rejected_contract."""
    bounds = aoi_bounds_in_crs(cfg.aoi, epsg)
    result = window_from_bounds(bounds, band_transform, band_width, band_height)
    if result is None:
        return None, "skipped_no_overlap"
    window, clipped = result
    if window.width > cfg.max_chip_px or window.height > cfg.max_chip_px:
        return None, "rejected_contract:aoi_too_large"

    transform = band_transform @ Affine.translation(window.col_off, window.row_off)
    geometry, bbox = _footprint(epsg, transform, int(window.width), int(window.height))
    return (
        ChipGrid(
            window=window,
            transform=transform,
            width=int(window.width),
            height=int(window.height),
            epsg=epsg,
            source_transform=band_transform,
            geometry=geometry,
            bbox=bbox,
            clipped=clipped,
        ),
        None,
    )
