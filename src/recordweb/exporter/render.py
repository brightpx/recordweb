"""One dispatch used by both the web UI and the CLI."""
import base64
import io
import json
import tempfile
import zipfile
from pathlib import Path

from recordweb.analyzer.catalog import build_catalog
from recordweb.analyzer.redact import redact_bytes, redact_entry, redact_text
from recordweb.analyzer.variables import find_variables
from recordweb.bundle.writer import BundleWriter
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
        import copy as _copy
        view = redact_entry(e) if redacted else _copy.deepcopy(e)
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
                elif redacted:
                    # Never emit binary bodies in a "redacted" HAR: bytes we
                    # cannot inspect may contain secrets.
                    node["text"] = ""
                    node.pop("encoding", None)
                    node["_recordweb_redacted_binary"] = True
                else:
                    node["text"] = base64.b64encode(data).decode()
                    node["encoding"] = "base64"
                node["size"] = len(data) if not (redacted and not is_textual(node.get("mimeType", ""), data)) else 0
                if which == "response":
                    # Body emitted below is decoded; a stale Content-Encoding
                    # header would make importers try to decompress it again.
                    entry["response"]["headers"] = [
                        h for h in (entry["response"].get("headers") or [])
                        if str(h.get("name", "")).lower() != "content-encoding"]
            if redacted and node.get("text") and node.get("encoding") != "base64":
                from recordweb.analyzer.redact import redact_text
                node["text"] = redact_text(node["text"], node.get("mimeType", ""))
        out.append(entry)
    return {"log": {"version": "1.2",
                    "creator": {"name": "recordweb", "version": "0.1.0"},
                    "entries": out}}


def _scrub(obj):
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


def _build_redacted_copy(bundle, dest: Path) -> Path:
    """A new bundle containing only scrubbed data: redacted entries/bodies,
    scrubbed jsonl sidecars, screenshots. Excludes trace/video/DOM/storage/
    HAR-raw, all of which can carry secrets that text redaction cannot see."""
    meta = {k: v for k, v in bundle.manifest.items()
            if k not in ("schema_version", "stats", "app")}
    w = BundleWriter(dest, meta=meta)
    for e in bundle.entries():
        view = redact_entry(e)
        bodies = {}
        for which, node in (("request", (view.get("request") or {}).get("postData") or {}),
                            ("response", (view.get("response") or {}).get("content") or {})):
            data = bundle.blob_for(e, which)
            if data is not None:
                mime = node.get("mimeType", "")
                data = redact_bytes(data, mime) if is_textual(mime, data) else None
            if data is None:
                node.pop("blobHash", None)
            bodies[which] = data
        w.append_entry(view, req_body=bodies["request"], resp_body=bodies["response"])
    for name in ("ws.jsonl", "console.jsonl", "events.jsonl", "cdp.jsonl"):
        rows = bundle.jsonl(name)
        if rows:
            (dest / name).write_text(
                "".join(json.dumps(_scrub(r), ensure_ascii=False) + "\n" for r in rows),
                encoding="utf-8")
    shots = bundle.root / "screenshots"
    if shots.exists():
        for p in shots.glob("*.png"):
            (dest / "screenshots" / p.name).write_bytes(p.read_bytes())
    w.finalize()
    return dest


def _zip_dir(root: Path, arc_prefix: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.name != "STOP":
                z.write(p, f"{arc_prefix}/{p.relative_to(root)}")
    return buf.getvalue()


def render_export(bundle, fmt: str, seq: int | None = None, redacted: bool = True,
                  llm: bool = False):
    """Return (bytes, media_type, filename)."""
    fmt = fmt.lower()
    if fmt in ("playwright", "playwright-ts"):
        from .playwright_test import build_playwright_test
        lang = "python" if fmt == "playwright" else "ts"
        text = build_playwright_test(bundle, lang=lang, llm=llm, redacted=redacted)
        ext = "py" if lang == "python" else "spec.ts"
        return text.encode(), "text/plain; charset=utf-8", f"recorded-flow.{ext}"
    if fmt == "catalog":
        return json.dumps(catalog_dict(bundle), ensure_ascii=False, indent=2).encode(), "application/json", "catalog.json"
    if fmt == "har":
        return json.dumps(_har(bundle, redacted), ensure_ascii=False).encode(), "application/json", "session.har"
    if fmt == "zip":
        if redacted:
            with tempfile.TemporaryDirectory() as td:
                copy_root = _build_redacted_copy(bundle, Path(td) / bundle.root.name)
                data = _zip_dir(copy_root, bundle.root.name)
            return data, "application/zip", f"{bundle.root.name}.zip"
        return _zip_dir(bundle.root, bundle.root.name), "application/zip", f"{bundle.root.name}.zip"
    if fmt in ("postman", "openapi", "wiremock"):
        data = {"postman": lambda: to_postman(bundle, redacted=redacted),
                "openapi": lambda: to_openapi(bundle, redacted=redacted),
                "wiremock": lambda: to_wiremock(bundle, redacted=redacted)}[fmt]()
        return json.dumps(data, ensure_ascii=False, indent=2).encode(), "application/json", f"export.{fmt}.json"
    if fmt in ("curl", "python", "js"):
        fn = {"curl": to_curl, "python": to_python, "js": to_js}[fmt]
        ext = {"curl": "sh", "python": "py", "js": "js"}[fmt]
        if seq is None:
            parts = [f"# --- seq {e.get('seq')} ---\n" + fn(e, redacted=redacted, bundle=bundle)
                     for e in bundle.entries()]
            return "\n\n".join(parts).encode(), "text/plain; charset=utf-8", f"all-entries.{ext}"
        entry = next((e for e in bundle.entries() if e.get("seq") == seq), None)
        if entry is None:
            raise KeyError(f"no entry with seq={seq}")
        text = fn(entry, redacted=redacted, bundle=bundle)
        return text.encode(), "text/plain; charset=utf-8", f"entry-{seq}.{ext}"
    raise ValueError(f"unknown export format: {fmt}")
