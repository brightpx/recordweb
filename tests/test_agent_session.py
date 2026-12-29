"""AI session persistence: conversation + browser state save/restore."""
import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from recordweb.agent import runner
from recordweb.server import app as server_app
from recordweb.server.app import create_app


def _turn(n):
    """A realistic pydantic-ai turn (text + tool call/return)."""
    return [
        ModelRequest(parts=[UserPromptPart(content=f"task {n}")]),
        ModelResponse(parts=[ToolCallPart(tool_name="python",
                                          args={"code": "print(1)"},
                                          tool_call_id=f"c{n}")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="python", content="1",
                                           tool_call_id=f"c{n}")]),
        ModelResponse(parts=[TextPart(content=f"answer {n}")]),
    ]


class FakeBrowser:
    def __init__(self):
        self.name = None
        self.keep_alive = True
        self.start_calls = 0
        self.stop_calls = 0

    async def start(self):
        if self.name is None:  # idempotent like browser-use's Browser.start
            self.start_calls += 1
            self.name = "fake-browser"

    async def stop(self):
        self.stop_calls += 1
        self.name = None


class FakeHistory:
    def __init__(self, errors=None, final="done", steps=1):
        self._errors = list(errors or [])
        self._final = final
        self._steps = steps
        self.history = [object()]

    def final_result(self):
        return None if self._errors else self._final

    def errors(self):
        return self._errors

    def is_successful(self):
        return not self._errors

    def number_of_steps(self):
        return self._steps


class FakeAgent:
    def __init__(self, browser=None, *, fail_empty=False, next_compacted=None):
        self.browser = browser
        self.task = None
        self._history = None
        self._compacted = {}
        self._continue = False
        self.calls = []
        self.closed = False
        self.fail_empty = fail_empty
        self.next_compacted = next_compacted

    def add_new_task(self, task):
        self.calls.append(("add_new_task", task, self._continue,
                           list(self._history or []), dict(self._compacted or {})))
        self.task = task
        self._continue = True

    async def run(self, max_steps=50):
        if self.browser is not None:
            await self.browser.start()
        self.calls.append(("run", self.task, self._continue,
                           list(self._history or []), dict(self._compacted or {}),
                           max_steps))
        if self.fail_empty:
            self._history = None
            return FakeHistory(errors=["ModelHTTPError: 429 quota"])
        prev = list(self._history or []) if self._continue else []
        n = len(prev) // 4 + 1
        self._history = prev + _turn(n)
        self._compacted = self.next_compacted if self.next_compacted is not None else {
            "checkpoint": None, "covered": 0, "usage_after": 0}
        return FakeHistory(final=f"answer {n}", steps=1)

    async def close(self):
        self.closed = True


def _patch_runner(monkeypatch, *, fail_empty=False, next_compacted=None):
    made = []
    restore_calls = []

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser(), fail_empty=fail_empty,
                          next_compacted=next_compacted)
        agent.make_kwargs = {"task": task, "url": url, "headed": headed,
                             "use_vision": use_vision, "keep_alive": keep_alive}
        made.append(agent)
        return agent

    captured = {
        "cookies": [{
            "name": "sid", "value": "abc123", "domain": "shop.test",
            "path": "/", "session": True, "expires": -1, "httpOnly": True,
            "secure": True, "sameSite": "Lax", "priority": "Medium",
            "size": 12, "sourceScheme": "Secure", "sourcePort": 443,
        }],
        "origins": {"https://shop.test": {"token": "xyz"}},
    }

    async def fake_capture(browser):
        return json.loads(json.dumps(captured))

    async def fake_restore(browser, state):
        restore_calls.append((browser, state))
        return {"cookies": len(state.get("cookies") or []),
                "origins": len(state.get("origins") or {})}

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", fake_capture)
    monkeypatch.setattr(runner, "_restore_browser_state", fake_restore)
    return made, restore_calls, captured


def test_run_task_saves_and_continues_conversation_and_browser_state(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    made, restore_calls, captured = _patch_runner(monkeypatch)

    r1 = asyncio.run(runner.run_task("https://shop.test/", "login",
                                     llm=object(), session_dir=session_dir))
    assert r1["successful"] is True
    assert r1["resumed"] is False
    assert r1["session_saved"] is True
    assert r1["session_turns"] == 1
    a1 = made[0]
    assert a1._continue is False
    assert a1.make_kwargs["keep_alive"] is True
    assert "login" in a1.make_kwargs["task"]
    assert a1.browser.stop_calls == 1
    assert a1.closed is True
    meta1 = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert meta1["turns"] == 1
    assert meta1["last_task"] == "login"
    assert meta1["last_url"] == "https://shop.test/"
    assert meta1["session_id"]
    assert json.loads((session_dir / "browser_state.json").read_text(encoding="utf-8")) == captured
    hist1 = ModelMessagesTypeAdapter.validate_json(
        (session_dir / "history.json").read_bytes())
    assert len(hist1) == 4
    assert restore_calls == []

    r2 = asyncio.run(runner.run_task("https://shop.test/", "buy",
                                     llm=object(), session_dir=session_dir,
                                     resume=True))
    assert r2["resumed"] is True
    assert r2["session_saved"] is True
    assert r2["session_turns"] == 2
    a2 = made[1]
    assert a2._continue is True
    assert a2.browser.stop_calls == 1
    assert a2.closed is True
    # conversation was restored and continued through add_new_task
    assert a2.calls[0][0] == "add_new_task"
    assert "buy" in a2.calls[0][1]
    assert len(a2.calls[0][3]) == 4
    run_call = next(c for c in a2.calls if c[0] == "run")
    assert run_call[2] is True
    assert len(run_call[3]) == 4
    # browser state restored before the agent ran
    assert len(restore_calls) == 1 and restore_calls[0][0] is a2.browser
    assert restore_calls[0][1]["cookies"][0]["name"] == "sid"
    assert a2.browser.start_calls >= 1
    hist2 = ModelMessagesTypeAdapter.validate_json(
        (session_dir / "history.json").read_bytes())
    assert len(hist2) == 8
    meta2 = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert meta2["turns"] == 2
    assert meta2["last_task"] == "buy"
    assert meta2["session_id"] == meta1["session_id"]  # stable provider session id


def test_run_task_new_session_replaces_saved_conversation(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    made, restore_calls, _ = _patch_runner(monkeypatch)
    asyncio.run(runner.run_task("https://shop.test/", "first",
                                llm=object(), session_dir=session_dir))
    meta1 = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))

    r2 = asyncio.run(runner.run_task("https://shop.test/", "fresh start",
                                     llm=object(), session_dir=session_dir,
                                     resume=False))
    assert r2["resumed"] is False and r2["session_turns"] == 1
    a2 = made[1]
    run_call = next(c for c in a2.calls if c[0] == "run")
    assert run_call[2] is False
    assert run_call[3] == []  # no prior history loaded
    assert all(c[0] != "add_new_task" for c in a2.calls)
    assert restore_calls == []
    hist2 = ModelMessagesTypeAdapter.validate_json(
        (session_dir / "history.json").read_bytes())
    assert len(hist2) == 4
    meta2 = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert meta2["turns"] == 1 and meta2["last_task"] == "fresh start"
    assert meta2["session_id"] != meta1["session_id"]


def test_run_task_resume_without_saved_session_starts_fresh(tmp_path, monkeypatch):
    session_dir = tmp_path / "missing-session"
    made, restore_calls, _ = _patch_runner(monkeypatch)
    r = asyncio.run(runner.run_task("https://shop.test/", "first",
                                    llm=object(), session_dir=session_dir,
                                    resume=True))
    assert r["resumed"] is False
    assert r["session_saved"] is True
    assert made[0]._continue is False
    assert restore_calls == []
    assert (session_dir / "session.json").exists()


def test_failed_run_does_not_clobber_saved_session(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)
    asyncio.run(runner.run_task("https://shop.test/", "first",
                                llm=object(), session_dir=session_dir))
    hist_before = (session_dir / "history.json").read_bytes()
    meta_before = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    state_before = json.loads((session_dir / "browser_state.json").read_text(encoding="utf-8"))

    made, restore_calls, _ = _patch_runner(monkeypatch, fail_empty=True)
    r2 = asyncio.run(runner.run_task("https://shop.test/", "second",
                                     llm=object(), session_dir=session_dir,
                                     resume=True))
    assert "429" in r2["error"]
    assert r2["session_saved"] is False
    assert made[0].closed is True
    assert made[0].browser.stop_calls == 1
    assert len(restore_calls) == 1
    assert (session_dir / "history.json").read_bytes() == hist_before
    meta_after = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    # run start was recorded, but the last completed turn stays intact
    assert meta_after["in_progress"] is True
    assert meta_after["pending_task"] == "second"
    for k in ("turns", "last_task", "last_url", "session_id"):
        assert meta_after[k] == meta_before[k]
    assert json.loads((session_dir / "browser_state.json").read_text(encoding="utf-8")) == state_before


def test_resume_exception_does_not_overwrite_saved_session(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)
    asyncio.run(runner.run_task("https://shop.test/", "first",
                                llm=object(), session_dir=session_dir))
    hist_before = (session_dir / "history.json").read_bytes()
    meta_before = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    state_before = (session_dir / "browser_state.json").read_text(encoding="utf-8")

    made = []

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser())

        async def boom(max_steps=50):
            await agent.browser.start()
            raise RuntimeError("browser crashed mid-task")

        agent.run = boom
        made.append(agent)
        return agent

    async def fake_capture(browser):
        return {"cookies": [], "origins": {}}

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", fake_capture)
    with pytest.raises(RuntimeError, match="browser crashed"):
        asyncio.run(runner.run_task("https://shop.test/", "second",
                                    llm=object(), session_dir=session_dir,
                                    resume=True))
    # the restored pre-run transcript must not be re-saved as a new turn
    assert (session_dir / "history.json").read_bytes() == hist_before
    meta_after = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert meta_after["in_progress"] is True
    assert meta_after["pending_task"] == "second"
    for k in ("turns", "last_task", "last_url", "session_id"):
        assert meta_after[k] == meta_before[k]
    assert (session_dir / "browser_state.json").read_text(encoding="utf-8") == state_before
    assert made[0].closed is True
    assert made[0].browser.stop_calls == 1


def test_session_metadata_saved_at_run_start_before_completion(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    seen = {}
    made = []

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser())
        orig_run = agent.run

        async def inspecting_run(max_steps=50):
            seen["meta_start"] = json.loads(
                (session_dir / "session.json").read_text(encoding="utf-8"))
            seen["history_exists"] = (session_dir / "history.json").exists()
            seen["bstate_start"] = json.loads(
                (session_dir / "browser_state.json").read_text(encoding="utf-8"))
            return await orig_run(max_steps)

        agent.run = inspecting_run
        made.append(agent)
        return agent

    async def fake_capture(browser):
        return {"cookies": [{"name": "sid", "value": "early", "domain": "shop.test",
                             "path": "/", "session": True, "expires": -1}],
                "origins": {}}

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", fake_capture)
    r = asyncio.run(runner.run_task("https://shop.test/", "long login task",
                                    llm=object(), session_dir=session_dir))
    assert r["session_saved"] is True
    m = seen["meta_start"]
    assert m["in_progress"] is True
    assert m["pending_task"] == "long login task"
    assert m["pending_url"] == "https://shop.test/"
    assert m["turns"] == 0
    assert m["session_id"]
    assert m["started_at"]
    assert seen["history_exists"] is True
    # initial browser snapshot is taken before the agent task completes
    assert seen["bstate_start"]["cookies"][0]["value"] == "early"
    final_meta = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert final_meta["in_progress"] is False
    assert final_meta["turns"] == 1
    assert final_meta["last_task"] == "long login task"
    assert "pending_task" not in final_meta
    assert final_meta["session_id"] == m["session_id"]


def test_aborted_fresh_run_persists_finally_browser_snapshot(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    calls = {"n": 0}

    async def capture(browser):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"cookies": [], "origins": {}}  # early snapshot: not logged in
        return {"cookies": [{"name": "sid", "value": "late", "domain": "shop.test",
                             "path": "/"}], "origins": {}}

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser())

        async def boom(max_steps=50):
            await agent.browser.start()
            raise RuntimeError("network died")

        agent.run = boom
        return agent

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", capture)
    with pytest.raises(RuntimeError, match="network died"):
        asyncio.run(runner.run_task("https://shop.test/", "login", llm=object(),
                                    session_dir=session_dir))
    assert calls["n"] >= 2
    state = json.loads((session_dir / "browser_state.json").read_text(encoding="utf-8"))
    assert state["cookies"][0]["value"] == "late"
    meta = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert meta["in_progress"] is True and meta["turns"] == 0


def test_periodic_browser_snapshot_saved_during_long_run(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_SESSION_SNAPSHOT_INTERVAL", "0.02")
    session_dir = tmp_path / "agent-session"
    seq = {"n": 0}
    mid = {}
    made = []

    async def fake_capture(browser):
        seq["n"] += 1
        return {"cookies": [{"name": "sid", "value": f"v{seq['n']}",
                             "domain": "x.test", "path": "/"}], "origins": {}}

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser())
        orig_run = agent.run

        async def slow_run(max_steps=50):
            await asyncio.sleep(0.25)
            mid["state"] = json.loads(
                (session_dir / "browser_state.json").read_text(encoding="utf-8"))
            mid["meta"] = json.loads(
                (session_dir / "session.json").read_text(encoding="utf-8"))
            return await orig_run(max_steps)

        agent.run = slow_run
        made.append(agent)
        return agent

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", fake_capture)
    r = asyncio.run(runner.run_task("https://shop.test/", "slow task",
                                    llm=object(), session_dir=session_dir))
    # initial snapshot is v1, periodic snapshots advanced while the task ran
    assert mid["state"]["cookies"][0]["value"] != "v1"
    assert mid["meta"]["in_progress"] is True
    assert seq["n"] >= 3
    final_state = json.loads(
        (session_dir / "browser_state.json").read_text(encoding="utf-8"))
    assert final_state["cookies"][0]["value"] == f"v{seq['n']}"
    assert r["session_saved"] is True


def test_interrupted_fresh_run_preserves_pending_session_and_restores_cookies(
        tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    made = []

    def fail_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser())

        async def boom(max_steps=50):
            await asyncio.sleep(0.02)
            raise RuntimeError("killed mid-run")

        agent.run = boom
        made.append(agent)
        return agent

    async def fake_capture(browser):
        return {"cookies": [{"name": "sid", "value": "abc", "domain": "shop.test",
                             "path": "/", "session": True, "expires": -1}],
                "origins": {}}

    monkeypatch.setattr(runner, "_make_agent", fail_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", fake_capture)
    with pytest.raises(RuntimeError, match="killed mid-run"):
        asyncio.run(runner.run_task("https://shop.test/", "login please",
                                    llm=object(), session_dir=session_dir))
    pending = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert pending["in_progress"] is True
    assert pending["pending_task"] == "login please"
    assert pending["turns"] == 0
    assert json.loads((session_dir / "history.json").read_text(encoding="utf-8")) == []
    assert json.loads((session_dir / "browser_state.json").read_text(encoding="utf-8"))[
        "cookies"][0]["name"] == "sid"

    # continuing a crashed fresh session restores the browser cookies even
    # though there is no completed conversation transcript yet
    made2, restore_calls, _ = _patch_runner(monkeypatch)
    r2 = asyncio.run(runner.run_task("https://shop.test/", "do the thing",
                                     llm=object(), session_dir=session_dir,
                                     resume=True))
    assert r2["resumed"] is True
    assert r2["session_saved"] is True
    assert r2["session_turns"] == 1
    assert len(restore_calls) == 1
    assert restore_calls[0][1]["cookies"][0]["name"] == "sid"
    a2 = made2[0]
    run_call = next(c for c in a2.calls if c[0] == "run")
    assert run_call[2] is False  # no prior conversation to continue
    assert run_call[3] == []
    assert all(c[0] != "add_new_task" for c in a2.calls)
    final_meta = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert final_meta["in_progress"] is False
    assert final_meta["turns"] == 1 and final_meta["last_task"] == "do the thing"


def test_new_session_resets_saved_state_at_run_start(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)
    asyncio.run(runner.run_task("https://shop.test/", "old task",
                                llm=object(), session_dir=session_dir))
    seen = {}

    async def empty_capture(browser):
        return {"cookies": [], "origins": {}}

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = FakeAgent(FakeBrowser())

        async def abort_run(max_steps=50):
            await agent.browser.start()
            seen["meta"] = json.loads(
                (session_dir / "session.json").read_text(encoding="utf-8"))
            seen["meta"]["_document"] = None
            seen["history"] = json.loads(
                (session_dir / "history.json").read_text(encoding="utf-8"))
            seen["old_state_exists"] = (session_dir / "browser_state.json").exists()
            raise RuntimeError("new run aborted")

        agent.run = abort_run
        return agent

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", empty_capture)
    with pytest.raises(RuntimeError, match="new run aborted"):
        asyncio.run(runner.run_task("https://shop.test/", "fresh task",
                                    llm=object(), session_dir=session_dir,
                                    resume=False))
    assert seen["meta"]["pending_task"] == "fresh task"
    assert seen["meta"]["turns"] == 0
    assert seen["meta"]["in_progress"] is True
    assert seen["meta"].get("last_task", "") == ""
    assert seen["history"] == []
    assert seen["old_state_exists"] is False  # stale snapshot was cleared
    after = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert after["in_progress"] is True
    assert after["pending_task"] == "fresh task"


def test_run_task_persists_compaction_checkpoint(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    checkpoint = ModelRequest(parts=[UserPromptPart(content="conversation summary")])
    _patch_runner(monkeypatch, next_compacted={
        "checkpoint": checkpoint, "covered": 2, "usage_after": 1})
    asyncio.run(runner.run_task("https://shop.test/", "long task",
                                llm=object(), session_dir=session_dir))

    made, _, _ = _patch_runner(monkeypatch)
    asyncio.run(runner.run_task("https://shop.test/", "follow-up",
                                llm=object(), session_dir=session_dir,
                                resume=True))
    a2 = made[0]
    add_call = next(c for c in a2.calls if c[0] == "add_new_task")
    restored = add_call[4]
    assert restored["covered"] == 2 and restored["usage_after"] == 1
    cp = restored["checkpoint"]
    assert isinstance(cp, ModelRequest)
    assert cp.parts[0].content == "conversation summary"


def test_cookie_params_keep_session_cookie_without_expiry():
    raw = [
        {"name": "s", "value": "1", "domain": ".x.test", "path": "/",
         "session": True, "expires": -1, "httpOnly": True, "secure": True,
         "sameSite": "Lax", "size": 10, "priority": "Medium",
         "sourceScheme": "Secure", "sourcePort": 443},
        {"name": "p", "value": "2", "domain": "x.test", "path": "/",
         "session": False, "expires": 1893456000.0, "httpOnly": False,
         "secure": False, "sameSite": "None", "priority": "Low", "size": 5},
    ]
    out = runner._cookie_params(raw)
    assert out[0] == {"name": "s", "value": "1", "domain": ".x.test", "path": "/",
                      "httpOnly": True, "secure": True, "sameSite": "Lax",
                      "priority": "Medium"}
    assert out[1]["expires"] == 1893456000.0
    for banned in ("session", "size", "sourceScheme", "sourcePort"):
        assert banned not in out[0]


def test_capture_and_restore_browser_state_roundtrip(monkeypatch):
    class B:
        name = "b1"

    calls = []

    def fake_cdp(browser, method, session_id=None, **params):
        calls.append((method, session_id, params))
        if method == "Storage.getCookies":
            return {"cookies": [{
                "name": "s", "value": "1", "domain": "example.test", "path": "/",
                "session": True, "expires": -1, "httpOnly": True, "secure": True,
                "sameSite": "Lax", "size": 5, "priority": "Medium",
                "sourceScheme": "Secure", "sourcePort": 443}]}
        if method == "Target.getTargets":
            return {"targetInfos": [
                {"type": "page", "url": "https://example.test/app", "targetId": "t1"},
                {"type": "service_worker", "url": "chrome-extension://x/y", "targetId": "t2"},
            ]}
        if method == "Target.attachToTarget":
            return {"sessionId": "s1"}
        if method == "Runtime.evaluate":
            return {"result": {"value": json.dumps({"token": "abc"})}}
        return {}

    monkeypatch.setattr(runner, "_cdp_browser", fake_cdp)
    captured = asyncio.run(runner._capture_browser_state(B()))
    assert captured["cookies"][0]["name"] == "s"
    assert "expires" not in captured["cookies"][0]
    assert captured["origins"] == {"https://example.test": {"token": "abc"}}
    assert any(m == "Target.detachFromTarget" for m, _, _ in calls)

    restore_calls = []

    def fake_cdp_restore(browser, method, session_id=None, **params):
        restore_calls.append((method, session_id, params))
        if method == "Target.createTarget":
            return {"targetId": "new1"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess1"}
        if method == "Runtime.evaluate":
            return {"result": {"value": "ok"}}
        return {}

    monkeypatch.setattr(runner, "_cdp_browser", fake_cdp_restore)
    info = asyncio.run(runner._restore_browser_state(B(), captured))
    methods = [m for m, _, _ in restore_calls]
    assert "Storage.setCookies" in methods
    assert "Target.createTarget" in methods
    assert "Target.closeTarget" in methods
    cset = next(p["cookies"] for m, _, p in restore_calls
                if m == "Storage.setCookies")
    assert cset == captured["cookies"]
    ev = next(p["expression"] for m, _, p in restore_calls
              if m == "Runtime.evaluate")
    assert "localStorage.setItem" in ev and "token" in ev and "abc" in ev
    assert info == {"cookies": 1, "origins": 1}


def test_agent_session_dir_env_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AGENT_SESSION_DIR", str(tmp_path / "sess"))
    assert runner.agent_session_dir() == tmp_path / "sess"
    monkeypatch.delenv("RW_AGENT_SESSION_DIR")
    monkeypatch.setenv("RW_AGENT_PROFILE", str(tmp_path / "prof" / "agent-profile"))
    assert runner.agent_session_dir() == tmp_path / "prof" / "agent-session"
    monkeypatch.delenv("RW_AGENT_PROFILE")
    assert runner.agent_session_dir().as_posix().endswith("recordings/agent-session")


def test_runner_cli_continue_flag_and_session_dir(tmp_path, monkeypatch):
    seen = {}

    async def fake_run_task(url, task, max_steps=50, headed=True, use_vision=True,
                            session_dir=None, resume=False):
        seen.update(url=url, task=task, session_dir=session_dir, resume=resume)
        return {"url": url, "task": task, "successful": True,
                "final_result": "ok", "steps": 1, "error": None,
                "resumed": resume, "session_saved": True, "session_turns": 2}

    monkeypatch.setattr(runner, "run_task", fake_run_task)
    out = tmp_path / "out.json"
    sess = tmp_path / "sess"
    code = runner.main(["--url", "https://x.test/", "--task", "t", "--out", str(out),
                        "--continue", "--session-dir", str(sess)])
    assert code == 0
    assert seen["url"] == "https://x.test/" and seen["task"] == "t"
    assert Path(seen["session_dir"]) == sess
    assert seen["resume"] is True
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["resumed"] is True and result["session_turns"] == 2

    # default (no --continue): new session in the default session dir
    code = runner.main(["--task", "t2", "--out", str(out)])
    assert code == 0
    assert seen["resume"] is False
    assert Path(seen["session_dir"]) == runner.agent_session_dir()


def test_build_llm_uses_supplied_session_id(tmp_path, monkeypatch):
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
    monkeypatch.setitem(__import__("sys").modules, "browser_use", bu_mod)
    monkeypatch.setitem(__import__("sys").modules, "browser_use.llm", llm_mod)
    seen_sid = {}

    def fake_proxy(base, sid):
        seen_sid["sid"] = sid
        return 45678

    monkeypatch.setattr(runner, "_start_header_proxy", fake_proxy)
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"opencode-go": {"key": "k"}}), encoding="utf-8")
    runner.build_llm({"RW_AGENT_PROVIDER": "opencode-go",
                      "OPENCODE_AUTH_FILE": str(auth)}, session_id="stable-sid")
    assert seen_sid["sid"] == "stable-sid"
    assert captured["base_url"] == "http://127.0.0.1:45678"


class FakeProc:
    pid = 4242

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def _seed_session(recordings, entries):
    d = recordings / "agent-session"
    d.mkdir(parents=True, exist_ok=True)
    (d / "history.json").write_text(json.dumps(entries), encoding="utf-8")
    return d


def test_agent_run_continue_flag_and_status_session(tmp_path, monkeypatch):
    seen = []

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False):
        seen.append({"resume": resume, "recordings": recordings_dir})
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    client = TestClient(create_app(tmp_path))
    st = client.get("/api/record/status").json()
    assert st["agent_session"]["exists"] is False

    r = client.post("/api/agent/run", json={"task": "continue it",
                                            "session": "continue"})
    assert r.status_code == 200, r.text
    assert r.json()["session"] == "continue"
    assert seen[-1]["resume"] is True
    # invalid session value rejected before any conflict check
    assert client.post("/api/agent/run", json={
        "task": "x", "session": "bogus"}).status_code == 400
    assert client.post("/api/agent/stop").json()["stopped"] is True

    # default session is "new"
    r2 = client.post("/api/agent/run", json={"task": "fresh"})
    assert r2.status_code == 200 and r2.json()["session"] == "new"
    assert seen[-1]["resume"] is False
    client.post("/api/agent/stop")

    _seed_session(tmp_path, [{"parts": []}])
    (tmp_path / "agent-session" / "session.json").write_text(json.dumps({
        "turns": 2, "updated_at": "2026-12-29T08:00:00Z",
        "last_task": "second task", "last_url": "https://shop.test/",
        "session_id": "abc"}), encoding="utf-8")
    (tmp_path / "agent-session" / "browser_state.json").write_text(json.dumps({
        "cookies": [{"name": "sid", "value": "1", "domain": "shop.test",
                     "path": "/"}],
        "origins": {}}), encoding="utf-8")
    st = client.get("/api/record/status").json()
    sess = st["agent_session"]
    assert sess["exists"] is True
    assert sess["turns"] == 2
    assert sess["last_task"] == "second task"
    assert sess["updated_at"] == "2026-12-29T08:00:00Z"
    assert sess["has_browser_state"] is True


def test_status_reports_pending_session_started_at_run_start(tmp_path):
    d = tmp_path / "agent-session"
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "turns": 0, "in_progress": True, "pending_task": "login now",
        "pending_url": "https://shop.test/", "last_task": "", "last_url": "",
        "updated_at": "2026-12-29T09:00:00Z", "session_id": "sid",
        "started_at": "2026-12-29T09:00:00Z"}), encoding="utf-8")
    (d / "history.json").write_text("[]", encoding="utf-8")
    (d / "browser_state.json").write_text(json.dumps({
        "cookies": [{"name": "sid", "value": "1", "domain": "shop.test",
                     "path": "/"}], "origins": {}}), encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    sess = client.get("/api/record/status").json()["agent_session"]
    assert sess["exists"] is True
    assert sess["in_progress"] is True
    assert sess["turns"] == 0
    assert sess["last_task"] == "login now"
    assert sess["has_browser_state"] is True


def test_spawn_agent_cli_flags_session_dir_and_continue(tmp_path, monkeypatch):
    captured = {}

    class FakePopen:
        def __init__(self, cmd, stdout=None, stderr=None):
            captured["cmd"] = cmd
            captured["stdout"] = stdout
            captured["stderr"] = stderr

    monkeypatch.setattr(server_app.subprocess, "Popen", FakePopen)
    server_app._spawn_agent(tmp_path, "run-1", "https://x.test/", "do it",
                            9, True, "m", resume=True)
    cmd = captured["cmd"]
    assert "--continue" in cmd
    i = cmd.index("--session-dir")
    assert Path(cmd[i + 1]) == tmp_path / "agent-session"
    assert cmd[cmd.index("--model") + 1] == "m"
    assert "--headless" not in cmd

    server_app._spawn_agent(tmp_path, "run-2", "", "do it", 5, False)
    cmd2 = captured["cmd"]
    assert "--continue" not in cmd2
    assert "--headless" in cmd2
    assert Path(cmd2[cmd2.index("--session-dir") + 1]) == tmp_path / "agent-session"


def test_agent_ui_has_session_resume_controls(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="agent-session-info"' in html
    assert 'id="agent-new"' in html
    assert 'id="agent-start"' in html
    js = client.get("/static/app.js").text
    assert "agent_session" in js
    assert "session: sessionMode" in js
    assert '"continue"' in js and '"new"' in js
    assert "agent-new" in js
    css = client.get("/static/style.css").text
    assert ".session-info" in css
