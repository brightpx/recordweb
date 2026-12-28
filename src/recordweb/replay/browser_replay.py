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
from urllib.parse import parse_qs, urlsplit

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


def _lower_headers(headers: dict) -> dict:
    return {str(k).lower(): v for k, v in (headers or {}).items()}


class _Cand:
    __slots__ = ("entry", "template", "host", "cookies", "query", "req_body", "is_html")

    def __init__(self, bundle: Bundle, entry: dict):
        self.entry = entry
        req = entry.get("request") or {}
        parsed = urlsplit(req.get("url", ""))
        self.template = normalize_path(req.get("url", ""))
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
        sniff = (bundle.blob_for(entry, "response") or b"")[:512].lstrip().lower()
        if not sniff:
            sniff = (((resp.get("content") or {}).get("text")) or "").encode()[:512].lstrip().lower()
        self.is_html = ("html" in mime or "html" in ct
                        or sniff.startswith(b"<!doctype") or sniff.startswith(b"<html"))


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
        if cand.cookies and cookies and equal == 0:
            s -= 4
        if not cand.cookies and not cookies:
            s += 1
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
        template = normalize_path(url)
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
        sniff = (bundle.blob_for(e, "response") or b"")[:512].lstrip().lower()
        if not sniff:
            sniff = (((resp.get("content") or {}).get("text")) or "").encode()[:512].lstrip().lower()
        if "html" in mime or sniff.startswith(b"<!doctype") or sniff.startswith(b"<html"):
            url = (e.get("request") or {}).get("url", "")
            depth = len([s for s in urlsplit(url).path.split("/") if s])
            html_entries.append((depth, e.get("seq", 0), url))
    if html_entries:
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
                 localhost_port: int | None = 8766):
        self.bundle = bundle_root if isinstance(bundle_root, Bundle) else read_bundle(bundle_root)
        self.matcher = BundleMatcher(self.bundle)
        self.start_url = start_url or default_start_url(self.bundle)
        self.headed = headed
        self.localhost_port = localhost_port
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
        context.route("**/*", self._handle_route)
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
        entry = self.matcher.match(req.method, req.url, req.headers,
                                    req.post_data_buffer or b"",
                                    resource_type=req.resource_type)
        if entry is None:
            route.abort()
            return
        status, headers, body = self.matcher.serve(
            entry, rewrite_for_localhost=self.localhost_port is not None)
        if self.localhost_port is not None:
            # Cross-origin (absolute recorded URLs) calls from the localhost
            # page need CORS permission the recorded response never granted.
            origin = _lower_headers(req.headers).get("origin")
            if origin:
                headers["Access-Control-Allow-Origin"] = origin
                headers["Access-Control-Allow-Credentials"] = "true"
                headers["Vary"] = "Origin"
        try:
            route.fulfill(status=status, headers=headers, body=body)
        except Exception:
            route.abort()

    def wait_until_closed(self):
        while self.page is not None and not self.page.is_closed():
            self.page.wait_for_timeout(500)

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
