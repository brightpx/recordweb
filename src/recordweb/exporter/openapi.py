"""OpenAPI 3.1 skeleton inferred from recorded examples (inference, not truth)."""
import json

from recordweb.analyzer.catalog import build_catalog, classify, normalize_path
from ._common import effective


def _infer(value):
    if isinstance(value, dict):
        return {"type": "object",
                "properties": {k: _infer(v) for k, v in value.items()},
                "required": list(value.keys())}
    if isinstance(value, list):
        return {"type": "array", "items": _infer(value[0]) if value else {}}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if value is None:
        return {"type": "null"}  # OpenAPI 3.1 (3.0's "nullable" is invalid here)
    return {"type": "string"}


def _example_schema(bundle, entry, which, redacted=False):
    _, req_bytes, resp_bytes = effective(entry, redacted, bundle.blobs.get)
    data = req_bytes if which == "request" else resp_bytes
    node = (entry.get("request") or {}).get("postData") if which == "request" \
        else ((entry.get("response") or {}).get("content"))
    mime = ((node or {}).get("mimeType") or "application/json").split(";")[0]
    if data is None:
        return mime, {}
    try:
        parsed = json.loads(data.decode())
        return mime, {"schema": _infer(parsed), "example": parsed}
    except Exception:
        return mime, {"schema": {"type": "string", "format": "binary"}}


def to_openapi(bundle, redacted=True) -> dict:
    catalog = build_catalog(bundle)
    by_seq = {e.get("seq"): e for e in bundle.entries()}
    paths: dict = {}
    for g in catalog["endpoints"]:
        if g["kind"] not in ("api", "other"):
            continue
        op = {"responses": {}}
        params = []
        for seg in [s for s in g["template"].split("/") if s.startswith("{")]:
            params.append({"name": seg.strip("{}"), "in": "path", "required": True,
                           "schema": {"type": "string"}})
        seen_q, seen_h = set(), set()
        for seq in g["seqs"]:
            e = by_seq.get(seq)
            if not e:
                continue
            req = e.get("request") or {}
            for q in (req.get("queryString") or []):
                if q.get("name") not in seen_q:
                    seen_q.add(q.get("name"))
                    params.append({"name": q.get("name"), "in": "query", "required": False,
                                   "schema": {"type": "string"}})
            for h in (req.get("headers") or []):
                hn = h.get("name", "")
                if hn.lower() in ("accept", "content-type", "user-agent") or hn in seen_h:
                    continue
                seen_h.add(hn)
                params.append({"name": hn, "in": "header", "required": False,
                               "schema": {"type": "string"}})
            if params:
                seen, uniq = set(), []
                for p in params:
                    key = (p["name"], p["in"])
                    if key not in seen:
                        seen.add(key); uniq.append(p)
                op["parameters"] = uniq
            if g["method"].upper() in ("POST", "PUT", "PATCH") and not op.get("requestBody"):
                mime, content = _example_schema(bundle, e, "request", redacted)
                if content:
                    op["requestBody"] = {"content": {mime: content}}
            status = str((e.get("response") or {}).get("status") or "default")
            if status not in op["responses"]:
                mime, content = _example_schema(bundle, e, "response", redacted)
                op["responses"][status] = {"description": "recorded" if status != "default" else "",
                                           "content": ({mime: content} if content else {})}
        paths.setdefault(g["template"], {})[g["method"].lower()] = op
    return {"openapi": "3.1.0",
            "info": {"title": "Recorded session (skeleton)", "version": "0.0.1"},
            "paths": paths}
