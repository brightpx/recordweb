from recordweb.analyzer.catalog import build_catalog, normalize_path
from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter


def test_normalize_path():
    assert normalize_path("http://x/api/orders/918273") == "/api/orders/{id}"
    assert normalize_path("http://x/api/seats?zone=A") == "/api/seats"
    assert normalize_path("http://x/u/550e8400-e29b-41d4-a716-446655440000") == "/u/{id}"
    assert normalize_path("http://x/api/concerts/taylor-swift") == "/api/concerts/taylor-swift"


def _bundle(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={"start_url": "http://x/"})
    def e(seq, method, url, rt, mime="application/json"):
        return {"id": str(seq), "seq": seq, "startedDateTime": "t",
                "request": {"method": method, "url": url, "headers": []},
                "response": {"status": 200, "headers": [], "content": {"mimeType": mime}},
                "resourceType": rt}
    w.append_entry(e(1, "GET", "http://x/img/logo.png", "image", "image/png"), resp_body=b"png")
    w.append_entry(e(2, "POST", "http://x/api/orders", "fetch"), resp_body=b'{"orderId":"ORD-1"}')
    w.append_entry(e(3, "POST", "http://x/api/orders", "fetch"), resp_body=b'{"orderId":"ORD-2"}')
    w.append_entry(e(4, "GET", "http://x/api/orders/918273", "fetch"), resp_body=b'{"orderId":"ORD-1"}')
    w.finalize()
    return read_bundle(tmp_path / "b.record")


def test_build_catalog_groups_and_classifies(tmp_path):
    cat = build_catalog(_bundle(tmp_path))
    groups = {(g["method"], g["template"]): g for g in cat["endpoints"]}
    assert groups[("POST", "/api/orders")]["count"] == 2
    assert groups[("POST", "/api/orders")]["kind"] == "api"
    assert groups[("GET", "/api/orders/{id}")]["count"] == 1
    kinds = {g["template"]: g["kind"] for g in cat["endpoints"]}
    assert kinds["/img/logo.png"] == "asset"
