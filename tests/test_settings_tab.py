"""Settings tab: OpenCode Go model presets, persisted and applied to agent runs."""
import json
import os

from fastapi.testclient import TestClient

from recordweb.server import app as server_app
from recordweb.server.app import create_app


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


def test_settings_defaults_and_presets(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode-go")
    monkeypatch.delenv("RW_LLM_MODEL", raising=False)
    client = TestClient(create_app(tmp_path))
    r = client.get("/api/settings")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["provider"] == "opencode-go"
    assert d["selected_model"] == ""
    assert d["effective_model"] == "kimi-k3"
    assert d["effective_source"] == "default"
    ids = [m["id"] for m in d["presets"]]
    assert "kimi-k3" in ids and "glm-5.3-flash" in ids
    assert any(m.get("recommended") for m in d["presets"])


def test_settings_post_persists_and_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode-go")
    monkeypatch.delenv("RW_LLM_MODEL", raising=False)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/settings", json={"model": "glm-5.3-flash"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["selected_model"] == "glm-5.3-flash"
    assert d["effective_model"] == "glm-5.3-flash"
    assert d["effective_source"] == "settings"
    # persisted to disk, loaded by a fresh app instance
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["opencode_go_model"] == "glm-5.3-flash"
    client2 = TestClient(create_app(tmp_path))
    assert client2.get("/api/settings").json()["effective_model"] == "glm-5.3-flash"
    # empty model resets to server default
    r2 = client.post("/api/settings", json={"model": ""})
    d2 = r2.json()
    assert d2["selected_model"] == ""
    assert d2["effective_model"] == "kimi-k3"
    assert d2["effective_source"] == "default"
    # junk model id rejected
    assert client.post("/api/settings", json={"model": "../bad model"}).status_code == 400


def test_saved_model_ignored_for_other_providers(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_PROVIDER", "openai")
    monkeypatch.setenv("RW_LLM_MODEL", "gpt-x")
    client = TestClient(create_app(tmp_path))
    client.post("/api/settings", json={"model": "glm-5.3-flash"})
    d = client.get("/api/settings").json()
    assert d["selected_model"] == "glm-5.3-flash"
    assert d["effective_model"] == "gpt-x"
    assert d["effective_source"] == "env"


def test_settings_models_live_and_preset_fallback(tmp_path, monkeypatch):
    live = [{
        "id": "x-flash", "name": "X Flash", "description": "d", "vision": True,
        "tools": True, "price_in": 0.1, "price_out": 0.2, "context": 1000,
        "recommended": False,
    }]
    calls = []

    def fake_fetch(env=None):
        calls.append(1)
        return live

    monkeypatch.setattr(server_app, "_fetch_opencode_go_models", fake_fetch)
    client = TestClient(create_app(tmp_path))
    d = client.get("/api/settings/models").json()
    assert d["source"] == "live"
    assert [m["id"] for m in d["models"]] == ["x-flash"]
    # cached on the second read
    client.get("/api/settings/models")
    assert len(calls) == 1
    # refresh forces a fetch
    client.get("/api/settings/models?refresh=1")
    assert len(calls) == 2

    def boom(env=None):
        raise RuntimeError("offline")

    monkeypatch.setattr(server_app, "_fetch_opencode_go_models", boom)
    d2 = client.get("/api/settings/models?refresh=1").json()
    assert d2["source"] in ("live", "preset")
    assert d2["models"]
    # a fresh app with no cache falls back to built-in presets
    client2 = TestClient(create_app(tmp_path / "fresh"))
    d3 = client2.get("/api/settings/models").json()
    assert d3["source"] == "preset"
    assert any(m["id"] == "kimi-k3" for m in d3["models"])


def test_agent_run_passes_saved_model_only_for_opencode_go(tmp_path, monkeypatch):
    seen = {}

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None, keep_browser_open=False):
        seen["model"] = model
        seen["reasoning_effort"] = reasoning_effort
        return _FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode-go")
    monkeypatch.delenv("RW_LLM_MODEL", raising=False)
    client = TestClient(create_app(tmp_path))
    # no saved model -> let the runner use env/default
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert seen["model"] is None
    client.post("/api/agent/stop")
    client.post("/api/settings", json={"model": "glm-5.3-flash"})
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert seen["model"] == "glm-5.3-flash"
    st = client.get("/api/record/status").json()
    assert st["agent_model"] == "glm-5.3-flash"
    client.post("/api/agent/stop")
    # non opencode-go provider ignores the saved preset
    monkeypatch.setenv("RW_AGENT_PROVIDER", "openai")
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert seen["model"] is None


def test_normalize_go_models_filters_vision_chat_with_tools():
    from recordweb.agent.presets import normalize_go_models
    payload = {"data": [
        {"id": "good-vision", "name": "Good", "type": "chat", "description": "d",
         "modalities": {"input": ["text", "image/png"]},
         "capabilities": {"tools": {"supported": True}},
         "limit": {"context": 1000000},
         "cost": {"text": {"input": {"price": 0.15}, "output": {"price": 0.5}}}},
        {"id": "no-vision", "name": "NoVis", "type": "chat",
         "modalities": {"input": ["text"]},
         "capabilities": {"tools": {"supported": True}}},
        {"id": "no-tools", "name": "NoTools", "type": "chat",
         "modalities": {"input": ["text", "image/png"]},
         "capabilities": {"tools": {"supported": False}}},
        {"id": "embed", "name": "Emb", "type": "embedding"},
    ]}
    out = normalize_go_models(payload)
    assert [m["id"] for m in out] == ["good-vision"]
    m = out[0]
    assert m["vision"] is True and m["tools"] is True
    assert m["price_in"] == 0.15 and m["price_out"] == 0.5
    assert m["context"] == 1000000 and m["recommended"] is False


def test_runner_model_flag_overrides_env(tmp_path, monkeypatch):
    from recordweb.agent import runner
    seen = {}

    async def fake_run_task(url, task, max_steps=50, headed=True, use_vision=True,
                            **kwargs):
        seen["model"] = os.environ.get("RW_LLM_MODEL")
        return {"url": url, "task": task, "successful": True,
                "final_result": "ok", "steps": 1, "error": None}

    monkeypatch.setattr(runner, "run_task", fake_run_task)
    monkeypatch.setenv("RW_LLM_MODEL", "old-model")
    out = tmp_path / "out.json"
    code = runner.main(["--task", "t", "--out", str(out), "--model", "glm-5.3-flash"])
    assert code == 0
    assert seen["model"] == "glm-5.3-flash"
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["model"] == "glm-5.3-flash"


def test_settings_tab_in_static_ui(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'data-tab="settings"' in html
    assert 'data-tab-panel="settings"' in html
    assert 'id="settings-panel"' in html
    assert 'id="model-presets"' in html
    js = client.get("/static/app.js").text
    assert "/api/settings" in js and "/api/settings/models" in js
    css = client.get("/static/style.css").text
    assert ".model-card" in css and ".model-grid" in css


def test_reasoning_effort_persists_and_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode-go")
    monkeypatch.delenv("RW_REASONING_EFFORT", raising=False)
    client = TestClient(create_app(tmp_path))
    d = client.get("/api/settings").json()
    assert d["reasoning_effort"] == ""
    assert d["effective_reasoning_effort"] == ""

    r = client.post("/api/settings", json={"reasoning_effort": "high"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["reasoning_effort"] == "high"
    assert d["effective_reasoning_effort"] == "high"
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["reasoning_effort"] == "high"

    # posting only a model must not clear the saved effort
    client.post("/api/settings", json={"model": "glm-5.3-flash"})
    assert client.get("/api/settings").json()["reasoning_effort"] == "high"

    # explicit empty clears back to the server default
    r2 = client.post("/api/settings", json={"reasoning_effort": ""})
    assert r2.status_code == 200
    assert r2.json()["effective_reasoning_effort"] == ""


def test_reasoning_effort_valid_levels_and_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode-go")
    client = TestClient(create_app(tmp_path))
    for level in ("low", "medium", "high", "max"):
        r = client.post("/api/settings", json={"reasoning_effort": level})
        assert r.status_code == 200, (level, r.text)
        assert r.json()["effective_reasoning_effort"] == level
    assert client.post("/api/settings",
                       json={"reasoning_effort": "ultra"}).status_code == 400
    # env provides the effective value when nothing is saved
    client.post("/api/settings", json={"reasoning_effort": ""})
    monkeypatch.setenv("RW_REASONING_EFFORT", "medium")
    assert client.get("/api/settings").json()["effective_reasoning_effort"] == "medium"


def test_agent_run_passes_saved_reasoning_effort(tmp_path, monkeypatch):
    seen = {}

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None,
                   keep_browser_open=False):
        seen["reasoning_effort"] = reasoning_effort
        return _FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    monkeypatch.setenv("RW_AGENT_PROVIDER", "opencode-go")
    monkeypatch.delenv("RW_REASONING_EFFORT", raising=False)
    client = TestClient(create_app(tmp_path))
    client.post("/api/settings", json={"reasoning_effort": "max"})
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert seen["reasoning_effort"] == "max"
    st = client.get("/api/record/status").json()
    assert st["agent_reasoning_effort"] == "max"
    client.post("/api/agent/stop")
    # non-OpenCode providers ignore the saved effort
    monkeypatch.setenv("RW_AGENT_PROVIDER", "openai")
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert seen["reasoning_effort"] is None


def test_runner_build_llm_passes_reasoning_effort(monkeypatch):
    import sys
    import types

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
    build_llm({"RW_AGENT_PROVIDER": "openai", "RW_LLM_API_KEY": "sk-test",
               "RW_REASONING_EFFORT": "high"})
    assert captured.get("reasoning_effort") == "high"
    captured.clear()
    build_llm({"RW_AGENT_PROVIDER": "openai", "RW_LLM_API_KEY": "sk-test"})
    assert captured.get("reasoning_effort") is None


def test_runner_cli_reasoning_effort_override(tmp_path, monkeypatch):
    from recordweb.agent import runner
    seen = {}

    async def fake_run_task(url, task, max_steps=50, headed=True, use_vision=True,
                            **kwargs):
        seen["effort"] = os.environ.get("RW_REASONING_EFFORT")
        return {"url": url, "task": task, "successful": True,
                "final_result": "ok", "steps": 1, "error": None}

    monkeypatch.setattr(runner, "run_task", fake_run_task)
    monkeypatch.delenv("RW_REASONING_EFFORT", raising=False)
    out = tmp_path / "out.json"
    code = runner.main(["--task", "t", "--out", str(out),
                        "--reasoning-effort", "low"])
    assert code == 0
    assert seen["effort"] == "low"
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["reasoning_effort"] == "low"


def test_settings_tab_has_reasoning_effort_controls(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="effort-controls"' in html
    for level in ("low", "medium", "high", "max"):
        assert f'data-effort="{level}"' in html
    js = client.get("/static/app.js").text
    assert "reasoning_effort" in js
    assert "effort-controls" in js
    css = client.get("/static/style.css").text
    assert ".effort-btn" in css
