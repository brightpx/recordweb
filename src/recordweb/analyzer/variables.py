"""Detect response values that flow into later requests (token/orderId/...)."""
import json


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


def _worth_tracking(value) -> str | None:
    s = str(value)
    if isinstance(value, bool):
        return None
    if len(s) < 4:
        return None
    if s.isdigit() and len(s) < 4:
        return None
    if s in {"true", "false", "null"}:
        return None
    return s


def find_variables(bundle) -> list[dict]:
    entries = bundle.entries()
    texts = {e.get("seq"): _request_text(e, bundle) for e in entries}
    found: dict[tuple, dict] = {}
    for idx, entry in enumerate(entries):
        raw = bundle.body_text(entry, "response")
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except Exception:
            continue
        for key, value in _scalars(parsed):
            s = _worth_tracking(value)
            if not s:
                continue
            used = [e.get("seq") for e in entries[idx + 1:] if s in texts.get(e.get("seq"), "")]
            if not used:
                continue
            var = found.setdefault((key, s), {
                "name": key or "value", "value_hint": s[:4] + "…", "value": s,
                "from_seq": entry.get("seq"), "used_in_seqs": []})
            for u in used:
                if u not in var["used_in_seqs"]:
                    var["used_in_seqs"].append(u)
    return sorted(found.values(), key=lambda v: v["from_seq"] or 0)
