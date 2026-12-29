import json
import zipfile
from io import BytesIO
from pathlib import Path

from recordweb.bundle.writer import BundleWriter
from recordweb.recorder.cookies import (
    harvest_from_entries,
    merge_cookies,
    parse_set_cookie,
)


def _entry(seq, url, req_headers=None, resp_headers=None, method="GET"):
    return {"id": str(seq), "seq": seq, "startedDateTime": "t",
            "request": {"method": method, "url": url, "headers": req_headers or []},
            "response": {"status": 200, "headers": resp_headers or [],
                         "content": {"mimeType": "text/html"}},
            "resourceType": "document"}


def test_parse_set_cookie_attrs():
    c = parse_set_cookie(
        "better-auth.session_token=abc123; Domain=.popmart.com; Path=/; "
        "Expires=Wed, 21 Oct 2026 07:28:00 GMT; HttpOnly; Secure; SameSite=Lax",
        "www.popmart.com")
    assert c["name"] == "better-auth.session_token"
    assert c["value"] == "abc123"
    assert c["domain"] == ".popmart.com"
    assert c["path"] == "/"
    assert c["httpOnly"] is True and c["secure"] is True
    assert c["sameSite"] == "Lax"


def test_parse_set_cookie_defaults_to_request_host():
    c = parse_set_cookie("sid=xyz; HttpOnly", "shop.example")
    assert c["domain"] == "shop.example" and c["path"] == "/"


def test_harvest_merges_request_and_set_cookie_latest_wins():
    entries = [
        _entry(1, "https://shop.example/login", method="POST",
               resp_headers=[{"name": "Set-Cookie",
                              "value": "session_token=old; Domain=.shop.example; Path=/; HttpOnly"}]),
        _entry(2, "https://www.shop.example/home",
               req_headers=[{"name": "Cookie", "value": "session_token=old; theme=dark"}]),
        _entry(3, "https://www.shop.example/home",
               resp_headers=[{"name": "Set-Cookie",
                              "value": "session_token=new; Domain=.shop.example; Path=/; HttpOnly"}]),
    ]
    jar = {c["name"]: c for c in harvest_from_entries(entries)}
    assert jar["session_token"]["value"] == "new"  # latest Set-Cookie wins
    assert jar["session_token"]["httpOnly"] is True
    assert jar["theme"]["value"] == "dark"
    assert jar["theme"]["domain"] == "www.shop.example"


def test_merge_cookies_primary_wins():
    primary = [{"name": "a", "value": "1", "domain": "x.example", "path": "/"}]
    secondary = [{"name": "a", "value": "2", "domain": "x.example", "path": "/"},
                 {"name": "b", "value": "3", "domain": "x.example", "path": "/"}]
    merged = {c["name"]: c["value"] for c in merge_cookies(primary, secondary)}
    assert merged == {"a": "1", "b": "3"}


def _make_bundle(tmp_path):
    w = BundleWriter(tmp_path / "c.record", meta={})
    w.append_entry(_entry(1, "https://shop.example/"), resp_body=b"<html></html>")
    w.finalize()
    return tmp_path / "c.record"


def test_reader_cookies_from_cookies_json(tmp_path):
    root = _make_bundle(tmp_path)
    (root / "cookies.json").write_text(json.dumps(
        [{"name": "session_token", "value": "tok", "domain": ".shop.example",
          "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}]))
    from recordweb.bundle.reader import read_bundle
    cookies = read_bundle(root).cookies()
    assert cookies[0]["name"] == "session_token" and cookies[0]["value"] == "tok"


def test_reader_cookies_fallback_storage_state(tmp_path):
    root = _make_bundle(tmp_path)
    (root / "storage-state.json").write_text(json.dumps(
        {"cookies": [{"name": "sid", "value": "v1", "domain": "shop.example",
                      "path": "/", "expires": -1, "httpOnly": False,
                      "secure": True, "sameSite": "Strict"}], "origins": []}))
    from recordweb.bundle.reader import read_bundle
    assert read_bundle(root).cookies()[0]["value"] == "v1"


def test_mitm_addon_harvests_cookies_json(tmp_path):
    from recordweb.recorder.mitm_addon import BundleAddon
    addon = BundleAddon(tmp_path / "mitm.record")
    entry = _entry(1, "https://shop.example/login", method="POST",
                   resp_headers=[{"name": "Set-Cookie",
                                  "value": "session_token=tok42; Domain=.shop.example; Path=/; HttpOnly"}])
    addon._harvest_entry(entry)
    data = json.loads((tmp_path / "mitm.record" / "cookies.json").read_text())
    assert data[0]["name"] == "session_token" and data[0]["value"] == "tok42"


def test_recorder_capture_cookies_from_storage_state(tmp_path):
    from recordweb.recorder.playwright_recorder import RecorderSession
    root = tmp_path / "pw.record"
    rec = RecorderSession(root, "https://shop.example/", headed=False)
    (root / "storage-state.json").write_text(json.dumps(
        {"cookies": [{"name": "session_token", "value": "tok99",
                      "domain": ".shop.example", "path": "/", "expires": -1,
                      "httpOnly": True, "secure": True, "sameSite": "Lax"}],
         "origins": []}))
    rec._capture_cookies()
    data = json.loads((root / "cookies.json").read_text())
    assert data[0]["value"] == "tok99"


def test_redacted_zip_excludes_cookies_json(tmp_path):
    from recordweb.exporter.render import render_export
    from recordweb.bundle.reader import read_bundle
    root = _make_bundle(tmp_path)
    (root / "cookies.json").write_text(json.dumps(
        [{"name": "session_token", "value": "secret", "domain": ".shop.example", "path": "/"}]))
    bundle = read_bundle(root)
    data, _, _ = render_export(bundle, "zip", redacted=True)
    names = zipfile.ZipFile(BytesIO(data)).namelist()
    assert not any(n.endswith("cookies.json") for n in names)
    data2, _, _ = render_export(bundle, "zip", redacted=False)
    names2 = zipfile.ZipFile(BytesIO(data2)).namelist()
    assert any(n.endswith("cookies.json") for n in names2)
