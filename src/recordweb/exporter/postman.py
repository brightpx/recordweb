import uuid

from ._common import effective, headers_for, is_textual


def to_postman(bundle, redacted=True) -> dict:
    items = []
    for e in bundle.entries():
        view, req_bytes, _ = effective(e, redacted, bundle.blobs.get)
        req = view.get("request") or {}
        item = {
            "name": f"{req.get('method')} {req.get('url')}",
            "request": {
                "method": req.get("method", "GET"),
                "header": [{"key": k, "value": v} for k, v in headers_for(view)],
                "url": {"raw": req.get("url", ""), "protocol": "https",
                        "host": [(view.get("request") or {}).get("url", "").split("://")[-1].split("/")[0]]},
            },
        }
        if req_bytes:
            mime = (req.get("postData") or {}).get("mimeType", "")
            if is_textual(mime, req_bytes):
                item["request"]["body"] = {
                    "mode": "raw",
                    "raw": req_bytes.decode("utf-8", "replace"),
                    "options": {"raw": {"language": "json" if "json" in mime else "text"}},
                }
        items.append(item)
    return {
        "info": {"_postman_id": str(uuid.uuid4()), "name": "recordweb-session",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "item": items,
    }
