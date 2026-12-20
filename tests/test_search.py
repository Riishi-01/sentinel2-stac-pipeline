import json
from pathlib import Path

import httpx
import pytest

from stacpipe.config import RunConfig
from stacpipe.search import (
    SEARCH_URL,
    SearchError,
    build_query,
    dedupe_acquisitions,
    parse_item,
    probe_sizes,
    search_items,
)
from tests.fixtures.make_fixtures import AOI_BBOX

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "search_page_recorded.json").read_text())


def make_cfg(tmp_path):
    return RunConfig.model_validate(
        {"aoi": AOI_BBOX, "start": "2024-12-27", "end": "2024-12-29", "output_prefix": str(tmp_path / "out")}
    )


def feature(item_id, moment, baseline="05.11", tile="44QLE"):
    return {
        "id": item_id,
        "collection": "sentinel-2-l2a",
        "stac_version": "1.0.0",
        "datetime": moment,
        "cloud_cover": 1.0,
        "processing_baseline": baseline,
        "epsg": 32644,
        "tile": tile,
        "source_url": "https://example.test/items/" + item_id,
        "assets": {},
    }


def test_build_query_uses_cql2_and_rfc3339(tmp_path):
    body = build_query(make_cfg(tmp_path))
    assert body["collections"] == ["sentinel-2-l2a"]
    assert body["datetime"] == "2024-12-27T00:00:00Z/2024-12-29T23:59:59Z"
    assert body["bbox"] == [round(value, 6) for value in AOI_BBOX]
    assert body["filter-lang"] == "cql2-json"
    assert body["filter"]["args"][1] == "sentinel-2-l2a"
    assert "properties.datetime" in body["fields"]["include"]


def test_parse_recorded_feature_keeps_plain_assets_only():
    stub = parse_item(RECORDED["features"][0], "sentinel-2-l2a")
    assert stub["collection"] == "sentinel-2-l2a"
    assert stub["epsg"] == 32644
    assert stub["processing_baseline"]
    assert stub["tile"] and stub["tile"].startswith("44Q")
    assert set(stub["assets"]) == {"red", "green", "blue", "nir", "scl"}
    assert all("-jp2" not in key for key in stub["assets"])
    assert stub["assets"]["red"]["href"].startswith("https://")
    assert stub["assets"]["red"]["raster_bands"][0]["scale"] == 0.0001
    assert stub["assets"]["red"]["gsd"] == 10
    assert stub["assets"]["scl"]["gsd"] == 20
    assert stub["source_url"].endswith("/items/" + stub["id"])


def test_parse_item_omits_missing_assets_for_contract_to_reject():
    page = {"features": [feature("A", "2024-01-01T00:00:00Z")]}
    stub = parse_item(page["features"][0], "sentinel-2-l2a")
    assert stub["assets"] == {}


def test_pagination_follows_next_token_and_dedupes(tmp_path):
    pages = {
        None: {
            "context": {"matched": 3},
            "features": [feature("A", "2024-01-01T00:00:00Z"), feature("B", "2024-01-02T00:00:00Z")],
            "links": [{"rel": "next", "method": "POST", "href": SEARCH_URL, "body": {"next": "token-1"}}],
        },
        "token-1": {
            "features": [feature("B", "2024-01-02T00:00:00Z"), feature("C", "2024-01-03T00:00:00Z")],
            "links": [],
        },
    }
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        token = body.get("next")
        calls.append(token)
        return httpx.Response(200, json=pages[token])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = search_items(make_cfg(tmp_path), client=client)
    assert calls == [None, "token-1"]
    assert result["pages"] == 2
    assert result["matched"] == 3
    assert result["collected"] == 3
    assert [item["id"] for item in result["items"]] == ["A", "B", "C"]


def test_pagination_stops_once_matched_count_is_reached(tmp_path):
    page = {
        "context": {"matched": 2},
        "features": [feature("A", "2024-01-01T00:00:00Z"), feature("B", "2024-01-02T00:00:00Z")],
        "links": [{"rel": "next", "method": "POST", "href": SEARCH_URL, "body": {"next": "empty-tail"}}],
    }
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=page)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = search_items(make_cfg(tmp_path), client=client)
    assert len(calls) == 1  # no wasted request for the trailing empty page
    assert result["collected"] == 2 and result["pages"] == 1


def test_incomplete_search_raises(tmp_path):
    page = {
        "context": {"matched": 5},
        "features": [feature("A", "2024-01-01T00:00:00Z")],
        "links": [],
    }
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=page)))
    with pytest.raises(SearchError, match="incomplete search"):
        search_items(make_cfg(tmp_path), client=client)


def test_dedupe_acquisitions_keeps_highest_baseline_numerically():
    stubs = [
        feature("LOW", "2024-01-01T00:00:00Z", baseline="02.14"),
        feature("HIGH", "2024-01-01T00:00:00Z", baseline="10.00"),
        feature("OTHER_TILE", "2024-01-01T00:00:00Z", baseline="02.14", tile="44QLF"),
    ]
    kept, dropped = dedupe_acquisitions(stubs)
    assert {stub["id"] for stub in kept} == {"HIGH", "OTHER_TILE"}
    assert dropped == ["LOW"]


def test_dedupe_acquisitions_without_tile_keeps_everything():
    stubs = [feature("A", "2024-01-01T00:00:00Z", tile=None), feature("B", "2024-01-01T00:00:00Z", tile=None)]
    kept, dropped = dedupe_acquisitions(stubs)
    assert len(kept) == 2 and dropped == []


def test_probe_sizes_reads_content_length():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-length": "1234"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert probe_sizes(["https://example.test/a.tif"], client=client) == {"https://example.test/a.tif": 1234}
