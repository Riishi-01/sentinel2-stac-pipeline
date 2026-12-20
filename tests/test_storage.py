import pytest

from stacpipe.storage import LocalBackend, make_storage


def test_put_get_exists_list_delete(tmp_path):
    storage = LocalBackend(tmp_path)
    storage.put("a/b.txt", b"hello")
    storage.put("a/c.txt", b"world")
    storage.put("other/d.txt", b"x")
    assert storage.exists("a/b.txt")
    assert storage.get("a/b.txt") == b"hello"
    assert storage.list("a/") == ["a/b.txt", "a/c.txt"]
    storage.delete("a/b.txt")
    assert not storage.exists("a/b.txt")
    storage.delete("a/b.txt")  # deleting a missing key is a no-op


def test_put_overwrites_atomically(tmp_path):
    storage = LocalBackend(tmp_path)
    storage.put("x.bin", b"one")
    storage.put("x.bin", b"two")
    assert storage.get("x.bin") == b"two"
    assert [key for key in storage.list() if key.startswith(".tmp-")] == []


def test_missing_key_raises_file_not_found(tmp_path):
    storage = LocalBackend(tmp_path)
    with pytest.raises(FileNotFoundError):
        storage.get("missing.txt")


@pytest.mark.parametrize("key", ["../escape.txt", "/abs.txt", "", "a/../../b.txt"])
def test_invalid_keys_rejected(tmp_path, key):
    storage = LocalBackend(tmp_path)
    with pytest.raises(ValueError):
        storage.put(key, b"x")


def test_make_storage_accepts_local_paths_only(tmp_path):
    assert isinstance(make_storage(str(tmp_path)), LocalBackend)
    for prefix in ("s3://bucket/prefix", "https://example.com/out"):
        with pytest.raises(ValueError, match="local directory"):
            make_storage(prefix)
