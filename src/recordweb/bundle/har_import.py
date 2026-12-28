"""Convert external HAR 1.2 files into normalized bundle entries."""
import base64
import json
import uuid
from pathlib import Path

from .reader import read_bundle
from .writer import BundleWriter


def _decode_content(content: dict):
    text = content.get("text")
    if text is None:
        return None
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text)
        except Exception:
            return None
    return text.encode("utf-8", errors="surrogatepass") if isinstance(text, str) else bytes(text)


def har_to_entries(har: dict):
    entries, bodies = [], []
    for i, e in enumerate(har.get("log", {}).get("entries", []), start=1):
        req = dict(e.get("request") or {})
        resp = dict(e.get("response") or {})
        content = dict(resp.get("content") or {})
        resp_body = _decode_content(content)
        pd = req.get("postData")
        req_body = pd.get("text") if pd else None
        req_bytes = req_body.encode("utf-8") if isinstance(req_body, str) else None
        cookies = []
        for h in req.get("headers") or []:
            if h.get("name", "").lower() == "cookie":
                for part in h.get("value", "").split(";"):
                    part = part.strip()
                    if "=" in part:
                        n, v = part.split("=", 1)
                        cookies.append({"name": n.strip(), "value": v.strip()})
        # Truncated = we know a body should exist but have no bytes for it.
        # size==0 with no text is a legit empty body; missing text with
        # unknown/nonzero size = truncated. Same logic for the request side.
        resp_trunc = resp_body is None and content.get("size", 0) != 0
        req_trunc = bool(pd) and req_bytes is None and (pd.get("text") is None)
        entries.append({
            "id": str(uuid.uuid4()),
            "seq": i,
            "startedDateTime": e.get("startedDateTime"),
            "duration_ms": e.get("time"),
            "request": {
                "method": req.get("method"), "url": req.get("url"),
                "httpVersion": req.get("httpVersion", ""),
                "headers": req.get("headers") or [],
                "cookies": cookies,
                "queryString": req.get("queryString") or [],
                "postData": ({"mimeType": pd.get("mimeType", ""), "text": pd.get("text")}
                             if pd else None),
            },
            "response": {
                "status": resp.get("status"), "statusText": resp.get("statusText", ""),
                "httpVersion": resp.get("httpVersion", ""),
                "headers": resp.get("headers") or [],
                "cookies": resp.get("cookies") or [],
                "content": {"mimeType": content.get("mimeType", ""),
                            "size": len(resp_body) if resp_body is not None else content.get("size", 0)},
                "redirectURL": resp.get("redirectURL", ""),
            },
            "serverIPAddress": e.get("serverIPAddress", ""),
            "resourceType": e.get("_resourceType") or e.get("resourceType") or "",
            "fromServiceWorker": bool(e.get("_fromServiceWorker", False)),
            "truncated": bool(resp_trunc or req_trunc),
        })
        bodies.append({"request": req_bytes, "response": resp_body})
    return entries, bodies


def import_har(har_path, out_root, meta: dict | None = None):
    har = json.loads(Path(har_path).read_text(encoding="utf-8"))
    entries, bodies = har_to_entries(har)
    w = BundleWriter(Path(out_root), meta=meta or {"source": "har-import", "start_url": ""})
    for e, b in zip(entries, bodies):
        w.append_entry(e, req_body=b["request"], resp_body=b["response"])
    w.finalize()
    return read_bundle(out_root)
