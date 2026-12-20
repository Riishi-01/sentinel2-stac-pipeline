import copy
import dataclasses

import pytest
from affine import Affine

from stacpipe.contract import check_input, check_output, resolve_href


def test_valid_input_passes(cfg, make_stub):
    assert check_input(make_stub(), cfg) is None


def mutate(stub, path, value):
    stub = copy.deepcopy(stub)
    target = stub
    for key in path[:-1]:
        target = target[key]
    if value is DELETE:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return stub


DELETE = object()


@pytest.mark.parametrize(
    ("path", "value", "expected"),
    [
        (("collection",), "landsat-c2-l2", "rejected_contract:bad_item"),
        (("stac_version",), "0.9.0", "rejected_contract:bad_item"),
        (("epsg",), None, "rejected_contract:no_crs"),
        (("processing_baseline",), None, "rejected_contract:no_baseline"),
        (("assets", "nir", "href"), "", "rejected_contract:missing_asset"),
        (("assets", "scl"), DELETE, "rejected_contract:missing_asset"),
        (("assets", "red", "raster_bands", 0, "scale"), None, "rejected_contract:no_scale_offset"),
        (("assets", "green", "raster_bands", 0, "offset"), None, "rejected_contract:no_scale_offset"),
        (("assets", "blue", "raster_bands", 0, "data_type"), "uint8", "rejected_contract:bad_dtype"),
        (("assets", "nir", "gsd"), 20, "rejected_contract:band_gsd_mismatch"),
        (("assets", "nir", "gsd"), None, "rejected_contract:band_gsd_mismatch"),
    ],
)
def test_input_contract_rules(cfg, make_stub, path, value, expected):
    stub = mutate(make_stub(), path, value)
    assert check_input(stub, cfg) == expected


def test_resolve_href_relative_only():
    assert resolve_href("stac/x.json", "../ard/x.tif") == "ard/x.tif"
    assert resolve_href("collections/c/collection.json", "../../stac/x.json") == "stac/x.json"
    with pytest.raises(ValueError):
        resolve_href("stac/x.json", "/abs/path.tif")
    with pytest.raises(ValueError):
        resolve_href("stac/x.json", "../../../escape.tif")


def test_valid_output_passes_all_checks(cfg, prepared_item):
    item, expected = prepared_item
    assert check_output(item, cfg, expected) == []


def test_output_contract_failures(cfg, prepared_item):
    item, expected = prepared_item

    bad = copy.deepcopy(item)
    bad["geometry"] = {"type": "Point", "coordinates": [81.0, 17.18]}
    assert "bad_geometry" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["properties"]["proj:shape"] = [4, 99, 99]
    assert "bad_proj" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["properties"]["raster:bands"][0]["scale"] = None
    assert "bad_raster_bands" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["assets"]["data"]["file:size"] += 1
    assert "bad_asset" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["assets"]["data"]["file:checksum"] = "1220" + "0" * 64
    assert "bad_asset" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["assets"]["mask"]["file:size"] += 1
    assert "bad_mask" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["assets"]["mask"]["file:checksum"] = "1220" + "0" * 64
    assert "bad_mask" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    del bad["assets"]["mask"]
    assert "bad_mask" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["properties"]["stacpipe:masked_fraction"] = 1.0
    assert "bad_mask" in check_output(bad, cfg, expected)

    bad_expected = dict(expected, mask=expected["mask"].astype("int32"))
    assert "bad_mask" in check_output(item, cfg, bad_expected)

    bad = copy.deepcopy(item)
    bad["links"] = [link for link in bad["links"] if link["rel"] != "derived_from"]
    assert "bad_links" in check_output(bad, cfg, expected)

    bad = copy.deepcopy(item)
    bad["properties"]["processing:software"] = {"stacpipe": "9.9.9"}
    assert "bad_processing" in check_output(bad, cfg, expected)

    bad_expected = dict(expected, arrays=expected["arrays"].astype("int32"))
    assert "bad_bands" in check_output(item, cfg, bad_expected)

    bad_chip = dataclasses.replace(expected["chip"], transform=expected["chip"].transform @ Affine.translation(0.5, 0))
    assert "bad_grid" in check_output(item, cfg, dict(expected, chip=bad_chip))
