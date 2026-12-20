import json

import pytest
from pydantic import ValidationError

from stacpipe.config import RunConfig
from tests.fixtures.make_fixtures import AOI_BBOX


def base_config(tmp_path):
    return {
        "aoi": AOI_BBOX,
        "start": "2024-01-01",
        "end": "2024-01-31",
        "output_prefix": str(tmp_path / "out"),
    }


def test_defaults_and_normalized_dates(tmp_path):
    cfg = RunConfig.model_validate(base_config(tmp_path))
    assert cfg.bands == ["red", "green", "blue", "nir"]
    assert cfg.collection == "sentinel-2-l2a"
    assert cfg.start == "2024-01-01T00:00:00Z"
    assert cfg.end == "2024-01-31T23:59:59Z"
    assert cfg.datetime_range == "2024-01-01T00:00:00Z/2024-01-31T23:59:59Z"
    assert cfg.invalid_scl_classes == {0, 1, 2, 3, 8, 9, 10}
    assert cfg.max_chip_px == 1024


def test_geojson_polygon_becomes_bbox(tmp_path):
    polygon = {
        "type": "Polygon",
        "coordinates": [[[79.36, 17.96], [79.44, 17.96], [79.44, 18.04], [79.36, 18.04], [79.36, 17.96]]],
    }
    data = base_config(tmp_path)
    data["aoi"] = polygon
    cfg = RunConfig.model_validate(data)
    assert cfg.aoi == [79.36, 17.96, 79.44, 18.04]


def test_band_order_is_preserved_and_non_default_allowed(tmp_path):
    data = base_config(tmp_path)
    data["bands"] = ["nir", "red"]
    cfg = RunConfig.model_validate(data)
    assert cfg.bands == ["nir", "red"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("bands", []),
        ("bands", ["red", "red"]),
        ("bands", ["swir16"]),
        ("start", "not-a-date"),
        ("valid_fraction_min", 1.5),
        ("max_chip_px", 0),
        ("collection", "landsat-c2-l2"),
        ("invalid_scl_classes", []),
        ("invalid_scl_classes", [12]),
        ("unknown_field", 1),
    ],
)
def test_invalid_values_rejected(tmp_path, key, value):
    data = base_config(tmp_path)
    data[key] = value
    with pytest.raises(ValidationError):
        RunConfig.model_validate(data)


def test_start_after_end_rejected(tmp_path):
    data = base_config(tmp_path)
    data["start"] = "2024-02-01"
    data["end"] = "2024-01-01"
    with pytest.raises(ValidationError):
        RunConfig.model_validate(data)


def test_aoi_too_large_is_a_config_error(tmp_path):
    data = base_config(tmp_path)
    data["aoi"] = [79.0, 17.9, 79.2, 18.1]  # about 21 x 22 km, cap is 10.24 km
    with pytest.raises(ValidationError, match="aoi_too_large"):
        RunConfig.model_validate(data)


def test_bad_bbox_order_rejected(tmp_path):
    data = base_config(tmp_path)
    data["aoi"] = [79.44, 17.96, 79.36, 18.04]
    with pytest.raises(ValidationError):
        RunConfig.model_validate(data)


def test_load_file_with_overrides(tmp_path):
    path = tmp_path / "run.json"
    path.write_text(json.dumps(base_config(tmp_path)))
    cfg = RunConfig.load(path, {"bands": ["red"], "force": True, "start": "2024-01-10T06:00:00+02:00"})
    assert cfg.bands == ["red"]
    assert cfg.force is True
    assert cfg.start == "2024-01-10T04:00:00Z"
