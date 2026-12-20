import importlib.util
from pathlib import Path

import pytest

from stacpipe.storage import LocalBackend
from tests.fixtures.make_fixtures import AOI_BBOX

HANDLER_PATH = Path(__file__).resolve().parent.parent / "lambda" / "handler.py"


def load_handler():
    spec = importlib.util.spec_from_file_location("stacpipe_lambda_handler", HANDLER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def patched_run(monkeypatch):
    calls = []

    def fake_run(cfg, storage, *, mode="cli", client=None, max_items=None):
        calls.append({"cfg": cfg, "storage": storage, "mode": mode, "max_items": max_items})
        return {"run_id": "r1", "counts": {"done": 1}, "remaining": 0, "exit_code": 0}

    monkeypatch.setattr("stacpipe.pipeline.run", fake_run)
    return calls


def test_handler_validates_event_and_uses_configured_batch(patched_run, tmp_path):
    handler_module = load_handler()
    output = str(tmp_path / "out")
    event = {"aoi": AOI_BBOX, "start": "2024-12-28", "end": "2024-12-28", "output_prefix": output, "max_items": 2}
    result = handler_module.handler(event, None)
    assert result["remaining"] == 0
    assert len(patched_run) == 1
    call = patched_run[0]
    assert call["mode"] == "lambda" and call["max_items"] == 2
    assert call["cfg"].output_prefix == output
    assert call["cfg"].aoi == [round(value, 6) for value in AOI_BBOX]
    assert isinstance(call["storage"], LocalBackend)


def test_handler_reads_s3_prefix_and_max_items_from_env(monkeypatch, patched_run):
    handler_module = load_handler()
    monkeypatch.setenv("STACPIPE_OUTPUT_PREFIX", "s3://demo-bucket/prefix")
    monkeypatch.setenv("STACPIPE_MAX_ITEMS", "3")
    event = {"aoi": AOI_BBOX, "start": "2024-12-28", "end": "2024-12-28"}
    handler_module.handler(event, None)
    call = patched_run[0]
    assert call["max_items"] == 3
    assert call["cfg"].output_prefix == "s3://demo-bucket/prefix"
    assert call["storage"].bucket == "demo-bucket" and call["storage"].prefix == "prefix"


@pytest.mark.parametrize("bad_value", [0, 101, "many", None])
def test_handler_rejects_bad_max_items(patched_run, bad_value):
    handler_module = load_handler()
    event = {
        "aoi": AOI_BBOX, "start": "2024-12-28", "end": "2024-12-28",
        "output_prefix": "out", "max_items": bad_value,
    }
    with pytest.raises(ValueError):
        handler_module.handler(event, None)
    assert patched_run == []


def test_handler_rejects_non_object_event(patched_run):
    handler_module = load_handler()
    with pytest.raises(ValueError):
        handler_module.handler(["not", "an", "object"], None)
