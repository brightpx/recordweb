"""Detect response values that flow into later requests (token/orderId/...)."""
import json
import re


def _scalars(obj, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _scalars(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _scalars(v, prefix)
    else:
        yield prefix, obj


def _request_text(entry: dict, bundle) -> str:
    req = entry.get("request") or {}
    parts = [req.get("url", "")]
    parts += [h.get("value", "") for h in (req.get("headers") or [])]
    body = bundle.body_text(entry, "request")
    parts.append(body or "")
    return "\n".join(str(p) for p in parts)


_MIME_LIKE = re.compile(r"^[\w.+-]+/[\w.+-]+(;.*)?$")
_GENERIC_KEYS = {"status", "state", "type", "kind", "message", "result", "success", "content-type"}


def _worth_tracking(value, key="") -> str | None:
    s = str(value)
    if isinstance(value, bool):
        return None
    if str(key).lower() in _GENERIC_KEYS:
        return None
    if len(s) < 4:
        return None
    if s.isdigit() and len(s) < 4:
        return None
    if s in {"true", "false", "null"}:
        return None
    if _MIME_LIKE.match(s):
        return None
    return s


def find_variables(bundle) -> list[dict]:
    entries = bundle.entries()
    texts = {e.get("seq"): _request_text(e, bundle) for e in entries}
    found: dict[tuple, dict] = {}
    for idx, entry in enumerate(entries):
        # Sources: JSON body scalars + Set-Cookie/Location response headers
        sources: list[tuple] = []
        raw = bundle.body_text(entry, "response")
        if raw:
            try:
                sources += list(_scalars(json.loads(raw)))
            except Exception:
                pass
        for h in ((entry.get("response") or {}).get("headers") or []):
            lname = str(h.get("name", "")).lower()
            val = str(h.get("value", ""))
            if lname == "set-cookie":
                for part in val.split(";"):
                    part = part.strip()
                    if "=" in part:
                        n, v = part.split("=", 1)
                        sources.append((n.strip(), v.strip()))
            elif lname == "location":
                sources.append(("location", val))
        for key, value in sources:
            s = _worth_tracking(value, key)
            if not s:
                continue
            used = [e.get("seq") for e in entries[idx + 1:] if s in texts.get(e.get("seq"), "")]
            if not used:
                continue
            var = found.setdefault((key, s), {
                "name": key or "value", "value_hint": f"<{len(s)} chars>", "value": s,
                "from_seq": entry.get("seq"), "used_in_seqs": []})
            for u in used:
                if u not in var["used_in_seqs"]:
                    var["used_in_seqs"].append(u)
    return sorted(found.values(), key=lambda v: v["from_seq"] or 0)
