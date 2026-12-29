"""Mock server that answers from a recorded bundle. Serves only what was
recorded; it never proxies to the network."""
import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from recordweb.analyzer.catalog import normalize_path
from recordweb.bundle.reader import Bundle, read_bundle

# Bodies are stored decoded (MITM/Playwright decompress), so replaying a
# stale Content-Encoding makes clients fail de-compressing plain bytes.
DROP_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}
VOLATILE_HEADERS = ["authorization", "cookie", "date", "x-request-id", "user-agent"]
VOLATILE_QUERY = ["ts", "timestamp", "t", "_", "nonce", "sig", "signature",
                  "expires", "expiry", "random", "cache", "cb", "v"]


@dataclass
class ReplayConfig:
    match_headers: list = field(default_factory=list)
    ignore_headers: list = field(default_factory=lambda: list(VOLATILE_HEADERS))
    ignore_query_params: list = field(default_factory=lambda: list(VOLATILE_QUERY))
    strict_sequence: bool = False
    normalize: bool = True
    match_body: bool = False  # True = require exact body; False = prefer exact, else first


def _template(entry, cfg: ReplayConfig) -> str:
    url = (entry.get("request") or {}).get("url", "")
    if cfg.normalize:
        return normalize_path(url)
    from urllib.parse import urlsplit
    return urlsplit(url).path or "/"


def _incoming_template(request: Request, cfg: ReplayConfig) -> str:
    if cfg.normalize:
        return normalize_path("http://replay.invalid" + request.url.path)
    return request.url.path or "/"


def _query_ok(entry, request: Request, cfg: ReplayConfig) -> bool:
    recorded = (entry.get("request") or {}).get("queryString") or []
    ignored = {q.lower() for q in cfg.ignore_query_params}
    recorded = [q for q in recorded if str(q.get("name", "")).lower() not in ignored]
    if not recorded:
        return True
    incoming = request.query_params
    return all(incoming.get(q.get("name")) == q.get("value") for q in recorded)


def _headers_ok(entry, request: Request, cfg: ReplayConfig) -> bool:
    ignored = {h.lower() for h in cfg.ignore_headers}
    wanted = [h for h in cfg.match_headers if h.lower() not in ignored]
    if not wanted:
        return True
    recorded = {h.get("name", "").lower(): h.get("value")
                for h in ((entry.get("request") or {}).get("headers") or [])}
    return all(request.headers.get(h.lower()) == recorded.get(h.lower())
               for h in wanted)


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

    @app.get("/")
    def mock_index():
        from fastapi.responses import HTMLResponse
        import html as _html
        paths, seen = [], set()
        # HTML pages first (navigable), then everything else, in record order
        for want_html in (True, False):
            for e in entries:
                mime = (((e.get("response") or {}).get("content") or {}).get("mimeType") or "")
                if ("html" in mime) != want_html:
                    continue
                p = urlsplit((e.get("request") or {}).get("url", "")).path
                if p and p not in seen:
                    seen.add(p); paths.append(p)
        items = "".join(f'<li><a href="{_html.escape(p, quote=True)}">{_html.escape(p)}</a></li>'
                        for p in paths[:60])
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>RecordWeb mock replay</title>"
            "<h1>RecordWeb mock replay</h1>"
            "<p>Recorded responses served locally (offline). Pick a recorded path:</p>"
            f"<ul>{items}</ul>")

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def replay(path: str, request: Request):
        template = _incoming_template(request, cfg)
        method = request.method.upper()
        group = [e for e in entries
                 if ((e.get("request") or {}).get("method", "").upper() == method
                     and _template(e, cfg) == template
                     and _query_ok(e, request, cfg))]
        body = await request.body()
        chosen = None
        if cfg.strict_sequence:
            # Sequence is authoritative: consume the next recorded response
            # for this endpoint regardless of volatile body/header values.
            key = (method, template)
            idx = cursors.get(key, 0)
            if idx < len(group):
                chosen = group[idx]
                cursors[key] = idx + 1
        else:
            candidates = [e for e in group if _headers_ok(e, request, cfg)]
            exact = [e for e in candidates if _body_ok(e, body, bundle)]
            if cfg.match_body:
                chosen = exact[0] if exact else None
            else:
                chosen = (exact or candidates or [None])[0]
        if chosen is None:
            return JSONResponse(status_code=404, content={
                "detail": f"no recorded response matches {method} {template}",
                "path": "/" + path, "method": method,
                "recorded_templates": sorted({f"{(e.get('request') or {}).get('method')} {_template(e, cfg)}"
                                               for e in entries})})
        resp = chosen.get("response")
        if resp is None or chosen.get("truncated") and bundle.blob_for(chosen, "response") is None \
                and not ((resp or {}).get("content") or {}).get("text"):
            return JSONResponse(status_code=503, content={
                "detail": "recorded response is truncated/missing for this entry",
                "path": "/" + path, "method": method, "seq": chosen.get("seq")})
        headers_list = [(h["name"], h["value"]) for h in (resp.get("headers") or [])
                        if h.get("name", "").lower() not in DROP_RESPONSE_HEADERS]
        data = bundle.blob_for(chosen, "response")
        if data is None:
            data = ((resp.get("content") or {}).get("text") or "").encode()
        response = Response(content=data, status_code=resp.get("status") or 200)
        # raw_headers preserves duplicate headers (e.g. Set-Cookie)
        response.raw_headers = [(k.lower().encode("latin-1"), str(v).encode("latin-1"))
                                for k, v in headers_list]
        return response

    return app
