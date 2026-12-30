"""HTTP-level API checks over a recorded bundle (regression / load / cases).

Inspired by Locust's virtual-user model but built on the already-present
httpx dependency: templates come from recorded bundle entries, auth
headers/cookies stay in memory only and never reach reports, and patterned
values (Thai ID, phone, email, long digit runs in bodies/query) are
regenerated fresh on every run/request so recorded originals are never
replayed verbatim.
"""
import asyncio
import json
import math
import random
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit, urlunsplit

import httpx

from recordweb.bundle.reader import read_bundle

MAX_TEMPLATES = 300
MAX_LOAD_REQUESTS = 5000
_STATIC_EXTS = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
                ".woff", ".woff2", ".ttf", ".map", ".mp4", ".webm")
_SKIP_RESOURCE = {"script", "stylesheet", "image", "font", "media", "manifest"}
_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}
_SKIP_HEADERS = {"host", "content-length", "accept-encoding"}


def _percentile(values, pct):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, math.ceil(pct / 100 * len(ordered)) - 1)
    return round(ordered[idx], 1)


def _fresh_thai_id(rng):
    first12 = "".join(rng.choice("0123456789") for _ in range(12))
    total = sum(int(ch) * (13 - i) for i, ch in enumerate(first12))
    return first12 + str((11 - (total % 11)) % 10)


def _fresh_phone(rng):
    return "08" + "".join(rng.choice("0123456789") for _ in range(8))


def _fresh_email(rng):
    return f"load{rng.randint(100000, 999999)}@test.local"


_TOKEN_RE = re.compile(
    r"(?P<thai>\b\d{13}\b)|(?P<email>[\w.+-]+@[\w-]+\.[\w.]+)"
    r"|(?P<phone>\b0\d{9}\b)|(?P<long>\b\d{10,12}\b)")


def _fresh_value_text(text, rng):
    if text is None:
        return None

    def _repl(m):
        if m.group("thai"):
            return _fresh_thai_id(rng)
        if m.group("email"):
            return _fresh_email(rng)
        if m.group("phone"):
            return _fresh_phone(rng)
        return "".join(rng.choice("0123456789") for _ in range(len(m.group(0))))

    return _TOKEN_RE.sub(_repl, str(text))


def _mask_path(path):
    return re.sub(r"\d{4,}", "<digits>", str(path))[:120]


def build_templates(bundle_root, limit=MAX_TEMPLATES):
    bundle = read_bundle(bundle_root)
    templates = []
    for entry in bundle.entries():
        req = entry.get("request") or {}
        resp = entry.get("response") or {}
        method = str(req.get("method") or "GET").upper()
        if method not in _METHODS:
            continue
        url = str(req.get("url") or "")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            continue
        if (entry.get("resourceType") or "") in _SKIP_RESOURCE:
            continue
        if parts.path.lower().endswith(_STATIC_EXTS):
            continue
        headers = {}
        for h in req.get("headers") or []:
            name = str(h.get("name") or "")
            if not name or name.lower() in _SKIP_HEADERS:
                continue
            headers[name] = str(h.get("value") or "")
        try:
            body = bundle.body_text(entry, "request")
        except Exception:
            body = None
        resp_keys = []
        try:
            resp_body = bundle.body_text(entry, "response")
            parsed = json.loads(resp_body) if resp_body else None
            if isinstance(parsed, dict):
                resp_keys = sorted(parsed.keys())
            elif isinstance(parsed, list):
                resp_keys = ["<array>"]
        except Exception:
            resp_keys = []
        templates.append({
            "method": method, "url": url, "path": parts.path,
            "headers": headers, "body": body,
            "expected_status": resp.get("status"),
            "response_keys": resp_keys,
        })
        if len(templates) >= limit:
            break
    return templates


def _apply_base(url, base_url):
    if not base_url:
        return url
    b = urlsplit(base_url)
    p = urlsplit(url)
    if not (b.scheme and b.netloc):
        return url
    return urlunsplit((b.scheme, b.netloc, p.path, p.query, p.fragment))


def _prepare(template, rng, base_url=None):
    url = _apply_base(template["url"], base_url)
    if "?" in url:
        head, qs = url.split("?", 1)
        url = head + "?" + _fresh_value_text(qs, rng)
    body = _fresh_value_text(template["body"], rng) if template.get("body") else None
    return url, body


def _response_keys(resp):
    try:
        parsed = resp.json()
    except Exception:
        return []
    if isinstance(parsed, dict):
        return sorted(parsed.keys())
    if isinstance(parsed, list):
        return ["<array>"]
    return []


def _summary(checks, duration_s):
    lat = [c["ms"] for c in checks if c.get("ms") is not None]
    total = len(checks)
    ok = sum(1 for c in checks if c.get("ok"))
    counts = {}
    for c in checks:
        if c.get("status") is not None:
            counts[c["status"]] = counts.get(c["status"], 0) + 1
    return {
        "total": total, "ok": ok,
        "error_rate": round(1 - ok / total, 4) if total else 0.0,
        "status_counts": counts,
        "p50_ms": _percentile(lat, 50), "p95_ms": _percentile(lat, 95),
        "p99_ms": _percentile(lat, 99),
        "rps": round(total / duration_s, 2) if duration_s > 0 else 0.0,
        "duration_s": round(duration_s, 3),
    }


def _run_sequential(pairs, base_url=None, timeout_s=15, transport=None, rng=None):
    """pairs: list of (template, case) where case has kind + optional mutation."""
    rng = rng or random.Random()
    checks = []
    started = time.monotonic()
    with httpx.Client(timeout=timeout_s, transport=transport,
                      follow_redirects=False) as client:
        for tmpl, case in pairs:
            url, body = _prepare(tmpl, rng, base_url)
            mutation = case.get("mutation") or {}
            if mutation.get("drop_field") and body:
                try:
                    obj = json.loads(body)
                    if isinstance(obj, dict):
                        obj.pop(mutation["drop_field"], None)
                        body = json.dumps(obj, ensure_ascii=False)
                except Exception:
                    pass
            t0 = time.monotonic()
            status = None
            error = None
            actual_keys = []
            try:
                resp = client.request(tmpl["method"], url,
                                      headers=tmpl["headers"], content=body)
                status = resp.status_code
                actual_keys = _response_keys(resp)
            except Exception as exc:  # noqa: BLE001 - recorded as failed check
                error = type(exc).__name__
            ms = round((time.monotonic() - t0) * 1000, 1)
            if case.get("kind") == "negative":
                ok = status is not None and 400 <= status < 500
                expected = "4xx"
            else:
                expected = tmpl.get("expected_status")
                ok = status is not None and status == expected
                if ok and tmpl.get("response_keys"):
                    ok = set(tmpl["response_keys"]) <= set(actual_keys)
            checks.append({
                "case_id": case.get("id"), "kind": case.get("kind", "regression"),
                "method": tmpl["method"], "path": _mask_path(tmpl["path"]),
                "status": status, "expected_status": expected,
                "ok": bool(ok), "ms": ms, "error": error,
            })
    duration = time.monotonic() - started
    return {"checks": checks, "summary": _summary(checks, duration)}


async def _run_load_async(templates, users, duration_s, base_url, timeout_s,
                          transport, rng):
    latencies = []
    counts = {}
    total = 0
    errors = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(duration_s, 0.05)

    async def vu(vid):
        nonlocal total, errors
        vrng = random.Random(rng.random())
        idx = vid % len(templates)
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport,
                                     follow_redirects=False) as client:
            while loop.time() < deadline and total < MAX_LOAD_REQUESTS:
                tmpl = templates[idx]
                idx = (idx + 1) % len(templates)
                total += 1
                url, body = _prepare(tmpl, vrng, base_url)
                t0 = time.monotonic()
                try:
                    resp = await client.request(tmpl["method"], url,
                                                headers=tmpl["headers"], content=body)
                    counts[resp.status_code] = counts.get(resp.status_code, 0) + 1
                except Exception:
                    errors += 1
                latencies.append(round((time.monotonic() - t0) * 1000, 1))

    started = time.monotonic()
    await asyncio.gather(*(vu(i) for i in range(max(1, users))))
    duration = time.monotonic() - started
    expected = {}
    checks_ok = total - errors
    summary = {
        "total": total, "ok": checks_ok,
        "error_rate": round(errors / total, 4) if total else 0.0,
        "status_counts": counts,
        "p50_ms": _percentile(latencies, 50),
        "p95_ms": _percentile(latencies, 95),
        "p99_ms": _percentile(latencies, 99),
        "rps": round(total / duration, 2) if duration > 0 else 0.0,
        "duration_s": round(duration, 3),
    }
    return {"checks": [], "summary": summary, "expected_status": expected}


def generate_cases(bundle_root, negatives=True, limit=30):
    templates = build_templates(bundle_root)
    rng = random.Random()
    datasets = [{"thai_id": _fresh_thai_id(rng), "phone": _fresh_phone(rng),
                 "email": _fresh_email(rng)} for _ in range(3)]
    cases = []
    for i, tmpl in enumerate(templates[:limit]):
        cases.append({"id": f"case-{i + 1}", "kind": "regression",
                      "template_index": i, "mutation": {}})
        if negatives and tmpl.get("body"):
            try:
                obj = json.loads(tmpl["body"])
            except Exception:
                obj = None
            if isinstance(obj, dict) and obj:
                field = next(iter(obj.keys()))
                cases.append({"id": f"case-{i + 1}-neg", "kind": "negative",
                              "template_index": i,
                              "mutation": {"drop_field": field}})
    return {"cases": cases, "datasets": datasets}


def run_api_checks(bundle_root, mode="regression", users=3, duration_s=10,
                   base_url=None, timeout_s=15, transport=None, seed=None,
                   safe_only=False):
    templates = build_templates(bundle_root)
    if safe_only and mode == "regression":
        # Pipeline L1 gate: only idempotent reads are replayed, so an
        # automatic verification can never create/modify target data.
        templates = [t for t in templates if t["method"] in ("GET", "HEAD")]
    if not templates:
        raise ValueError("no API entries found in bundle")
    rng = random.Random(seed) if seed is not None else random.Random()
    if mode == "load":
        report = asyncio.run(_run_load_async(
            templates, users, duration_s, base_url, timeout_s, transport, rng))
        report = {"mode": mode, "checks": report["checks"],
                  "summary": report["summary"]}
        return report
    if mode == "cases":
        doc = generate_cases(bundle_root)
        pairs = [(templates[c["template_index"]], c) for c in doc["cases"]
                 if c["template_index"] < len(templates)]
        if safe_only:
            pairs = [(t, c) for t, c in pairs if t["method"] in ("GET", "HEAD")]
        report = _run_sequential(pairs, base_url, timeout_s, transport, rng)
        report["mode"] = mode
        return report
    if mode != "regression":
        raise ValueError(f"unknown mode {mode!r} (expected regression|load|cases)")
    pairs = [(t, {"id": f"req-{i + 1}", "kind": "regression"})
             for i, t in enumerate(templates)]
    report = _run_sequential(pairs, base_url, timeout_s, transport, rng)
    report["mode"] = mode
    return report


def to_junit(report, suite_name="api-tests"):
    summary = report.get("summary") or {}
    total = int(summary.get("total") or 0)
    failures = total - int(summary.get("ok") or 0)
    suite = ET.Element("testsuite", {
        "name": suite_name, "tests": str(total), "failures": str(failures),
        "errors": "0", "time": str(summary.get("duration_s") or 0),
    })
    for c in report.get("checks") or []:
        name = f"{c.get('case_id') or ''} {c.get('method')} {c.get('path')}".strip()
        tc = ET.SubElement(suite, "testcase", {
            "classname": str(c.get("kind") or suite_name), "name": name,
            "time": str((c.get("ms") or 0) / 1000),
        })
        if not c.get("ok"):
            msg = c.get("error") or (
                f"status {c.get('status')} != expected {c.get('expected_status')}")
            fail = ET.SubElement(tc, "failure", {"message": str(msg)[:200]})
            fail.text = str(msg)[:500]
    body = ET.tostring(suite, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}'
