"""One dispatch used by both the web UI and the CLI."""
import base64
import io
import json
import zipfile

from recordweb.analyzer.catalog import build_catalog
from recordweb.analyzer.variables import find_variables
from ._common import is_textual
from .curl import to_curl
from .js_code import to_js
from .openapi import to_openapi
from .postman import to_postman
from .python_code import to_python
from .wiremock import to_wiremock


def _strip_variable_values(variables):
    return [{k: v for k, v in var.items() if k != "value"} for var in variables]


def catalog_dict(bundle) -> dict:
    return {**build_catalog(bundle), "variables": _strip_variable_values(find_variables(bundle))}


def _har(bundle, redacted: bool) -> dict:
    from recordweb.analyzer.redact import redact_entry
    out = []
    for e in bundle.entries():
        view = redact_entry(e) if redacted else e
        entry = {"startedDateTime": view.get("startedDateTime"),
                 "time": view.get("duration_ms") or 0,
                 "request": view.get("request") or {},
                 "response": view.get("response") or {}}
        for which, node in (("request", (entry["request"].get("postData") or {})),
                            ("response", (entry["response"].get("content") or {}))):
            data = bundle.blob_for(e, which)
            if data is not None:
                if is_textual(node.get("mimeType", ""), data):
                    node["text"] = data.decode("utf-8", "replace")
                    node.pop("encoding", None)
                else:
                    node["text"] = base64.b64encode(data).decode()
                    node["encoding"] = "base64"
                node["size"] = len(data)
            if redacted and node.get("text") and node.get("encoding") != "base64":
                from recordweb.analyzer.redact import redact_text
                node["text"] = redact_text(node["text"], node.get("mimeType", ""))
        out.append(entry)
    return {"log": {"version": "1.2",
                    "creator": {"name": "recordweb", "version": "0.1.0"},
                    "entries": out}}


def render_export(bundle, fmt: str, seq: int | None = None, redacted: bool = True):
    """Return (bytes, media_type, filename)."""
    fmt = fmt.lower()
    if fmt == "catalog":
        return json.dumps(catalog_dict(bundle), ensure_ascii=False, indent=2).encode(), "application/json", "catalog.json"
    if fmt == "har":
        return json.dumps(_har(bundle, redacted), ensure_ascii=False).encode(), "application/json", "session.har"
    if fmt == "zip":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(bundle.root.rglob("*")):
                if p.is_file() and "STOP" not in p.name:
                    z.write(p, f"{bundle.root.name}/{p.relative_to(bundle.root)}")
        return buf.getvalue(), "application/zip", f"{bundle.root.name}.zip"
    if fmt in ("postman", "openapi", "wiremock"):
        data = {"postman": lambda: to_postman(bundle, redacted=redacted),
                "openapi": lambda: to_openapi(bundle, redacted=redacted),
                "wiremock": lambda: to_wiremock(bundle, redacted=redacted)}[fmt]()
        return json.dumps(data, ensure_ascii=False, indent=2).encode(), "application/json", f"export.{fmt}.json"
    if fmt in ("curl", "python", "js"):
        if seq is None:
            raise ValueError("seq is required for curl/python/js export")
        entry = next((e for e in bundle.entries() if e.get("seq") == seq), None)
        if entry is None:
            raise KeyError(f"no entry with seq={seq}")
        fn = {"curl": to_curl, "python": to_python, "js": to_js}[fmt]
        text = fn(entry, redacted=redacted, bundle=bundle)
        ext = {"curl": "sh", "python": "py", "js": "js"}[fmt]
        return text.encode(), "text/plain; charset=utf-8", f"entry-{seq}.{ext}"
    raise ValueError(f"unknown export format: {fmt}")
