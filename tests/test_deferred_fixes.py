import json

import httpx
from fastapi.testclient import TestClient

from recordweb.analyzer.variables import find_variables
from recordweb.bundle.writer import BundleWriter
from recordweb.server import app as server_app
from recordweb.recorder.playwright_recorder import RecorderSession
from recordweb.server.app import create_app
from test_recorder import base_url  # noqa: F401,E402  (shared fixture)


def _bundle(recordings, name="b.record"):
    w = BundleWriter(recordings / name, meta={"start_url": "http://o/"})
    w.append_entry({
        "id": "1", "seq": 1, "startedDateTime": "t",
        "request": {"method": "GET", "url": "http://o/api/seats", "headers": []},
        "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json"}},
        "resourceType": "fetch"}, resp_body=b'{"token":"supersecretvalue"}')
    w.append_entry({
        "id": "2", "seq": 2, "startedDateTime": "t",
        "request": {"method": "GET", "url": "http://o/api/x",
                    "headers": [{"name": "Authorization", "value": "Bearer supersecretvalue"}]},
        "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json"}},
        "resourceType": "fetch"}, resp_body=b"{}")
    w.finalize()


def test_value_hint_does_not_leak_secret_prefix(tmp_path):
    _bundle(tmp_path)
    from recordweb.bundle.reader import read_bundle
    variables = find_variables(read_bundle(tmp_path / "b.record"))
    tok = [v for v in variables if v["name"] == "token"][0]
    assert "supe" not in tok["value_hint"]
    assert "supersecretvalue" not in json.dumps({k: v for k, v in tok.items() if k != "value"})


def test_record_status_endpoint_reports_dead_process(tmp_path, monkeypatch):
    class DeadProc:
        pid = 999
        def poll(self): return 1
        def wait(self, timeout=None): return 1
    monkeypatch.setattr(server_app, "_spawn_recorder", lambda rec, bid, url, cdp=False, click_mode=False: DeadProc())
    client = TestClient(create_app(tmp_path))
    assert client.get("/api/record/status").json()["running"] is False
    r = client.post("/api/record/start", json={"url": "http://o/"})
    assert r.status_code == 200
    status = client.get("/api/record/status").json()
    assert status["running"] is False  # dead proc must not be reported running


def test_replay_bind_ephemeral_port_and_stop(tmp_path):
    _bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/b.record/replay", json={})
    assert r.status_code == 200, r.text
    port = r.json()["port"]
    assert port > 0
    resp = httpx.get(f"http://127.0.0.1:{port}/api/seats", timeout=5)
    assert resp.status_code == 200 and resp.json()["token"] == "supersecretvalue"
    # status endpoint must tell the UI the live replay port/bundle so the
    # mock button can render the correct state (not a stale one)
    st = client.get("/api/record/status").json()
    assert st["replay_running"] is True
    assert st["replay_port"] == port
    assert st["replay_bundle"] == "b.record"
    r2 = client.post("/api/bundles/b.record/replay/stop")
    assert r2.status_code == 200


def test_bundle_encryption_roundtrip_and_wrong_passphrase(tmp_path):
    pytest = __import__("pytest")
    pytest.importorskip("cryptography")
    from recordweb.bundle.crypto import decrypt_bundle, encrypt_bundle
    _bundle(tmp_path)
    enc = tmp_path / "b.zip.enc"
    encrypt_bundle(tmp_path / "b.record", enc, "correct horse battery")
    assert enc.read_bytes()[:6] == b"RWENC1"
    out = decrypt_bundle(enc, tmp_path / "restored", "correct horse battery")
    assert (out / "manifest.json").exists()
    with pytest.raises(Exception):
        decrypt_bundle(enc, tmp_path / "bad", "wrong passphrase")


def test_rrweb_recording_and_player_endpoint(base_url, tmp_path):
    from recordweb.bundle.reader import read_bundle
    root = tmp_path / "rr.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", rrweb=True) as rec:
        rec.page.click("#login")
        rec.page.wait_for_timeout(800)
    bundle = read_bundle(root)
    events = bundle.jsonl("rrweb.jsonl")
    assert events, "rrweb events must be captured"
    assert any(str(e.get("type")) == "2" for e in events), events[:2]
    client = TestClient(create_app(tmp_path))
    page = client.get("/api/bundles/rr.record/rrweb-player")
    assert page.status_code == 200 and "rrweb" in page.text.lower()
    ev = client.get("/api/bundles/rr.record/rrweb-events")
    assert ev.status_code == 200 and len(ev.json()) >= 1


def test_mitm_flow_conversion():
    from recordweb.recorder.mitm_addon import flow_to_entry

    class H(dict):
        pass
    class Req:
        method = "POST"; url = "http://o/api/login"; content = b'{"password":"x"}'
        headers = {"Content-Type": "application/json", "X-Dup": "1"}
        timestamp_start = 1700000000.0
    class Resp:
        status_code = 200; reason = "OK"; content = b'{"token":"t"}'
        headers = {"Content-Type": "application/json"}
    class Flow:
        request = Req(); response = Resp(); server_conn = None
    entry, req_body, resp_body = flow_to_entry(Flow(), seq=7)
    assert entry["seq"] == 7 and entry["request"]["method"] == "POST"
    assert req_body == b'{"password":"x"}' and resp_body == b'{"token":"t"}'
    assert entry["response"]["status"] == 200
