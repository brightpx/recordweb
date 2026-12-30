import pytest

from recordweb.bundle.reader import read_bundle
from recordweb.recorder.playwright_recorder import RecorderSession
from test_recorder import base_url  # noqa: F401  (shared fixture)


def _record_with_clicks(base_url, tmp_path):
    root = tmp_path / "clicks.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True) as rec:
        rec.page.click("#login"); rec.page.wait_for_timeout(500)
        rec.page.click("#seats"); rec.page.wait_for_timeout(500)
        rec.page.click("#order"); rec.page.wait_for_timeout(700)
    return root


def test_click_mode_captures_selector_and_point(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = _record_with_clicks(base_url, tmp_path)
    bundle = read_bundle(root)
    clicks = bundle.jsonl("clicks.jsonl")
    assert clicks, "click mode must write clicks.jsonl"
    by_id = {c.get("selector", {}).get("id"): c for c in clicks if c.get("type") == "click"}
    assert "login" in by_id and "order" in by_id
    login = by_id["login"]
    assert login["selector"]["css"] == "#login"
    assert login["point"]["x"] > 0 and login["point"]["y"] > 0
    assert login["viewport"]["w"] > 0
    assert login["t_offset_ms"] >= 0
    assert login["url"].startswith("http")


def test_click_playback_replays_fixture_flow(base_url, tmp_path):
    pytest.importorskip("playwright")
    from recordweb.replay.browser_replay import BrowserReplaySession
    root = _record_with_clicks(base_url, tmp_path)
    with BrowserReplaySession(root, headed=False) as replay:
        results = replay.play_clicks(speed=4)
        replay.page.wait_for_timeout(1000)
        out = replay.page.inner_text("#out")
    assert results and all(r.ok for r in results), results
    assert "ORD-918273" in out, out


def test_mitm_inject_helper_adds_collector_once():
    from recordweb.recorder.mitm_addon import inject_collector
    html = b"<html><body>hi</body></html>"
    out = inject_collector(html, b"<script>window.__rwInstalled=true;</script>")
    assert out.index(b"__rwInstalled") < out.index(b"</body>") or b"</body>" not in out.lower()
    again = inject_collector(out, b"<script>window.__rwInstalled=true;</script>")
    assert again == out  # idempotent


def test_mitm_injection_strips_csp_but_keeps_stored_body(tmp_path):
    """Sites like POP MART send a CSP that blocks injected inline scripts.
    In click mode the addon must strip CSP from the live response (only for
    the browser being recorded) while the stored entry keeps the original
    response untouched."""
    from recordweb.bundle.reader import read_bundle
    from recordweb.recorder.mitm_addon import BundleAddon

    class Req:
        method = "GET"; url = "https://www.popmart.com/th"; content = b""
        headers = {"Accept": "text/html"}; timestamp_start = 1700000000.0
    class Resp:
        status_code = 200; reason = "OK"
        content = b"<html><head></head><body>hi</body></html>"
        headers = {"content-type": "text/html; charset=utf-8",
                   "content-security-policy": "default-src 'self'",
                   "content-length": "46"}
    class Flow:
        request = Req(); response = Resp()

    addon = BundleAddon(tmp_path / "csp.record")
    addon.click_mode = True
    flow = Flow()
    addon.response(flow)
    assert b"__rwInstalled" in flow.response.content
    assert "content-security-policy" not in flow.response.headers
    addon.done()
    stored = read_bundle(tmp_path / "csp.record").entries()[0]
    assert b"__rwInstalled" not in (read_bundle(tmp_path / "csp.record").blob_for(stored, "response") or b"")


def test_mitm_loopback_beacon_server_receives_clicks(tmp_path, monkeypatch):
    import httpx
    import socket as _socket
    from recordweb.recorder.mitm_addon import BundleAddon

    s = _socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    monkeypatch.setenv("RW_CLICK_MODE", "1")
    monkeypatch.setenv("RW_BEACON_PORT", str(port))
    addon = BundleAddon(tmp_path / "beacon.record")
    try:
        assert addon._beacon_server is not None
        pre = httpx.request("OPTIONS", f"http://127.0.0.1:{port}/clicks",
                            headers={"Origin": "https://www.popmart.com",
                                     "Access-Control-Request-Method": "POST",
                                     "Access-Control-Request-Private-Network": "true"},
                            timeout=10)
        assert pre.status_code == 204
        assert pre.headers.get("access-control-allow-private-network") == "true"
        r = httpx.post(f"http://127.0.0.1:{port}/clicks",
                       content=b'{"type":"click","selector":{"css":"#login"}}',
                       headers={"Origin": "https://www.popmart.com", "Content-Type": "text/plain"},
                       timeout=10)
        assert r.status_code == 204
    finally:
        addon.done()
    rows = (tmp_path / "beacon.record" / "clicks.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and "#login" in rows[0]


def test_mitm_click_beacon_writes_clicks(tmp_path):
    from recordweb.recorder.mitm_addon import BundleAddon
    addon = BundleAddon(tmp_path / "mitm-clicks.record")
    addon.click_mode = True

    class Req:
        pretty_host = "recordweb.invalid"
        path = "/clicks"
        content = b'{"type":"click","url":"http://x/login","selector":{"css":"#login","id":"login"},"point":{"x":10,"y":20},"viewport":{"w":1280,"h":900}}'
        headers = {}
    class Flow:
        request = Req()
        response = None

    assert addon.handle_click_beacon(Flow()) is True
    rows = (tmp_path / "mitm-clicks.record" / "clicks.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and '"#login"' in rows[0]


def test_collector_records_best_locator_at_action_time(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = tmp_path / "best.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True) as rec:
        rec.page.click("#login"); rec.page.wait_for_timeout(400)
    clicks = read_bundle(root).jsonl("clicks.jsonl")
    login_clicks = [c for c in clicks if c.get("type") == "click"
                    and (c.get("selector") or {}).get("id") == "login"]
    assert login_clicks, "login click not captured"
    best = login_clicks[0]["selector"].get("best") or {}
    # fixture button: role+name (score 100) beats text (180) and css id (500)
    assert best.get("spec") == ["role", "button", "Login"], best
    assert best.get("count") == 1


def test_collector_captures_combobox_enter_selection(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = tmp_path / "combo.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True) as rec:
        rec.page.fill("#combo", "Bangkok")
        rec.page.keyboard.press("Enter")
        rec.page.wait_for_timeout(900)
    clicks = read_bundle(root).jsonl("clicks.jsonl")
    keys = [c for c in clicks if c.get("type") == "key" and c.get("key") == "Enter"]
    assert keys, clicks
    assert (keys[0].get("selector") or {}).get("id") == "combo"
    inputs = [c for c in clicks if c.get("type") == "input"
              and (c.get("selector") or {}).get("id") == "combo"]
    assert inputs and inputs[0]["input"]["value"] == "Bangkok", inputs


def test_collector_captures_real_values_when_enabled(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = tmp_path / "values.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True,
                         click_values=True) as rec:
        rec.page.fill("#name", "student-x")
        rec.page.fill("#pw", "secret-x")
        rec.page.wait_for_timeout(900)
    clicks = read_bundle(root).jsonl("clicks.jsonl")
    by_id = {}
    for c in clicks:
        if c.get("type") == "input":
            by_id[(c.get("selector") or {}).get("id")] = (c.get("input") or {}).get("value")
    assert by_id.get("name") == "student-x", by_id
    assert by_id.get("pw") == "secret-x", by_id


def test_collector_captures_special_keys_and_select_change(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = tmp_path / "keys.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True,
                         click_values=True) as rec:
        rec.page.focus("#combo")
        rec.page.keyboard.press("ArrowDown")
        rec.page.select_option("#sel", "b")
        rec.page.wait_for_timeout(900)
    clicks = read_bundle(root).jsonl("clicks.jsonl")
    keys = [c.get("key") for c in clicks if c.get("type") == "key"]
    assert "ArrowDown" in keys, clicks
    sel_inputs = [c for c in clicks if c.get("type") == "input"
                  and (c.get("selector") or {}).get("id") == "sel"]
    assert sel_inputs and sel_inputs[-1]["input"]["value"] == "b", sel_inputs


def test_recorder_snapshots_dom_after_actions_throttled(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = tmp_path / "snap.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True) as rec:
        rec.page.click("#login")
        rec.page.wait_for_timeout(2500)
    dom = root / "dom"
    files = sorted(dom.glob("*.html")) if dom.is_dir() else []
    assert len(files) >= 2, files
    index = dom / "index.jsonl"
    assert index.is_file()
    import json as _json
    rows = [_json.loads(x) for x in index.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) >= 2 and all("t_offset_ms" in r for r in rows)


def test_collector_source_uses_queue_and_blur_flush():
    from pathlib import Path

    src = (Path(__file__).parent.parent / "src/recordweb/recorder/collector.js").read_text(
        encoding="utf-8")
    assert "__rwQueue" in src
    assert '"blur"' in src
    assert "sendInput" in src


def test_collector_dedup_keeps_same_ms_scrolls_and_evicts_oldest():
    from recordweb.recorder.playwright_recorder import RecorderSession

    class _Writer:
        def __init__(self):
            self.rows = []

        def append_jsonl(self, name, row):
            if name == "clicks.jsonl":
                self.rows.append(row)

    rec = object.__new__(RecorderSession)
    rec.writer = _Writer()
    rec.click_mode = True
    rec._start_mono = None
    rec._click_seq = 0
    base = {"t": 123, "type": "scroll", "scroll_x": 0, "scroll_y": 100}
    rec._handle_collector_payload(dict(base))
    rec._handle_collector_payload({**base, "scroll_y": 200})
    assert len(rec.writer.rows) == 2  # same t, different scroll position: both kept
    rec._handle_collector_payload(dict(base))
    assert len(rec.writer.rows) == 2  # exact duplicate dropped
    # eviction is oldest-first, not a full clear
    rec._collector_seen = {(f"k{i}",): None for i in range(20000)}
    rec._handle_collector_payload({"t": 999, "type": "click",
                                    "selector": {"css": "#x"}, "point": {"x": 1, "y": 2}})
    assert ("k0",) not in rec._collector_seen
    assert len(rec._collector_seen) == 20000


def test_beacon_bind_failure_falls_back_to_queue(base_url, tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    from recordweb.recorder import playwright_recorder as pr

    def _boom(q):
        raise OSError("bind failed (test)")

    monkeypatch.setattr(pr, "_start_beacon_server", _boom)
    root = tmp_path / "fallback.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True) as rec:
        rec.page.click("#login"); rec.page.wait_for_timeout(400)
    clicks = read_bundle(root).jsonl("clicks.jsonl")
    ids = {c.get("selector", {}).get("id") for c in clicks if c.get("type") == "click"}
    assert "login" in ids


def test_click_mode_stop_drains_queued_clicks(base_url, tmp_path):
    """Clicks made right before stop (no settle wait) must still land in
    clicks.jsonl via the collector queue drain on stop."""
    pytest.importorskip("playwright")
    root = tmp_path / "drain.record"
    with RecorderSession(root, base_url, headed=False,
                         profile_dir=tmp_path / "prof", click_mode=True) as rec:
        rec.page.click("#login")
        rec.page.click("#seats")
    clicks = read_bundle(root).jsonl("clicks.jsonl")
    got = {c.get("selector", {}).get("id") for c in clicks if c.get("type") == "click"}
    assert "login" in got and "seats" in got
