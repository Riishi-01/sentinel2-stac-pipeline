"""Input (IC) and output (OC) contract rules. Every failure maps to a reason code."""

from __future__ import annotations

import posixpath

import numpy as np
from pydantic import ValidationError
from stac_pydantic import Item

from stacpipe.config import COLLECTION, RunConfig
from stacpipe.grid import ChipGrid, same_transform
from stacpipe.item import (
    COLLECTION_ID,
    STAC_EXTENSIONS,
    STAC_VERSION,
    expected_collection_link,
    expected_item_root_link,
    expected_item_self_link,
)

SUPPORTED_STAC_VERSIONS = ("1.0.0", "1.1.0")
BAND_GSD_M = 10.0
PIXEL_SIZE_M = 10.0


def check_input(stub: dict, cfg: RunConfig) -> str | None:
    """Run IC-1..IC-7 on metadata only; return None when the item is acceptable."""
    if stub.get("collection") != COLLECTION or stub.get("stac_version") not in SUPPORTED_STAC_VERSIONS:
        return "rejected_contract:bad_item"
    if not stub.get("id"):
        return "rejected_contract:bad_item"

    epsg = stub.get("epsg")
    if not isinstance(epsg, int) or isinstance(epsg, bool) or epsg <= 0:
        return "rejected_contract:no_crs"
    if not stub.get("processing_baseline"):
        return "rejected_contract:no_baseline"

    assets = stub.get("assets") or {}
    for key in ("scl", *cfg.bands):
        asset = assets.get(key)
        if not asset or not isinstance(asset.get("href"), str) or not asset["href"]:
            return "rejected_contract:missing_asset"

    for band in cfg.bands:
        raster_bands = assets[band].get("raster_bands") or []
        band_info = raster_bands[0] if raster_bands else {}
        if band_info.get("scale") is None or band_info.get("offset") is None:
            return "rejected_contract:no_scale_offset"
        if band_info.get("data_type") != "uint16":
            return "rejected_contract:bad_dtype"

    gsds = [assets[band].get("gsd") for band in cfg.bands]
    if any(gsd is None for gsd in gsds) or len({float(gsd) for gsd in gsds}) != 1:
        return "rejected_contract:band_gsd_mismatch"
    if abs(float(gsds[0]) - BAND_GSD_M) > 1e-6:
        return "rejected_contract:band_gsd_mismatch"
    return None


def resolve_href(base_key: str, href: str) -> str:
    """Resolve a relative href against the storage key of the referring document."""
    if not href or href.startswith("/") or "://" in href:
        raise ValueError(f"href must be relative to the storage layout: {href!r}")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(base_key), href))
    if resolved.startswith(".."):
        raise ValueError(f"href escapes the storage root: {href!r}")
    return resolved


def _check_geometry(item: dict, chip: ChipGrid) -> bool:
    geometry = item.get("geometry") or {}
    if geometry.get("type") != "Polygon":
        return False
    rings = geometry.get("coordinates") or []
    if not rings or len(rings[0]) < 4:
        return False
    xs = [point[0] for point in rings[0]]
    ys = [point[1] for point in rings[0]]
    if min(xs) < -180 or max(xs) > 180 or min(ys) < -90 or max(ys) > 90:
        return False
    bbox = item.get("bbox") or []
    if len(bbox) != 4 or any(abs(a - b) > 1e-6 for a, b in zip(bbox, chip.bbox)):
        return False
    props = item.get("properties") or {}
    return props.get("proj:epsg") == chip.epsg


def _check_proj(item: dict, chip: ChipGrid) -> bool:
    props = item.get("properties") or {}
    if props.get("proj:shape") != [chip.height, chip.width]:
        return False
    transform = props.get("proj:transform")
    if not isinstance(transform, list) or len(transform) not in (6, 9):
        return False
    if len(transform) == 9:
        transform = transform[:6]
    return all(abs(a - b) <= 1e-6 for a, b in zip(transform, tuple(chip.transform)[:6]))


def _check_raster_bands(item: dict, cfg: RunConfig, stub: dict) -> bool:
    props = item.get("properties") or {}
    raster_bands = props.get("raster:bands") or []
    if len(raster_bands) != len(cfg.bands):
        return False
    for index, band in enumerate(cfg.bands):
        info = raster_bands[index]
        source = stub["assets"][band]["raster_bands"][0]
        if info.get("name") != band:
            return False
        if info.get("data_type") != "uint16" or info.get("nodata") != 0:
            return False
        if info.get("scale") is None or info.get("offset") is None:
            return False
        if info.get("scale") != source["scale"] or info.get("offset") != source["offset"]:
            return False
    return True


def _check_asset(item: dict, cfg: RunConfig, expected: dict) -> bool:
    output_id = item.get("id")
    asset = (item.get("assets") or {}).get("data") or {}
    try:
        resolved = resolve_href(f"stac/{output_id}.json", asset.get("href", ""))
    except ValueError:
        return False
    if resolved != f"ard/{output_id}.tif":
        return False
    if asset.get("file:size") != expected["size"]:
        return False
    if asset.get("file:checksum") != "1220" + expected["sha256"]:
        return False
    if "data" not in (asset.get("roles") or []):
        return False
    return True


def _check_mask_asset(item: dict, expected: dict) -> bool:
    output_id = item.get("id")
    asset = (item.get("assets") or {}).get("mask") or {}
    try:
        resolved = resolve_href(f"stac/{output_id}.json", asset.get("href", ""))
    except ValueError:
        return False
    if resolved != f"ard/{output_id}_mask.tif":
        return False
    meta = expected.get("mask_meta") or {}
    if asset.get("file:size") != meta.get("size"):
        return False
    if asset.get("file:checksum") != "1220" + str(meta.get("sha256")):
        return False
    if "data" not in (asset.get("roles") or []):
        return False
    bands = asset.get("raster:bands") or []
    if len(bands) != 1 or bands[0].get("data_type") != "uint8" or bands[0].get("nodata") != 0:
        return False
    return True


def _check_links(item: dict, stub: dict) -> bool:
    output_id = item.get("id")
    links = {}
    for link in item.get("links") or []:
        links[link.get("rel")] = link.get("href")
    required = {
        "self": expected_item_self_link(output_id),
        "root": expected_item_root_link(),
        "parent": expected_collection_link(),
        "collection": expected_collection_link(),
        "derived_from": stub.get("source_url"),
    }
    if any(links.get(rel) != href for rel, href in required.items()):
        return False
    return item.get("collection") == COLLECTION_ID


def check_output(item: dict, cfg: RunConfig, expected: dict) -> list[str]:
    """Run OC-1..OC-9; return problem codes (empty means the item passed)."""
    problems: list[str] = []
    stub = expected["stub"]
    chip: ChipGrid = expected["chip"]
    arrays: np.ndarray = expected["arrays"]

    try:
        Item.model_validate(item)
    except ValidationError:
        problems.append("bad_item")
    if item.get("stac_version") != STAC_VERSION or any(ext not in (item.get("stac_extensions") or []) for ext in STAC_EXTENSIONS):
        problems.append("bad_item")
    if not _check_geometry(item, chip):
        problems.append("bad_geometry")
    if not _check_proj(item, chip):
        problems.append("bad_proj")
    if not _check_raster_bands(item, cfg, stub):
        problems.append("bad_raster_bands")
    if not _check_asset(item, cfg, expected):
        problems.append("bad_asset")
    if not _check_mask_asset(item, expected):
        problems.append("bad_mask")
    mask = expected.get("mask")
    if mask is not None:
        if mask.dtype != np.uint8 or mask.shape != (chip.height, chip.width):
            problems.append("bad_mask")
        elif not np.isin(mask, (0, 1)).all():
            problems.append("bad_mask")
        elif (item.get("properties") or {}).get("stacpipe:masked_fraction") != expected.get("masked_fraction"):
            problems.append("bad_mask")
    if arrays.dtype != np.uint16 or arrays.shape[0] != len(cfg.bands):
        problems.append("bad_bands")
    if not (0 < chip.width <= cfg.max_chip_px and 0 < chip.height <= cfg.max_chip_px):
        problems.append("bad_grid")
    if abs(chip.transform.a - PIXEL_SIZE_M) > 1e-6 or abs(chip.transform.e + PIXEL_SIZE_M) > 1e-6:
        problems.append("bad_grid")
    if abs(chip.transform.c - round(chip.transform.c / PIXEL_SIZE_M) * PIXEL_SIZE_M) > 1e-6:
        problems.append("bad_grid")
    if abs(chip.transform.f - round(chip.transform.f / PIXEL_SIZE_M) * PIXEL_SIZE_M) > 1e-6:
        problems.append("bad_grid")
    if not _check_links(item, stub):
        problems.append("bad_links")
    props = item.get("properties") or {}
    if (props.get("processing:software") or {}).get("stacpipe") != expected["pipeline_version"]:
        problems.append("bad_processing")
    return problems
