import importlib.util
import json

import pytest

_spec = importlib.util.spec_from_file_location(
    "run_all_e2e", "e2e/run_all_e2e.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


class _Resp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def json(self):
        return self._data


def test_wait_agent_done_returns_fast_failed_result(monkeypatch):
    """A run that dies at the first model call (steps=0, quota error) is
    terminal immediately — the waiter must not poll until its timeout."""
    monkeypatch.setattr(mod, "get_status", lambda: {
        "agent_id": "run-x", "agent_running": False,
        "agent_waiting_close": False})
    monkeypatch.setattr(mod.httpx, "get", lambda url, **kw: _Resp(
        {"successful": False, "steps": 0, "error": "429 quota exceeded"}))
    rec = mod.wait_agent_done("run-x", timeout=30)
    assert rec["steps"] == 0 and rec["successful"] is False


def test_wait_agent_done_timeout_mentions_run(monkeypatch):
    monkeypatch.setattr(mod, "get_status", lambda: {
        "agent_id": "run-y", "agent_running": True,
        "agent_waiting_close": False})
    monkeypatch.setattr(mod.httpx, "get", lambda url, **kw: _Resp({"steps": 3}))
    monkeypatch.setattr(mod.time, "sleep", lambda *_a: None)
    with pytest.raises(AssertionError, match="run-y"):
        mod.wait_agent_done("run-y", timeout=1)


def test_is_quota_error_classification():
    assert mod._is_quota_error("429 Too Many Requests")
    assert mod._is_quota_error("insufficient quota balance")
    assert not mod._is_quota_error("validation failed on passport field")
    assert not mod._is_quota_error("")


def test_beacon_server_caps_body_and_path(tmp_path):
    import queue as _queue

    import httpx

    from recordweb.recorder.playwright_recorder import _start_beacon_server

    q = _queue.Queue()
    srv, port = _start_beacon_server(q)
    try:
        big = httpx.post(f"http://127.0.0.1:{port}/clicks",
                         content=b"x" * 1_000_001, timeout=10)
        assert big.status_code == 413
        wrong = httpx.post(f"http://127.0.0.1:{port}/nope",
                           content=b'{"type":"click"}', timeout=10)
        assert wrong.status_code == 404
        ok = httpx.post(f"http://127.0.0.1:{port}/clicks",
                        content=json.dumps({"type": "click"}).encode(), timeout=10)
        assert ok.status_code == 204
        assert q.get_nowait() == {"type": "click"}
    finally:
        srv.shutdown()
