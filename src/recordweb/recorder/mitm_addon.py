"""mitmproxy addon: capture flows into the same bundle format as the
Playwright recorder (Phase 2 mode: record any browser/app via proxy).

Usage via CLI: `recordweb mitm --bundle recordings/x.record --listen-port 8080`
then point the browser at 127.0.0.1:8080 and install mitmproxy's CA cert.
This module duck-types flows, so conversion logic is testable without
mitmproxy installed; the addon hooks use mitmproxy's API when present.
"""
import base64
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from recordweb.bundle.writer import BundleWriter, existing_max_seq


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

    def _next(self):
        self._seq += 1
        return self._seq

    def response(self, flow):
        try:
            entry, req_body, resp_body = flow_to_entry(flow, self._next())
            self.writer.append_entry(entry, req_body=req_body, resp_body=resp_body)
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
        self.writer.finalize()


# Only self-register when launched by our CLI (RW_BUNDLE set); merely
# importing this module (e.g. in tests) must not create a bundle dir.
addons = [BundleAddon()] if os.environ.get("RW_BUNDLE") else []
