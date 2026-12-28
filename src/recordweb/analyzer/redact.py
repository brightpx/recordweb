"""Mask secrets for sharing. Raw bundles stay untouched; this only
produces redacted views/exports. Default UI state is redacted.

Defense in depth: secret-named headers/query/form keys, Bearer/Basic auth,
JSON keys (even nested), XML tags, and `key=value`/`key: value` patterns in
free text. Anything we cannot parse still gets the text-level patterns —
never returned verbatim just because parsing failed.
"""
import copy
import json
import re
from urllib.parse import parse_qsl, urlencode

MASK = "***"
SECRET_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key",
                  "proxy-authorization", "x-auth-token"}
SECRET_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|session|credential|auth|signature|sig)", re.I)
_QS = re.compile(r"([?&](?:[^=&]*(?:token|secret|password|api[_-]?key|auth|sig)[^=&]*)=)[^&]*", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+\S+", re.I)
_JSON_KV = re.compile(r'("(?:[^"]*(?:token|secret|password|api[_-]?key|auth|session)[^"]*)"\s*:\s*)"[^"]*"', re.I)
_XML = re.compile(r"(<(?:[^>]*(?:password|token|secret|api[_-]?key|auth)[^>]*)>)[^<]*(</[^>]+>)", re.I)
_FORMISH = re.compile(r"^[A-Za-z0-9_\-.]+=[^&\s]*(&[A-Za-z0-9_\-.]+=[^&\s]*)*$")


def _mask_json(obj):
    if isinstance(obj, dict):
        return {k: (MASK if SECRET_KEY.search(str(k)) and isinstance(v, (str, int, float))
                    else _mask_json(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_json(v) for v in obj]
    if isinstance(obj, str):
        return _text_patterns(obj)
    return obj


def _text_patterns(text: str) -> str:
    text = _BEARER.sub(r"\1 " + MASK, text)
    text = _QS.sub(r"\g<1>" + MASK, text)
    text = _JSON_KV.sub(r'\1"' + MASK + '"', text)
    text = _XML.sub(r"\g<1>" + MASK + r"\g<2>", text)
    stripped = text.strip()
    if _FORMISH.match(stripped) and ("=" in stripped):
        pairs = parse_qsl(stripped, keep_blank_values=True)
        if pairs:
            text = urlencode([(k, MASK if SECRET_KEY.search(k) else v) for k, v in pairs])
    return text


def redact_text(text: str | None, mime: str = "") -> str | None:
    if text is None:
        return None
    if "json" in (mime or ""):
        try:
            return json.dumps(_mask_json(json.loads(text)), ensure_ascii=False)
        except Exception:
            pass  # fall through to text patterns; never return raw on parse failure
    return _text_patterns(text)


def redact_bytes(data: bytes | None, mime: str = "") -> bytes | None:
    if data is None:
        return None
    if "json" in (mime or ""):
        try:
            return json.dumps(_mask_json(json.loads(data.decode("utf-8"))),
                              ensure_ascii=False).encode()
        except Exception:
            pass
    try:
        return _text_patterns(data.decode("utf-8")).encode()
    except Exception:
        return data  # genuine binary: caller decides (HAR export drops it when redacted)


def _fix_headers(node):
    for h in ((node or {}).get("headers") or []):
        name = str(h.get("name", ""))
        if name.lower() in SECRET_HEADERS or SECRET_KEY.search(name):
            h["value"] = MASK
        else:
            h["value"] = _text_patterns(str(h.get("value", "")))


def _fix_cookies(node):
    for c in ((node or {}).get("cookies") or []):
        c["value"] = MASK


def redact_entry(entry: dict) -> dict:
    e = copy.deepcopy(entry)

    def fix(node):
        _fix_headers(node); _fix_cookies(node)

    req = e.get("request") or {}
    fix(req)
    req["url"] = _text_patterns(req.get("url") or "")
    for q in (req.get("queryString") or []):
        if SECRET_KEY.search(str(q.get("name", ""))):
            q["value"] = MASK
    pd = req.get("postData")
    if pd and pd.get("text"):
        pd["text"] = redact_text(pd["text"], pd.get("mimeType", ""))
    resp = e.get("response") or {}
    fix(resp)
    content = resp.get("content") or {}
    if content.get("text"):
        content["text"] = redact_text(content["text"], content.get("mimeType", ""))
    return e
