"""Mock server that answers from a recorded bundle. Serves only what was
recorded; it never proxies to the network."""
import json
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from recordweb.analyzer.catalog import normalize_path
from recordweb.bundle.reader import Bundle, read_bundle

DROP_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection"}
VOLATILE_HEADERS = ["authorization", "cookie", "date", "x-request-id", "user-agent"]


@dataclass
class ReplayConfig:
    match_headers: list = field(default_factory=list)
    ignore_headers: list = field(default_factory=lambda: list(VOLATILE_HEADERS))
    strict_sequence: bool = False
    normalize: bool = True
    match_body: bool = False


def _template(entry, cfg: ReplayConfig) -> str:
    url = (entry.get("request") or {}).get("url", "")
    return normalize_path(url) if cfg.normalize else url


def _incoming_template(request: Request, cfg: ReplayConfig) -> str:
    raw = "http://replay.invalid" + request.url.path
    return normalize_path(raw) if cfg.normalize else request.url.path


def _query_ok(entry, request: Request) -> bool:
    recorded = (entry.get("request") or {}).get("queryString") or []
    if not recorded:
        return True
    incoming = request.query_params
    return all(incoming.get(q.get("name")) == q.get("value") for q in recorded)


def _headers_ok(entry, request: Request, cfg: ReplayConfig) -> bool:
    if not cfg.match_headers:
        return True
    recorded = {h.get("name", "").lower(): h.get("value")
                for h in ((entry.get("request") or {}).get("headers") or [])}
    return all(request.headers.get(h.lower()) == recorded.get(h.lower())
               for h in cfg.match_headers)


def _body_ok(entry, body: bytes, bundle: Bundle) -> bool:
    recorded = bundle.blob_for(entry, "request")
    if recorded is None:
        text = ((entry.get("request") or {}).get("postData") or {}).get("text")
        recorded = text.encode() if text else b""
    try:
        return json.loads(recorded or b"null") == json.loads(body or b"null")
    except Exception:
        return recorded == body


def create_app(bundle_root, config: ReplayConfig | None = None) -> FastAPI:
    cfg = config or ReplayConfig()
    bundle = bundle_root if isinstance(bundle_root, Bundle) else read_bundle(Path(bundle_root))
    entries = bundle.entries()
    cursors: dict[tuple, int] = {}

    app = FastAPI(title="recordweb-replay")

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def replay(path: str, request: Request):
        template = _incoming_template(request, cfg)
        method = request.method.upper()
        group = [e for e in entries
                 if ((e.get("request") or {}).get("method", "").upper() == method
                     and _template(e, cfg) == template
                     and _query_ok(e, request))]
        body = await request.body()
        chosen = None
        if cfg.strict_sequence:
            key = (method, template)
            idx = cursors.get(key, 0)
            if idx < len(group):
                candidate = group[idx]
                if (not cfg.match_body or _body_ok(candidate, body, bundle)) and \
                        _headers_ok(candidate, request, cfg):
                    chosen = candidate
                    cursors[key] = idx + 1
        else:
            for e in group:
                if cfg.match_body and not _body_ok(e, body, bundle):
                    continue
                if not _headers_ok(e, request, cfg):
                    continue
                chosen = e
                break
        if chosen is None:
            return JSONResponse(status_code=404, content={
                "detail": f"no recorded response matches {method} {template}",
                "path": "/" + path, "method": method,
                "recorded_templates": sorted({f"{(e.get('request') or {}).get('method')} {_template(e, cfg)}"
                                               for e in entries})})
        resp = chosen.get("response") or {}
        headers = {h["name"]: h["value"] for h in (resp.get("headers") or [])
                   if h.get("name", "").lower() not in DROP_RESPONSE_HEADERS}
        data = bundle.blob_for(chosen, "response")
        if data is None:
            data = ((resp.get("content") or {}).get("text") or "").encode()
        return Response(content=data, status_code=resp.get("status") or 200, headers=headers)

    return app
