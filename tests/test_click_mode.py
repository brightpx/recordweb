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
