import base64

from recordweb.bundle.har_import import har_to_entries, import_har
from recordweb.bundle.reader import read_bundle


def hv(*pairs):
    return [{"name": k, "value": v} for k, v in pairs]


HAR = {
    "log": {"entries": [
        {
            "startedDateTime": "2026-12-28T10:00:00Z", "time": 12,
            "request": {"method": "POST", "url": "http://x/api/login?next=/home", "httpVersion": "HTTP/2",
                        "headers": hv(("Content-Type", "application/json"), ("X-Dup", "1"), ("X-Dup", "2")),
                        "queryString": [{"name": "next", "value": "/home"}],
                        "postData": {"mimeType": "application/json", "text": '{"user":"fan"}'}},
            "response": {"status": 200, "statusText": "OK", "httpVersion": "HTTP/2",
                         "headers": hv(("Content-Type", "application/json"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")),
                         "cookies": [], "redirectURL": "",
                         "content": {"mimeType": "application/json", "size": -1, "text": '{"token":"t1"}'}},
            "_resourceType": "fetch",
        },
        {
            "startedDateTime": "2026-12-28T10:00:01Z", "time": 3,
            "request": {"method": "GET", "url": "http://x/img.png", "headers": [], "queryString": []},
            "response": {"status": 200, "headers": hv(("Content-Type", "image/png")), "cookies": [],
                         "content": {"mimeType": "image/png", "size": -1, "encoding": "base64",
                                     "text": base64.b64encode(b"\x89PNGdata").decode()}},
            "_resourceType": "image",
        },
        {
            "startedDateTime": "2026-12-28T10:00:02Z", "time": 1,
            "request": {"method": "GET", "url": "http://x/stream", "headers": [], "queryString": []},
            "response": {"status": 200, "headers": [], "cookies": [],
                         "content": {"mimeType": "text/event-stream", "size": -1}},
        },
    ]}
}


def test_har_to_entries_preserves_dup_headers_and_decodes_bodies():
    entries, bodies = har_to_entries(HAR)
    assert len(entries) == 3
    assert [h["value"] for h in entries[0]["request"]["headers"] if h["name"] == "X-Dup"] == ["1", "2"]
    assert [h["value"] for h in entries[0]["response"]["headers"] if h["name"] == "Set-Cookie"] == ["a=1", "b=2"]
    assert bodies[0]["response"] == b'{"token":"t1"}'
    assert bodies[1]["response"] == b"\x89PNGdata"
    assert entries[2]["truncated"] is True
    assert bodies[2]["response"] is None


def test_import_har_roundtrip(tmp_path):
    import json as _json
    p = tmp_path / "in.har"; p.write_text(_json.dumps(HAR), encoding="utf-8")
    bundle = import_har(p, tmp_path / "out.record")
    assert bundle.manifest["stats"]["entries"] == 3
    e0 = bundle.entries()[0]
    assert bundle.blob_for(e0, "request") == b'{"user":"fan"}'
    assert bundle.blob_for(e0, "response") == b'{"token":"t1"}'
    assert read_bundle(tmp_path / "out.record").entries()[1]["resourceType"] == "image"
