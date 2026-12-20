"""Earth Search discovery: CQL2-json query, next-token pagination, dedupe, item stubs."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import httpx

from stacpipe.config import ALLOWED_BANDS, RunConfig
from stacpipe.retry import retry_call

SEARCH_URL = "https://earth-search.aws.element84.com/v1/search"
ITEM_URL = "https://earth-search.aws.element84.com/v1/collections/{collection}/items/{id}"
SEARCH_LIMIT = 100
MAX_PAGES = 1000

# The fields extension trims item properties only; assets are always returned.
FIELDS_INCLUDE = [
    "id",
    "properties.datetime",
    "properties.eo:cloud_cover",
    "properties.s2:processing_baseline",
    "properties.proj:epsg",
    "properties.platform",
    "properties.constellation",
    "properties.instruments",
    "properties.gsd",
    "properties.grid:code",
    "properties.earthsearch:boa_offset_applied",
    "properties.updated",
]

RETRYABLE_HTTP = (httpx.TransportError, httpx.HTTPStatusError)


class SearchError(RuntimeError):
    """Search failed or returned an incomplete result."""


def build_query(cfg: RunConfig) -> dict:
    return {
        "collections": [cfg.collection],
        "bbox": cfg.aoi,
        "datetime": cfg.datetime_range,
        "limit": SEARCH_LIMIT,
        "filter-lang": "cql2-json",
        "filter": {"op": "=", "args": [{"property": "collection"}, cfg.collection]},
        "fields": {"include": FIELDS_INCLUDE, "exclude": []},
    }


def _post_page(client: httpx.Client, url: str, body: dict) -> dict:
    response = client.post(url, json=body, timeout=60)
    if response.status_code in (429,) or response.status_code >= 500:
        raise httpx.HTTPStatusError(
            f"retryable status {response.status_code}", request=response.request, response=response
        )
    if response.status_code >= 400:
        raise SearchError(f"search returned HTTP {response.status_code}: {response.text[:200]}")
    return response.json()


def _get_page(client: httpx.Client, url: str) -> dict:
    response = client.get(url, timeout=60)
    if response.status_code in (429,) or response.status_code >= 500:
        raise httpx.HTTPStatusError(
            f"retryable status {response.status_code}", request=response.request, response=response
        )
    if response.status_code >= 400:
        raise SearchError(f"search returned HTTP {response.status_code}: {response.text[:200]}")
    return response.json()


def _next_link(page: dict) -> dict | None:
    for link in page.get("links") or []:
        if link.get("rel") == "next":
            return link
    return None


def collect_features(cfg: RunConfig, client: httpx.Client) -> dict:
    """Follow next links until exhausted; dedupe by item id and check against matched count."""
    url = SEARCH_URL
    method = "POST"
    body: dict | None = build_query(cfg)
    matched: int | None = None
    features: dict[str, dict] = {}
    pages = 0

    while True:
        pages += 1
        if pages > MAX_PAGES:
            raise SearchError(f"pagination exceeded {MAX_PAGES} pages")
        if method == "GET":
            page = retry_call(lambda: _get_page(client, url), retry_on=RETRYABLE_HTTP)
        else:
            page = retry_call(lambda: _post_page(client, url, body), retry_on=RETRYABLE_HTTP)

        context = page.get("context") or {}
        if matched is None and isinstance(context.get("matched"), int):
            matched = context["matched"]
        for feature in page.get("features") or []:
            item_id = feature.get("id")
            if item_id and item_id not in features:
                features[item_id] = feature

        # Some servers keep returning a next link after the last item; stop once matched is satisfied.
        if matched is not None and len(features) >= matched:
            break

        link = _next_link(page)
        if link is None:
            break
        url = link.get("href", url)
        method = str(link.get("method", "POST")).upper()
        body = link.get("body", body)

    if matched is not None and len(features) != matched:
        raise SearchError(f"incomplete search: collected {len(features)} unique items, server matched {matched}")
    return {"matched": matched, "collected": len(features), "pages": pages, "features": list(features.values())}


def parse_item(feature: dict, collection: str) -> dict:
    """Keep only what later stages need; missing requested assets are left out for the contract to reject."""
    props = feature.get("properties") or {}
    raw_assets = feature.get("assets") or {}
    assets = {}
    for key in (*ALLOWED_BANDS, "scl"):
        raw = raw_assets.get(key)
        if not raw:
            continue
        raster_bands = raw.get("raster:bands") or []
        assets[key] = {
            "href": raw.get("href"),
            "type": raw.get("type"),
            "gsd": raw.get("gsd", raster_bands[0].get("spatial_resolution") if raster_bands else None),
            "proj_shape": raw.get("proj:shape"),
            "proj_transform": raw.get("proj:transform"),
            "raster_bands": raster_bands,
        }
    grid_code = props.get("grid:code") or ""
    return {
        "id": feature.get("id"),
        "collection": feature.get("collection") or collection,
        "stac_version": feature.get("stac_version"),
        "datetime": props.get("datetime"),
        "cloud_cover": props.get("eo:cloud_cover"),
        "processing_baseline": props.get("s2:processing_baseline"),
        "epsg": props.get("proj:epsg"),
        "platform": props.get("platform"),
        "constellation": props.get("constellation"),
        "instruments": props.get("instruments"),
        "gsd": props.get("gsd", 10),
        "tile": grid_code.removeprefix("MGRS-") or None,
        "boa_offset_applied": props.get("earthsearch:boa_offset_applied"),
        "updated": props.get("updated"),
        "source_url": ITEM_URL.format(collection=collection, id=feature.get("id")),
        "assets": assets,
    }


def _baseline(stub: dict) -> Decimal:
    try:
        return Decimal(str(stub.get("processing_baseline")))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("-1")


def dedupe_acquisitions(stubs: list[dict]) -> tuple[list[dict], list[str]]:
    """Keep the highest processing baseline per (tile, datetime); log the superseded ids."""
    groups: dict[tuple, list[dict]] = {}
    for stub in stubs:
        tile, moment = stub.get("tile"), stub.get("datetime")
        key = ("acquisition", tile, moment) if tile and moment else ("id", stub["id"])
        groups.setdefault(key, []).append(stub)

    kept: list[dict] = []
    dropped: list[str] = []
    for group in groups.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        ranked = sorted(group, key=lambda stub: (-_baseline(stub), stub["id"]))
        kept.append(ranked[0])
        dropped.extend(stub["id"] for stub in ranked[1:])
    return kept, sorted(dropped)


def search_items(cfg: RunConfig, client: httpx.Client | None = None) -> dict:
    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=60, follow_redirects=True)
    try:
        result = collect_features(cfg, client)
    finally:
        if owns_client:
            client.close()

    stubs = [parse_item(feature, cfg.collection) for feature in result["features"]]
    kept, dropped = dedupe_acquisitions(stubs)
    kept.sort(key=lambda stub: (stub.get("datetime") or "", stub["id"]))
    return {
        "matched": result["matched"],
        "collected": result["collected"],
        "pages": result["pages"],
        "dropped_baseline_ids": dropped,
        "items": kept,
    }


def probe_sizes(hrefs: list[str], client: httpx.Client | None = None) -> dict[str, int | None]:
    """HEAD each asset href for its compressed size (Earth Search publishes no file:size)."""
    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=60, follow_redirects=True)
    def head(url: str) -> httpx.Response:
        response = client.head(url, timeout=60)
        if response.status_code == 429 or response.status_code >= 500:
            raise httpx.HTTPStatusError(
                f"retryable status {response.status_code}", request=response.request, response=response
            )
        return response

    sizes: dict[str, int | None] = {}
    try:
        for href in hrefs:
            try:
                response = retry_call(lambda: head(href), retry_on=RETRYABLE_HTTP)
                sizes[href] = int(response.headers["content-length"]) if response.status_code == 200 else None
            except (httpx.HTTPError, KeyError, ValueError):
                sizes[href] = None
    finally:
        if owns_client:
            client.close()
    return sizes
