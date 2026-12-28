"""E2E: replay a recorded login sequence (POP MART-shaped) against the
offline mock over real HTTP, plus run the exported client code."""
import contextlib
import io
import threading
import time
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn

from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter
from recordweb.exporter.python_code import to_python
from recordweb.replay.mock_server import ReplayConfig, create_app

API = "https://prod-apac-api.popmart.com"


def _bundle(tmp_path):
    w = BundleWriter(tmp_path / "login.record", meta={"start_url": f"{API}/en-TH/user/authenticate"})
    def e(seq, method, url, body, status=200, req_body=None):
        ent = {"id": str(seq), "seq": seq, "startedDateTime": "t",
               "request": {"method": method, "url": url,
                           "headers": [{"name": "Content-Type", "value": "application/json"}],
                           "queryString": [], "postData": {"mimeType": "application/json"} if req_body else None},
               "response": {"status": status,
                            "headers": [{"name": "Content-Type", "value": "application/json"}],
                            "content": {"mimeType": "application/json"}},
               "resourceType": "fetch"}
        w.append_entry(ent, req_body=req_body, resp_body=body)
    e(1, "GET", f"{API}/api/auth/get-session", b"null")
    e(2, "GET", f"{API}/api/auth/get-session", b"null")
    e(3, "POST", f"{API}/api/auth/sign-in/email", b'{"session":"recorded-session"}',
      req_body=b'{"email":"synthetic@example.com","password":"synthetic-pw"}')
    e(4, "GET", f"{API}/api/auth/get-session", b'{"user":{"id":"u1"}}')
    e(5, "GET", "https://www.popmart.com/en-TH/account", b"<html>account</html>")
    w.finalize()
    return tmp_path / "login.record"


@pytest.fixture()
def mock_base(tmp_path):
    root = _bundle(tmp_path)
    server = uvicorn.Server(uvicorn.Config(
        create_app(root, ReplayConfig(strict_sequence=True)),
        host="127.0.0.1", port=0, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True); t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    yield root, f"http://127.0.0.1:{port}"
    server.should_exit = True


def test_login_sequence_replays_in_order(mock_base):
    root, base = mock_base
    bundle = read_bundle(root)
    for entry in bundle.entries():
        path = urlsplit(entry["request"]["url"]).path
        method = entry["request"]["method"]
        kwargs = {"timeout": 5}
        if method == "POST":
            kwargs["json"] = {"email": "replay@example.com", "password": "dummy-not-real"}
        resp = httpx.request(method, base + path, **kwargs)
        recorded = bundle.blob_for(entry, "response")
        assert resp.status_code == (entry.get("response") or {}).get("status"), path
        assert len(resp.content) == len(recorded or b""), path


def test_replay_drops_stale_content_encoding(tmp_path):
    """Recorded bodies are stored decoded (MITM/Playwright already
    decompress), so replaying the original Content-Encoding header makes
    clients try to decompress plain bytes and fail (brotli/gzip error)."""
    from fastapi.testclient import TestClient
    w = BundleWriter(tmp_path / "enc.record", meta={})
    w.append_entry({
        "id": "1", "seq": 1, "startedDateTime": "t",
        "request": {"method": "GET", "url": f"{API}/api/auth/get-session", "headers": []},
        "response": {"status": 200,
                     "headers": [{"name": "Content-Encoding", "value": "br"},
                                 {"name": "Content-Type", "value": "application/json"}],
                     "content": {"mimeType": "application/json"}},
        "resourceType": "fetch"}, resp_body=b"null")
    w.finalize()
    client = TestClient(create_app(tmp_path / "enc.record"))
    resp = client.get("/api/auth/get-session")
    assert resp.status_code == 200
    assert resp.content == b"null"
    # WireMock export must not carry the stale encoding header either
    from recordweb.bundle.reader import read_bundle
    from recordweb.exporter.wiremock import to_wiremock
    mapping = to_wiremock(read_bundle(tmp_path / "enc.record"))[0]
    assert "Content-Encoding" not in mapping["response"]["headers"]


def test_exported_signin_code_runs_against_mock(mock_base):
    root, base = mock_base
    bundle = read_bundle(root)
    # Replay the pre-login get-session calls first so the strict-sequence
    # cursor for sign-in/email stays aligned (it is its own template, so
    # only the export itself is exercised here).
    entry = [e for e in bundle.entries() if e["request"]["url"].endswith("/sign-in/email")][0]
    code = to_python(entry, bundle=bundle).replace(API, base)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(code, "<exported-signin>", "exec"), {})
    out = buf.getvalue()
    assert out.startswith("200")
    assert "recorded-session" in out
