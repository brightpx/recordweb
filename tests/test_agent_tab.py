import sys
import types

import pytest
from fastapi.testclient import TestClient

from recordweb.server import app as server_app
from recordweb.server.app import create_app


class FakeProc:
    pid = 31337

    def __init__(self, seen):
        self.seen = seen

    def poll(self):
        return None

    def terminate(self):
        self.seen["terminated"] = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.seen["killed"] = True


def test_agent_run_status_stop_with_spawn_seam(tmp_path, monkeypatch):
    seen = {}

    def fake_spawn_agent(recordings_dir, run_id, url, task, max_steps, headed,
                         model=None, resume=False, reasoning_effort=None, keep_browser_open=False):
        seen["call"] = (run_id, url, task, max_steps, headed, model)
        seen["resume"] = resume
        runs = recordings_dir / "agent-runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{run_id}.log").write_text("agent step 1: goto\n", encoding="utf-8")
        return FakeProc(seen)

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn_agent)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent/run", json={
        "url": "https://shop.example/", "task": "find the cheapest book",
        "max_steps": 7, "headed": False})
    assert r.status_code == 200, r.text
    run_id = r.json()["id"]
    assert seen["call"] == (run_id, "https://shop.example/", "find the cheapest book", 7, False, None)
    assert seen["resume"] is False
    st = client.get("/api/record/status").json()
    assert st["agent_running"] is True
    assert st["agent_id"] == run_id
    assert "agent step 1" in st["agent_log_tail"]
    # scan start conflicts while agent is running
    assert client.post("/api/record/scan", json={"url": "https://shop.example/"}).status_code == 409
    r2 = client.post("/api/agent/stop")
    assert r2.json()["stopped"] is True and seen.get("terminated") is True
    assert client.get("/api/record/status").json()["agent_running"] is False


def test_agent_run_requires_task(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not spawn")

    monkeypatch.setattr(server_app, "_spawn_agent", boom)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/agent/run", json={"task": "  "}).status_code == 400
    assert client.post("/api/agent/run", json={"url": "ftp://x", "task": "t"}).status_code == 400


def test_agent_max_steps_default_and_cap_300(tmp_path, monkeypatch):
    seen = {}

    def fake_spawn_agent(recordings_dir, run_id, url, task, max_steps, headed,
                         model=None, resume=False, reasoning_effort=None, keep_browser_open=False):
        seen["max_steps"] = max_steps
        return FakeProc(seen)

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn_agent)
    client = TestClient(create_app(tmp_path))
    # default when omitted
    r = client.post("/api/agent/run", json={"url": "https://shop.example/", "task": "work"})
    assert r.status_code == 200, r.text
    assert seen["max_steps"] == 300
    client.post("/api/agent/stop")
    # cap at 300
    r = client.post("/api/agent/run", json={
        "url": "https://shop.example/", "task": "work", "max_steps": 999})
    assert r.status_code == 200, r.text
    assert seen["max_steps"] == 300
    client.post("/api/agent/stop")
    # UI field default + max
    html = client.get("/").text
    assert 'id="agent-max-steps"' in html
    assert 'value="300"' in html
    assert 'max="300"' in html
    js = client.get("/static/app.js").text
    assert '$("#agent-max-steps").value || "300"' in js


def test_stale_profile_chrome_pids_selects_orphaned_mains_only():
    profile = r"D:\recordweb\recordings\agent-profile"
    procs = [
        {"ProcessId": 100, "ParentProcessId": 9999, "Name": "chrome.exe",
         "CommandLine": f'chrome.exe --user-data-dir={profile} --remote-debugging-port=9222'},
        {"ProcessId": 101, "ParentProcessId": 100, "Name": "chrome.exe",
         "CommandLine": f"chrome.exe --type=renderer --user-data-dir={profile}"},
        {"ProcessId": 200, "ParentProcessId": 300, "Name": "chrome.exe",
         "CommandLine": f"chrome.exe --user-data-dir={profile}"},
        {"ProcessId": 300, "ParentProcessId": 1, "Name": "python.exe",
         "CommandLine": "python -m recordweb.agent.runner"},
        {"ProcessId": 400, "ParentProcessId": 9999, "Name": "chrome.exe",
         "CommandLine": r"chrome.exe --user-data-dir=C:\other\profile"},
        {"ProcessId": 500, "ParentProcessId": 9999, "Name": "notepad.exe",
         "CommandLine": f"notepad {profile}"},
    ]
    assert server_app._stale_profile_chrome_pids(procs, profile) == [100]


def test_reap_stale_profile_chromes_taskkills_orphaned_main(tmp_path, monkeypatch):
    import json as _json
    from types import SimpleNamespace

    recordings = tmp_path / "recordings"
    profile_dir = recordings / "agent-profile"
    profile_dir.mkdir(parents=True)
    profile = str(profile_dir.resolve())
    procs = [
        {"ProcessId": 100, "ParentProcessId": 9999, "Name": "chrome.exe",
         "CommandLine": f"chrome.exe --user-data-dir={profile}"},
        {"ProcessId": 200, "ParentProcessId": 300, "Name": "chrome.exe",
         "CommandLine": f"chrome.exe --user-data-dir={profile}"},
        {"ProcessId": 300, "ParentProcessId": 1, "Name": "python.exe",
         "CommandLine": "python -m recordweb.agent.runner"},
    ]
    killed = []

    def fake_run(cmd, **kwargs):
        if cmd and cmd[0] == "powershell":
            return SimpleNamespace(stdout=_json.dumps(procs), returncode=0)
        if cmd and cmd[0] == "taskkill":
            killed.append(cmd)
            return SimpleNamespace(stdout="", returncode=0)
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(server_app.subprocess, "run", fake_run)
    if server_app.os.name == "nt":
        server_app._reap_stale_profile_chromes(recordings)
        assert len(killed) == 1
        assert killed[0][1] == "/PID" and killed[0][2] == "100" and "/T" in killed[0]


def test_make_agent_uses_local_chromium_browser(monkeypatch):
    captured = {}

    class FakeBrowser:
        def __init__(self, *args, **kwargs):
            captured["browser_args"] = args
            captured["browser_kwargs"] = kwargs

    class FakeAgent:
        def __init__(self, **kwargs):
            captured["agent_kwargs"] = kwargs

    bu = types.ModuleType("browser_use")
    bu.Agent = FakeAgent
    bu.Browser = FakeBrowser
    monkeypatch.setitem(sys.modules, "browser_use", bu)
    monkeypatch.setitem(sys.modules, "browser_use.llm", types.ModuleType("browser_use.llm"))

    from recordweb.agent.runner import _make_agent
    _make_agent("do things", "https://shop.example/", llm=object(), headed=False)
    assert captured["browser_args"] == ("chromium",)
    assert captured["browser_kwargs"]["headless"] is True
    # agent runs in its OWN persistent AI session profile, not a sidebar bundle's
    assert captured["browser_kwargs"]["user_data_dir"].replace("\\", "/").endswith("recordings/agent-profile")
    # keep_alive lets the runner snapshot browser state before stopping it
    assert captured["browser_kwargs"]["keep_alive"] is True
    assert "https://shop.example/" in captured["agent_kwargs"]["task"]


def test_run_task_surfaces_history_errors(monkeypatch):
    import asyncio as _aio

    class FakeHistory:
        history = [object(), object()]

        def is_successful(self):
            return False

        def final_result(self):
            return None

        def errors(self):
            return ["ModelAuthenticationError: 401 Invalid API key"]

    class FakeAgent:
        async def run(self, max_steps=50):
            return FakeHistory()

    monkeypatch.setattr("recordweb.agent.runner._make_agent",
                        lambda *a, **k: FakeAgent())
    from recordweb.agent.runner import run_task
    result = _aio.run(run_task("https://x.test/", "t", llm=object()))
    assert result["steps"] == 2
    assert "401" in result["error"]


def test_pipeline_steps_ui_present(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="pipeline-steps"' in html
    assert 'id="pipeline-detail"' in html
    for stage in ("record", "generate", "verify", "repair", "ready"):
        assert f'data-stage="{stage}"' in html
    js = client.get("/static/app.js").text
    assert "pipeline-steps" in js
    assert "กำลังยืนยันสคริปต์อัตโนมัติ" in js
    assert "กำลังซ่อม locator ออฟไลน์" in js
    assert "กำลังให้ AI แก้สคริปต์" not in js
    assert "renderPipeDetail" in js


def test_resolve_opencode_go_from_auth_file(tmp_path):
    import json as _json
    from recordweb.agent.runner import resolve_provider
    auth = tmp_path / "auth.json"
    auth.write_text(_json.dumps({"opencode-go": {"key": "oc-go-key", "type": "api"}}))
    env = {"RW_AGENT_PROVIDER": "opencode-go", "OPENCODE_AUTH_FILE": str(auth)}
    provider, key, model, base = resolve_provider(env)
    assert provider == "opencode-go"
    assert key == "oc-go-key"
    assert model == "kimi-k3"
    assert base == "https://opencode.ai/inference/go/openai/v1"


def test_build_llm_opencode_go_via_header_proxy(tmp_path, monkeypatch):
    import json as _json
    from recordweb.agent import runner as runner_mod
    captured = {}

    class FakeChat:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    llm_mod = types.ModuleType("browser_use.llm")
    llm_mod.ChatOpenAI = FakeChat
    llm_mod.ChatAnthropic = FakeChat
    llm_mod.ChatGoogle = FakeChat
    bu_mod = types.ModuleType("browser_use")
    bu_mod.llm = llm_mod
    monkeypatch.setitem(sys.modules, "browser_use", bu_mod)
    monkeypatch.setitem(sys.modules, "browser_use.llm", llm_mod)
    auth = tmp_path / "auth.json"
    auth.write_text(_json.dumps({"opencode-go": {"key": "oc-go-key", "type": "api"}}))
    try:
        runner_mod.build_llm({"RW_AGENT_PROVIDER": "opencode-go",
                              "OPENCODE_AUTH_FILE": str(auth)})
        assert captured["base_url"].startswith("http://127.0.0.1:")
        assert captured["model"] == "kimi-k3"
        assert captured["api_key"] == "oc-go-key"
    finally:
        runner_mod._stop_header_proxies()


def test_header_proxy_forwards_session_and_ua():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx

    seen = {}

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen["body"] = self.rfile.read(length)
            seen["session"] = self.headers.get("x-opencode-session")
            seen["ua"] = self.headers.get("User-Agent")
            seen["auth"] = self.headers.get("Authorization")
            seen["path"] = self.path
            payload = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    from recordweb.agent import runner as runner_mod
    port = runner_mod._start_header_proxy(
        f"http://127.0.0.1:{upstream.server_address[1]}/v1", "sess-xyz")
    try:
        r = httpx.post(f"http://127.0.0.1:{port}/chat/completions",
                       json={"model": "kimi-k3", "messages": []},
                       headers={"Authorization": "Bearer oc-go-key"}, timeout=10)
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert seen["session"] == "sess-xyz"
        assert seen["ua"] == "recordweb-agent/1.0"
        assert seen["auth"] == "Bearer oc-go-key"
        assert seen["path"] == "/v1/chat/completions"
        assert b'"kimi-k3"' in seen["body"]
    finally:
        runner_mod._stop_header_proxies()
        upstream.shutdown()


def test_ensure_utf8_stdio_reconfigures_streams():
    calls = []

    class FakeStream:
        def reconfigure(self, encoding=None, errors=None):
            calls.append((encoding, errors))

    from recordweb.agent.runner import _ensure_utf8_stdio
    _ensure_utf8_stdio(streams=[FakeStream(), FakeStream()])
    assert calls == [("utf-8", "replace"), ("utf-8", "replace")]


def test_summarize_result_one_line():
    from recordweb.agent.runner import _summarize_result
    s = _summarize_result({"successful": True, "steps": 4,
                           "final_result": "บรรทัดที่หนึ่ง\nบรรทัดที่สอง £13.99"})
    assert "successful=True" in s and "steps=4" in s
    assert "\n" not in s and "บรรทัดที่หนึ่ง บรรทัดที่สอง" in s


def test_build_llm_missing_key_raises(monkeypatch):
    from recordweb.agent.runner import AgentError, build_llm
    for k in ("RW_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(AgentError, match="missing LLM API key"):
        build_llm({"RW_AGENT_PROVIDER": "openai"})


def test_build_llm_openai_with_base_url(monkeypatch):
    captured = {}

    class FakeChat:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    llm_mod = types.ModuleType("browser_use.llm")
    llm_mod.ChatOpenAI = FakeChat
    llm_mod.ChatAnthropic = FakeChat
    llm_mod.ChatGoogle = FakeChat
    bu_mod = types.ModuleType("browser_use")
    bu_mod.llm = llm_mod
    monkeypatch.setitem(sys.modules, "browser_use", bu_mod)
    monkeypatch.setitem(sys.modules, "browser_use.llm", llm_mod)

    from recordweb.agent.runner import build_llm
    llm = build_llm({"RW_AGENT_PROVIDER": "openai", "RW_LLM_API_KEY": "sk-test",
                     "RW_LLM_MODEL": "gpt-x", "RW_LLM_BASE_URL": "https://example.test/v1"})
    assert isinstance(llm, FakeChat)
    assert captured["model"] == "gpt-x"
    assert captured["api_key"] == "sk-test"
    assert captured["base_url"] == "https://example.test/v1"
