"""Browser replay: smart matching (cookie/body-aware) + real clickable page."""
import threading
import time

import pytest
import uvicorn

from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter
from recordweb.replay.browser_replay import BrowserReplaySession, BundleMatcher
from test_recorder import base_url  # noqa: F401  (shared fixture)

API = "https://prod-apac-api.popmart.com"


def _auth_bundle(tmp_path):
    w = BundleWriter(tmp_path / "auth.record", meta={})
    def e(seq, method, url, resp, status=200, cookie=None, req_body=None):
        headers = []
        if cookie:
            headers.append({"name": "Cookie", "value": cookie})
        ent = {"id": str(seq), "seq": seq, "startedDateTime": "t",
               "request": {"method": method, "url": url, "headers": headers,
                           "postData": {"mimeType": "application/json"} if req_body else None},
               "response": {"status": status,
                            "headers": [{"name": "Content-Type", "value": "application/json"},
                                        {"name": "Access-Control-Allow-Origin", "value": "https://www.popmart.com"},
                                        {"name": "Set-Cookie", "value": "sess=abc123; Path=/"}],
                            "content": {"mimeType": "application/json"}},
               "resourceType": "fetch"}
        w.append_entry(ent, req_body=req_body, resp_body=resp)
    e(1, "GET", f"{API}/api/auth/get-session", b"null")
    e(2, "POST", f"{API}/api/auth/sign-in/email", b'{"session":"abc123"}',
      req_body=b'{"email":"x@y.z","password":"pw"}')
    e(3, "GET", f"{API}/api/auth/get-session", b'{"user":"logged-in"}', cookie="sess=abc123")
    e(4, "POST", f"{API}/api/orders", b'{"seat":"A1"}', cookie="sess=abc123", req_body=b'{"seat":"A1"}')
    e(5, "POST", f"{API}/api/orders", b'{"seat":"B9"}', cookie="sess=abc123", req_body=b'{"seat":"B9"}')
    w.finalize()
    return read_bundle(tmp_path / "auth.record")


def test_matcher_matches_cdn_image_any_width(tmp_path):
    """Cloudflare image-resizing URLs embed the original image path after
    a width/format prefix (/cdn-cgi/image/width=256,.../https://host/x.png).
    Replay browsers request different widths than the recorder did, so
    matching must key on the original filename, not the full path."""
    from recordweb.bundle.writer import BundleWriter as BW
    w = BW(tmp_path / "img.record", meta={})
    w.append_entry({"id": "1", "seq": 1, "startedDateTime": "t",
                    "request": {"method": "GET",
                                "url": "https://prod-apac-r2.popmart.com/cdn-cgi/image/width=25,format=webp/https://prod-apac-r2.popmart.com/migration/th/box_robot_.png",
                                "headers": []},
                    "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "image/webp"}],
                                 "content": {"mimeType": "image/webp"}},
                    "resourceType": "image"}, resp_body=b"imgbytes")
    w.finalize()
    from recordweb.bundle.reader import read_bundle
    m = BundleMatcher(read_bundle(tmp_path / "img.record"))
    hit = m.match("GET", "https://prod-apac-r2.popmart.com/cdn-cgi/image/width=256%2Cformat=webp/https://prod-apac-r2.popmart.com/migration/th/box_robot_.png", {}, b"")
    assert hit is not None and hit["seq"] == 1


def test_matcher_uses_cookie_and_progression_for_session(tmp_path):
    m = BundleMatcher(_auth_bundle(tmp_path))
    pre = m.match("GET", f"{API}/api/auth/get-session", {}, b"")
    assert pre["seq"] == 1  # no cookie -> pre-login response
    signin = m.match("POST", f"{API}/api/auth/sign-in/email", {}, b'{"email":"whoever","password":"dummy"}')
    assert signin["seq"] == 2
    post = m.match("GET", f"{API}/api/auth/get-session", {"cookie": "sess=abc123"}, b"")
    assert post["seq"] == 3  # cookie from recorded sign-in -> logged-in response


def test_matcher_cookie_presence_distinguishes_session_state(tmp_path):
    """Recorded post-login requests may carry unrelated cookies while the
    replay browser sends the session cookie under a different name/host —
    presence vs absence of any cookie is the reliable pre/post signal."""
    m = BundleMatcher(_auth_bundle(tmp_path))
    m.last_seq = 999  # timeline already ran past all auth entries (assets etc.)
    m.match("POST", f"{API}/api/auth/sign-in/email", {}, b'{"email":"a@b.c","password":"x"}')
    hit = m.match("GET", f"{API}/api/auth/get-session", {"cookie": "unrelated=1"}, b"")
    assert hit["seq"] == 3


def test_matcher_prefers_body_matching_candidate(tmp_path):
    m = BundleMatcher(_auth_bundle(tmp_path))
    hit = m.match("POST", f"{API}/api/orders", {"cookie": "sess=abc123"}, b'{"seat":"B9"}')
    assert hit["seq"] == 5


def test_matcher_ignores_rsc_query_param(tmp_path):
    m = BundleMatcher(_auth_bundle(tmp_path))
    hit = m.match("GET", f"{API}/api/auth/get-session?_rsc=whatever123", {}, b"")
    assert hit is not None and hit["seq"] == 1


def test_matcher_document_request_prefers_real_html_over_rsc(tmp_path):
    """Next.js records RSC payloads (text/x-component) for client-side
    navigations to the same path as full HTML documents. A document
    request must never be served the RSC payload (browser shows raw text)."""
    w = BundleWriter(tmp_path / "doc.record", meta={})
    def e(seq, ct):
        return {"id": str(seq), "seq": seq, "startedDateTime": "t",
                "request": {"method": "GET", "url": "https://www.popmart.com/en-TH/user/login", "headers": []},
                "response": {"status": 200, "headers": [{"name": "Content-Type", "value": ct}],
                             "content": {"mimeType": ct.split(";")[0]}},
                "resourceType": "fetch"}
    w.append_entry(e(1, "text/x-component", ), resp_body=b'4:"$Sreact.fragment"\n5:"https://cdn/x.js"')
    w.append_entry(e(2, "text/html; charset=utf-8"), resp_body=b"<!DOCTYPE html><html><body>login</body></html>")
    w.finalize()
    from recordweb.bundle.reader import read_bundle
    bundle = read_bundle(tmp_path / "doc.record")
    m = BundleMatcher(bundle)
    hit = m.match("GET", "https://www.popmart.com/en-TH/user/login", {}, b"", resource_type="document")
    assert hit["seq"] == 2
    status, headers, body = m.serve(hit)
    assert "html" in headers.get("Content-Type", "")
    assert body.startswith(b"<!DOCTYPE")


def test_matcher_document_falls_back_to_app_html_when_path_has_only_rsc(tmp_path):
    """Hard-navigating to a path recorded only as RSC (client-side nav in
    the original session) must boot the app shell from another recorded
    HTML document instead of serving raw flight text."""
    w = BundleWriter(tmp_path / "doc.record", meta={})
    def e(seq, url, ct):
        return {"id": str(seq), "seq": seq, "startedDateTime": "t",
                "request": {"method": "GET", "url": url, "headers": []},
                "response": {"status": 200, "headers": [{"name": "Content-Type", "value": ct}],
                             "content": {"mimeType": ct.split(";")[0]}},
                "resourceType": "fetch"}
    w.append_entry(e(1, "https://www.popmart.com/en-TH/user/authenticate", "text/html"),
                   resp_body=b"<!DOCTYPE html><html><body>app shell</body></html>")
    w.append_entry(e(2, "https://www.popmart.com/en-TH", "text/x-component"),
                   resp_body=b'4:"$Sreact.fragment"\n5:"https://cdn/x.js"')
    w.finalize()
    from recordweb.bundle.reader import read_bundle
    m = BundleMatcher(read_bundle(tmp_path / "doc.record"))
    hit = m.match("GET", "https://www.popmart.com/en-TH", {}, b"", resource_type="document")
    assert hit is not None and hit["seq"] == 1
    _s, headers, body = m.serve(hit)
    assert "html" in headers.get("Content-Type", "") and body.startswith(b"<!DOCTYPE")


def test_serve_localhost_strips_recorded_cors_headers(tmp_path):
    """Recorded ACAO (www origin) must not duplicate the localhost one the
    handler adds — browsers reject responses with mismatched/duplicated CORS."""
    m = BundleMatcher(_auth_bundle(tmp_path))
    entry = m.match("GET", f"{API}/api/auth/get-session", {}, b"")
    _s, headers, _b = m.serve(entry, rewrite_for_localhost=True)
    assert not any(k.lower().startswith("access-control-") for k in headers)


def test_default_start_url_picks_real_html_document(tmp_path):
    w = BundleWriter(tmp_path / "doc.record", meta={})
    # An empty-body HTML response (e.g. measurement redirect) must not
    # win either — it boots no app at all
    w.append_entry({"id": "0b", "seq": 0, "startedDateTime": "t",
                    "request": {"method": "POST", "url": "https://www.popmart.com/measurement/conversion", "headers": []},
                    "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "text/html"}],
                                 "content": {"mimeType": "text/html", "size": 0}},
                    "resourceType": ""}, resp_body=b"")
    # A shallow third-party document (e.g. Chrome's /downloads page) must
    # not win over the bundle's main-host pages either
    w.append_entry({"id": "0", "seq": 0, "startedDateTime": "t",
                    "request": {"method": "GET", "url": "https://optimizationguide-pa.googleapis.com/downloads?x=1", "headers": []},
                    "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "text/html"}],
                                 "content": {"mimeType": "text/html"}},
                    "resourceType": ""}, resp_body=b"<!DOCTYPE html><html>downloads</html>")
    w.append_entry({"id": "00", "seq": 0, "startedDateTime": "t",
                    "request": {"method": "GET", "url": "https://js.stripe.com/inner.html", "headers": []},
                    "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "text/html"}],
                                 "content": {"mimeType": "text/html"}},
                    "resourceType": ""}, resp_body=b"<!DOCTYPE html><html>stripe iframe</html>")
    w.append_entry({"id": "1", "seq": 1, "startedDateTime": "t",
                    "request": {"method": "GET", "url": "https://www.popmart.com/en-TH/user/login", "headers": []},
                    "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "text/x-component"}],
                                 "content": {"mimeType": "text/x-component"}},
                    "resourceType": ""}, resp_body=b'4:"$Sreact.fragment"')
    w.append_entry({"id": "2", "seq": 2, "startedDateTime": "t",
                    "request": {"method": "GET", "url": "https://www.popmart.com/en-TH/user/authenticate", "headers": []},
                    "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "text/html"}],
                                 "content": {"mimeType": "text/html"}},
                    "resourceType": ""}, resp_body=b"<!DOCTYPE html><html>auth</html>")
    w.finalize()
    from recordweb.bundle.reader import read_bundle
    from recordweb.replay.browser_replay import default_start_url
    assert default_start_url(read_bundle(tmp_path / "doc.record")) == \
        "https://www.popmart.com/en-TH/user/authenticate"


def test_serve_localhost_strips_cookie_domain(tmp_path):
    m = BundleMatcher(_auth_bundle(tmp_path))
    entry = m.match("POST", f"{API}/api/auth/sign-in/email", {}, b'{"email":"a@b.c","password":"x"}')
    _status, headers, _body = m.serve(entry, rewrite_for_localhost=True)
    set_cookie = headers.get("Set-Cookie", "")
    assert "sess=abc123" in set_cookie
    assert "Domain=" not in set_cookie


def test_browser_replay_localhost_clickable_fixture_flow(base_url, tmp_path):
    pytest.importorskip("playwright")
    from recordweb.recorder.playwright_recorder import RecorderSession
    root = tmp_path / "sess.record"
    with RecorderSession(root, base_url, headed=False, profile_dir=tmp_path / "prof") as rec:
        rec.page.click("#login"); rec.page.wait_for_timeout(400)
        rec.page.click("#order"); rec.page.wait_for_timeout(600)

    with BrowserReplaySession(root, headed=False, localhost_port=18766) as replay:
        page = replay.page
        assert page.url.startswith("http://127.0.0.1:18766"), page.url
        page.wait_for_function("document.getElementById('login') !== null")
        page.click("#login"); page.wait_for_timeout(600)
        page.click("#order"); page.wait_for_timeout(700)
        out = page.inner_text("#out")
    assert "ORD-918273" in out, out


def test_cors_preflight_headers_echo_request():
    from recordweb.replay.browser_replay import _cors_allow_headers
    h = _cors_allow_headers({"origin": "http://127.0.0.1:8766",
                             "access-control-request-method": "POST",
                             "access-control-request-headers": "content-type,authorization"})
    assert h["Access-Control-Allow-Origin"] == "http://127.0.0.1:8766"
    assert h["Access-Control-Allow-Credentials"] == "true"
    assert h["Access-Control-Allow-Methods"] == "POST"
    assert h["Access-Control-Allow-Headers"] == "content-type,authorization"


def test_recorded_account_email_extraction(tmp_path):
    from recordweb.replay.browser_replay import _recorded_account_email
    m_bundle = _auth_bundle(tmp_path)
    assert _recorded_account_email(m_bundle) == "x@y.z"


def test_set_cookie_helper_rewrites_domain_for_localhost():
    from recordweb.replay.browser_replay import _set_cookie_to_add
    c = _set_cookie_to_add("sess=abc123; Domain=popmart.com; Path=/; HttpOnly; Secure",
                           "https://prod-apac-api.popmart.com/api/auth/sign-in/email",
                           rewrite_domain=True)
    assert c["name"] == "sess" and c["value"] == "abc123"
    assert c["domain"] == "prod-apac-api.popmart.com"
    assert c["httpOnly"] is True and c["secure"] is True
    c2 = _set_cookie_to_add("sess=abc123; Domain=popmart.com; Path=/",
                            "https://prod-apac-api.popmart.com/api/auth/sign-in/email",
                            rewrite_domain=False)
    assert c2["domain"] == "popmart.com"


def test_session_primes_timeline_and_account_param_at_signin(tmp_path):
    """Replay starting at the authenticate step must prime the matcher to
    just-before the recorded sign-in and carry account=<email> in the URL,
    mirroring the step1->step2 handoff of the original session."""
    bundle = _auth_bundle(tmp_path)  # sign-in is seq 2, email x@y.z
    s = BrowserReplaySession(bundle, start_url="https://www.popmart.com/en-TH/user/authenticate",
                             headed=False)
    assert s.matcher.last_seq == 1
    assert "account=x%40y.z" in s.start_url
    assert s.start_url.startswith("http://127.0.0.1:")


def test_wait_until_closed_tolerates_browser_killed_externally(tmp_path):
    """If the browser window is killed/closed externally while we're
    pumping wait_for_timeout, that call raises TargetClosedError -
    wait_until_closed must return cleanly instead of crashing."""
    s = BrowserReplaySession(_auth_bundle(tmp_path), headed=False)

    class FakePage:
        def is_closed(self): return False
        def wait_for_timeout(self, ms): raise RuntimeError("TargetClosedError: page closed")

    s.page = FakePage()
    s.wait_until_closed()  # must not raise


def test_wait_until_closed_stops_on_stop_file(tmp_path):
    s = BrowserReplaySession(_auth_bundle(tmp_path), headed=False)
    stop = tmp_path / "REPLAY_STOP"
    calls = {"n": 0}

    class FakePage:
        def is_closed(self): return False
        def wait_for_timeout(self, ms):
            calls["n"] += 1
            if calls["n"] >= 2:
                stop.write_text("stop", encoding="utf-8")

    s.page = FakePage()
    s.wait_until_closed(stop_file=stop)  # must return, not hang
    assert calls["n"] >= 2


def test_live_images_fallback_continues_unmatched_image(monkeypatch):
    """With live_images on, an unmatched image request falls through to
    the real network (public CDN assets missing from the recording due
    to browser cache); everything else still aborts offline."""
    from types import SimpleNamespace
    # build a session object without launching a browser (init only reads bundle)
    import tempfile
    from pathlib import Path as _P
    tmp = _P(tempfile.mkdtemp())
    sess = BrowserReplaySession(_auth_bundle(tmp), headed=False, live_images=True)

    calls = []
    class FakeRoute:
        request = SimpleNamespace(method="GET", url="https://cdn.example.com/missing.png",
                                  headers={}, post_data_buffer=None, resource_type="image")
        def continue_(self): calls.append("continue")
        def abort(self): calls.append("abort")
        def fulfill(self, **kw): calls.append("fulfill")

    sess._handle_route(FakeRoute())
    assert calls == ["continue"]

    sess2 = BrowserReplaySession(sess.bundle, headed=False, live_images=False)
    sess2._handle_route(FakeRoute())
    assert calls == ["continue", "abort"]


def test_use_locator_center_preference():
    from recordweb.replay.click_player import _use_locator_center
    # strong selector (id/text): trust the located element even if far
    assert _use_locator_center(True, (900, 900), (100, 100)) is True
    # generic selector near recorded point: trust it
    assert _use_locator_center(False, (120, 110), (100, 100)) is True
    # generic selector far from recorded point: likely wrong element -> coords win
    assert _use_locator_center(False, (900, 900), (100, 100)) is False
    assert _use_locator_center(False, None, (100, 100)) is False


def test_scaled_point_uses_width_ratio_for_both_axes():
    from recordweb.replay.click_player import _scale_point
    # Recorded at 1264x805, replayed at 1280x900: layout is top-anchored,
    # so y must NOT scale by viewport height (that overshoots targets).
    x, y = _scale_point({"x": 493, "y": 390}, {"w": 1264, "h": 805}, {"width": 1280, "height": 900})
    assert abs(x - 499) <= 1 and abs(y - 395) <= 1


def test_same_page_compares_path_and_query_only():
    from recordweb.replay.click_player import _same_page
    # localhost replay origin vs recorded real origin, same path+query
    assert _same_page("http://127.0.0.1:8766/th/pop-now/box-set/abc?setNo=s1&boxNo=b1",
                      "https://www.popmart.com/th/pop-now/box-set/abc?setNo=s1&boxNo=b1") is True
    # query (box selection params) differs -> not the same page yet
    assert _same_page("https://www.popmart.com/th/pop-now/box-set/abc",
                      "https://www.popmart.com/th/pop-now/box-set/abc?setNo=s1") is False
    assert _same_page("https://www.popmart.com/th/a", "https://www.popmart.com/th/b") is False


def _asset_bundle(tmp_path, specs):
    """Bundle with script entries; specs = [(seq, status, body), ...]."""
    from recordweb.bundle.writer import BundleWriter as BW
    w = BW(tmp_path / "asset.record", meta={})
    url = "https://cdn.example.com/_next/static/chunks/main.js"
    for seq, status, body in specs:
        w.append_entry({"id": str(seq), "seq": seq, "startedDateTime": "t",
                        "request": {"method": "GET", "url": url, "headers": []},
                        "response": {"status": status,
                                     "headers": [{"name": "Content-Type", "value": "application/javascript"}],
                                     "content": {"mimeType": "application/javascript"}},
                        "resourceType": "script"}, resp_body=body)
    w.finalize()
    from recordweb.bundle.reader import read_bundle
    return read_bundle(tmp_path / "asset.record")


def test_matcher_skips_empty_304_script_candidates(tmp_path):
    """Recordings made with a warm browser cache store JS chunks as 304
    with empty bodies (247/251 in a real POP MART bundle). Serving an
    empty script silently breaks hydration, so the matcher must fall
    through to a full-body candidate for the same URL."""
    m = BundleMatcher(_asset_bundle(tmp_path, [(1, 304, b""), (2, 200, b"real-code")]))
    hit = m.match("GET", "https://cdn.example.com/_next/static/chunks/main.js",
                  {}, b"", resource_type="script")
    assert hit is not None and hit["seq"] == 2


def test_matcher_returns_none_when_only_empty_script_candidate(tmp_path):
    """With only an empty 304 candidate, a script request must miss
    (return None) so the live-assets fallback can fetch the real chunk;
    fetch/xhr matching keeps the 304 candidate untouched."""
    url = "https://cdn.example.com/_next/static/chunks/main.js"
    m = BundleMatcher(_asset_bundle(tmp_path, [(1, 304, b"")]))
    assert m.match("GET", url, {}, b"", resource_type="script") is None
    m2 = BundleMatcher(m.bundle)
    hit = m2.match("GET", url, {}, b"", resource_type="fetch")
    assert hit is not None and hit["seq"] == 1


def test_live_assets_fallback_continues_script_request(tmp_path):
    """live_assets: unmatched/empty script+stylesheet requests continue
    to the real CDN (public static assets missing from the bundle);
    fetches still abort offline."""
    from types import SimpleNamespace
    bundle = _asset_bundle(tmp_path, [(1, 304, b"")])
    calls = []

    class FakeRoute:
        def __init__(self, resource_type, url):
            self.request = SimpleNamespace(method="GET", url=url, headers={},
                                           post_data_buffer=None,
                                           resource_type=resource_type)
        def continue_(self): calls.append("continue")
        def abort(self): calls.append("abort")
        def fulfill(self, **kw): calls.append("fulfill")

    url = "https://cdn.example.com/_next/static/chunks/main.js"
    sess = BrowserReplaySession(bundle, headed=False, live_assets=True)
    sess._handle_route(FakeRoute("script", url))
    assert calls == ["continue"]

    sess2 = BrowserReplaySession(bundle, headed=False, live_assets=False)
    sess2._handle_route(FakeRoute("script", url))
    assert calls == ["continue", "abort"]

    sess._handle_route(FakeRoute("fetch", "https://api.example.com/rpc/nope"))
    assert calls == ["continue", "abort", "abort"]


def test_mitm_addon_strips_conditional_headers(tmp_path):
    """The MITM recorder must strip conditional request headers so the
    upstream returns full 200 bodies instead of 304s that would be
    stored as empty blobs (the cache-gap that emptied loop3's JS)."""
    from types import SimpleNamespace
    from recordweb.recorder.mitm_addon import BundleAddon
    addon = BundleAddon(tmp_path / "mitm.record")
    headers = {"If-None-Match": '"abc"', "If-Modified-Since": "Wed, 01 Jan 2025",
               "Cookie": "a=b"}
    flow = SimpleNamespace(request=SimpleNamespace(
        headers=headers, pretty_host="", path="/", url="https://example.com/x.js"))
    addon.request(flow)
    lowered = {k.lower() for k in headers}
    assert "if-none-match" not in lowered
    assert "if-modified-since" not in lowered
    assert headers.get("Cookie") == "a=b"


def test_browser_replay_clickable_fixture_flow(base_url, tmp_path):
    """Record the fixture with the real recorder, then open the recorded
    page in a fresh browser and click through login/seats/order — all
    requests fulfilled offline from the bundle."""
    pytest.importorskip("playwright")
    from recordweb.recorder.playwright_recorder import RecorderSession
    root = tmp_path / "sess.record"
    with RecorderSession(root, base_url, headed=False, profile_dir=tmp_path / "prof") as rec:
        rec.page.click("#login"); rec.page.wait_for_timeout(500)
        rec.page.click("#seats"); rec.page.wait_for_timeout(500)
        rec.page.click("#order"); rec.page.wait_for_timeout(700)

    with BrowserReplaySession(root, headed=False) as replay:
        page = replay.page
        page.wait_for_function("document.getElementById('login') !== null")
        page.click("#login"); page.wait_for_timeout(600)
        page.click("#seats"); page.wait_for_timeout(600)
        page.click("#order"); page.wait_for_timeout(800)
        out = page.inner_text("#out")
    assert "ORD-918273" in out, out
    assert replay.matcher.served >= 3
