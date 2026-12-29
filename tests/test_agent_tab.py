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

    def fake_spawn_agent(recordings_dir, run_id, url, task, max_steps, headed):
        seen["call"] = (run_id, url, task, max_steps, headed)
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
    assert seen["call"] == (run_id, "https://shop.example/", "find the cheapest book", 7, False)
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
