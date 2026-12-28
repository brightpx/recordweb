import uuid
from urllib.parse import urlsplit

from ._common import effective, headers_for, is_textual


def to_postman(bundle, redacted=True) -> dict:
    items = []
    for e in bundle.entries():
        view, req_bytes, _ = effective(e, redacted, bundle.blobs.get)
        req = view.get("request") or {}
        parts = urlsplit(req.get("url", ""))
        item = {
            "name": f"{req.get('method')} {req.get('url')}",
            "request": {
                "method": req.get("method", "GET"),
                "header": [{"key": k, "value": v} for k, v in headers_for(view)],
                "url": {"raw": req.get("url", ""),
                        "protocol": parts.scheme or "https",
                        "host": (parts.hostname or "").split("."),
                        **({"port": parts.port} if parts.port else {})},
            },
        }
        if view.get("truncated"):
            item["request"]["description"] = "WARNING: recorded truncated (missing body parts)"
        if req_bytes:
            mime = (req.get("postData") or {}).get("mimeType", "")
            if is_textual(mime, req_bytes):
                item["request"]["body"] = {
                    "mode": "raw",
                    "raw": req_bytes.decode("utf-8", "replace"),
                    "options": {"raw": {"language": "json" if "json" in mime else "text"}},
                }
            else:
                fname = f"entry-{view.get('seq')}.bin"
                item["request"]["body"] = {"mode": "file", "file": {"src": fname}}
                item["request"]["description"] = (
                    (item["request"].get("description", "") + " ").strip()
                    + f"Binary body stored separately as {fname} in the bundle blobs.")
        items.append(item)
    return {
        "info": {"_postman_id": str(uuid.uuid4()), "name": "recordweb-session",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "item": items,
    }
