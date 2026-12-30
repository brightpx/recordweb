"""Sidebar: unified sessions from record/scan/agent tabs + independent scroll."""
import json

from fastapi.testclient import TestClient

from recordweb.bundle.writer import BundleWriter
from recordweb.server.app import create_app


def _make_bundle(recordings, name):
    w = BundleWriter(recordings / name, meta={"start_url": "http://orig/"})
    w.append_entry({
        "id": "1", "seq": 1, "startedDateTime": "t",
        "request": {"method": "GET", "url": "http://orig/page",
                    "headers": [], "postData": {"mimeType": "", "text": ""}},
        "response": {"status": 200, "headers": [],
                     "content": {"mimeType": "text/html"}},
        "resourceType": "document"}, resp_body=b"<html></html>")
    w.finalize()


def _make_agent_session(recordings):
    d = recordings / "agent-session"
    d.mkdir(parents=True, exist_ok=True)
    (d / "session.json").write_text(json.dumps({
        "version": 1, "session_id": "s1", "turns": 2,
        "updated_at": "2026-12-29T10:00:00+00:00",
        "last_task": "open shop", "last_url": "https://shop.example/",
        "in_progress": False,
    }), encoding="utf-8")
    (d / "history.json").write_text("[]", encoding="utf-8")


def _make_agent_run(recordings):
    d = recordings / "agent-runs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "run-20261229-120000-abc123.json").write_text(json.dumps({
        "url": "https://shop.example/", "task": "SECRET_TASK_TEXT_99",
        "successful": True, "final_result": "SECRET_RESULT_TEXT_99",
        "steps": 7, "error": None, "model": "deepseek-v4.1-flash-free",
        "resumed": False, "session_saved": True, "session_turns": 2,
    }), encoding="utf-8")


def test_bundles_list_includes_origins_for_all_three_tabs(tmp_path):
    _make_bundle(tmp_path, "sess1.record")
    _make_bundle(tmp_path, "scan-shop-one.record")
    _make_agent_session(tmp_path)
    _make_agent_run(tmp_path)

    client = TestClient(create_app(tmp_path))
    r = client.get("/api/bundles")
    assert r.status_code == 200, r.text
    items = r.json()
    by_id = {b["id"]: b for b in items}

    assert by_id["sess1.record"]["origin"] == "record"
    assert by_id["sess1.record"]["kind"] == "bundle"
    assert by_id["scan-shop-one.record"]["origin"] == "scan"

    agent_session = by_id["agent-session"]
    assert agent_session["origin"] == "agent"
    assert agent_session["kind"] == "agent-session"
    assert agent_session["start_url"] == "https://shop.example/"

    agent_run = by_id["run-20261229-120000-abc123"]
    assert agent_run["origin"] == "agent"
    assert agent_run["kind"] == "agent-run"
    assert agent_run["start_url"] == "https://shop.example/"
    assert agent_run["stats"]["steps"] == 7

    # List stays metadata-only: run task/result text never leaks into it.
    assert "SECRET_TASK_TEXT_99" not in r.text
    assert "SECRET_RESULT_TEXT_99" not in r.text


def test_sidebar_ui_filter_agent_jump_and_independent_scroll(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert '<option value="agent">AI Agent</option>' in html

    js = client.get("/static/app.js").text
    # clicking an item jumps to its originating tab
    assert 'activateTab(b.origin' in js or "activateTab(item.origin" in js \
        or 'activateTab(origin' in js
    assert "agent-session" in js

    css = client.get("/static/style.css").text
    assert ".sidebar" in css and "calc(100vh" in css
    assert ".bundle-list" in css and "overflow-y:auto" in css


def test_delete_agent_session_removes_saved_session_only(tmp_path):
    _make_agent_session(tmp_path)
    _make_agent_run(tmp_path)
    client = TestClient(create_app(tmp_path))

    r = client.delete("/api/agent-session")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True
    assert not (tmp_path / "agent-session").exists()
    # agent runs are separate entries and survive a session delete
    ids = [b["id"] for b in client.get("/api/bundles").json()]
    assert "agent-session" not in ids
    assert "run-20261229-120000-abc123" in ids


def test_delete_agent_run_removes_run_files(tmp_path):
    _make_agent_run(tmp_path)
    log = tmp_path / "agent-runs" / "run-20261229-120000-abc123.log"
    log.write_text("log", encoding="utf-8")
    client = TestClient(create_app(tmp_path))

    r = client.delete("/api/agent-runs/run-20261229-120000-abc123")
    assert r.status_code == 200, r.text
    assert not (tmp_path / "agent-runs" / "run-20261229-120000-abc123.json").exists()
    assert not log.exists()
    assert client.get("/api/bundles").json() == []
    # unknown / unsafe ids are rejected
    assert client.delete("/api/agent-runs/run-nope").status_code == 404
    assert client.delete("/api/agent-runs/..%2Fsettings").status_code in (400, 404)


def test_delete_agent_session_blocked_while_agent_running(tmp_path, monkeypatch):
    from recordweb.server import app as server_app

    class _FakeProc:
        pid = 4242

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None, keep_browser_open=False):
        return _FakeProc()

    _make_agent_session(tmp_path)
    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert client.delete("/api/agent-session").status_code == 409
    assert (tmp_path / "agent-session").exists()
    client.post("/api/agent/stop")
    # the run started above is the current run: deleting it is also blocked
    # only while running, so after stop it may be removed
    assert client.delete("/api/agent-session").status_code == 200


def test_sidebar_ui_agent_items_have_delete_buttons(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    assert "/api/agent-session" in js
    assert "/api/agent-runs/" in js
    assert "delete-btn" in js


def test_get_agent_run_returns_that_runs_result_and_log(tmp_path):
    _make_agent_run(tmp_path)
    (tmp_path / "agent-runs" / "run-20261229-120000-abc123.log").write_text(
        "step 1\nstep 2\n", encoding="utf-8")
    client = TestClient(create_app(tmp_path))

    r = client.get("/api/agent-runs/run-20261229-120000-abc123")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["id"] == "run-20261229-120000-abc123"
    assert d["successful"] is True
    assert d["steps"] == 7
    assert d["final_result"] == "SECRET_RESULT_TEXT_99"
    assert "step 2" in d["log_tail"]


def test_get_agent_run_unknown_is_404(tmp_path):
    client = TestClient(create_app(tmp_path))
    assert client.get("/api/agent-runs/run-nope").status_code == 404
    assert client.get("/api/agent-runs/..%2Fsettings").status_code in (400, 404)


def test_status_exposes_session_url_and_task_for_form_restore(tmp_path):
    _make_agent_session(tmp_path)
    client = TestClient(create_app(tmp_path))
    d = client.get("/api/record/status").json()
    sess = d["agent_session"]
    assert sess["exists"] is True
    assert sess["last_url"] == "https://shop.example/"
    assert sess["last_task"] == "open shop"


def test_agent_form_restores_url_and_task_from_session(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # form fields are auto-filled from the saved session / viewed run
    assert "autoFillAgentForm" in js
    assert "agentFormAuto" in js
    assert "last_url" in js
    assert "last_task" in js


def test_agent_panel_marks_current_session_and_viewed_run(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="agent-viewing-run"' in html
    js = client.get("/static/app.js").text
    assert "viewAgentRun" in js
    assert "viewingRunId" in js
    assert "current-session" in js
    css = client.get("/static/style.css").text
    assert ".current-session" in css
    assert ".bundle-item.running" in css
