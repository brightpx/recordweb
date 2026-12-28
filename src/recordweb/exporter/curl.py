import base64
import shlex

from ._common import effective, headers_for, is_textual


def to_curl(entry, redacted=False, blob_resolver=None, bundle=None) -> str:
    if bundle is not None and blob_resolver is None:
        blob_resolver = bundle.blobs.get
    view, req_bytes, _ = effective(entry, redacted, blob_resolver)
    req = view.get("request") or {}
    prefix = ""
    if view.get("truncated"):
        prefix = "# WARNING: this entry was recorded truncated (missing body parts)\n"
    parts = [f"curl -X {req.get('method', 'GET')} {shlex.quote(req.get('url', ''))}"]
    for name, value in headers_for(view):
        parts.append(f"  -H {shlex.quote(f'{name}: {value}')}")
    if req_bytes:
        mime = (req.get("postData") or {}).get("mimeType", "")
        if is_textual(mime, req_bytes):
            parts.append(f"  --data-raw {shlex.quote(req_bytes.decode('utf-8', 'replace'))}")
        else:
            b64 = base64.b64encode(req_bytes).decode()
            parts = [f"printf %s {shlex.quote(b64)} | base64 -d | " + parts[0]] + parts[1:]
            parts.append("  --data-binary @-")
    return prefix + " \\\n".join(parts)
