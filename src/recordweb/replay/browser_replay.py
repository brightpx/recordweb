"""Browser replay: serve a recorded bundle inside a real Chromium window
so pages render like the original site and clicks actually navigate.
Every network request is fulfilled from the bundle (offline); requests
with no recorded match are aborted, never sent to the real network.

Matching is smarter than the plain API mock because a real page makes
stateful calls (e.g. get-session before/after login): candidates are
scored by host, cookie agreement, body agreement, query agreement and
forward progression through the recorded timeline.
"""
import json
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import sync_playwright

from recordweb.analyzer.catalog import normalize_path
from recordweb.bundle.reader import Bundle, read_bundle

DROP_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}
VOLATILE_QUERY = {"_rsc", "ts", "timestamp", "_", "nonce", "sig", "signature", "cache", "cb"}


def _parse_cookies(value: str) -> dict:
    out = {}
    for part in (value or "").split(";"):
        part = part.strip()
        if "=" in part:
            n, v = part.split("=", 1)
            out[n.strip()] = v.strip()
    return out


def _match_template(url: str) -> str:
    """Path key for matching. Cloudflare image-resizing URLs embed the
    original image URL after a width/format prefix — key those by the
    original filename so any requested width matches the recording."""
    path = urlsplit(url).path or "/"
    if "/cdn-cgi/image/" in path:
        return "/cdn-image/" + path.rstrip("/").rsplit("/", 1)[-1]
    return normalize_path(url)


def _lower_headers(headers: dict) -> dict:
    return {str(k).lower(): v for k, v in (headers or {}).items()}


def _cors_allow_headers(lower_headers: dict, origin: str | None = None) -> dict:
    """CORS headers that let a localhost page use recorded cross-origin
    API responses (echo the request's origin/method/headers)."""
    return {
        "Access-Control-Allow-Origin": origin or lower_headers.get("origin", "*"),
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": lower_headers.get(
            "access-control-request-method", "GET,POST,PUT,PATCH,DELETE,OPTIONS"),
        "Access-Control-Allow-Headers": lower_headers.get(
            "access-control-request-headers", "Content-Type, Authorization"),
        "Vary": "Origin",
    }


def _set_cookie_to_add(value: str, request_url: str, rewrite_domain: bool = False):
    """Parse a Set-Cookie header value into a Playwright add_cookies dict.

    route.fulfill headers are a dict (one value per name), so multiple
    Set-Cookie headers collapse and session cookies get lost. Setting
    cookies directly via context.add_cookies avoids that; in localhost
    mode the Domain is rewritten to the API host so the browser actually
    sends the cookie on subsequent cross-origin API calls."""
    from email.utils import parsedate_to_datetime
    parts = [p.strip() for p in (value or "").split(";") if p.strip()]
    if not parts or "=" not in parts[0]:
        return None
    name, val = parts[0].split("=", 1)
    cookie = {"name": name.strip(), "value": val.strip(), "path": "/"}
    host = urlsplit(request_url).hostname or ""
    for attr in parts[1:]:
        if "=" in attr:
            k, v = attr.split("=", 1)
            k = k.strip().lower(); v = v.strip()
            if k == "domain":
                cookie["domain"] = v.lstrip(".")
            elif k == "path":
                cookie["path"] = v or "/"
            elif k == "expires":
                try:
                    cookie["expires"] = parsedate_to_datetime(v).timestamp()
                except Exception:
                    pass
            elif k == "samesite":
                cookie["sameSite"] = v.capitalize()
        else:
            flag = attr.strip().lower()
            if flag == "httponly":
                cookie["httpOnly"] = True
            elif flag == "secure":
                cookie["secure"] = True
    if rewrite_domain or "domain" not in cookie:
        cookie["domain"] = host
    return cookie


def _signin_entry(bundle: Bundle):
    for e in bundle.entries():
        req = e.get("request") or {}
        if req.get("method", "").upper() == "POST" and \
                (req.get("url", "").rstrip("/").endswith("/sign-in/email")):
            return e
    return None


def _recorded_account_email(bundle: Bundle) -> str | None:
    """Account email from the recorded sign-in request, if any. Used only
    to seed the site's own step1->step2 handoff (see BrowserReplaySession)."""
    for e in bundle.entries():
        req = e.get("request") or {}
        if req.get("method", "").upper() != "POST":
            continue
        if not (req.get("url", "").rstrip("/").endswith("/sign-in/email")):
            continue
        body = bundle.blob_for(e, "request")
        if not body:
            text = ((req.get("postData") or {}).get("text")) or ""
            body = text.encode()
        try:
            data = json.loads(body)
        except Exception:
            continue
        for key in ("email", "account"):
            value = data.get(key) if isinstance(data, dict) else None
            if isinstance(value, str) and value:
                return value
    return None


_ASSET_RESOURCE_TYPES = {"script", "stylesheet", "image", "font"}


class _Cand:
    __slots__ = ("entry", "template", "host", "cookies", "query", "req_body", "is_html", "is_empty_asset")

    def __init__(self, bundle: Bundle, entry: dict):
        self.entry = entry
        req = entry.get("request") or {}
        parsed = urlsplit(req.get("url", ""))
        self.template = _match_template(req.get("url", ""))
        self.host = parsed.hostname or ""
        headers = {str(h.get("name", "")).lower(): h.get("value", "")
                   for h in (req.get("headers") or [])}
        self.cookies = _parse_cookies(headers.get("cookie", ""))
        self.query = {k: v[0] for k, v in parse_qs(parsed.query).items()
                      if k.lower() not in VOLATILE_QUERY}
        body = bundle.blob_for(entry, "request")
        if body is None:
            text = ((req.get("postData") or {}).get("text"))
            body = text.encode() if text else b""
        self.req_body = body or b""
        resp = entry.get("response") or {}
        mime = ((resp.get("content") or {}).get("mimeType") or "").lower()
        ct = next((str(h.get("value", "")).lower() for h in (resp.get("headers") or [])
                   if str(h.get("name", "")).lower() == "content-type"), "")
        _resp_blob = bundle.blob_for(entry, "response") or b""
        sniff = _resp_blob[:512].lstrip().lower()
        if not sniff:
            sniff = (((resp.get("content") or {}).get("text")) or "").encode()[:512].lstrip().lower()
        self.is_html = (("html" in mime or "html" in ct
                         or sniff.startswith(b"<!doctype") or sniff.startswith(b"<html"))
                        and (len(_resp_blob) > 0 or bool(sniff)))
        # 304s recorded through a warm-cache browser proxy have no body:
        # for static assets that means "content missing", not a real
        # empty file, so such candidates must never be served as assets.
        self.is_empty_asset = (resp.get("status") or 200) == 304 or len(_resp_blob) == 0


class BundleMatcher:
    def __init__(self, bundle):
        self.bundle = bundle if isinstance(bundle, Bundle) else read_bundle(bundle)
        self._cands = [_Cand(self.bundle, e) for e in self.bundle.entries()]
        self.last_seq = 0
        self.served = 0
        self.missed = 0
        self.unmatched: set[str] = set()

    def _score(self, cand: _Cand, host: str, cookies: dict, query: dict, body: bytes) -> int:
        s = 0
        if cand.host == host:
            s += 3
        equal = sum(1 for k, v in cand.cookies.items() if cookies.get(k) == v)
        s += 4 * equal
        # Presence vs absence of cookies is the reliable pre/post-login
        # signal: recorded post-login requests may carry unrelated cookies
        # (analytics etc.) while the replay browser sends the session
        # cookie under different names/hosts — penalising name mismatch
        # would wrongly pick the pre-login response. Bonus for exact
        # name=value pairs above still rewards true cookie continuity.
        if bool(cand.cookies) == bool(cookies):
            s += 3
        else:
            s -= 3
        if cand.req_body and body:
            if cand.req_body == body:
                s += 10
            else:
                try:
                    rec = json.loads(cand.req_body); inc = json.loads(body)
                    s += 5 if (isinstance(rec, dict) and isinstance(inc, dict)
                               and (rec.items() <= inc.items() or inc.items() <= rec.items())) else 0
                except Exception:
                    pass
        elif not cand.req_body and not body:
            s += 1
        if cand.query:
            s += 4 if all(query.get(k) == v for k, v in cand.query.items()) else -3
        s += 2 if cand.entry.get("seq", 0) >= self.last_seq else -2
        return s

    def match(self, method: str, url: str, headers: dict, body: bytes = b"",
              resource_type: str = ""):
        parsed = urlsplit(url)
        template = _match_template(url)
        host = parsed.hostname or ""
        lower = _lower_headers(headers)
        cookies = _parse_cookies(lower.get("cookie", ""))
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()
                 if k.lower() not in VOLATILE_QUERY}
        cands = [c for c in self._cands
                 if (c.entry.get("request") or {}).get("method", "").upper() == method.upper()
                 and c.template == template]
        if resource_type == "document":
            # A document navigation must get a real HTML page. The same path
            # may only exist as an RSC/flight payload (client-side nav in the
            # recording) — serving that renders raw text in the browser.
            html_cands = [c for c in cands if c.is_html]
            if html_cands:
                cands = html_cands
            else:
                # No full HTML document was recorded for this path (hard
                # navigation to a client-routed page). Boot the app shell
                # from another recorded HTML document of the same host
                # instead of showing raw flight text; the app's client
                # router then takes over from the current URL.
                shell = [c for c in self._cands if c.is_html and c.host == host
                         and (c.entry.get("request") or {}).get("method", "").upper() == method.upper()]
                if not shell:
                    shell = [c for c in self._cands if c.is_html
                             and (c.entry.get("request") or {}).get("method", "").upper() == method.upper()]
                if shell:
                    cands = shell
        if resource_type in _ASSET_RESOURCE_TYPES:
            # Never serve an empty-bodied asset (304 cache-gap): it loads
            # "successfully" but executes/renders nothing, silently
            # breaking hydration. Miss instead so live fallbacks apply.
            cands = [c for c in cands if not c.is_empty_asset]
        if not cands:
            self.missed += 1
            self.unmatched.add(urlsplit(url)._replace(query="").geturl())
            return None

        def key(c: _Cand):
            seq = c.entry.get("seq", 0)
            distance = (seq - self.last_seq) if seq >= self.last_seq else 100000 + (self.last_seq - seq)
            return (-self._score(c, host, cookies, query, body or b""), distance)

        chosen = min(cands, key=key)
        self.last_seq = max(self.last_seq, chosen.entry.get("seq", 0))
        self.served += 1
        return chosen.entry

    def serve(self, entry: dict, rewrite_for_localhost: bool = False):
        resp = entry.get("response") or {}
        headers = {}
        for h in (resp.get("headers") or []):
            name = str(h.get("name", ""))
            if name.lower() in DROP_HEADERS:
                continue
            value = str(h.get("value", ""))
            if rewrite_for_localhost and name.lower().startswith("access-control-"):
                # Recorded CORS headers name the original origin; the route
                # handler re-adds correct ones for the localhost origin.
                # Duplicated/mismatched ACAO makes browsers block responses.
                continue
            if rewrite_for_localhost and name.lower() == "set-cookie":
                # A Domain=popmart.com cookie is rejected on a localhost
                # origin; keep the cookie, drop only its Domain attribute.
                value = "; ".join(p.strip() for p in value.split(";")
                                  if not p.strip().lower().startswith("domain="))
            headers[name] = value
        body = self.bundle.blob_for(entry, "response")
        if body is None:
            body = (((resp.get("content") or {}).get("text")) or "").encode()
        if not any(k.lower() == "content-type" for k in headers):
            mime = (resp.get("content") or {}).get("mimeType")
            if mime:
                headers["Content-Type"] = mime
        return resp.get("status") or 200, headers, body


def default_start_url(bundle: Bundle) -> str:
    """First real HTML document in the recording (prefer shallow/root-ish
    paths, then earliest) — never an RSC payload or an API response."""
    html_entries = []
    for e in bundle.entries():
        resp = e.get("response") or {}
        mime = ((resp.get("content") or {}).get("mimeType") or "").lower()
        _resp_blob = bundle.blob_for(e, "response") or b""
        sniff = _resp_blob[:512].lstrip().lower()
        if not sniff:
            sniff = (((resp.get("content") or {}).get("text")) or "").encode()[:512].lstrip().lower()
        if (("html" in mime or sniff.startswith(b"<!doctype") or sniff.startswith(b"<html"))
                and (len(_resp_blob) > 0 or bool(sniff))):
            url = (e.get("request") or {}).get("url", "")
            last_segment = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
            if "." in last_segment:
                continue  # files like /inner.html, downloads — not app pages
            depth = len([s for s in urlsplit(url).path.split("/") if s])
            html_entries.append((depth, e.get("seq", 0), url, urlsplit(url).hostname or ""))
    if html_entries:
        # Restrict to the bundle's main host (most entries overall) so a
        # shallow third-party page (e.g. Chrome's /downloads) can't win.
        from collections import Counter
        host_counts = Counter(urlsplit((e.get("request") or {}).get("url", "")).hostname
                              for e in bundle.entries())
        best_host = max({h for *_x, h in html_entries},
                        key=lambda h: (host_counts.get(h, 0), -min(s for _d, s, _u, hh in html_entries if hh == h)))
        html_entries = [x for x in html_entries if x[3] == best_host]
        html_entries.sort()
        return html_entries[0][2]
    for e in bundle.entries():
        if (e.get("resourceType") or "").lower() == "document":
            return (e.get("request") or {}).get("url", "")
    entries = bundle.entries()
    return (entries[0].get("request") or {}).get("url", "about:blank") if entries else "about:blank"


class BrowserReplaySession:
    """Headed/headless Chromium whose every request is fulfilled from a
    bundle via route interception. The user sees and clicks the real
    recorded page; nothing reaches the network."""

    def __init__(self, bundle_root, start_url: str | None = None, headed: bool = True,
                 localhost_port: int | None = 8766, seed_account: bool = True,
                 intercept: bool = True, live_images: bool = False,
                 live_assets: bool = False):
        self.seed_account = seed_account
        self.intercept = intercept
        self.live_images = live_images
        self.live_assets = live_assets
        self.click_results = []
        self.bundle = bundle_root if isinstance(bundle_root, Bundle) else read_bundle(bundle_root)
        self.matcher = BundleMatcher(self.bundle)
        self.start_url = start_url or default_start_url(self.bundle)
        self.headed = headed
        self.localhost_port = localhost_port
        self._context = None
        self._seed_email = _recorded_account_email(self.bundle) if seed_account else None
        if seed_account:
            # Prime the matcher timeline to just before the recorded
            # sign-in, and carry account=<email> in the start URL — the
            # same handoff state the original step1->step2 navigation had.
            # Without this, fresh-session get-session calls resolve to the
            # pre-login (empty) session and the app never unlocks login.
            signin = _signin_entry(self.bundle)
            if signin is not None:
                self.matcher.last_seq = max(self.matcher.last_seq,
                                            int(signin.get("seq") or 0) - 1)
            if self._seed_email and "/authenticate" in urlsplit(self.start_url).path:
                parsed = urlsplit(self.start_url)
                qs = dict(parse_qsl(parsed.query))
                if "account" not in qs:
                    qs["account"] = self._seed_email
                    self.start_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                                                 urlencode(qs), parsed.fragment))
        if localhost_port:
            # Serve under a localhost origin (address bar shows 127.0.0.1);
            # route interception still fulfills every recorded host.
            parsed = urlsplit(self.start_url)
            if parsed.scheme in ("http", "https"):
                path = parsed.path or "/"
                query = f"?{parsed.query}" if parsed.query else ""
                self.start_url = f"http://127.0.0.1:{localhost_port}{path}{query}"
        self._pw = None
        self.browser = None
        self.page = None

    def start(self):
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(headless=not self.headed)
        context = self.browser.new_context(viewport={"width": 1280, "height": 900})
        self._context = context
        if self.intercept:
            context.route("**/*", self._handle_route)
        if self.seed_account:
            # POP MART's login is two steps: step 1 (enter email) stores the
            # account in sessionStorage['popmart.web.pendingAssistCode'];
            # step 2 (authenticate, the page recorded as a full document)
            # reads it to unlock the password field. A fresh replay browser
            # has no such entry, so the page is a dead end. Seed exactly
            # that handoff value from the recorded sign-in request.
            email = self._seed_email or _recorded_account_email(self.bundle)
            if email:
                context.add_init_script(
                    "try{sessionStorage.setItem('popmart.web.pendingAssistCode',"
                    + json.dumps(email) + ")}catch(e){}")
        if self.intercept:
            try:
                context.route_web_socket("**/*", lambda ws: ws.close())
            except Exception:
                pass
        self.page = context.new_page()
        try:
            self.page.goto(self.start_url, wait_until="load", timeout=30000)
        except Exception:
            pass  # page may still be usable; user can navigate manually
        return self

    def _handle_route(self, route):
        req = route.request
        if req.url.startswith(("data:", "blob:", "about:")):
            route.continue_()
            return
        lower = _lower_headers(req.headers)
        origin = lower.get("origin")
        if self.localhost_port is not None and req.method.upper() == "OPTIONS" and origin:
            # Synthesize CORS preflight locally: recorded responses name the
            # original origin and lack allow-headers for localhost, which
            # would block the actual cross-origin API request in-browser.
            route.fulfill(status=204, headers=_cors_allow_headers(lower, origin), body=b"")
            return
        entry = self.matcher.match(req.method, req.url, req.headers,
                                    req.post_data_buffer or b"",
                                    resource_type=req.resource_type)
        if entry is None:
            rtype = getattr(req, "resource_type", "")
            if (self.live_images and rtype == "image") or \
                    (self.live_assets and rtype in ("script", "stylesheet")):
                route.continue_()  # public CDN asset missing from recording (cache gap)
            else:
                route.abort()
            return
        status, headers, body = self.matcher.serve(
            entry, rewrite_for_localhost=self.localhost_port is not None)
        if self.localhost_port is not None and origin:
            headers.update(_cors_allow_headers(lower, origin))
        # fulfill() headers are a dict (duplicates collapse), so Set-Cookie
        # from the recorded response can lose the session cookie. Set the
        # cookies directly on the context instead and drop them from the
        # fulfilled headers.
        if self._context is not None:
            cookies = [_set_cookie_to_add(str(h.get("value", "")), req.url,
                                          rewrite_domain=self.localhost_port is not None)
                       for h in ((entry.get("response") or {}).get("headers") or [])
                       if str(h.get("name", "")).lower() == "set-cookie"]
            cookies = [c for c in cookies if c]
            if cookies:
                try:
                    self._context.add_cookies(cookies)
                    headers = {k: v for k, v in headers.items() if k.lower() != "set-cookie"}
                except Exception:
                    pass  # keep Set-Cookie in fulfilled response as fallback
        try:
            route.fulfill(status=status, headers=headers, body=body)
        except Exception:
            route.abort()

    def play_clicks(self, speed: float = 1.0):
        """Play back this bundle's clicks.jsonl on the open page with a
        visible cursor (recorded clicks -> selector/coordinate clicks)."""
        clicks = self.bundle.jsonl("clicks.jsonl")
        if not clicks:
            self.click_results = []
            return self.click_results
        from recordweb.replay.click_player import ClickPlayer
        self.click_results = ClickPlayer(self.page, clicks, speed=speed).play()
        return self.click_results

    def wait_until_closed(self, stop_file=None):
        while self.page is not None and not self.page.is_closed():
            if stop_file is not None and Path(stop_file).exists():
                break
            try:
                self.page.wait_for_timeout(500)
            except Exception:
                break  # browser closed/killed externally (TargetClosedError)

    def stop(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        if self._pw:
            try:
                self._pw.stop()
            except Exception:
                pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False
