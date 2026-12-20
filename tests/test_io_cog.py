import numpy as np
import pytest
import rasterio
from affine import Affine

from stacpipe.grid import chip_from_dict
from stacpipe.io_cog import ReadContractError, blocksize_for, decode_reflectance, read_bands, write_cog


def test_read_bands_shape_dtype_and_bytes(cfg, ready_record):
    chip = chip_from_dict(ready_record["chip"])
    read = read_bands(ready_record["item"], chip, cfg)
    arrays = read["arrays"]
    assert arrays.shape == (len(cfg.bands), chip.height, chip.width)
    assert arrays.dtype == np.uint16
    assert read["bytes_read"] == len(cfg.bands) * chip.height * chip.width * 2


def test_cog_round_trip_and_profile(cfg, ready_record, tmp_path):
    chip = chip_from_dict(ready_record["chip"])
    arrays = read_bands(ready_record["item"], chip, cfg)["arrays"]
    path = tmp_path / "chip.tif"
    meta = write_cog(path, arrays, chip.transform, chip.epsg)
    assert meta["size"] == path.stat().st_size
    assert len(meta["sha256"]) == 64

    with rasterio.open(path) as dataset:
        assert dataset.count == 4
        assert dataset.dtypes == ("uint16",) * 4
        assert dataset.nodata == 0
        assert dataset.crs.to_epsg() == 32644
        assert dataset.transform == chip.transform
        assert dataset.profile["tiled"] is True
        assert dataset.block_shapes[0] == (256, 256)  # small chip -> 256 blocks
        assert dataset.overviews(1) == []
        assert dataset.compression.name.lower() == "deflate"
        np.testing.assert_array_equal(dataset.read(), arrays)


def test_t5_radiometric_round_trip_is_exact(cfg, ready_record, tmp_path):
    chip = chip_from_dict(ready_record["chip"])
    arrays = read_bands(ready_record["item"], chip, cfg)["arrays"]
    path = tmp_path / "chip.tif"
    write_cog(path, arrays, chip.transform, chip.epsg)
    with rasterio.open(path) as dataset:
        round_tripped = dataset.read()

    scale, offset = 0.0001, -0.1
    decoded_source = decode_reflectance(arrays, scale, offset)
    decoded_output = decode_reflectance(round_tripped, scale, offset)
    rmse = float(np.sqrt(np.mean((decoded_source - decoded_output) ** 2)))
    assert rmse == 0.0
    assert rmse < 0.001


def test_t3_integer_mask_integrity(cfg, ready_record, tmp_path):
    chip = chip_from_dict(ready_record["chip"])
    arrays = read_bands(ready_record["item"], chip, cfg)["arrays"]
    path = tmp_path / "chip.tif"
    write_cog(path, arrays, chip.transform, chip.epsg)
    with rasterio.open(path) as dataset:
        out = dataset.read()
    assert out.dtype == np.uint16
    unique = np.unique(out)
    assert unique.min() >= 0 and unique.max() <= 65535
    assert np.array_equal(out, out.astype(np.uint16))
    assert "scl" not in cfg.bands


def test_mask_cog_profile_round_trip(cfg, ready_record, tmp_path):
    from stacpipe.grid import chip_from_dict
    from stacpipe.mask import read_mask

    chip = chip_from_dict(ready_record["chip"])
    mask = read_mask(ready_record["item"], chip, cfg)["mask"]
    path = tmp_path / "mask.tif"
    meta = write_cog(path, mask[None, :, :], chip.transform, chip.epsg, dtype="uint8", nodata=0)
    assert meta["size"] == path.stat().st_size
    with rasterio.open(path) as dataset:
        assert dataset.count == 1
        assert dataset.dtypes == ("uint8",)
        assert dataset.nodata == 0
        assert dataset.transform == chip.transform
        assert dataset.crs.to_epsg() == 32644
        assert dataset.compression.name.lower() == "deflate"
        assert dataset.overviews(1) == []
        np.testing.assert_array_equal(dataset.read(1), mask)


def test_blocksize_rule():
    assert blocksize_for(856, 519) == 512
    assert blocksize_for(511, 600) == 256
    assert blocksize_for(1024, 1024) == 512


def test_grid_mismatch_is_a_read_contract_error(cfg, ready_record, tmp_path):
    shifted = tmp_path / "shifted.tif"
    data = np.ones((64, 64), dtype=np.uint16)
    with rasterio.open(
        shifted, "w", driver="GTiff", width=64, height=64, count=1, dtype="uint16",
        crs="EPSG:32644", transform=Affine(10, 0, 500010, 0, -10, 1900000),
    ) as dataset:
        dataset.write(data, 1)
    stub = ready_record["item"]
    stub["assets"]["red"]["href"] = str(shifted)
    chip = chip_from_dict(ready_record["chip"])
    with pytest.raises(ReadContractError) as error:
        read_bands(stub, chip, cfg)
    assert error.value.code == "grid_mismatch"
