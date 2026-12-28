"""Group recorded entries into endpoint templates and classify noise."""
import re

from recordweb.analyzer.redact import redact_text
from urllib.parse import unquote, urlsplit

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}$")
_HEX = re.compile(r"^[0-9a-fA-F]{16,}$")
_NUM = re.compile(r"^\d+$")
_PREFIX_NUM = re.compile(r"^[A-Za-z]{1,12}[-_]\d{2,}$|^\d{2,}[-_][A-Za-z]{1,12}$")

ANALYTICS_HINTS = ("analytics", "collect", "track", "telemetry", "beacon", "pixel", "gtag", "metrics")
ASSET_TYPES = {"image", "script", "stylesheet", "font", "media"}


def normalize_path(url: str) -> str:
    path = urlsplit(url).path or "/"
    out = []
    for seg in path.split("/"):
        seg = unquote(seg)
        if _NUM.match(seg) or _UUID.match(seg) or _HEX.match(seg) or _PREFIX_NUM.match(seg):
            out.append("{id}")
        else:
            out.append(seg)
    return "/".join(out) or "/"


def classify(entry: dict) -> str:
    url = (entry.get("request") or {}).get("url", "").lower()
    rt = (entry.get("resourceType") or "").lower()
    mime = ((entry.get("response") or {}).get("content") or {}).get("mimeType", "")
    if any(h in url for h in ANALYTICS_HINTS) or rt == "ping":
        return "analytics"
    if rt in ASSET_TYPES:
        return "asset"
    if rt == "document":
        return "document"
    if rt in ("fetch", "xhr") or "json" in mime:
        return "api"
    if mime.startswith("image/") or mime.startswith("font"):
        return "asset"
    return "other"


def build_catalog(bundle) -> dict:
    groups: dict[tuple, dict] = {}
    for e in bundle.entries():
        req = e.get("request") or {}
        template = normalize_path(req.get("url", ""))
        key = (req.get("method", ""), template)
        g = groups.get(key)
        if g is None:
            g = {"method": key[0], "template": template, "kind": classify(e),
                 "count": 0, "statuses": {}, "first_seq": e.get("seq"), "last_seq": e.get("seq"),
                 "example_url": redact_text(req.get("url") or ""), "seqs": []}
            groups[key] = g
        g["count"] += 1
        g["last_seq"] = e.get("seq")
        g["seqs"].append(e.get("seq"))
        status = str((e.get("response") or {}).get("status"))
        g["statuses"][status] = g["statuses"].get(status, 0) + 1
        if g["kind"] == "other":
            g["kind"] = classify(e)
    endpoints = sorted(groups.values(), key=lambda g: g["first_seq"] or 0)
    return {"endpoints": endpoints,
            "stats": {"total": len(bundle.entries()), "endpoints": len(endpoints)}}
