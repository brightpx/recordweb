import pytest

from recordweb.bundle.writer import BundleWriter
from recordweb.loadtest.runner import run_loadtest
from test_click_mode import _record_with_clicks
from test_recorder import base_url  # noqa: F401  (shared fixture)


def test_loadtest_rejects_bundle_without_clicks(tmp_path):
    w = BundleWriter(tmp_path / "plain.record", meta={})
    w.append_entry({"id": "1", "seq": 1, "startedDateTime": "t",
                    "request": {"method": "GET", "url": "http://x/", "headers": []},
                    "response": {"status": 200, "headers": [], "content": {"mimeType": "text/html"}},
                    "resourceType": "document"}, resp_body=b"<html>hi</html>")
    w.finalize()
    with pytest.raises(ValueError, match="clicks"):
        run_loadtest(tmp_path / "plain.record", users=1, iterations=1)


def test_loadtest_replay_users_iterations(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = _record_with_clicks(base_url, tmp_path)
    report = run_loadtest(root, users=2, iterations=1, mode="replay", speed=4)
    s = report["summary"]
    assert s["total"] == 2 and s["ok"] == 2 and s["error_rate"] == 0.0
    assert s["p95_ms"] >= s["p50_ms"] >= 0
    assert len(report["iterations"]) == 2
    assert all(it["steps"] for it in report["iterations"])


def test_loadtest_live_against_local_fixture(base_url, tmp_path):
    pytest.importorskip("playwright")
    root = _record_with_clicks(base_url, tmp_path)
    report = run_loadtest(root, users=1, iterations=1, mode="live",
                          speed=4, url=base_url)
    s = report["summary"]
    assert s["total"] == 1 and s["ok"] == 1, report["iterations"]
