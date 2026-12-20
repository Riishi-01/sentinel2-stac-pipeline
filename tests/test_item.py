from stac_pydantic import Item

from stacpipe.item import COLLECTION_ID, STAC_EXTENSIONS, STAC_VERSION, expected_collection_link


def test_output_item_structure(prepared_item):
    item, _ = prepared_item
    Item.model_validate(item)  # raises on failure

    assert item["stac_version"] == STAC_VERSION
    assert item["collection"] == COLLECTION_ID
    assert item["stac_extensions"] == STAC_EXTENSIONS

    props = item["properties"]
    assert len(props["proj:shape"]) == 2  # [height, width], not [bands, h, w]
    assert props["proj:shape"][0] < props["proj:shape"][1]  # fixture chip is wider than tall
    assert len(props["proj:transform"]) == 6
    assert [band["name"] for band in props["raster:bands"]] == ["red", "green", "blue", "nir"]
    assert props["processing:software"]["stacpipe"]
    assert props["stacpipe:source_item"]
    assert props["stacpipe:source_processing_baseline"] == "05.11"

    links = {link["rel"]: link["href"] for link in item["links"]}
    assert links["self"] == f"./{item['id']}.json"
    assert links["root"] == "../catalog.json"
    assert links["parent"] == links["collection"] == expected_collection_link()
    assert links["derived_from"].startswith("https://")

    asset = item["assets"]["data"]
    assert asset["href"] == f"../ard/{item['id']}.tif"
    assert asset["file:checksum"].startswith("1220")
    assert len(asset["file:checksum"]) == 68
    assert "cloud-optimized" in asset["type"]

    mask = item["assets"]["mask"]
    assert mask["href"] == f"../ard/{item['id']}_mask.tif"
    assert mask["roles"] == ["data"]
    assert mask["file:checksum"].startswith("1220") and len(mask["file:checksum"]) == 68
    assert mask["raster:bands"][0]["data_type"] == "uint8"
    assert props["stacpipe:masked_fraction"] == 0.0
    assert props["stacpipe:scl_invalid_classes"] == [0, 1, 3, 8, 9, 10]
