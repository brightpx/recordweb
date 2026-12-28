"""Shared view of an entry for exporters: redaction + blob resolution."""
from recordweb.analyzer.redact import redact_bytes, redact_entry

SKIP_HEADERS = {"host", "content-length", "connection"}


def effective(entry, redacted=False, blob_resolver=None):
    view = redact_entry(entry) if redacted else entry
    req = view.get("request") or {}
    pd = req.get("postData") or {}
    req_bytes = _resolve(pd, blob_resolver)
    if req_bytes is not None and redacted:
        req_bytes = redact_bytes(req_bytes, pd.get("mimeType", ""))
    resp = view.get("response") or {}
    content = resp.get("content") or {}
    resp_bytes = _resolve(content, blob_resolver)
    if resp_bytes is not None and redacted:
        resp_bytes = redact_bytes(resp_bytes, content.get("mimeType", ""))
    return view, req_bytes, resp_bytes


def _resolve(node, resolver):
    h = (node or {}).get("blobHash")
    if h and resolver:
        try:
            return resolver(h)
        except Exception:
            return None
    t = (node or {}).get("text")
    return t.encode() if isinstance(t, str) else None


def headers_for(entry, node_key="request"):
    node = entry.get(node_key) or {}
    return [(h.get("name"), h.get("value", "")) for h in (node.get("headers") or [])
            if str(h.get("name", "")).lower() not in SKIP_HEADERS]


def is_textual(mime: str, data: bytes | None) -> bool:
    if data is None:
        return False
    mime = (mime or "").lower()
    if mime.startswith(("text/", "application/json", "application/javascript",
                        "application/x-www-form", "application/xml", "image/svg")):
        return True
    try:
        data.decode("utf-8")
        return b"\x00" not in data
    except Exception:
        return False
