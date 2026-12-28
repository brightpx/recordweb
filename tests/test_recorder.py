import socket
import threading
import time

import pytest
import uvicorn

from fixtures.target_app import PNG_1PX, create_app
from recordweb.bundle.reader import read_bundle
from recordweb.recorder.playwright_recorder import RecorderSession


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


@pytest.fixture(scope="module")
def base_url():
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True); t.start()
    url = f"http://127.0.0.1:{port}/"
    for _ in range(50):
        try:
            import urllib.request
            urllib.request.urlopen(url, timeout=1); break
        except Exception:
            time.sleep(0.1)
    yield url
    server.should_exit = True


def test_recorder_captures_full_flow(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = tmp_path / "sess.record"
    with RecorderSession(root, base_url, headed=False, profile_dir=tmp_path / "profile") as rec:
        page = rec.page
        page.click("#login"); page.wait_for_timeout(500)
        page.click("#seats"); page.wait_for_timeout(500)
        page.click("#order"); page.wait_for_timeout(800)

    bundle = read_bundle(root)
    urls = [e["request"]["url"] for e in bundle.entries()]
    assert any("/api/login" in u for u in urls)
    assert any("/api/orders" in u for u in urls)
    login = [e for e in bundle.entries() if "/api/login" in e["request"]["url"]][0]
    assert bundle.blob_for(login, "request") == b'{"user":"fan","password":"secret-pw-1"}'
    png = [e for e in bundle.entries() if "logo.png" in e["request"]["url"]][0]
    assert bundle.blob_for(png, "response") == PNG_1PX
    assert (root / "har.json").exists()
    assert (root / "trace.zip").exists()
    assert (root / "video.webm").exists()
    assert (root / "storage-state.json").exists()
    events = bundle.jsonl("events.jsonl")
    assert any(e.get("type") == "click" for e in events)
    ws = bundle.jsonl("ws.jsonl")
    assert any("echo:hello-ws" in str(m.get("payload")) for m in ws)
