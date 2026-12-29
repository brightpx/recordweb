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
