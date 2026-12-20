from stacpipe import metrics


def row(status, **overrides):
    base = dict(
        run_id="r1", ts_utc="2026-01-01T00:00:00Z", mode="cli", source_item_id="ITEM",
        status=status, lineage="hash", output_item_id="OUT", reason=None, valid_fraction=0.9,
        scl_bytes=0, spectral_bytes=0, scene_bytes=None, full_download_bytes=None, latency_s=0.5, notes=[],
    )
    base.update(overrides)
    return metrics.make_row(**base)


def test_append_writes_header_once_and_round_trips(storage):
    metrics.append_rows(storage, [row("done", spectral_bytes=100, scene_bytes=10000, full_download_bytes=5000)])
    metrics.append_rows(storage, [row("skipped_cloud", run_id="r2", scl_bytes=10, scene_bytes=10000)])
    text = storage.get(metrics.RUNS_KEY).decode()
    assert text.splitlines()[0].split(",") == metrics.COLUMNS
    assert text.count("run_id") == 1
    rows = metrics.read_rows(storage)
    assert len(rows) == 2
    assert rows[0]["status"] == "done"


def test_saved_ratio_uses_matched_uncompressed_units():
    done = row("done", spectral_bytes=100, scl_bytes=10, mask_bytes=5, scene_bytes=10000)
    assert done["saved_ratio"] == round(1 - 115 / 10000, 6)
    cached = row("skipped_cached", scene_bytes=10000)
    assert cached["saved_ratio"] == ""
    unknown = row("rejected_contract:missing_asset", scene_bytes=None)
    assert unknown["saved_ratio"] == ""


def test_summary_excludes_cached_rows_from_bytes_and_latency():
    rows = [
        row("done", run_id="r1", spectral_bytes=100, scl_bytes=10, mask_bytes=5, scene_bytes=10000, full_download_bytes=5000, latency_s=2.0),
        row("skipped_cloud", run_id="r1", scl_bytes=20, scene_bytes=10000, full_download_bytes=5000, latency_s=4.0),
        row("skipped_cached", run_id="r2", scene_bytes=10000, full_download_bytes=5000, latency_s=0.0001),
    ]
    summary = metrics.summarize_rows(rows)
    assert summary["rows"] == 3 and summary["runs"] == 2
    assert summary["counts"] == {"done": 1, "skipped_cached": 1, "skipped_cloud": 1}
    assert summary["bytes"]["mask_est"] == 5
    assert summary["bytes"]["total_est"] == 135
    assert summary["bytes"]["scene_uncompressed_bytes"] == 20000
    assert summary["bytes"]["full_download_bytes"] == 10000
    assert summary["bytes"]["saved_ratio"] == round(1 - 135 / 20000, 6)
    assert summary["median_latency_s"] == 3.0
    assert summary["skip_percent"] == round(100 * 2 / 3, 3)


def test_empty_summary_is_safe():
    summary = metrics.summarize_rows([])
    assert summary["rows"] == 0
    assert summary["bytes"]["saved_ratio"] is None
    assert summary["median_latency_s"] is None
    assert summary["skip_percent"] == 0.0
