"""Output STAC item construction with pinned extension schemas and relative links."""

from __future__ import annotations

from stacpipe.config import RunConfig
from stacpipe.grid import ChipGrid
from stacpipe.version import build_info

STAC_VERSION = "1.0.0"
COLLECTION_ID = "sentinel-2-l2a-chips"
STAC_EXTENSIONS = [
    "https://stac-extensions.github.io/projection/v1.1.0/schema.json",
    "https://stac-extensions.github.io/raster/v1.1.0/schema.json",
    "https://stac-extensions.github.io/file/v2.0.0/schema.json",
    "https://stac-extensions.github.io/processing/v1.1.0/schema.json",
]
COG_MEDIA_TYPE = "image/tiff; application=geotiff; profile=cloud-optimized"


def expected_item_self_link(output_id: str) -> str:
    return f"./{output_id}.json"


def expected_item_root_link() -> str:
    return "../catalog.json"


def expected_collection_link() -> str:
    return f"../collections/{COLLECTION_ID}/collection.json"


def expected_collection_self_link() -> str:
    return "./collection.json"


def expected_collection_root_link() -> str:
    return "../../catalog.json"


def expected_collection_item_link(output_id: str) -> str:
    return f"../../stac/{output_id}.json"


def _raster_bands(stub: dict, cfg: RunConfig) -> list[dict]:
    bands = []
    for band in cfg.bands:
        source = stub["assets"][band]["raster_bands"][0]
        entry = {
            "name": band,
            "data_type": "uint16",
            "nodata": 0,
            "scale": source["scale"],
            "offset": source["offset"],
            "spatial_resolution": 10,
        }
        if source.get("bits_per_sample") is not None:
            entry["bits_per_sample"] = source["bits_per_sample"]
        bands.append(entry)
    return bands


def build_output_item(
    stub: dict,
    cfg: RunConfig,
    chip: ChipGrid,
    cog_meta: dict,
    output_id: str,
    pipeline_version: str,
    *,
    mask_meta: dict,
    masked_fraction: float,
) -> dict:
    """Assemble the output STAC item that satisfies OC-1..OC-9."""
    properties = {
        "datetime": stub["datetime"],
        "platform": stub.get("platform"),
        "constellation": stub.get("constellation"),
        "instruments": stub.get("instruments"),
        "gsd": 10,
        "proj:epsg": chip.epsg,
        "proj:shape": [chip.height, chip.width],
        "proj:transform": list(tuple(chip.transform)[:6]),
        "raster:bands": _raster_bands(stub, cfg),
        "processing:software": {"stacpipe": pipeline_version},
        "stacpipe:masked_fraction": masked_fraction,
        "stacpipe:scl_invalid_classes": sorted(cfg.invalid_scl_classes),
        "stacpipe:source_item": stub["id"],
        "stacpipe:source_collection": stub.get("collection"),
        "stacpipe:source_processing_baseline": stub.get("processing_baseline"),
        "stacpipe:source_boa_offset_applied": stub.get("boa_offset_applied"),
        "stacpipe:source_updated": stub.get("updated"),
    }
    info = build_info()
    if info["git_sha"]:
        properties["stacpipe:git_sha"] = info["git_sha"]
        if info["git_dirty"] is not None:
            properties["stacpipe:git_dirty"] = info["git_dirty"]
    properties = {key: value for key, value in properties.items() if value is not None}

    links = [
        {"rel": "self", "href": expected_item_self_link(output_id), "type": "application/json"},
        {"rel": "root", "href": expected_item_root_link(), "type": "application/json"},
        {"rel": "parent", "href": expected_collection_link(), "type": "application/json"},
        {"rel": "collection", "href": expected_collection_link(), "type": "application/json"},
        {"rel": "derived_from", "href": stub["source_url"], "type": "application/geo+json"},
    ]
    asset = {
        "href": f"../ard/{output_id}.tif",
        "type": COG_MEDIA_TYPE,
        "title": f"ARD chip {output_id}",
        "roles": ["data"],
        "file:size": cog_meta["size"],
        "file:checksum": "1220" + cog_meta["sha256"],
    }
    mask_asset = {
        "href": f"../ard/{output_id}_mask.tif",
        "type": COG_MEDIA_TYPE,
        "title": f"Cloud/shadow validity mask {output_id}",
        "description": "uint8 mask at 10 m from native 20 m SCL (nearest): 1 = valid, 0 = masked (SCL class in stacpipe:scl_invalid_classes or outside scene).",
        "roles": ["data"],
        "file:size": mask_meta["size"],
        "file:checksum": "1220" + mask_meta["sha256"],
        "raster:bands": [{"data_type": "uint8", "nodata": 0, "spatial_resolution": 10}],
    }
    return {
        "type": "Feature",
        "stac_version": STAC_VERSION,
        "stac_extensions": list(STAC_EXTENSIONS),
        "id": output_id,
        "collection": COLLECTION_ID,
        "geometry": chip.geometry,
        "bbox": chip.bbox,
        "properties": properties,
        "links": links,
        "assets": {"data": asset, "mask": mask_asset},
    }
