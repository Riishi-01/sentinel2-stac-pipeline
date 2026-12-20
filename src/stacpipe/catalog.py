"""Deterministic rewrite of the static STAC catalog and collection."""

from __future__ import annotations

import json

from stacpipe.item import (
    COLLECTION_ID,
    STAC_VERSION,
    expected_collection_item_link,
    expected_collection_root_link,
    expected_collection_self_link,
)

CATALOG_KEY = "catalog.json"
COLLECTION_KEY = f"collections/{COLLECTION_ID}/collection.json"


def _dump(data: dict) -> bytes:
    return json.dumps(data, indent=2, sort_keys=True).encode("utf-8")


def _root_catalog(with_collection: bool) -> dict:
    links = [
        {"rel": "self", "href": "./catalog.json", "type": "application/json"},
        {"rel": "root", "href": "./catalog.json", "type": "application/json"},
    ]
    if with_collection:
        links.append({"rel": "child", "href": f"./collections/{COLLECTION_ID}/collection.json", "type": "application/json"})
    return {
        "type": "Catalog",
        "stac_version": STAC_VERSION,
        "id": "stacpipe-catalog",
        "title": "stacpipe ARD chips",
        "description": "QA-gated Sentinel-2 L2A analysis-ready chips produced by stacpipe.",
        "links": links,
    }


def _collection(items: list[dict]) -> dict:
    minx = min(item["bbox"][0] for item in items)
    miny = min(item["bbox"][1] for item in items)
    maxx = max(item["bbox"][2] for item in items)
    maxy = max(item["bbox"][3] for item in items)
    datetimes = sorted(item["properties"]["datetime"] for item in items)
    links = [
        {"rel": "self", "href": expected_collection_self_link(), "type": "application/json"},
        {"rel": "root", "href": expected_collection_root_link(), "type": "application/json"},
        {"rel": "parent", "href": expected_collection_root_link(), "type": "application/json"},
    ]
    for item in items:
        links.append(
            {"rel": "item", "href": expected_collection_item_link(item["id"]), "type": "application/geo+json"}
        )
    return {
        "type": "Collection",
        "stac_version": STAC_VERSION,
        "stac_extensions": [],
        "id": COLLECTION_ID,
        "title": "Sentinel-2 L2A ARD chips",
        "description": "Multi-band uint16 COG chips clipped to a configured AOI, with source scale/offset preserved.",
        "license": "proprietary",
        "extent": {
            "spatial": {"bbox": [[minx, miny, maxx, maxy]]},
            "temporal": {"interval": [[datetimes[0], datetimes[-1]]]},
        },
        "links": links,
    }


def regenerate_catalog(storage) -> dict:
    """Rebuild catalog.json and collection.json from every item under stac/."""
    keys = sorted(key for key in storage.list("stac/") if key.endswith(".json"))
    items = [json.loads(storage.get(key)) for key in keys]
    items.sort(key=lambda item: item["id"])

    if not items:
        storage.put(CATALOG_KEY, _dump(_root_catalog(with_collection=False)))
        return {"catalog": CATALOG_KEY, "collection": None, "items": 0}

    storage.put(COLLECTION_KEY, _dump(_collection(items)))
    storage.put(CATALOG_KEY, _dump(_root_catalog(with_collection=True)))
    return {"catalog": CATALOG_KEY, "collection": COLLECTION_KEY, "items": len(items)}
