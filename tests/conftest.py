from __future__ import annotations

import copy

import pytest

from stacpipe.config import RunConfig
from stacpipe.grid import chip_from_dict
from stacpipe.io_cog import read_bands, write_cog
from stacpipe.item import build_output_item
from stacpipe.mask import read_mask
from stacpipe.pipeline import stage_preflight
from stacpipe.storage import LocalBackend
from stacpipe.version import pipeline_version
from tests.fixtures.make_fixtures import AOI_BBOX, make_stub_payload, write_fixture_cogs


@pytest.fixture(scope="session")
def fixture_paths(tmp_path_factory):
    return write_fixture_cogs(tmp_path_factory.mktemp("cogs"))


@pytest.fixture
def make_stub(fixture_paths):
    def factory():
        return copy.deepcopy(make_stub_payload(fixture_paths))

    return factory


@pytest.fixture
def cfg(tmp_path):
    return RunConfig.model_validate(
        {
            "aoi": AOI_BBOX,
            "start": "2024-01-01",
            "end": "2024-01-31",
            "output_prefix": str(tmp_path / "out"),
        }
    )


@pytest.fixture
def storage(cfg):
    return LocalBackend(cfg.output_prefix)


@pytest.fixture
def cloudy_stub(make_stub, fixture_paths):
    stub = make_stub()
    stub["assets"]["scl"]["href"] = str(fixture_paths["scl_cloudy"])
    return stub


@pytest.fixture
def ready_record(cfg, make_stub, storage):
    records = stage_preflight(cfg, [make_stub()], storage)
    assert records[0]["status"] == "ready", records[0]
    return records[0]


@pytest.fixture
def prepared_item(cfg, ready_record, tmp_path):
    stub = ready_record["item"]
    chip = chip_from_dict(ready_record["chip"])
    read = read_bands(stub, chip, cfg)
    cog_meta = write_cog(tmp_path / "chip.tif", read["arrays"], chip.transform, chip.epsg)
    mask_read = read_mask(stub, chip, cfg)
    mask_meta = write_cog(
        tmp_path / "mask.tif", mask_read["mask"][None, :, :], chip.transform, chip.epsg,
        dtype="uint8", nodata=0,
    )
    output_id = ready_record["output_item_id"]
    item = build_output_item(
        stub, cfg, chip, cog_meta, output_id, pipeline_version(),
        mask_meta=mask_meta, masked_fraction=mask_read["masked_fraction"],
    )
    expected = {
        "size": cog_meta["size"],
        "sha256": cog_meta["sha256"],
        "mask_meta": mask_meta,
        "mask": mask_read["mask"],
        "masked_fraction": mask_read["masked_fraction"],
        "stub": stub,
        "chip": chip,
        "arrays": read["arrays"],
        "pipeline_version": pipeline_version(),
    }
    return item, expected
