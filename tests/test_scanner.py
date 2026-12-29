import json

from recordweb.bundle.writer import BundleWriter
from recordweb.recorder.scanner import (
    ScanConfig,
    normalize_url,
    same_site,
    scan_site,
    slugify_url,
)

GRAPH = {
    "https://shop.test/": [
        "https://shop.test/a",
        "https://shop.test/b",
        "https://external.test/x",
        "https://shop.test/a#reviews",
        "https://shop.test/file.pdf",
        "https://shop.test/logout",
    ],
    "https://shop.test/a": ["https://shop.test/c", "https://shop.test/"],
    "https://shop.test/b": [],
    "https://shop.test/c": [],
}
TITLES = {
    "https://shop.test/": "Home",
    "https://shop.test/a": "Page A",
    "https://shop.test/b": "Page B",
    "https://shop.test/c": "Page C",
}


class FakePage:
    def __init__(self, url):
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, script, *args):
        if "querySelectorAll" in script:
            return list(GRAPH.get(self.url, []))
        return 0

    def title(self):
        return TITLES.get(self.url, "")


class FakeSession:
    def __init__(self, bundle, url, headed=False):
        self.bundle = bundle
        self.url = url
        self.page = None

    def start(self):
        self.page = FakePage(self.url)
        return self

    def stop(self):
        w = BundleWriter(self.bundle, meta={"start_url": self.url})
        w.append_entry({
            "id": "1", "seq": 1, "startedDateTime": "t",
            "request": {"method": "GET", "url": self.url, "headers": []},
            "response": {"status": 200,
                         "headers": [{"name": "Content-Type", "value": "text/html"}],
                         "content": {"mimeType": "text/html"}},
            "resourceType": "document"}, resp_body=b"<!DOCTYPE html><html></html>")
        w.finalize()


def _factory(bundle, url, headed=False):
    return FakeSession(bundle, url, headed)


def test_normalize_url_rules():
    assert normalize_url("https://shop.test/a#frag") == "https://shop.test/a"
    assert normalize_url("https://shop.test/a/") == "https://shop.test/a"
    assert normalize_url("https://SHOP.test:443/a") == "https://shop.test/a"
    assert normalize_url("https://shop.test/file.pdf") is None
    assert normalize_url("https://shop.test/logout") is None
    assert normalize_url("mailto:x@y.test") is None
    assert normalize_url("javascript:void(0)") is None


def test_same_site_and_slug():
    assert same_site("https://www.shop.test/a", "https://shop.test/")
    assert not same_site("https://external.test/a", "https://shop.test/")
    assert slugify_url("https://www.shop.test/menu/lunch?x=1") == "www-shop-test-menu-lunch"


def test_scan_splits_sub_sessions_and_caps_depth(tmp_path):
    cfg = ScanConfig(seed_url="https://shop.test/", out_dir=tmp_path / "scan",
                     max_pages=10, max_depth=1, scroll=False)
    logs = []
    manifest = scan_site(cfg, session_factory=_factory, log=logs.append)
    urls = [p["url"] for p in manifest["pages"]]
    # seed + depth-1 pages only; external/file/logout/fragment-dupes excluded
    assert urls == ["https://shop.test/", "https://shop.test/a", "https://shop.test/b"]
    assert manifest["scanned"] == 3 and manifest["total"] == 3
    for p in manifest["pages"]:
        assert p["status"] == "ok" and p["entries"] == 1 and p["title"]
        assert (tmp_path / "scan" / p["bundle"]).is_dir()
    saved = json.loads((tmp_path / "scan" / "scan.json").read_text())
    assert saved["seed_url"] == "https://shop.test/"
    assert len(saved["pages"]) == 3


def test_scan_prefix_and_custom_manifest_name(tmp_path):
    cfg = ScanConfig(seed_url="https://shop.test/", out_dir=tmp_path / "recs",
                     max_pages=2, max_depth=1, scroll=False,
                     name_prefix="scan-shop-", manifest_name="scan-shop-scan.json")
    manifest = scan_site(cfg, session_factory=_factory, log=lambda m: None)
    assert manifest["complete"] is True
    names = [p["bundle"] for p in manifest["pages"]]
    assert all(n.startswith("scan-shop-00") for n in names)
    assert (tmp_path / "recs" / "scan-shop-scan.json").exists()
    assert not (tmp_path / "recs" / "scan.json").exists()


def test_scan_respects_max_pages(tmp_path):
    cfg = ScanConfig(seed_url="https://shop.test/", out_dir=tmp_path / "scan",
                     max_pages=2, max_depth=2, scroll=False)
    manifest = scan_site(cfg, session_factory=_factory, log=lambda m: None)
    assert [p["url"] for p in manifest["pages"]] == ["https://shop.test/", "https://shop.test/a"]
