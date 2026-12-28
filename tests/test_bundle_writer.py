from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter


def entry(seq, url):
    return {
        "seq": seq,
        "startedDateTime": "2026-12-28T10:00:00Z",
        "request": {"method": "GET", "url": url, "headers": [], "postData": None},
        "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json", "size": 2}},
    }


def test_entries_readable_without_finalize_crash_safe(tmp_path):
    root = tmp_path / "s1.record"
    w = BundleWriter(root, meta={"start_url": "http://x/"})
    w.append_entry(entry(1, "http://x/a"), resp_body=b"{}")
    w.append_entry(entry(2, "http://x/b"), resp_body=b"[]")
    # simulate crash: no finalize() call
    bundle = read_bundle(root)
    assert [e["seq"] for e in bundle.entries()] == [1, 2]
    assert bundle.blob_for(bundle.entries()[0], "response") == b"{}"


def test_finalize_writes_manifest_and_stats(tmp_path):
    root = tmp_path / "s2.record"
    w = BundleWriter(root, meta={"start_url": "http://x/"})
    w.append_entry(entry(1, "http://x/a"), resp_body=b"png-bytes")
    w.finalize()
    bundle = read_bundle(root)
    assert bundle.manifest["schema_version"] == 1
    assert bundle.manifest["stats"]["entries"] == 1
    assert (root / "index.sqlite").exists()
