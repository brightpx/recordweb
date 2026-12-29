"""mitmproxy addon: capture flows into the same bundle format as the
Playwright recorder (Phase 2 mode: record any browser/app via proxy).

Usage via CLI: `recordweb mitm --bundle recordings/x.record --listen-port 8080`
then point the browser at 127.0.0.1:8080 and install mitmproxy's CA cert.
This module duck-types flows, so conversion logic is testable without
mitmproxy installed; the addon hooks use mitmproxy's API when present.
"""
import base64
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from recordweb.bundle.writer import BundleWriter, existing_max_seq
from recordweb.recorder.cookies import harvest_from_entries, write_cookies


def _headers(headers) -> list[dict]:
    try:
        items = list(headers.items())  # mitmproxy Headers: preserves duplicates
    except Exception:
        try:
            items = list(headers)
        except Exception:
            items = []
    out = []
    for k, v in items:
        out.append({"name": str(k), "value": str(v)})
    return out


def _cookies(headers_list) -> list[dict]:
    out = []
    for h in headers_list:
        if h["name"].lower() == "cookie":
            for part in h["value"].split(";"):
                part = part.strip()
                if "=" in part:
                    n, v = part.split("=", 1)
                    out.append({"name": n.strip(), "value": v.strip()})
    return out


def flow_to_entry(flow, seq: int):
    req = flow.request
    resp = getattr(flow, "response", None)
    req_headers = _headers(req.headers)
    req_body = getattr(req, "content", None) or b""
    mime = next((h["value"] for h in req_headers if h["name"].lower() == "content-type"), "")
    pd = None
    if req_body:
        pd = {"mimeType": mime,
              "text": req_body.decode("utf-8", "replace")
              if mime.startswith(("text/", "application/json", "application/x-www-form")) else None}
    entry = {
        "id": str(uuid.uuid4()), "seq": seq,
        "startedDateTime": datetime.fromtimestamp(
            getattr(req, "timestamp_start", 0) or datetime.now(timezone.utc).timestamp(),
            tz=timezone.utc).isoformat(),
        "request": {"method": req.method, "url": req.url, "httpVersion": "",
                    "headers": req_headers, "cookies": _cookies(req_headers),
                    "queryString": [{"name": k, "value": v}
                                     for k, v in parse_qsl(urlsplit(req.url).query)],
                    "postData": pd},
        "resourceType": "", "pageId": "", "fromServiceWorker": False,
    }
    resp_body = None
    if resp is not None:
        resp_headers = _headers(resp.headers)
        resp_body = getattr(resp, "content", None) or b""
        rmime = next((h["value"] for h in resp_headers if h["name"].lower() == "content-type"), "")
        entry["response"] = {
            "status": resp.status_code, "statusText": getattr(resp, "reason", "") or "",
            "httpVersion": "", "headers": resp_headers, "cookies": [],
            "redirectURL": next((h["value"] for h in resp_headers if h["name"].lower() == "location"), ""),
            "content": {"mimeType": rmime.split(";")[0].strip(), "size": len(resp_body)}}
        entry["truncated"] = False
    else:
        entry["response"] = None
        entry["truncated"] = True
    return entry, (req_body or None), resp_body


def inject_collector(content: bytes, script: bytes) -> bytes:
    """Insert the click-collector script before </body> (once only)."""
    if b"__rwInstalled" in content or b"recordweb.invalid" in content:
        return content
    tag = b"<script>" + script + b"</script>"
    m = re.search(rb"</body\s*>", content, re.IGNORECASE)
    if m:
        return content[:m.start()] + tag + content[m.start():]
    return content + tag


class BundleAddon:
    """mitmproxy addon hooks (loaded with `mitmdump -s mitm_addon.py`)."""

    def __init__(self, bundle_dir=None):
        bundle_dir = bundle_dir or os.environ.get("RW_BUNDLE", "recordings/mitm.record")
        self.writer = BundleWriter(Path(bundle_dir), meta={
            "start_url": "", "source": "mitmproxy",
            "started_at": datetime.now(timezone.utc).isoformat()})
        # Resume numbering when continuing an existing bundle (e.g. after
        # stopping and restarting the proxy) instead of colliding at seq 1.
        self._seq = existing_max_seq(Path(bundle_dir))
        self.click_mode = os.environ.get("RW_CLICK_MODE") == "1"
        self._start_mono = time.monotonic()
        self._collector_cache = None
        self._beacon_port = 18765
        self._beacon_server = None
        self._click_seq = 0
        self._jar: dict[tuple, dict] = {}  # (name, domain, path) -> cookie dict
        _clicks = Path(bundle_dir) / "clicks.jsonl"
        if _clicks.exists():
            for _line in _clicks.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    self._click_seq = max(self._click_seq, int(json.loads(_line).get("seq") or 0))
                except Exception:
                    continue

        if self.click_mode:
            try:
                self._beacon_port = int(os.environ.get("RW_BEACON_PORT", "18765"))
            except Exception:
                pass
            self._start_beacon_server()

    def _harvest_entry(self, entry):
        """Fold this flow's cookies (request Cookie + response Set-Cookie)
        into the jar and write cookies.json through on any change, so a
        crash still leaves the latest session cookies in the bundle."""
        changed = False
        for c in harvest_from_entries([entry]):
            k = (c.get("name", ""), c.get("domain", ""), c.get("path", "/"))
            if self._jar.get(k) != c:
                self._jar[k] = c
                changed = True
        if changed:
            try:
                write_cookies(self.writer.root, sorted(
                    self._jar.values(),
                    key=lambda c: (c.get("domain", ""), c.get("name", ""), c.get("path", ""))))
            except Exception:
                pass

    def _record_click(self, payload):
        if not isinstance(payload, dict):
            return
        self._click_seq += 1
        row = {k: v for k, v in payload.items() if k != "t"}
        row["seq"] = self._click_seq
        row["t_offset_ms"] = int((time.monotonic() - self._start_mono) * 1000)
        self.writer.append_jsonl("clicks.jsonl", row)

    def _start_beacon_server(self):
        """Loopback receiver for collector beacons. HTTPS pages may fetch
        http://127.0.0.1 (potentially trustworthy) and Chrome bypasses the
        proxy for loopback, so clicks never touch the network. CORS/PNA
        headers let the public-origin page fetch it."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        addon = self

        class Handler(BaseHTTPRequestHandler):
            def _cors(self):
                origin = self.headers.get("Origin", "*")
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers",
                                 self.headers.get("Access-Control-Request-Headers", "Content-Type"))

            def do_OPTIONS(self):
                self.send_response(204); self._cors()
                self.send_header("Content-Length", "0"); self.end_headers()

            def do_POST(self):
                if not self.path.startswith("/clicks"):
                    self.send_response(404); self.end_headers(); return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    addon._record_click(json.loads(raw or b"{}"))
                except Exception:
                    pass
                self.send_response(204); self._cors()
                self.send_header("Content-Length", "0"); self.end_headers()

            def log_message(self, *args):
                pass

        try:
            self._beacon_server = ThreadingHTTPServer(("127.0.0.1", self._beacon_port), Handler)
            threading.Thread(target=self._beacon_server.serve_forever, daemon=True).start()
        except Exception:
            self._beacon_server = None

    def _collector_bytes(self) -> bytes:
        if self._collector_cache is None:
            src = Path(__file__).with_name("collector.js").read_text(encoding="utf-8")
            prefix = ("window.__rwClickOptions={transport:'beacon',beacon_url:"
                      "'http://127.0.0.1:%d/clicks'};" % self._beacon_port)
            self._collector_cache = (prefix + src).encode()
        return self._collector_cache

    def handle_click_beacon(self, flow) -> bool:
        """Collector beacons arrive at recordweb.invalid/clicks — write to
        clicks.jsonl and answer locally without forwarding anywhere."""
        req = flow.request
        if getattr(req, "pretty_host", "") != "recordweb.invalid":
            return False
        if not getattr(req, "path", "").startswith("/clicks"):
            return False
        try:
            payload = json.loads(getattr(req, "content", b"") or b"{}")
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        self._record_click(payload)
        try:
            from mitmproxy import http as _http
            flow.response = _http.Response.make(204)
        except Exception:
            pass
        return True

    def request(self, flow):
        # Force full 200 responses so the bundle stores complete bodies:
        # conditional headers make upstreams answer 304 to a warm-cache
        # browser, which would be recorded as empty blobs (JS/CSS/images
        # missing -> replay pages that never hydrate).
        try:
            hdrs = flow.request.headers
            for _k in list(hdrs.keys()):
                if str(_k).lower() in ("if-none-match", "if-modified-since", "if-range"):
                    del hdrs[_k]
        except Exception:
            pass
        if self.click_mode:
            try:
                self.handle_click_beacon(flow)
            except Exception:
                pass

    def _next(self):
        self._seq += 1
        return self._seq

    def response(self, flow):
        try:
            entry, req_body, resp_body = flow_to_entry(flow, self._next())
            self.writer.append_entry(entry, req_body=req_body, resp_body=resp_body)
            try:
                self._harvest_entry(entry)
            except Exception:
                pass
            # Click Mode: inject collector into the live response (the
            # stored entry above keeps the original body). Best-effort only.
            if self.click_mode and resp_body:
                mime = ((entry.get("response") or {}).get("content") or {}).get("mimeType", "")
                if "html" in mime:
                    injected = inject_collector(resp_body, self._collector_bytes())
                    if injected != resp_body:
                        flow.response.content = injected
                        try:
                            if "content-length" in flow.response.headers:
                                flow.response.headers["content-length"] = str(len(injected))
                        except Exception:
                            pass
                        # Many sites (e.g. POP MART) send CSP that blocks
                        # inline injected scripts and the beacon fetch.
                        # Strip it for this recorded browser only.
                        for _h in ("content-security-policy",
                                   "content-security-policy-report-only"):
                            try:
                                if _h in flow.response.headers:
                                    del flow.response.headers[_h]
                            except Exception:
                                pass
        except Exception as exc:  # never break the proxied user flow
            self.writer.append_jsonl("errors.jsonl", {"error": str(exc)})

    def websocket_message(self, flow):
        try:
            msg = flow.websocket.messages[-1]
            row = {"url": flow.request.url,
                   "direction": "sent" if msg.from_client else "received",
                   "t": datetime.now(timezone.utc).isoformat()}
            content = msg.content
            if isinstance(content, (bytes, bytearray)):
                row["payload_b64"] = base64.b64encode(bytes(content)).decode()
                row["payload_encoding"] = "base64"
            else:
                row["payload"] = str(content)
            self.writer.append_jsonl("ws.jsonl", row)
        except Exception:
            pass

    def done(self):
        if getattr(self, "_jar", None):
            try:
                write_cookies(self.writer.root, sorted(
                    self._jar.values(),
                    key=lambda c: (c.get("domain", ""), c.get("name", ""), c.get("path", ""))))
            except Exception:
                pass
        if self._beacon_server is not None:
            try:
                self._beacon_server.shutdown()
            except Exception:
                pass
        self.writer.finalize()


# Only self-register when launched by our CLI (RW_BUNDLE set); merely
# importing this module (e.g. in tests) must not create a bundle dir.
addons = [BundleAddon()] if os.environ.get("RW_BUNDLE") else []
