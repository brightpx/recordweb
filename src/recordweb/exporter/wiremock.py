import base64
import re

from recordweb.analyzer.catalog import normalize_path
from ._common import effective, is_textual
from urllib.parse import urlsplit


def to_wiremock(bundle, redacted=True) -> list[dict]:
    mappings = []
    for e in bundle.entries():
        view, _, resp_bytes = effective(e, redacted, bundle.blobs.get)
        req = view.get("request") or {}
        resp = view.get("response") or {}
        template = normalize_path(req.get("url", ""))
        pattern = re.sub(r"\{id\}", "[^/]+", re.escape(template))
        mapping = {
            "request": {"method": req.get("method", "GET"), "urlPattern": f"^{pattern}$"},
            "response": {"status": resp.get("status") or 200,
                         "headers": {h["name"]: h["value"] for h in (resp.get("headers") or [])
                                     if h.get("name", "").lower() not in ("content-encoding", "content-length")}},
        }
        if view.get("truncated"):
            mapping["response"]["_comment"] = "WARNING: recorded truncated (missing body parts)"
        if resp_bytes:
            mime = (resp.get("content") or {}).get("mimeType", "")
            if is_textual(mime, resp_bytes):
                mapping["response"]["body"] = resp_bytes.decode("utf-8", "replace")
            else:
                mapping["response"]["base64Body"] = base64.b64encode(resp_bytes).decode()
        mappings.append(mapping)
    return mappings
