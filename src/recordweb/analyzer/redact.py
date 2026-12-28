"""Mask secrets for sharing. Raw bundles stay untouched; this only
produces redacted views/exports. Default UI state is redacted."""
import copy
import json
import re

MASK = "***"
SECRET_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key",
                  "proxy-authorization", "x-auth-token"}
SECRET_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|session|credential)", re.I)
_SECRET_QS = re.compile(r"([?&](?:[^=&]*(?:token|secret|password|api[_-]?key|auth)[^=&]*)=)[^&]*", re.I)


def _mask_json(obj):
    if isinstance(obj, dict):
        return {k: (MASK if SECRET_KEY.search(str(k)) and isinstance(v, (str, int, float))
                    else _mask_json(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_json(v) for v in obj]
    return obj


def redact_text(text: str | None, mime: str = "") -> str | None:
    if text is None:
        return None
    if "json" in (mime or ""):
        try:
            return json.dumps(_mask_json(json.loads(text)), ensure_ascii=False)
        except Exception:
            pass
    return _SECRET_QS.sub(r"\g<1>" + MASK, text)


def redact_bytes(data: bytes | None, mime: str = "") -> bytes | None:
    if data is None:
        return None
    if "json" in (mime or ""):
        try:
            return json.dumps(_mask_json(json.loads(data.decode("utf-8"))),
                              ensure_ascii=False).encode()
        except Exception:
            return data
    return data


def redact_entry(entry: dict) -> dict:
    e = copy.deepcopy(entry)

    def fix_headers(node):
        for h in ((node or {}).get("headers") or []):
            if str(h.get("name", "")).lower() in SECRET_HEADERS or SECRET_KEY.search(str(h.get("name", ""))):
                h["value"] = MASK
            else:
                h["value"] = _SECRET_QS.sub(r"\g<1>" + MASK, str(h.get("value", "")))

    def fix_cookies(node):
        for c in ((node or {}).get("cookies") or []):
            c["value"] = MASK

    req = e.get("request") or {}
    fix_headers(req); fix_cookies(req)
    req["url"] = _SECRET_QS.sub(r"\g<1>" + MASK, req.get("url") or "")
    pd = req.get("postData")
    if pd and pd.get("text"):
        pd["text"] = redact_text(pd["text"], pd.get("mimeType", ""))
    resp = e.get("response") or {}
    fix_headers(resp); fix_cookies(resp)
    content = resp.get("content") or {}
    if content.get("text"):
        content["text"] = redact_text(content["text"], content.get("mimeType", ""))
    return e
