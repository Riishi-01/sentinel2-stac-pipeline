import json

import pytest

from stacpipe import cli, pipeline
from tests.fixtures.make_fixtures import AOI_BBOX


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "run.json"
    path.write_text(
        json.dumps(
            {
                "aoi": AOI_BBOX,
                "start": "2024-01-01",
                "end": "2024-01-31",
                "output_prefix": str(tmp_path / "out"),
            }
        )
    )
    return path


def fake_search(stub):
    return {"matched": 1, "collected": 1, "pages": 1, "dropped_baseline_ids": [], "items": [stub]}


def test_invalid_config_exits_1(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"aoi": AOI_BBOX, "start": "2024-01-01", "end": "2024-01-31", "bands": ["swir16"]}))
    code = cli.main(["run", "--config", str(bad)])
    assert code == 1
    assert "error" in json.loads(capsys.readouterr().out)


def test_missing_config_and_unknown_command_exit_1(capsys):
    assert cli.main(["search"]) == 1
    capsys.readouterr()
    assert cli.main(["nonsense"]) == 1
    capsys.readouterr()


def test_url_output_prefix_is_a_usage_error(config_file, capsys):
    code = cli.main(["report", "--config", str(config_file), "--output-prefix", "s3://bucket/prefix"])
    assert code == 1
    assert "local directory" in json.loads(capsys.readouterr().out)["error"]


def test_run_cli_end_to_end_and_cached_rerun(config_file, make_stub, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "stage_search", lambda cfg, client=None: fake_search(make_stub()))

    assert cli.main(["run", "--config", str(config_file)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["counts"] == {"done": 1}
    assert first["exit_code"] == 0
    assert (tmp_path / "out" / "catalog.json").is_file()

    assert cli.main(["run", "--config", str(config_file)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["counts"]["skipped_cached"] == 1

    assert cli.main(["report", "--config", str(config_file)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["items"] == 1
    assert report["summary"]["rows"] == 2


def test_run_cli_dry_run_writes_no_files(config_file, make_stub, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "stage_search", lambda cfg, client=None: fake_search(make_stub()))
    assert cli.main(["run", "--config", str(config_file), "--dry-run"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["dry_run"] is True
    assert list((tmp_path / "out").iterdir()) == []


def test_search_cli_prints_item_summaries(config_file, make_stub, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "stage_search", lambda cfg, client=None: fake_search(make_stub()))
    items_file = tmp_path / "items.json"
    assert cli.main(["search", "--config", str(config_file), "--out", str(items_file)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["items"][0]["id"] == "TEST_44QLE_20240115_0_L2A"
    assert json.loads(items_file.read_text())[0]["id"] == "TEST_44QLE_20240115_0_L2A"


def test_preflight_and_build_commands_hand_off_through_files(config_file, make_stub, tmp_path, monkeypatch, capsys):
    items_file = tmp_path / "items.json"
    items_file.write_text(json.dumps([make_stub()]))
    preflight_file = tmp_path / "preflight.json"
    build_file = tmp_path / "build.json"

    assert cli.main(["preflight", "--config", str(config_file), "--items", str(items_file), "--out", str(preflight_file)]) == 0
    capsys.readouterr()
    assert json.loads(preflight_file.read_text())[0]["status"] == "ready"

    assert cli.main(["build", "--config", str(config_file), "--preflight", str(preflight_file), "--out", str(build_file)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["counts"] == {"done": 1}
    assert json.loads(build_file.read_text())[0]["outputs"]
