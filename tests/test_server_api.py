import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from recordweb.bundle.writer import BundleWriter
from recordweb.server import app as server_app
from recordweb.server.app import create_app


def _make_bundle(recordings: Path, name="sess1.record"):
    w = BundleWriter(recordings / name, meta={"start_url": "http://orig/"})
    w.append_entry({
        "id": "1", "seq": 1, "startedDateTime": "t",
        "request": {"method": "POST", "url": "http://orig/api/login",
                    "headers": [{"name": "Authorization", "value": "Bearer tok-secret-99"}],
                    "postData": {"mimeType": "application/json", "text": '{"token":"tok-secret-99"}'}},
        "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json"}},
        "resourceType": "fetch"}, resp_body=b'{"token":"tok-secret-99"}')
    w.finalize()
    return recordings / name


def test_index_and_empty_list(tmp_path):
    client = TestClient(create_app(tmp_path))
    assert "RecordWeb" in client.get("/").text
    assert client.get("/api/bundles").json() == []


def test_list_entries_catalog_redacted_by_default(tmp_path):
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    bundles = client.get("/api/bundles").json()
    assert len(bundles) == 1 and bundles[0]["id"] == "sess1.record"
    entries = client.get("/api/bundles/sess1.record/entries?kind=api").json()
    assert len(entries) == 1
    assert "tok-secret-99" not in json.dumps(entries)
    cat = client.get("/api/bundles/sess1.record/catalog").json()
    assert cat["endpoints"][0]["template"] == "/api/login"
    detail = client.get("/api/bundles/sess1.record/entries/1").json()
    assert detail["seq"] == 1
    assert "tok-secret-99" not in json.dumps(detail)


def test_export_formats_and_raw_opt_in(tmp_path):
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    curl = client.get("/api/bundles/sess1.record/export/curl?seq=1").text
    assert "curl -X POST" in curl and "tok-secret-99" not in curl
    raw = client.get("/api/bundles/sess1.record/export/curl?seq=1&redacted=false").text
    assert "tok-secret-99" in raw
    oa = client.get("/api/bundles/sess1.record/export/openapi").json()
    assert "/api/login" in oa["paths"]
    assert "tok-secret-99" not in json.dumps(oa)


def test_record_start_stop_with_spawn_seam(tmp_path, monkeypatch):
    calls = {}

    class FakeProc:
        pid = 4242
        def poll(self): return None
        def wait(self, timeout=None): return 0
        def terminate(self): calls["terminated"] = True
        def kill(self): calls["killed"] = True

    def fake_spawn(recordings_dir, bundle_id, url, cdp=False, click_mode=False):
        calls["spawn"] = (bundle_id, url)
        (recordings_dir / bundle_id).mkdir(parents=True, exist_ok=True)
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_recorder", fake_spawn)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/start", json={"url": "http://orig/"})
    assert r.status_code == 200
    bundle_id = r.json()["id"]
    assert calls["spawn"] == (bundle_id, "http://orig/")
    r = client.post("/api/record/stop")
    assert r.status_code == 200
    assert (tmp_path / bundle_id / "STOP").exists()


def test_record_start_mitm_mode_spawns_mitm_chrome(tmp_path, monkeypatch):
    seen = {}

    class FakeProc:
        pid = 777
        def poll(self): return None
        def wait(self, timeout=None): return 0

    def fake_spawn_mitm(recordings_dir, bundle_id, url, click_mode=False):
        seen["call"] = (bundle_id, url, click_mode)
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_mitm_chrome", fake_spawn_mitm)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/start",
                    json={"url": "https://example.com/", "mode": "mitm", "click_mode": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["mode"] == "mitm"
    assert seen["call"] == (data["id"], "https://example.com/", True)
    assert client.get("/api/record/status").json()["running"] is True


def test_record_start_unknown_mode_400(tmp_path):
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/start", json={"url": "https://example.com/", "mode": "bogus"})
    assert r.status_code == 400


def test_scan_start_status_stop_with_spawn_seam(tmp_path, monkeypatch):
    seen = {}

    class FakeProc:
        pid = 7777

        def poll(self): return None
        def terminate(self): seen["terminated"] = True
        def wait(self, timeout=None): return 0
        def kill(self): seen["killed"] = True

    def fake_spawn_scan(recordings_dir, prefix, url, max_pages, max_depth, headed):
        seen["call"] = (prefix, url, max_pages, max_depth, headed)
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_scan", fake_spawn_scan)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/scan",
                    json={"url": "https://shop.example/", "max_pages": 5, "max_depth": 1})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["prefix"].startswith("scan-shop.example-")
    assert seen["call"] == (data["prefix"], "https://shop.example/", 5, 1, False)
    st = client.get("/api/record/status").json()
    assert st["scan_running"] is True
    assert st["scan_url"] == "https://shop.example/"
    assert st["scan_pages"] == 0
    # recording start conflicts while a scan is running (shared profile)
    r2 = client.post("/api/record/start", json={"url": "http://orig/"})
    assert r2.status_code == 409
    r3 = client.post("/api/record/scan/stop")
    assert r3.status_code == 200 and r3.json()["stopped"] is True
    assert seen.get("terminated") is True
    st2 = client.get("/api/record/status").json()
    assert st2["scan_running"] is False


def test_scan_start_rejects_bad_url(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not spawn")

    monkeypatch.setattr(server_app, "_spawn_scan", boom)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/record/scan", json={"url": "ftp://x/"}).status_code == 400
    assert client.post("/api/record/scan", json={"url": ""}).status_code == 400


def test_import_zip_bundle(tmp_path):
    src = _make_bundle(tmp_path / "src")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for p in src.rglob("*"):
            if p.is_file():
                z.write(p, f"sess1.record/{p.relative_to(src)}")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/import", files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 200, r.text
    assert client.get("/api/bundles/sess1.record/entries").json()[0]["seq"] == 1


def test_resume_mitm_mode_spawns_and_clears_stale_stop(tmp_path, monkeypatch):
    _make_bundle(tmp_path)
    (tmp_path / "sess1.record" / "STOP").write_text("old", encoding="utf-8")
    seen = {}

    class FakeProc:
        pid = 555
        def poll(self): return None
        def wait(self, timeout=None): return 0
    def fake_spawn_mitm(recordings_dir, bundle_id, url, click_mode=False):
        seen["call"] = (bundle_id, url)
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_mitm_chrome", fake_spawn_mitm)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/resume", json={"id": "sess1.record", "mode": "mitm"})
    assert r.status_code == 200, r.text
    assert r.json()["resumed"] is True and r.json()["mode"] == "mitm"
    assert seen["call"][0] == "sess1.record"
    assert not (tmp_path / "sess1.record" / "STOP").exists()
    assert client.get("/api/record/status").json()["running"] is True


def test_resume_opens_at_last_page_url(tmp_path, monkeypatch):
    """Resume should reopen the browser at the last page the bundle
    recorded (จุดเดิมที่ค้างไว้), not the bundle's first URL."""
    w = BundleWriter(tmp_path / "sess2.record", meta={"start_url": "http://orig/first"})
    for seq, url in ((1, "http://orig/first"), (2, "http://orig/last")):
        w.append_entry({
            "id": str(seq), "seq": seq, "startedDateTime": "t",
            "request": {"method": "GET", "url": url, "headers": []},
            "response": {"status": 200, "headers": [], "content": {"mimeType": "text/html"}},
            "resourceType": "document"}, resp_body=b"<!DOCTYPE html><html></html>")
    # A tracker pixel recorded after the last real page must not be
    # mistaken for the page to reopen on.
    w.append_entry({
        "id": "3", "seq": 3, "startedDateTime": "t",
        "request": {"method": "GET",
                    "url": "https://www.google.com/measurement/1p-conversion/?random=1",
                    "headers": []},
        "response": {"status": 200, "headers": [], "content": {"mimeType": "text/html"}},
        "resourceType": "document"}, resp_body=b"<html>pixel</html>")
    w.finalize()
    seen = {}

    class FakeProc:
        pid = 556
        def poll(self): return None
        def wait(self, timeout=None): return 0

    def fake_spawn_mitm(recordings_dir, bundle_id, url, click_mode=False):
        seen["url"] = url
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_mitm_chrome", fake_spawn_mitm)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/resume", json={"id": "sess2.record", "mode": "mitm"})
    assert r.status_code == 200, r.text
    assert seen["url"] == "http://orig/last"


def test_resume_unknown_bundle_404_and_bad_mode_400(tmp_path):
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/record/resume", json={"id": "nope.record"}).status_code == 404
    assert client.post("/api/record/resume", json={"id": "sess1.record", "mode": "bogus"}).status_code == 400


def test_list_entries_excludes_bodies_by_default(tmp_path):
    """List endpoint must stay light (metadata only) on large bundles;
    full bodies are only in the single-entry detail view."""
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    listed = client.get("/api/bundles/sess1.record/entries").json()
    assert listed and "response_body" not in listed[0] and "request_body" not in listed[0]
    full = client.get("/api/bundles/sess1.record/entries?with_bodies=true").json()
    assert "response_body" in full[0]
    detail = client.get("/api/bundles/sess1.record/entries/1").json()
    assert "response_body" in detail


def test_replay_browser_start_stop_and_status(tmp_path, monkeypatch):
    _make_bundle(tmp_path)
    seen = {}

    class FakeProc:
        pid = 888
        def poll(self): return None
        def wait(self, timeout=None): return 0
    def fake_spawn(recordings_dir, bundle_id, url, play_clicks=False, speed=1.0, live_images=False, live_assets=False):
        seen["call"] = (bundle_id, url)
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_browser_replay", fake_spawn)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/sess1.record/replay-browser", json={})
    assert r.status_code == 200, r.text
    assert r.json()["pid"] == 888
    assert r.json()["url"].startswith("http://127.0.0.1:8766")
    st = client.get("/api/record/status").json()
    assert st["browser_replay_running"] is True
    assert st["browser_replay_bundle"] == "sess1.record"
    assert st["browser_replay_url"] == r.json()["url"]
    r2 = client.post("/api/bundles/sess1.record/replay-browser/stop")
    assert r2.json()["stopped"] is True
    assert (tmp_path / "sess1.record" / "REPLAY_STOP").exists()
    assert client.get("/api/record/status").json()["browser_replay_running"] is False


def test_list_bundles_derives_start_url_when_manifest_empty(tmp_path):
    """MITM-recorded bundles have an empty manifest start_url; the list
    and detail APIs must still surface the original page URL (derived
    from the first HTML document entry) for display in the sidebar."""
    w = BundleWriter(tmp_path / "mitm1.record", meta={})

    def _entry(seq, method, url, mime, rtype, body):
        return ({"id": str(seq), "seq": seq, "startedDateTime": "t",
                 "request": {"method": method, "url": url, "headers": []},
                 "response": {"status": 200, "headers": [], "content": {"mimeType": mime}},
                 "resourceType": rtype}, body)

    # Tracker pixels returning HTML-ish responses must not win over the
    # real site host (which has the most entries overall).
    for i in range(3):
        e, body = _entry(i + 1, "GET", f"https://www.google.com/measurement/1p-conversion/?r={i}",
                         "text/html", "document", b"<html>pixel</html>")
        w.append_entry(e, resp_body=body)
    e, body = _entry(4, "POST", "https://shop.example/api/track", "application/json", "fetch", b"{}")
    w.append_entry(e, resp_body=body)
    e, body = _entry(5, "GET", "https://shop.example/th", "text/html", "document",
                     b"<!DOCTYPE html><html></html>")
    w.append_entry(e, resp_body=body)
    for j, seq in enumerate((6, 7, 8, 9, 10)):
        # API traffic lives on a subdomain: the site's registrable domain,
        # not the document hostname alone, must win the host vote.
        e, body = _entry(seq, "POST", f"https://api.shop.example/api/x{j}", "application/json", "fetch", b"{}")
        w.append_entry(e, resp_body=body)
    w.finalize()
    client = TestClient(create_app(tmp_path))
    listed = client.get("/api/bundles").json()
    assert listed[0]["start_url"] == "https://shop.example/th"
    detail = client.get("/api/bundles/mitm1.record").json()
    assert detail["start_url"] == "https://shop.example/th"


def test_rename_bundle_renames_directory(tmp_path):
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/sess1.record/rename", json={"name": "my-trip"})
    assert r.status_code == 200, r.text
    assert r.json()["new_id"] == "my-trip.record"
    assert (tmp_path / "my-trip.record").is_dir()
    assert not (tmp_path / "sess1.record").exists()
    ids = [b["id"] for b in client.get("/api/bundles").json()]
    assert ids == ["my-trip.record"]


def test_rename_bundle_suffix_and_validation(tmp_path):
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    # ".record" suffix appended/stripped sensibly, whitespace trimmed
    r = client.post("/api/bundles/sess1.record/rename", json={"name": "  foo.record "})
    assert r.status_code == 200 and r.json()["new_id"] == "foo.record"
    # invalid names -> 400 (traversal, separators, empty, illegal chars)
    for bad in ("../evil", "a/b", "a\\b", "", "  ", "bad:name", "CON"):
        r = client.post("/api/bundles/foo.record/rename", json={"name": bad})
        assert r.status_code == 400, (bad, r.status_code, r.text)
    # renaming onto an existing bundle -> 409
    _make_bundle(tmp_path, "other.record")
    r = client.post("/api/bundles/foo.record/rename", json={"name": "other"})
    assert r.status_code == 409
    # missing bundle -> 404
    r = client.post("/api/bundles/nope.record/rename", json={"name": "x"})
    assert r.status_code == 404


def test_rename_bundle_blocked_while_recording(tmp_path, monkeypatch):
    _make_bundle(tmp_path)

    class FakeProc:
        pid = 999
        def poll(self): return None

    client = TestClient(create_app(tmp_path))
    # drive the recorder state through the start endpoint seam
    def fake_spawn(recordings_dir, bundle_id, url, cdp=False, click_mode=False):
        (recordings_dir / bundle_id).mkdir(parents=True, exist_ok=True)
        return FakeProc()
    monkeypatch.setattr(server_app, "_spawn_recorder", fake_spawn)
    r = client.post("/api/record/start", json={"url": "http://orig/"})
    assert r.status_code == 200, r.text
    running_id = r.json()["id"]
    r = client.post(f"/api/bundles/{running_id}/rename", json={"name": "later"})
    assert r.status_code == 409


def test_delete_bundle_removes_directory(tmp_path):
    _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    r = client.delete("/api/bundles/sess1.record")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert not (tmp_path / "sess1.record").exists()
    assert client.get("/api/bundles").json() == []


def test_delete_unknown_bundle_404(tmp_path):
    client = TestClient(create_app(tmp_path))
    assert client.delete("/api/bundles/nope.record").status_code == 404


def test_unknown_bundle_404(tmp_path):
    client = TestClient(create_app(tmp_path))
    assert client.get("/api/bundles/nope.record/entries").status_code == 404
    assert client.get("/api/bundles/../etc/passwd/entries").status_code in (404, 422)
