from recordweb.bundle.blobstore import BlobStore

PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"\x00\xffbinary\x80"


def test_put_get_binary_byte_identical(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    h = store.put(PNG)
    assert len(h) == 64
    assert store.get(h) == PNG
    assert store.path_for(h).exists()


def test_put_dedupes_same_bytes(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    h1 = store.put(b"same-body")
    h2 = store.put(b"same-body")
    assert h1 == h2
    files = [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]
    assert len(files) == 1
