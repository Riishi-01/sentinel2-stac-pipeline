from stac_pydantic import Collection

from stacpipe import catalog, metrics, pipeline
from stacpipe.contract import resolve_href
from stacpipe.storage import LocalBackend


def publish_one(cfg, make_stub, storage):
    records = pipeline.stage_preflight(cfg, [make_stub()], storage)
    built = pipeline.stage_build(cfg, records, storage, run_id="r1")
    metrics.append_rows(storage, built["rows"])
    return built


def test_t8_catalog_links_resolve_and_collection_validates(cfg, make_stub, storage):
    built = publish_one(cfg, make_stub, storage)
    output_id = built["records"][0]["output_item_id"]
    result = catalog.regenerate_catalog(storage)
    assert result == {"catalog": "catalog.json", "collection": catalog.COLLECTION_KEY, "items": 1}

    root = __import__("json").loads(storage.get("catalog.json"))
    links = {link["rel"]: link["href"] for link in root["links"]}
    assert resolve_href("catalog.json", links["self"]) == "catalog.json"
    collection_key = resolve_href("catalog.json", links["child"])
    assert collection_key == catalog.COLLECTION_KEY
    assert storage.exists(collection_key)

    collection = __import__("json").loads(storage.get(collection_key))
    Collection.model_validate(collection)
    collection_links = {link["rel"]: link["href"] for link in collection["links"]}
    assert resolve_href(collection_key, collection_links["self"]) == collection_key
    assert resolve_href(collection_key, collection_links["root"]) == "catalog.json"
    item_links = [link for link in collection["links"] if link["rel"] == "item"]
    assert len(item_links) == 1
    item_key = resolve_href(collection_key, item_links[0]["href"])
    assert item_key == f"stac/{output_id}.json"
    assert storage.exists(item_key)

    item = __import__("json").loads(storage.get(item_key))
    item_links_by_rel = {link["rel"]: link["href"] for link in item["links"]}
    assert resolve_href(item_key, item_links_by_rel["self"]) == item_key
    assert resolve_href(item_key, item_links_by_rel["root"]) == "catalog.json"
    assert resolve_href(item_key, item_links_by_rel["collection"]) == collection_key
    assert resolve_href(item_key, item["assets"]["data"]["href"]) == f"ard/{output_id}.tif"
    assert storage.exists(f"ard/{output_id}.tif")


def test_catalog_regeneration_is_idempotent(cfg, make_stub, storage):
    publish_one(cfg, make_stub, storage)
    catalog.regenerate_catalog(storage)
    first = (storage.get("catalog.json"), storage.get(catalog.COLLECTION_KEY))
    catalog.regenerate_catalog(storage)
    second = (storage.get("catalog.json"), storage.get(catalog.COLLECTION_KEY))
    assert first == second


def test_empty_store_has_root_only(tmp_path):
    storage = LocalBackend(tmp_path / "empty")
    result = catalog.regenerate_catalog(storage)
    assert result["items"] == 0 and result["collection"] is None
    root = __import__("json").loads(storage.get("catalog.json"))
    assert [link["rel"] for link in root["links"]] == ["self", "root"]
    assert not storage.exists(catalog.COLLECTION_KEY)
