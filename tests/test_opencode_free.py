import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from recordweb.server.app import create_app


def _make_opencode_db(tmp_path, token="tok_console_123", org="wrk_test_org"):
    db = tmp_path / "opencode.db"
    con = sqlite3.connect(db)
    con.execute("create table account (access_token text, token_expiry integer)")
    con.execute("insert into account values (?, ?)", (token, 4102444800000))  # year 2100
    con.execute("create table account_state (active_org_id text)")
    con.execute("insert into account_state values (?)", (org,))
    con.commit()
    con.close()
    return db


def test_resolve_provider_opencode_uses_console_db_and_free_default(tmp_path, monkeypatch):
    from recordweb.agent.runner import resolve_provider

    db = _make_opencode_db(tmp_path, token="console_tok", org="wrk_1")
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode")
    monkeypatch.delenv("RW_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("RW_LLM_MODEL", raising=False)
    monkeypatch.setenv("OPENCODE_DB_FILE", str(db))

    provider, key, model, base_url = resolve_provider(os.environ)
    assert provider == "opencode"
    assert key == "console_tok"
    assert model == "deepseek-v4.1-flash-free"
    assert base_url == "https://opencode.ai/inference/openai/v1"


def test_opencode_proxy_augments_request_for_free_gate(tmp_path, monkeypatch):
    from recordweb.agent import runner

    db = _make_opencode_db(tmp_path, token="console_tok", org="wrk_org_1")
    monkeypatch.setenv("OPENCODE_DB_FILE", str(db))

    captured = {}

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            captured["headers"] = {k.lower(): v for k, v in self.headers.items()}
            captured["body"] = json.loads(body.decode("utf-8"))
            resp = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        port = runner._start_header_proxy(
            f"http://127.0.0.1:{upstream.server_address[1]}", "ses_test_fixed_1234567890abcd",
            provider="opencode", env=os.environ)

        import httpx
        payload = {
            "model": "deepseek-v4.1-flash-free",
            "messages": [
                {"role": "system", "content": "You are a browser agent."},
                {"role": "user", "content": "Open example.com"},
            ],
            "tools": [{"type": "function", "function": {"name": "navigate", "description": "go", "parameters": {"type": "object", "properties": {}}}}],
            "stream": False,
        }
        r = httpx.post(f"http://127.0.0.1:{port}/v1/chat/completions",
                       headers={"Authorization": "Bearer console_tok", "Content-Type": "application/json"},
                       content=json.dumps(payload), timeout=30)
        assert r.status_code == 200
    finally:
        upstream.shutdown()
        upstream.server_close()
        runner._stop_header_proxies()

    h = captured["headers"]
    assert h["x-opencode-client"] == "cli"
    assert h["x-opencode-org-id"] == "wrk_org_1"
    assert h["x-opencode-project"] == "recordweb-agent"
    assert h["x-opencode-session"].startswith("ses_")
    assert h["x-opencode-session-id"] == h["x-opencode-session"]
    assert h["x-opencode-request"].startswith("msg_")
    assert "opencode/" in h["user-agent"]

    body = captured["body"]
    assert body["stream"] is True
    assert body["stream_options"]["include_usage"] is True
    # OpenCode main prompt prepended; browser-use system prompt preserved.
    assert body["messages"][0]["role"] == "system"
    assert "You are opencode" in body["messages"][0]["content"]
    assert any(m.get("content") == "You are a browser agent." for m in body["messages"])
    # All 11 required OpenCode tools present, plus the caller's tool.
    names = [t["function"]["name"] for t in body["tools"]]
    for required in ("bash", "edit", "glob", "grep", "read", "skill", "task", "todowrite", "webfetch", "websearch", "write"):
        assert required in names
    assert "navigate" in names
    assert body["tool_choice"] == "auto"


def test_settings_show_zen_presets_for_opencode_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode")
    monkeypatch.delenv("RW_LLM_MODEL", raising=False)
    client = TestClient(create_app(tmp_path))
    r = client.get("/api/settings")
    assert r.status_code == 200
    d = r.json()
    assert d["provider"] == "opencode"
    ids = [m["id"] for m in d["presets"]]
    assert "deepseek-v4.1-flash-free" in ids
    # selecting model applies to opencode provider
    r2 = client.post("/api/settings", json={"model": "deepseek-v4.1-flash-free"})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["selected_model"] == "deepseek-v4.1-flash-free"
    assert d2["effective_model"] == "deepseek-v4.1-flash-free"
    assert d2["effective_source"] == "settings"
