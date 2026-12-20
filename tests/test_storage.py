import io

import pytest

from stacpipe.storage import LocalBackend, S3Backend, make_storage


class FakeS3Error(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakePaginator:
    def __init__(self, objects, page_size=2):
        self.objects = objects
        self.page_size = page_size

    def paginate(self, Bucket, Prefix):
        matching = sorted(key for key in self.objects if key.startswith(Prefix))
        pages = [matching[i : i + self.page_size] for i in range(0, len(matching), self.page_size)] or [[]]
        for page in pages:
            yield {"Contents": [{"Key": key} for key in page]}


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.deleted = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise FakeS3Error("404")
        return {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise FakeS3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body):
        self.objects[Key] = Body

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return FakePaginator(self.objects)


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


def test_make_storage_accepts_local_paths_and_s3_prefixes(tmp_path):
    assert isinstance(make_storage(str(tmp_path)), LocalBackend)
    s3 = make_storage("s3://my-bucket/ard/prefix", client=FakeS3())
    assert isinstance(s3, S3Backend)
    assert (s3.bucket, s3.prefix) == ("my-bucket", "ard/prefix")
    with pytest.raises(ValueError):
        make_storage("s3://")


def test_s3_backend_round_trip_with_prefix_and_pagination():
    client = FakeS3()
    storage = S3Backend("my-bucket", "root", client=client)
    storage.put("ard/a.tif", b"a")
    storage.put("ard/b.tif", b"b")
    storage.put("ard/c.tif", b"c")
    storage.put("stac/a.json", b"{}")
    assert set(client.objects) == {"root/ard/a.tif", "root/ard/b.tif", "root/ard/c.tif", "root/stac/a.json"}
    assert storage.exists("ard/a.tif")
    assert not storage.exists("ard/missing.tif")
    assert storage.get("ard/a.tif") == b"a"
    with pytest.raises(FileNotFoundError):
        storage.get("ard/missing.tif")
    # FakePaginator returns two objects per page; list must follow every page and strip the root prefix
    assert storage.list("ard/") == ["ard/a.tif", "ard/b.tif", "ard/c.tif"]
    assert storage.list("") == ["ard/a.tif", "ard/b.tif", "ard/c.tif", "stac/a.json"]
    storage.delete("ard/b.tif")
    assert client.deleted == ["root/ard/b.tif"]
    assert not storage.exists("ard/b.tif")


def test_s3_backend_without_prefix_uses_bucket_root():
    client = FakeS3()
    storage = S3Backend("my-bucket", "", client=client)
    storage.put("catalog.json", b"{}")
    assert list(client.objects) == ["catalog.json"]
    assert storage.list() == ["catalog.json"]
    with pytest.raises(ValueError):
        storage.list("../other")
