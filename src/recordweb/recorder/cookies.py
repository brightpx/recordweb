"""Session-cookie capture for bundles.

Every recording mode (Playwright, CDP-attached Chrome, MITM proxy) must
leave the session cookies it observed in the bundle as `cookies.json`
(Playwright storage-state format), so later tooling (e.g. the POP MART
hint bot in live mode) can re-authenticate without a fresh login.

Harvesting is traffic-based: latest value per (name, domain, path) from
response Set-Cookie headers wins over request Cookie headers. The
Playwright recorder additionally merges the browser context's full
cookie jar (which includes cookies set before recording started).
"""
import json
import time
from pathlib import Path
from urllib.parse import urlsplit


def parse_set_cookie(value: str, default_domain: str = "") -> dict | None:
    parts = [p.strip() for p in (value or "").split(";") if p.strip()]
    if not parts or "=" not in parts[0]:
        return None
    name, val = parts[0].split("=", 1)
    cookie = {"name": name.strip(), "value": val.strip(),
              "domain": default_domain or "", "path": "/",
              "expires": -1, "httpOnly": False, "secure": False, "sameSite": "Lax"}
    for attr in parts[1:]:
        if "=" in attr:
            k, v = attr.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "domain":
                cookie["domain"] = v
            elif k == "path":
                cookie["path"] = v or "/"
            elif k == "expires":
                cookie["expires"] = v  # keep header string (or epoch if numeric below)
            elif k == "max-age":
                try:
                    cookie["expires"] = time.time() + int(v)
                except Exception:
                    pass
            elif k == "samesite":
                cookie["sameSite"] = v.capitalize()
        else:
            flag = attr.strip().lower()
            if flag == "httponly":
                cookie["httpOnly"] = True
            elif flag == "secure":
                cookie["secure"] = True
    return cookie


def _key(c: dict):
    return (c.get("name", ""), c.get("domain", ""), c.get("path", "/"))


def _domains_overlap(a: str, b: str) -> bool:
    a0, b0 = (a or "").lstrip("."), (b or "").lstrip(".")
    return a0 == b0 or a0.endswith("." + b0) or b0.endswith("." + a0)


def harvest_from_entries(entries) -> list[dict]:
    """Latest cookie per (name, domain, path) seen in recorded traffic.
    A Set-Cookie supersedes same-name cookies observed on related
    domains (parent domain cookie vs host cookie are one session)."""
    jar: dict[tuple, dict] = {}
    for e in entries:
        req = e.get("request") or {}
        host = urlsplit(req.get("url") or "").hostname or ""
        for h in req.get("headers") or []:
            if str(h.get("name", "")).lower() == "cookie":
                for part in str(h.get("value", "")).split(";"):
                    part = part.strip()
                    if "=" in part:
                        n, v = part.split("=", 1)
                        c = {"name": n.strip(), "value": v.strip(), "domain": host,
                             "path": "/", "expires": -1, "httpOnly": False,
                             "secure": False, "sameSite": "Lax"}
                        jar[_key(c)] = c
        for h in (e.get("response") or {}).get("headers") or []:
            if str(h.get("name", "")).lower() == "set-cookie":
                c = parse_set_cookie(str(h.get("value", "")), host)
                if c:
                    for k in [k for k in jar if k[0] == c["name"] and _domains_overlap(k[1], c["domain"])]:
                        del jar[k]
                    jar[_key(c)] = c
    return sorted(jar.values(), key=lambda c: (c.get("domain", ""), c.get("name", ""), c.get("path", "")))


def merge_cookies(primary, secondary) -> list[dict]:
    """Secondary first, primary wins on (name, domain, path)."""
    jar = {_key(c): c for c in (secondary or [])}
    for c in (primary or []):
        jar[_key(c)] = c
    return sorted(jar.values(), key=lambda c: (c.get("domain", ""), c.get("name", ""), c.get("path", "")))


def write_cookies(root, cookies) -> None:
    Path(root, "cookies.json").write_text(
        json.dumps(list(cookies), ensure_ascii=False, indent=1), encoding="utf-8")
