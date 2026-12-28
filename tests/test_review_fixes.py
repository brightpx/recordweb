import io, json, zipfile

import pytest
from fastapi.testclient import TestClient

from recordweb.analyzer.redact import redact_entry
from recordweb.bundle.har_import import har_to_entries
from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter
from recordweb.exporter.render import render_export
from recordweb.replay.mock_server import ReplayConfig, create_app as mock_app
from recordweb.server.app import create_app as server_app


def _entry(seq=1, url="http://x/api/login", qs=None, headers=None, pd_text=None, pd_mime="application/json"):
    return {"id": str(seq), "seq": seq, "startedDateTime": "t",
            "request": {"method": "POST", "url": url, "headers": headers or [],
                        "queryString": qs or [],
                        "postData": {"mimeType": pd_mime, "text": pd_text} if pd_text else None},
            "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json", "text": '{"ok":true}'}}, "resourceType": "fetch"}


# ---------- C3: torn line + manifest stats ----------
def test_reader_tolerates_torn_last_line(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    w.append_entry(_entry(), resp_body=b'{"ok":true}')
    with open(tmp_path / "b.record" / "entries.jsonl", "a", encoding="utf-8") as f:
        f.write('{"seq": 2, "requ')  # torn write from a kill
    bundle = read_bundle(tmp_path / "b.record")
    assert [e["seq"] for e in bundle.entries()] == [1]


def test_manifest_stats_updated_before_finalize(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    w.append_entry(_entry(), resp_body=b"{}")
    assert read_bundle(tmp_path / "b.record").manifest["stats"]["entries"] == 1


# ---------- C5: redaction coverage ----------
def test_redact_querystring_form_xml_and_weird_headers():
    entry = _entry(url="http://x/api?token=qs-secret&ok=1",
                   qs=[{"name": "token", "value": "qs-secret"}, {"name": "ok", "value": "1"}],
                   headers=[{"name": "X-Auth", "value": "Bearer hdr-secret"},
                            {"name": "X-Custom-Sig", "value": "sig-secret"}])
    entry["request"]["postData"] = {"mimeType": "application/x-www-form-urlencoded",
                                    "text": "password=form-secret&user=fan"}
    out = json.dumps(redact_entry(entry))
    for s in ("qs-secret", "hdr-secret", "sig-secret", "form-secret"):
        assert s not in out, s
    assert "user=fan" in out and "ok=1" in out or "fan" in out

    xml = _entry(); xml["request"]["postData"] = {"mimeType": "application/xml", "text": "<login><password>xml-secret</password><user>fan</user></login>"}
    assert "xml-secret" not in json.dumps(redact_entry(xml))

    nested = _entry(); nested["response"]["content"] = {"mimeType": "application/json", "text": '{"redirect":"http://x/cb?token=nested-secret"}'}
    assert "nested-secret" not in json.dumps(redact_entry(nested))


def test_redacted_har_hides_binary_and_query(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    e = _entry(url="http://x/img.png?token=bin-secret", qs=[{"name": "token", "value": "bin-secret"}])
    e["request"]["method"] = "GET"; e["request"]["postData"] = None
    e["response"]["content"] = {"mimeType": "image/png"}
    w.append_entry(e, resp_body=b"\x89PNGtoken=bin-secret-bytes")
    w.finalize()
    bundle = read_bundle(tmp_path / "b.record")
    data, _, _ = render_export(bundle, "har", redacted=True)
    text = data.decode()
    assert "bin-secret" not in text


# ---------- C4: redacted zip ----------
def test_redacted_zip_has_no_secrets_raw_zip_does(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    e = _entry(headers=[{"name": "Authorization", "value": "Bearer zip-secret"}],
               pd_text='{"password":"zip-secret"}')
    w.append_entry(e, resp_body=b'{"token":"zip-secret"}')
    w.finalize()
    (tmp_path / "b.record" / "storage-state.json").write_text('{"cookies":[{"value":"zip-secret"}]}')
    bundle = read_bundle(tmp_path / "b.record")
    for redacted, expect in ((True, False), (False, True)):
        data, _, _ = render_export(bundle, "zip", redacted=redacted)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            blob = b"".join(z.read(n) for n in z.namelist())
        assert (b"zip-secret" in blob) is expect, redacted


# ---------- C6: traversal ----------
def test_blob_hash_traversal_blocked(tmp_path):
    from recordweb.bundle.blobstore import BlobStore
    store = BlobStore(tmp_path / "blobs")
    with pytest.raises(ValueError):
        store.path_for("../outside_secret.txt")
    assert store.exists("../outside_secret.txt") is False


def test_server_rejects_non_record_bundle_and_zip_traversal(tmp_path):
    recordings = tmp_path / "recs"; recordings.mkdir()
    (recordings / "profile").mkdir()
    (recordings / "profile" / "cookies.txt").write_text("secret")
    (recordings / "victim.record").mkdir()
    (recordings / "victim.record" / "keep.txt").write_text("keep")
    client = TestClient(server_app(recordings))
    assert client.get("/api/bundles/profile/export/zip").status_code == 404

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("evil.record/entries.jsonl", "{}")
        z.writestr("evil.record/../victim.record/entries.jsonl", "pwned")
    r = client.post("/api/bundles/import", files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 400
    assert (recordings / "victim.record" / "keep.txt").read_text() == "keep"
    assert not (recordings / "victim.record" / "entries.jsonl").exists()
    assert not (recordings / "evil.record").exists()


# ---------- replay volatile handling ----------
def _replay_bundle(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    rows = [
        ({"id": "1", "seq": 1, "startedDateTime": "t",
          "request": {"method": "GET", "url": "http://o/api/seats?zone=A&ts=111&sig=abc",
                      "headers": [], "queryString": [{"name": "zone", "value": "A"}, {"name": "ts", "value": "111"}, {"name": "sig", "value": "abc"}]},
          "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json"}}, "resourceType": "fetch"}, b'{"seats":["A1"]}'),
        ({"id": "2", "seq": 2, "startedDateTime": "t",
          "request": {"method": "GET", "url": "http://o/api/orders/ORD-111", "headers": []},
          "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json"}}, "resourceType": "fetch"}, b'{"orderId":"ORD-111"}'),
    ]
    for ent, body in rows:
        w.append_entry(ent, resp_body=body)
    w.finalize()
    return tmp_path / "b.record"


def test_replay_ignores_volatile_query_params(tmp_path):
    client = TestClient(mock_app(_replay_bundle(tmp_path)))
    r = client.get("/api/seats?zone=A&ts=999&sig=zzz")
    assert r.status_code == 200, r.text


def test_replay_templates_dash_number_ids(tmp_path):
    client = TestClient(mock_app(_replay_bundle(tmp_path)))
    assert client.get("/api/orders/ORD-999").status_code == 200


def test_replay_normalize_false_still_matches_path(tmp_path):
    client = TestClient(mock_app(_replay_bundle(tmp_path), ReplayConfig(normalize=False)))
    assert client.get("/api/seats?zone=A&ts=1").status_code in (200, 404)  # must not be origin-mismatch 404 for all
    r = client.get("/api/orders/ORD-111")
    assert r.status_code == 200, r.text


def test_replay_truncated_response_is_not_200_empty(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    e = _entry(url="http://o/api/stream"); e["response"] = None; e["truncated"] = True
    w.append_entry(e)
    w.finalize()
    client = TestClient(mock_app(tmp_path / "b.record"))
    assert client.post("/api/stream").status_code >= 500


# ---------- har import truncated flags ----------
def test_har_import_flags_missing_postdata_text():
    har = {"log": {"entries": [{
        "startedDateTime": "t",
        "request": {"method": "POST", "url": "http://x/up", "headers": [],
                    "postData": {"mimeType": "multipart/form-data", "params": [{"name": "f", "value": "v"}]}},
        "response": {"status": 204, "headers": [], "content": {"mimeType": "", "size": 0}},
    }]}}
    entries, _ = har_to_entries(har)
    assert entries[0]["truncated"] is True


# ---------- exporters ----------
def test_curl_without_seq_exports_all_and_binary_python_roundtrip(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    e = _entry(); e["request"]["postData"] = {"mimeType": "application/octet-stream"}
    w.append_entry(e, req_body=b"\x00\xffbinary", resp_body=b"{}")
    w.finalize()
    bundle = read_bundle(tmp_path / "b.record")
    from recordweb.exporter.curl import to_curl
    from recordweb.exporter.python_code import to_python
    assert "curl" in to_curl(bundle.entries()[0], bundle=bundle)
    data, _, _ = render_export(bundle, "curl", redacted=True)
    assert b"curl" in data
    code = to_python(bundle.entries()[0], bundle=bundle)
    ns = {}
    import httpx
    orig = httpx.request
    captured = {}
    def fake(method, url, headers=None, content=None, json=None):
        captured["content"] = content
        class R: status_code = 200; text = "{}"
        return R()
    httpx.request = fake
    try:
        compile(code, "<g>", "exec"); exec(compile(code, "<g>", "exec"), ns)
    finally:
        httpx.request = orig
    assert captured["content"] == b"\x00\xffbinary"


def test_openapi_no_nullable_and_unique_params(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    e = _entry(url="http://o/api/orders/111/items/222")
    w.append_entry(e, resp_body=b'{"note": null, "token": "oa-secret"}')
    w.finalize()
    bundle = read_bundle(tmp_path / "b.record")
    from recordweb.exporter.openapi import to_openapi
    oa = to_openapi(bundle, redacted=True)
    blob = json.dumps(oa)
    assert "nullable" not in blob
    assert "oa-secret" not in blob
    for methods in oa["paths"].values():
        for op in methods.values():
            names = [(p["name"], p["in"]) for p in op.get("parameters", [])]
            assert len(names) == len(set(names)), names
