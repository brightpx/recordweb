import json

from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter
from recordweb.exporter.curl import to_curl
from recordweb.exporter.js_code import to_js
from recordweb.exporter.openapi import to_openapi
from recordweb.exporter.postman import to_postman
from recordweb.exporter.python_code import to_python
from recordweb.exporter.wiremock import to_wiremock

WEIRD = "o'clock \"quoted\" \\ ภาษาไทย\nline"


def _bundle(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    w.append_entry({
        "id": "1", "seq": 1, "startedDateTime": "t",
        "request": {"method": "POST", "url": "http://127.0.0.1:9/api/orders/918273?ref='x'",
                    "headers": [{"name": "Authorization", "value": "Bearer tok-secret-99"},
                                {"name": "Content-Type", "value": "application/json"},
                                {"name": "Host", "value": "127.0.0.1:9"}],
                    "queryString": [{"name": "ref", "value": "'x'"}],
                    "postData": {"mimeType": "application/json"}},
        "response": {"status": 201, "headers": [{"name": "Content-Type", "value": "application/json"}],
                     "content": {"mimeType": "application/json"}},
        "resourceType": "fetch",
    }, req_body=json.dumps({"seat": WEIRD, "token": "tok-secret-99"}).encode(),
        resp_body=b'{"orderId":"ORD-918273"}')
    w.finalize()
    return read_bundle(tmp_path / "b.record")


def test_curl_python_js_escape_and_compile(tmp_path):
    b = _bundle(tmp_path); e = b.entries()[0]
    curl = to_curl(e, blob_resolver=b.blobs.get)
    assert "curl -X POST" in curl
    assert "tok-secret-99" in curl
    assert "Host:" not in curl
    py = to_python(e, blob_resolver=b.blobs.get)
    compile(py, "<gen>", "exec")  # must be valid python
    js = to_js(e, blob_resolver=b.blobs.get)
    assert "fetch(" in js and "POST" in js


def test_redacted_exports_hide_token(tmp_path):
    b = _bundle(tmp_path); e = b.entries()[0]
    for out in (to_curl(e, redacted=True, blob_resolver=b.blobs.get),
                to_python(e, redacted=True, blob_resolver=b.blobs.get),
                to_js(e, redacted=True, blob_resolver=b.blobs.get)):
        assert "tok-secret-99" not in out, out


def test_collections_from_bundle(tmp_path):
    b = _bundle(tmp_path)
    pm = to_postman(b, redacted=True)
    assert pm["info"]["schema"].endswith("collection.json")
    assert "tok-secret-99" not in json.dumps(pm)
    oa = to_openapi(b, redacted=True)
    assert oa["openapi"].startswith("3.")
    assert "/api/orders/{id}" in oa["paths"]
    op = oa["paths"]["/api/orders/{id}"]["post"]
    assert "201" in op["responses"]
    wm = to_wiremock(b)
    assert wm[0]["request"]["method"] == "POST"
    assert "urlPattern" in wm[0]["request"]
    assert wm[0]["response"]["status"] == 201
    assert json.loads(wm[0]["response"]["body"]) == {"orderId": "ORD-918273"}
