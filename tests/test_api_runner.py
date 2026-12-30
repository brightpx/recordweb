import json
import re

import httpx
import pytest

from recordweb.analyzer.visual_diff import compare_images
from recordweb.bundle.writer import BundleWriter
from recordweb.loadtest.api_runner import generate_cases, run_api_checks, to_junit


def _make_bundle(tmp_path):
    w = BundleWriter(tmp_path / "api.record", meta={})

    def entry(seq, method, url, status, req_text=None, resp_obj=None):
        e = {"id": str(seq), "seq": seq, "startedDateTime": "t", "resourceType": "fetch",
             "request": {"method": method, "url": url,
                         "headers": [{"name": "Content-Type", "value": "application/json"}],
                         "cookies": [], "queryString": [],
                         "postData": ({"mimeType": "application/json", "text": req_text}
                                      if req_text else None)},
             "response": {"status": status, "headers": [],
                          "content": {"mimeType": "application/json"}}}
        w.append_entry(e, resp_body=json.dumps(resp_obj or {}).encode())

    entry(1, "GET", "https://ex.test/api/items", 200, resp_obj={"items": [1]})
    entry(2, "POST", "https://ex.test/api/orders", 201,
          req_text='{"phone":"0812345678","note":"x"}', resp_obj={"id": 42})
    w.finalize()
    return tmp_path / "api.record"


def _handler(seen_bodies):
    def handler(request):
        if request.url.path == "/api/items":
            return httpx.Response(200, json={"items": [1, 2]})
        if request.url.path == "/api/orders":
            body = request.content.decode("utf-8", errors="replace")
            seen_bodies.append(body)
            if '"phone"' in body:
                return httpx.Response(201, json={"id": 42})
            return httpx.Response(400, json={"error": "phone required"})
        return httpx.Response(404, json={})
    return handler


def test_api_regression_with_mock_transport(tmp_path):
    root = _make_bundle(tmp_path)
    seen = []
    report = run_api_checks(root, mode="regression",
                            transport=httpx.MockTransport(_handler(seen)))
    s = report["summary"]
    assert s["total"] == 2 and s["ok"] == 2 and s["error_rate"] == 0.0
    assert all(c["ok"] for c in report["checks"])
    # recorded phone value must be regenerated, never replayed verbatim
    assert seen and all("0812345678" not in b for b in seen)
    assert all(re.search(r"\b0\d{9}\b", b) for b in seen)


def test_api_regression_safe_only_skips_mutating(tmp_path):
    root = _make_bundle(tmp_path)
    seen = []
    report = run_api_checks(root, mode="regression", safe_only=True,
                            transport=httpx.MockTransport(_handler(seen)))
    # only the GET template runs; the POST orders template is excluded
    assert report["summary"]["total"] == 1
    assert seen == []


def test_api_cases_include_negative(tmp_path):
    root = _make_bundle(tmp_path)
    doc = generate_cases(root)
    kinds = [c["kind"] for c in doc["cases"]]
    assert "regression" in kinds and "negative" in kinds
    neg = [c for c in doc["cases"] if c["kind"] == "negative"][0]
    assert neg["mutation"]["drop_field"] == "phone"
    assert len(doc["datasets"]) == 3
    report = run_api_checks(root, mode="cases", transport=httpx.MockTransport(_handler([])))
    assert report["summary"]["ok"] == report["summary"]["total"]


def test_api_load_with_mock_transport(tmp_path):
    root = _make_bundle(tmp_path)
    report = run_api_checks(root, mode="load", users=2, duration_s=0.4,
                            transport=httpx.MockTransport(_handler([])))
    s = report["summary"]
    assert s["total"] > 0
    assert s["p95_ms"] >= s["p50_ms"] >= 0
    assert s["rps"] > 0
    assert 200 in s["status_counts"]


def test_junit_xml(tmp_path):
    root = _make_bundle(tmp_path)
    report = run_api_checks(root, mode="regression",
                            transport=httpx.MockTransport(_handler([])))
    xml = to_junit(report)
    assert "<testsuite" in xml
    assert 'failures="0"' in xml


def test_visual_diff_identical_and_different(tmp_path):
    from PIL import Image

    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    Image.new("RGB", (10, 10), (0, 0, 0)).save(a)
    Image.new("RGB", (10, 10), (0, 0, 0)).save(b)
    assert compare_images(a, b)["ratio"] == 0.0
    Image.new("RGB", (10, 10), (255, 255, 255)).save(b)
    assert compare_images(a, b)["ratio"] == 1.0
