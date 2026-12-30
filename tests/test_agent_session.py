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

    def fake_make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True,
                        cdp_url=None):
        agent = FakeAgent(FakeBrowser(), fail_empty=fail_empty,
                          next_compacted=next_compacted)
        agent.make_kwargs = {"task": task, "url": url, "headed": headed,
                             "use_vision": use_vision, "keep_alive": keep_alive,
                             "cdp_url": cdp_url}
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

    async def fake_cdp(browser, method, session_id=None, **params):
        return {"targetInfos": []}

    monkeypatch.setattr(runner, "_make_agent", fake_make_agent)
    monkeypatch.setattr(runner, "_capture_browser_state", fake_capture)
    monkeypatch.setattr(runner, "_restore_browser_state", fake_restore)
    monkeypatch.setattr(runner, "_cdp_async", fake_cdp)
    monkeypatch.setattr(runner, "_start_agent_recording", lambda *a, **kw: None)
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
    r = asyncio.run(runner.run_task("https://shop.test/", "second",
                                    llm=object(), session_dir=session_dir,
                                    resume=True))
    assert r["successful"] is False and "browser crashed" in (r.get("error") or "")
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
    r = asyncio.run(runner.run_task("https://shop.test/", "login", llm=object(),
                                    session_dir=session_dir))
    assert r["successful"] is False and "network died" in (r.get("error") or "")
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
    r = asyncio.run(runner.run_task("https://shop.test/", "login please",
                                    llm=object(), session_dir=session_dir))
    assert r["successful"] is False and "killed mid-run" in (r.get("error") or "")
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
    r = asyncio.run(runner.run_task("https://shop.test/", "fresh task",
                                    llm=object(), session_dir=session_dir,
                                    resume=False))
    assert r["successful"] is False and "new run aborted" in (r.get("error") or "")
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
                            session_dir=None, resume=False, **kwargs):
        seen.update(url=url, task=task, session_dir=session_dir, resume=resume,
                    keep_browser_open=kwargs.get("keep_browser_open", False))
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
                   model=None, resume=False, reasoning_effort=None, keep_browser_open=False):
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


class _FakeChromeProc:
    """poll() -> None (window open) twice, then 0 (user closed it)."""

    def __init__(self):
        self.calls = 0

    def poll(self):
        self.calls += 1
        return None if self.calls <= 2 else 0


def test_keep_browser_open_skips_close_and_stop_until_window_closed(tmp_path, monkeypatch):
    import types as _types

    session_dir = tmp_path / "agent-session"
    made, _, _ = _patch_runner(monkeypatch)
    orig_make = runner._make_agent

    def make_with_proc(*a, **kw):
        agent = orig_make(*a, **kw)
        agent.browser._local = _types.SimpleNamespace(proc=_FakeChromeProc())
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_with_proc)
    out_path = tmp_path / "out.json"
    r = asyncio.run(runner.run_task("https://shop.test/", "look around",
                                    llm=object(), session_dir=session_dir,
                                    keep_browser_open=True, out_path=out_path))
    assert r["successful"] is True
    agent = made[-1]
    # browser window was left open: neither agent nor browser was closed
    assert agent.closed is False
    assert agent.browser.stop_calls == 0
    assert agent.browser.name == "fake-browser"
    # result was already written before the keep-open wait finished
    early = json.loads(out_path.read_text(encoding="utf-8"))
    assert early["successful"] is True

    # default behaviour unchanged: close + stop are called
    made2, _, _ = _patch_runner(monkeypatch)
    orig_make2 = runner._make_agent

    def make_with_proc2(*a, **kw):
        agent = orig_make2(*a, **kw)
        agent.browser._local = _types.SimpleNamespace(proc=_FakeChromeProc())
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_with_proc2)
    r2 = asyncio.run(runner.run_task("https://shop.test/", "look around",
                                     llm=object(), session_dir=session_dir))
    assert r2["successful"] is True
    assert made2[-1].closed is True
    assert made2[-1].browser.stop_calls == 1


def test_spawn_agent_keep_browser_open_flag(tmp_path, monkeypatch):
    captured = {}

    class FakePopen:
        def __init__(self, cmd, stdout=None, stderr=None):
            captured["cmd"] = cmd

    monkeypatch.setattr(server_app.subprocess, "Popen", FakePopen)
    server_app._spawn_agent(tmp_path, "run-1", "", "do it", 5, True,
                            keep_browser_open=True)
    assert "--keep-browser-open" in captured["cmd"]
    server_app._spawn_agent(tmp_path, "run-2", "", "do it", 5, True)
    assert "--keep-browser-open" not in captured["cmd"]


def test_agent_run_passes_keep_browser_open_from_body(tmp_path, monkeypatch):
    seen = {}

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None,
                   keep_browser_open=False):
        seen["keep_browser_open"] = keep_browser_open
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    client = TestClient(create_app(tmp_path))
    # default (UI checkbox checked) keeps the window open
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    assert seen["keep_browser_open"] is True
    client.post("/api/agent/stop")
    assert client.post("/api/agent/run", json={
        "task": "do", "keep_browser_open": False}).status_code == 200
    assert seen["keep_browser_open"] is False
    client.post("/api/agent/stop")


class _AlwaysOpenProc:
    def poll(self):
        return None


def test_keep_browser_open_wait_exits_on_stop_file(tmp_path, monkeypatch):
    import types as _types

    session_dir = tmp_path / "agent-session"
    made, _, _ = _patch_runner(monkeypatch)
    orig_make = runner._make_agent

    def make_with_proc(*a, **kw):
        agent = orig_make(*a, **kw)
        agent.browser._local = _types.SimpleNamespace(proc=_AlwaysOpenProc())
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_with_proc)
    out_path = tmp_path / "out.json"

    async def scenario():
        task = asyncio.create_task(runner.run_task(
            "https://shop.test/", "look around", llm=object(), headed=True,
            session_dir=session_dir, keep_browser_open=True, out_path=out_path))
        for _ in range(60):
            if out_path.exists() and not task.done():
                break
            await asyncio.sleep(0.1)
        assert out_path.exists()
        assert not task.done()  # still holding the window open
        (session_dir / "KEEP_OPEN_STOP").write_text("stop", encoding="utf-8")
        return await asyncio.wait_for(task, timeout=10)

    result = asyncio.run(scenario())
    assert result["successful"] is True
    assert made[-1].browser.stop_calls == 0


class _WaitingProc:
    """Fake runner proc stuck in the keep-open wait: exits when the
    KEEP_OPEN_STOP file appears (or when terminate()d)."""

    pid = 5151

    def __init__(self, recordings):
        self.recordings = recordings
        self.terminated = False
        self._saw_stop = False
        self.saw_detach = False

    def poll(self):
        if self.terminated or self._saw_stop:
            return 0
        if (self.recordings / "agent-session" / "KEEP_OPEN_DETACH").exists():
            self._saw_stop = True
            self.saw_detach = True
            return 0
        stop = self.recordings / "agent-session" / "KEEP_OPEN_STOP"
        if stop.exists():
            self._saw_stop = True
            return 0
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


def _seed_finished_session(recordings):
    d = recordings / "agent-session"
    d.mkdir(parents=True, exist_ok=True)
    (d / "session.json").write_text(json.dumps({
        "version": 1, "session_id": "s1", "turns": 1, "in_progress": False,
        "last_task": "old task", "last_url": "https://shop.test/",
        "updated_at": "2026-12-29T10:00:00+00:00"}), encoding="utf-8")
    (d / "history.json").write_text("[]", encoding="utf-8")
    return d


def test_agent_run_while_waiting_close_ends_previous_and_starts_new(tmp_path, monkeypatch):
    _seed_finished_session(tmp_path)
    procs = []

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None,
                   keep_browser_open=False):
        proc = _WaitingProc(recordings_dir)
        procs.append(proc)
        return proc

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    client = TestClient(create_app(tmp_path))
    r1 = client.post("/api/agent/run", json={"task": "first"})
    assert r1.status_code == 200, r1.text
    # simulate run 1 finished but keeping the window open: result written,
    # session saved (in_progress False), runner proc still alive waiting
    out1 = tmp_path / "agent-runs" / f"{r1.json()['id']}.json"
    out1.parent.mkdir(parents=True, exist_ok=True)
    out1.write_text(json.dumps({"successful": True, "final_result": "done",
                                 "steps": 1, "error": None}), encoding="utf-8")
    st = client.get("/api/record/status").json()
    assert st["agent_waiting_close"] is True

    r2 = client.post("/api/agent/run", json={"task": "next", "session": "continue"})
    assert r2.status_code == 200, r2.text
    assert len(procs) == 2
    assert procs[0].poll() == 0  # previous waiting runner was ended
    assert procs[0].terminated is False  # gracefully, via the STOP file
    assert not (tmp_path / "agent-session" / "KEEP_OPEN_STOP").exists()
    client.post("/api/agent/stop")


def test_agent_stop_while_waiting_untracks_without_ending_runner(tmp_path, monkeypatch):
    _seed_finished_session(tmp_path)
    procs = []

    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None,
                   keep_browser_open=False):
        proc = _WaitingProc(recordings_dir)
        procs.append(proc)
        return proc

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    client = TestClient(create_app(tmp_path))
    r1 = client.post("/api/agent/run", json={"task": "first"})
    assert r1.status_code == 200
    out1 = tmp_path / "agent-runs" / f"{r1.json()['id']}.json"
    out1.parent.mkdir(parents=True, exist_ok=True)
    out1.write_text(json.dumps({"successful": True, "final_result": "done",
                                 "steps": 1, "error": None}), encoding="utf-8")
    stopped = client.post("/api/agent/stop")
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["stopped"] is True
    # Stop while waiting only untracks the runner server-side: the runner
    # process stays alive holding the Chrome window open (any process exit
    # closes it via browser-use's watchdog). The next run/stop clears it
    # through the orphan machinery instead.
    assert procs[0].poll() is None
    assert procs[0].terminated is False
    assert procs[0].saw_detach is False
    assert not (tmp_path / "agent-session" / "KEEP_OPEN_DETACH").exists()
    assert not (tmp_path / "agent-session" / "KEEP_OPEN_STOP").exists()
    assert client.get("/api/record/status").json()["agent_running"] is False


def test_keep_browser_open_wait_exits_on_detach_file(tmp_path, monkeypatch):
    import types as _types

    session_dir = tmp_path / "agent-session"
    made, _, _ = _patch_runner(monkeypatch)
    orig_make = runner._make_agent

    def make_with_proc(*a, **kw):
        agent = orig_make(*a, **kw)
        agent.browser._local = _types.SimpleNamespace(proc=_AlwaysOpenProc())
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_with_proc)
    detach_calls = []
    monkeypatch.setattr(runner, "_detach_browser",
                        lambda b: detach_calls.append(b) or 424242)
    out_path = tmp_path / "out.json"

    async def scenario():
        task = asyncio.create_task(runner.run_task(
            "https://shop.test/", "look around", llm=object(), headed=True,
            session_dir=session_dir, keep_browser_open=True, out_path=out_path))
        for _ in range(60):
            if out_path.exists() and not task.done():
                break
            await asyncio.sleep(0.1)
        assert out_path.exists() and not task.done()
        (session_dir / "KEEP_OPEN_DETACH").write_text("detach", encoding="utf-8")
        return await asyncio.wait_for(task, timeout=10)

    result = asyncio.run(scenario())
    assert result["successful"] is True
    assert len(detach_calls) == 1
    assert (session_dir / "DETACHED_CHROME_PID").read_text(encoding="utf-8").strip() == "424242"


def test_next_run_reaps_detached_chrome_pid(tmp_path, monkeypatch):
    import subprocess as _sp
    import sys as _sys

    _seed_finished_session(tmp_path)
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (tmp_path / "agent-session" / "DETACHED_CHROME_PID").write_text(
            str(sleeper.pid), encoding="utf-8")

        def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                       model=None, resume=False, reasoning_effort=None,
                       keep_browser_open=False):
            return FakeProc()

        monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
        client = TestClient(create_app(tmp_path))
        r = client.post("/api/agent/run", json={"task": "next"})
        assert r.status_code == 200, r.text
        # detached Chrome from the stopped run was closed before spawning
        assert sleeper.poll() is not None
        assert not (tmp_path / "agent-session" / "DETACHED_CHROME_PID").exists()
        client.post("/api/agent/stop")
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_agent_ui_waiting_close_state(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    assert "agent_waiting_close" in js
    assert "เบราว์เซอร์ยังเปิดอยู่" in js


def test_run_task_prenavigates_to_start_url(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)
    calls = []

    async def fake_cdp(browser, method, session_id=None, **params):
        calls.append((method, params.get("url")))
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": "t1",
                                     "url": "about:blank"}]}
        return {}

    monkeypatch.setattr(runner, "_cdp_async", fake_cdp)
    r = asyncio.run(runner.run_task("https://shop.test/start", "look",
                                    llm=object(), session_dir=session_dir))
    assert r["successful"] is True
    assert ("Page.navigate", "https://shop.test/start") in calls


def _write_registry(recordings, run_id, pid, *, in_progress_session=False):
    runs = recordings / "agent-runs"
    runs.mkdir(parents=True, exist_ok=True)
    entry = {"runner_pid": pid, "chrome_pid": None, "run_id": run_id,
             "session_dir": str(recordings / "agent-session"),
             "started_at": "2026-12-29T10:00:00+00:00"}
    (runs / f"{run_id}.pid").write_text(json.dumps(entry), encoding="utf-8")
    return runs / f"{run_id}.pid"


def test_runner_registry_written_during_run_and_removed_after(tmp_path, monkeypatch):
    import os as _os

    seen = {}

    async def fake_run_task(url, task, max_steps=50, headed=True, use_vision=True,
                            **kwargs):
        pid_file = tmp_path / "agent-runs" / "run-xyz.pid"
        seen["exists_during"] = pid_file.exists()
        if seen["exists_during"]:
            seen["entry"] = json.loads(pid_file.read_text(encoding="utf-8"))
        return {"url": url, "task": task, "successful": True,
                "final_result": "ok", "steps": 1, "error": None}

    monkeypatch.setattr(runner, "run_task", fake_run_task)
    out = tmp_path / "agent-runs" / "run-xyz.json"
    code = runner.main(["--task", "t", "--out", str(out)])
    assert code == 0
    assert seen["exists_during"] is True
    assert seen["entry"]["runner_pid"] == _os.getpid()
    assert seen["entry"]["run_id"] == "run-xyz"
    assert not (tmp_path / "agent-runs" / "run-xyz.pid").exists()


def test_keep_browser_open_wait_times_out_into_detach(tmp_path, monkeypatch):
    import types as _types

    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)
    orig_make = runner._make_agent

    def make_with_proc(*a, **kw):
        agent = orig_make(*a, **kw)
        agent.browser._local = _types.SimpleNamespace(proc=_AlwaysOpenProc())
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_with_proc)
    detach_calls = []
    monkeypatch.setattr(runner, "_detach_browser",
                        lambda b: detach_calls.append(b) or 777)
    monkeypatch.setenv("RW_KEEP_OPEN_TIMEOUT_S", "0.2")
    r = asyncio.run(runner.run_task("https://shop.test/", "look",
                                    llm=object(), headed=True,
                                    session_dir=session_dir,
                                    keep_browser_open=True))
    assert r["successful"] is True
    assert len(detach_calls) == 1


def test_status_lists_orphan_runners_and_cleans_dead_registry(tmp_path):
    import os as _os

    _seed_finished_session(tmp_path)
    dead_file = _write_registry(tmp_path, "run-dead", 999999999)
    live_file = _write_registry(tmp_path, "run-live", _os.getpid())
    client = TestClient(create_app(tmp_path))
    st = client.get("/api/record/status").json()
    assert st["orphan_count"] == 1
    assert st["orphan_runners"][0]["run_id"] == "run-live"
    assert not dead_file.exists()
    assert live_file.exists()


def test_startup_requests_detach_for_waiting_orphans(tmp_path):
    import subprocess as _sp
    import sys as _sys

    _seed_finished_session(tmp_path)
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _write_registry(tmp_path, "run-orphan", sleeper.pid)
        create_app(tmp_path)  # startup reap runs inside create_app
        assert (tmp_path / "agent-session" / "KEEP_OPEN_DETACH").exists()
        assert sleeper.poll() is None  # not killed at startup
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_agent_run_clears_waiting_orphan_before_spawning(tmp_path, monkeypatch):
    import subprocess as _sp
    import sys as _sys

    _seed_finished_session(tmp_path)
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    pid_file = _write_registry(tmp_path, "run-orphan", sleeper.pid)
    try:
        def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                       model=None, resume=False, reasoning_effort=None,
                       keep_browser_open=False):
            return FakeProc()

        monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
        client = TestClient(create_app(tmp_path))
        r = client.post("/api/agent/run", json={"task": "next"})
        assert r.status_code == 200, r.text
        assert sleeper.poll() is not None
        assert not pid_file.exists()
        client.post("/api/agent/stop")
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_agent_run_blocked_by_in_progress_orphan(tmp_path, monkeypatch):
    import subprocess as _sp
    import sys as _sys

    d = _seed_finished_session(tmp_path)
    meta = json.loads((d / "session.json").read_text(encoding="utf-8"))
    meta["in_progress"] = True
    (d / "session.json").write_text(json.dumps(meta), encoding="utf-8")
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _write_registry(tmp_path, "run-orphan", sleeper.pid)

        def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                       model=None, resume=False, reasoning_effort=None,
                       keep_browser_open=False):
            return FakeProc()

        monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
        client = TestClient(create_app(tmp_path))
        r = client.post("/api/agent/run", json={"task": "next"})
        assert r.status_code == 409
        assert sleeper.poll() is None  # working orphan is never killed implicitly
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_agent_stop_clears_orphan_runners(tmp_path, monkeypatch):
    import subprocess as _sp
    import sys as _sys

    _seed_finished_session(tmp_path)
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _write_registry(tmp_path, "run-orphan", sleeper.pid)
        client = TestClient(create_app(tmp_path))
        stopped = client.post("/api/agent/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["stopped"] is True
        assert sleeper.poll() is not None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_agent_ui_shows_orphan_runners(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    assert "orphan_count" in js
    assert "runner ค้าง" in js


def _transcript_messages():
    from pydantic_ai.messages import ThinkingPart
    return [
        ModelRequest(parts=[UserPromptPart(content="first task")]),
        ModelResponse(parts=[ThinkingPart(content="plan first"),
                             ToolCallPart(tool_name="python",
                                          args={"code": "print(1)"},
                                          tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="python", content="1",
                                           tool_call_id="c1")]),
        ModelResponse(parts=[ThinkingPart(content="checked result"),
                             TextPart(content="answer one")]),
        ModelRequest(parts=[UserPromptPart(content="second task")]),
        ModelResponse(parts=[ThinkingPart(content="plan second"),
                             TextPart(content="answer two")]),
    ]


def test_summarize_transcript_includes_reasoning_per_turn():
    turns = runner.summarize_transcript(_transcript_messages())
    assert len(turns) == 2
    assert turns[0]["user"] == "first task"
    assert "plan first" in turns[0]["reasoning"]
    assert "checked result" in turns[0]["reasoning"]
    assert turns[0]["reply"] == "answer one"
    assert turns[1]["user"] == "second task"
    assert "plan second" in turns[1]["reasoning"]
    assert turns[1]["reply"] == "answer two"

    with_runs = runner.summarize_transcript(
        _transcript_messages(),
        run_results=[{"final_result": "RUN1 FINAL", "successful": True, "steps": 3},
                     {"final_result": "RUN2 FINAL", "successful": False, "steps": 5}])
    assert with_runs[0]["reply"] == "RUN1 FINAL"
    assert with_runs[0]["successful"] is True
    assert with_runs[0]["steps"] == 3
    assert with_runs[1]["reply"] == "RUN2 FINAL"
    assert with_runs[1]["successful"] is False


def test_save_session_last_url_is_final_page_url(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)

    async def fake_cdp(browser, method, session_id=None, **params):
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": "t1",
                                     "url": "https://shop.test/draft/123"}]}
        return {}

    monkeypatch.setattr(runner, "_cdp_async", fake_cdp)
    asyncio.run(runner.run_task("https://shop.test/start", "work",
                                llm=object(), session_dir=session_dir))
    meta = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert meta["last_url"] == "https://shop.test/draft/123"


def test_transcript_endpoint_returns_turns_with_reasoning(tmp_path):
    import os as _os

    from pydantic_ai.messages import ModelMessagesTypeAdapter

    d = tmp_path / "agent-session"
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "version": 1, "session_id": "s1", "turns": 2,
        "last_task": "second task", "last_url": "https://shop.test/draft/123",
        "updated_at": "2026-12-29T10:00:00+00:00", "in_progress": False}),
        encoding="utf-8")
    (d / "history.json").write_bytes(
        ModelMessagesTypeAdapter.dump_json(_transcript_messages()))
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-0.json").write_text(json.dumps(
        {"successful": True, "final_result": "OLD FINAL", "steps": 9}),
        encoding="utf-8")
    (runs / "run-a.json").write_text(json.dumps(
        {"successful": True, "final_result": "RUN1 FINAL", "steps": 3}),
        encoding="utf-8")
    (runs / "run-b.json").write_text(json.dumps(
        {"successful": False, "final_result": "RUN2 FINAL", "steps": 5}),
        encoding="utf-8")
    _os.utime(runs / "run-0.json", (1699999900, 1699999900))
    _os.utime(runs / "run-a.json", (1700000000, 1700000000))
    _os.utime(runs / "run-b.json", (1700000100, 1700000100))

    client = TestClient(create_app(tmp_path))
    r = client.get("/api/agent-session/transcript")
    assert r.status_code == 200, r.text
    turns = r.json()["turns"]
    assert len(turns) == 2
    assert turns[0]["user"] == "first task"
    assert "plan first" in turns[0]["reasoning"]
    assert turns[0]["reply"] == "RUN1 FINAL"
    assert turns[1]["reply"] == "RUN2 FINAL"


def test_agent_ui_has_chat_history_panel(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="agent-chat"' in html
    assert 'id="agent-chat-turns"' in html
    js = client.get("/static/app.js").text
    assert "/api/agent-session/transcript" in js
    assert "loadAgentTranscript" in js
    assert "reasoning" in js
    css = client.get("/static/style.css").text
    assert ".chat-turn" in css


def test_full_task_includes_question_directive():
    full = runner._full_task("https://shop.test/", "do the thing")
    assert full.startswith("First go to https://shop.test/. Then: do the thing")
    assert "❓ คำถาม:" in full
    assert "❓ คำถาม:" in runner._full_task("", "do the thing")


def test_run_task_question_result_needs_input(tmp_path, monkeypatch):
    class QAgent(FakeAgent):
        async def run(self, max_steps=50):
            if self.browser is not None:
                await self.browser.start()
            self._history = _turn(1)
            self._compacted = {"checkpoint": None, "covered": 0, "usage_after": 0}
            return FakeHistory(final="❓ คำถาม: ต้องกรอกเบอร์โทรอะไร?", steps=1)

    def make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        return QAgent(FakeBrowser())

    _patch_runner(monkeypatch)
    monkeypatch.setattr(runner, "_make_agent", make_agent)
    r = asyncio.run(runner.run_task("https://shop.test/", "work it",
                                    llm=object(), session_dir=tmp_path / "s"))
    assert r["needs_input"] is True
    assert r["question"] == "ต้องกรอกเบอร์โทรอะไร?"
    # asking the user is not a completed task, even if history says success
    assert r["successful"] is False


def test_status_exposes_agent_question(tmp_path, monkeypatch):
    def fake_spawn(recordings_dir, run_id, url, task, max_steps, headed,
                   model=None, resume=False, reasoning_effort=None,
                   keep_browser_open=False):
        runs = recordings_dir / "agent-runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{run_id}.json").write_text(json.dumps({
            "successful": False, "needs_input": True,
            "question": "ต้องใช้เบอร์โทรอะไร?",
            "final_result": "❓ คำถาม: ต้องใช้เบอร์โทรอะไร?",
            "steps": 1, "error": None}), encoding="utf-8")
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/agent/run", json={"task": "do"}).status_code == 200
    st = client.get("/api/record/status").json()
    assert st["agent_question"] == "ต้องใช้เบอร์โทรอะไร?"
    client.post("/api/agent/stop")


def test_agent_ui_has_question_card(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="agent-question"' in html
    assert 'id="agent-question-answer"' in html
    js = client.get("/static/app.js").text
    assert "agent_question" in js
    assert "agent-question-answer" in js


def test_periodic_snapshot_writes_live_transcript(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    session_dir.mkdir(parents=True)
    _patch_runner(monkeypatch)
    agent = FakeAgent(FakeBrowser())
    agent._history = _transcript_messages()

    async def scenario():
        await agent.browser.start()
        task = asyncio.create_task(
            runner._periodic_snapshot(session_dir, agent.browser, 0.05, agent))
        try:
            for _ in range(60):
                if (session_dir / "transcript_live.json").exists():
                    return True
                await asyncio.sleep(0.1)
            return False
        finally:
            task.cancel()

    assert asyncio.run(scenario()) is True
    turns = json.loads((session_dir / "transcript_live.json")
                       .read_text(encoding="utf-8"))["turns"]
    assert turns[0]["user"] == "first task"
    assert "plan first" in turns[0]["reasoning"]


def test_transcript_endpoint_prefers_live_turns_while_in_progress(tmp_path):
    d = _seed_finished_session(tmp_path)
    meta = json.loads((d / "session.json").read_text(encoding="utf-8"))
    meta["in_progress"] = True
    meta["turns"] = 0
    (d / "session.json").write_text(json.dumps(meta), encoding="utf-8")
    (d / "transcript_live.json").write_text(json.dumps({
        "turns": [{"user": "live task", "reasoning": "live reasoning",
                   "reply": ""}]}), encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    turns = client.get("/api/agent-session/transcript").json()["turns"]
    assert len(turns) == 1
    assert turns[0]["reasoning"] == "live reasoning"
    # once the run finishes (in_progress False) the stale live file is ignored
    meta["in_progress"] = False
    (d / "session.json").write_text(json.dumps(meta), encoding="utf-8")
    assert client.get("/api/agent-session/transcript").json()["turns"] == []


def test_agent_chat_preserves_collapsed_reasoning_and_autoscrolls(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # collapsed reasoning state survives re-renders; unchanged content is
    # not re-rendered at all (that was reopening details by itself)
    assert "chatCollapsed" in js
    assert "chatRenderSig" in js
    # new turns / new text scroll the history container to the bottom
    assert "chatStickBottom" in js
    assert "scrollTop = box.scrollHeight" in js
    css = client.get("/static/style.css").text
    assert "#agent-chat-turns" in css and "overflow-y:auto" in css


def test_agent_result_renders_json_as_readable_sections(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # JSON final_result (one-line blob) is structured into headed sections
    # instead of one unreadable paragraph.
    assert "jsonResultHtml" in js
    assert "resultBodyHtml" in js
    assert "ตรวจยืนยันแล้ว" in js
    assert "ยังไม่เสร็จ" in js
    css = client.get("/static/style.css").text
    assert ".result-section" in css


def test_agent_run_gets_request_limit_buffer(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    made, _, _ = _patch_runner(monkeypatch)
    asyncio.run(runner.run_task("https://shop.test/", "work", max_steps=50,
                                llm=object(), session_dir=session_dir))
    run_calls = [c for c in made[-1].calls if c[0] == "run"]
    assert run_calls and run_calls[-1][5] == 60


def test_run_task_exception_still_keeps_browser_open(tmp_path, monkeypatch):
    import types as _types

    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)

    class CrashingAgent(FakeAgent):
        async def run(self, max_steps=50):
            if self.browser is not None:
                await self.browser.start()
            self._history = _turn(1)
            self._compacted = {"checkpoint": None, "covered": 0, "usage_after": 0}
            raise RuntimeError("provider exploded")

    def make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
        agent = CrashingAgent(FakeBrowser())
        agent.browser._local = _types.SimpleNamespace(proc=_AlwaysOpenProc())
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_agent)
    out_path = tmp_path / "out.json"

    async def scenario():
        task = asyncio.create_task(runner.run_task(
            "https://shop.test/", "work", llm=object(), headed=True,
            session_dir=session_dir, keep_browser_open=True, out_path=out_path))
        for _ in range(60):
            if out_path.exists() and not task.done():
                break
            if task.done():
                break
            await asyncio.sleep(0.1)
        assert out_path.exists() and not task.done()
        (session_dir / "KEEP_OPEN_STOP").write_text("stop", encoding="utf-8")
        return await asyncio.wait_for(task, timeout=10)

    result = asyncio.run(scenario())
    assert result["successful"] is False
    assert "provider exploded" in (result.get("error") or "")


def _cells_messages():
    return [
        ModelRequest(parts=[UserPromptPart(content="first task")]),
        ModelResponse(parts=[ToolCallPart(
            tool_name="python",
            args={"code": "js(\"fillId('1234567890121')\")"},
            tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="python", content="ok",
                                           tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(content="answer one")]),
        ModelRequest(parts=[UserPromptPart(content="second task")]),
        ModelResponse(parts=[ToolCallPart(
            tool_name="python",
            args={"code": "js(\"fillPhone('0812345678'); fillMail('a@b.co')\")"},
            tool_call_id="c2")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="python", content="ok",
                                           tool_call_id="c2")]),
        ModelResponse(parts=[TextPart(content="answer two")]),
    ]


def test_extract_turn_cells_and_parameterize():
    msgs = _cells_messages()
    assert runner.extract_turn_cells(msgs, 0) == ["js(\"fillId('1234567890121')\")"]
    assert len(runner.extract_turn_cells(msgs, 1)) == 1
    assert runner.extract_turn_cells(msgs, -1) == runner.extract_turn_cells(msgs, 1)
    assert runner.extract_turn_cells(msgs, 9) == []

    script = runner.build_replay_script(
        runner.extract_turn_cells(msgs, 0) + runner.extract_turn_cells(msgs, 1),
        run_id="run-x", start_url="https://shop.test/start")
    assert "1234567890121" not in script
    assert "0812345678" not in script
    assert "a@b.co" not in script
    assert "__RW_THAI_ID__" in script
    assert "__RW_PHONE__" in script
    assert "__RW_EMAIL__" in script
    assert "def _thai_id" in script
    compile(script, "exported.py", "exec")  # generated file must be valid python


def test_export_script_endpoint(tmp_path):
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    d = tmp_path / "agent-session"
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "version": 1, "session_id": "s1", "turns": 2,
        "last_task": "second task", "last_url": "https://shop.test/start",
        "in_progress": False}), encoding="utf-8")
    (d / "history.json").write_bytes(
        ModelMessagesTypeAdapter.dump_json(_cells_messages()))
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-a.json").write_text(json.dumps(
        {"successful": True, "final_result": "RUN1", "steps": 1,
         "url": "https://shop.test/start"}), encoding="utf-8")
    (runs / "run-b.json").write_text(json.dumps(
        {"successful": True, "final_result": "RUN2", "steps": 1,
         "url": "https://shop.test/start"}), encoding="utf-8")

    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-b/export-script")
    assert r.status_code == 200, r.text
    assert r.json()["cells"] == 1
    script = (runs / "run-b.py").read_text(encoding="utf-8")
    assert "__RW_PHONE__" in script
    assert "0812345678" not in script
    assert client.post("/api/agent-runs/run-nope/export-script").status_code == 404


def test_runner_copies_evidence_workspace(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    _patch_runner(monkeypatch)
    orig_make = runner._make_agent
    ws = tmp_path / "workspace"
    (ws / "evidence").mkdir(parents=True)
    (ws / "evidence" / "shot.jpg").write_bytes(b"fake-jpeg")
    (ws / "screenshots").mkdir(parents=True)
    (ws / "screenshots" / "s1.jpg").write_bytes(b"fake-shot")

    def make_with_ws(*a, **kw):
        agent = orig_make(*a, **kw)
        agent.workspace = ws
        return agent

    monkeypatch.setattr(runner, "_make_agent", make_with_ws)
    out_path = tmp_path / "agent-runs" / "run-ev.json"
    asyncio.run(runner.run_task("https://shop.test/", "work", llm=object(),
                                session_dir=session_dir, out_path=out_path))
    dest = tmp_path / "agent-runs" / "run-ev-evidence"
    assert (dest / "evidence" / "shot.jpg").read_bytes() == b"fake-jpeg"
    assert (dest / "screenshots" / "s1.jpg").read_bytes() == b"fake-shot"


def test_agent_ui_has_export_script_button(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    assert "/export-script" in js
    css = client.get("/static/style.css").text
    assert ".export-btn" in css


def test_agent_chat_reasoning_defaults_collapsed_except_latest(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # entering the history defaults every earlier round's reasoning to
    # collapsed; only the latest round starts expanded (unless the user
    # has explicitly toggled a round, which is then remembered)
    assert "chatExpanded" in js
    assert "i === turns.length - 1" in js


def test_sidebar_agent_runs_render_as_tree_under_session(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # agent runs are children of the single AI session (tree root)
    assert "tree-child" in js
    assert "tree-toggle" in js
    assert "agentTreeCollapsed" in js
    css = client.get("/static/style.css").text
    assert ".tree-child" in css
    assert ".tree-toggle" in css


def _usage_messages():
    from pydantic_ai.usage import RequestUsage
    return [
        ModelRequest(parts=[UserPromptPart(content="task")]),
        ModelResponse(parts=[TextPart(content="a")],
                      usage=RequestUsage(input_tokens=100, output_tokens=10,
                                         cache_read_tokens=80)),
        ModelResponse(parts=[TextPart(content="b")],
                      usage=RequestUsage(input_tokens=100, output_tokens=10,
                                         cache_read_tokens=80)),
        ModelResponse(parts=[TextPart(content="c")]),
    ]


def test_transcript_usage_sums_message_usage():
    u = runner.transcript_usage(_usage_messages())
    assert u["input"] == 200
    assert u["output"] == 20
    assert u["cache_read"] == 160
    assert u["total"] == 220
    assert u["requests"] == 2


def test_run_task_result_includes_usage(tmp_path, monkeypatch):
    class UAgent(FakeAgent):
        async def run(self, max_steps=50):
            if self.browser is not None:
                await self.browser.start()
            self._history = _usage_messages()
            self._compacted = {"checkpoint": None, "covered": 0, "usage_after": 0}
            return FakeHistory(final="done", steps=2)

    _patch_runner(monkeypatch)
    monkeypatch.setattr(
        runner, "_make_agent",
        lambda task, url, llm, headed=True, use_vision=True, keep_alive=True:
            UAgent(FakeBrowser()))
    r = asyncio.run(runner.run_task("https://shop.test/", "work",
                                    llm=object(), session_dir=tmp_path / "s"))
    assert r["usage"]["total"] == 220
    assert r["usage"]["input"] == 200


def test_status_token_totals_session_and_overall(tmp_path):
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    d = tmp_path / "agent-session"
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "version": 1, "session_id": "s1", "turns": 1,
        "last_task": "task", "last_url": "https://shop.test/",
        "in_progress": False}), encoding="utf-8")
    (d / "history.json").write_bytes(
        ModelMessagesTypeAdapter.dump_json(_usage_messages()))
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-old.json").write_text(json.dumps(
        {"successful": True, "usage": {"total": 999999, "input": 900000,
                                       "output": 99999}}), encoding="utf-8")

    client = TestClient(create_app(tmp_path))
    st = client.get("/api/record/status").json()
    assert st["agent_tokens_used"] == 220
    assert st["agent_tokens_total"] == 999999
    tr = client.get("/api/agent-session/transcript").json()
    assert tr["usage"]["total"] == 220


def test_header_shows_total_tokens_ui(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="token-total"' in html
    js = client.get("/static/app.js").text
    assert "agent_tokens_total" in js
    assert "agent_tokens_used" in js


def test_agent_chat_details_toggle_recorded_only_on_user_click(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # The default-open state set programmatically at render time fires a
    # toggle event too; recording that as a user choice made the previous
    # latest round stay expanded forever. Record only real clicks.
    assert 'det.addEventListener("click"' in js


def test_status_result_falls_back_to_latest_run_file_on_disk(tmp_path):
    # After a page refresh (or server restart) the in-memory agent_out is
    # gone; the result card must come back from the newest run file.
    runs = tmp_path / "agent-runs"
    runs.mkdir(parents=True)
    (runs / "run-20261229-100000-aaaaaa.json").write_text(json.dumps(
        {"successful": False, "final_result": "old failed", "steps": 3,
         "error": "boom"}), encoding="utf-8")
    (runs / "run-20261229-110000-bbbbbb.json").write_text(json.dumps(
        {"successful": True, "final_result": "latest success", "steps": 112,
         "error": None}), encoding="utf-8")

    client = TestClient(create_app(tmp_path))  # fresh app: no state at all
    st = client.get("/api/record/status").json()
    assert st["agent_result"] is not None
    assert st["agent_result"]["successful"] is True
    assert st["agent_result"]["final_result"] == "latest success"


def test_collect_evidence_endpoint_copies_temp_workspace(tmp_path, monkeypatch):
    import tempfile as _tempfile

    troot = tmp_path / "tmp"
    ws = troot / "browser-use-fake1"
    (ws / "evidence").mkdir(parents=True)
    (ws / "evidence" / "a.jpg").write_bytes(b"x")
    (ws / "screenshots").mkdir()
    (ws / "screenshots" / "s.jpg").write_bytes(b"y")
    monkeypatch.setattr(_tempfile, "tempdir", str(troot))
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-ev1.json").write_text(json.dumps({"successful": True}),
                                       encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-ev1/evidence/collect")
    assert r.status_code == 200, r.text
    assert r.json()["copied"] == 2
    dest = tmp_path / "agent-runs" / "run-ev1-evidence"
    assert (dest / "evidence" / "a.jpg").read_bytes() == b"x"
    assert (dest / "screenshots" / "s.jpg").read_bytes() == b"y"
    assert client.post("/api/agent-runs/run-nope/evidence/collect").status_code == 404


def test_run_script_endpoint_spawns_exported_script(tmp_path):
    import time as _time

    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-rs1.json").write_text(json.dumps(
        {"successful": True, "final_result": "ok", "steps": 1}),
        encoding="utf-8")
    (runs / "run-rs1.py").write_text('print("replay-ok")\n', encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-rs1/run-script")
    assert r.status_code == 200, r.text
    assert r.json()["started"] is True
    deadline = _time.time() + 15
    tail = ""
    while _time.time() < deadline:
        st = client.get("/api/record/status").json()
        tail = st.get("replay_log_tail") or ""
        if "replay-ok" in tail and not st.get("replay_script_running"):
            break
        _time.sleep(0.3)
    assert "replay-ok" in tail
    assert client.post("/api/agent-runs/run-nope/run-script").status_code == 404


def test_agent_workflow_buttons_in_ui(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    for element_id in ("agent-workflow", "wf-collect", "wf-replay", "wf-help"):
        assert f'id="{element_id}"' in html, element_id
    # AI script creation was cut entirely: standard path is codegen only
    assert 'id="wf-export"' not in html
    js = client.get("/static/app.js").text
    assert "/evidence/collect" in js
    assert "/run-script" in js
    assert "workflowRunId" in js


def test_agent_chat_header_toggles_round_and_autocollapses_previous_latest(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # clicking a round header folds/unfolds the whole round; a new round
    # auto-collapses the former latest round
    assert "chat-head" in js
    assert "chatTurnOpen" in js
    assert "chatTurnClosed" in js
    css = client.get("/static/style.css").text
    assert ".chat-head" in css


def test_evidence_list_and_file_endpoints(tmp_path):
    runs = tmp_path / "agent-runs"
    ev = runs / "run-ev1-evidence"
    (ev / "evidence").mkdir(parents=True)
    (ev / "evidence" / "a.jpg").write_bytes(b"fake-jpeg")
    (ev / "evidence" / "note.txt").write_text("hello", encoding="utf-8")
    (runs / "run-ev1.json").write_text(json.dumps({"successful": True}),
                                        encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.get("/api/agent-runs/run-ev1/evidence")
    assert r.status_code == 200, r.text
    files = {f["name"]: f for f in r.json()["files"]}
    assert files["a.jpg"]["kind"] == "image"
    assert files["note.txt"]["kind"] == "file"
    img = client.get("/api/agent-runs/run-ev1/evidence/evidence/a.jpg")
    assert img.status_code == 200 and img.content == b"fake-jpeg"
    assert "image/jpeg" in img.headers.get("content-type", "")
    assert client.get("/api/agent-runs/run-ev1/evidence/..%2Frun-ev1.json").status_code == 404
    assert client.get("/api/agent-runs/run-nope/evidence").status_code == 404


def test_script_download_endpoint_builds_and_serves(tmp_path):
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    d = tmp_path / "agent-session"
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "version": 1, "session_id": "s1", "turns": 1,
        "last_task": "second task", "last_url": "https://shop.test/start",
        "in_progress": False}), encoding="utf-8")
    (d / "history.json").write_bytes(
        ModelMessagesTypeAdapter.dump_json(_cells_messages()))
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-b.json").write_text(json.dumps(
        {"successful": True, "final_result": "RUN2", "steps": 1,
         "url": "https://shop.test/start"}), encoding="utf-8")
    (runs / "run-a.json").write_text(json.dumps(
        {"successful": True, "final_result": "RUN1", "steps": 1,
         "url": "https://shop.test/start"}), encoding="utf-8")

    client = TestClient(create_app(tmp_path))
    r = client.get("/api/agent-runs/run-b/script/download")
    assert r.status_code == 200, r.text
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "__RW_PHONE__" in r.text
    assert "0812345678" not in r.text


def test_run_script_count_loop_executes_repeatedly(tmp_path):
    import time as _time

    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-rs1.json").write_text(json.dumps(
        {"successful": True, "final_result": "ok", "steps": 1}),
        encoding="utf-8")
    (runs / "run-rs1.py").write_text('print("replay-ok")\n', encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-rs1/run-script?count=3")
    assert r.status_code == 200, r.text
    deadline = _time.time() + 20
    tail = ""
    while _time.time() < deadline:
        st = client.get("/api/record/status").json()
        tail = st.get("replay_log_tail") or ""
        if tail.count("replay-ok") >= 3 and not st.get("replay_script_running"):
            break
        _time.sleep(0.3)
    assert tail.count("replay-ok") >= 3
    assert client.post("/api/agent-runs/run-rs1/run-script?count=99").status_code in (200, 422)


def test_replay_script_tolerates_cell_errors(tmp_path):
    script = runner.build_replay_script(
        ["raise RuntimeError('boom')", "print('after')"],
        run_id="run-x", start_url="https://shop.test/")
    assert "failures" in script
    compile(script, "exported.py", "exec")


def test_evidence_and_download_ui(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    for element_id in ("evidence-panel", "evidence-grid", "wf-replay-count"):
        assert f'id="{element_id}"' in html, element_id
    js = client.get("/static/app.js").text
    assert "loadEvidence" in js
    assert "/script/download" in js
    assert "/evidence/" in js


def test_replay_script_reconfigures_utf8_stdio():
    script = runner.build_replay_script(["print('x')"], run_id="run-x",
                                         start_url="https://shop.test/")
    assert 'reconfigure(encoding="utf-8"' in script
    compile(script, "exported.py", "exec")


def test_run_script_env_utf8_log_is_readable(tmp_path):
    import time as _time

    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-rs1.json").write_text(json.dumps(
        {"successful": True, "final_result": "ok", "steps": 1}),
        encoding="utf-8")
    (runs / "run-rs1.py").write_text(
        'print("สวัสดี × world")\n', encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-rs1/run-script?count=1")
    assert r.status_code == 200, r.text
    deadline = _time.time() + 15
    tail = ""
    while _time.time() < deadline:
        st = client.get("/api/record/status").json()
        tail = st.get("replay_log_tail") or ""
        if "สวัสดี" in tail and not st.get("replay_script_running"):
            break
        _time.sleep(0.3)
    assert "สวัสดี" in tail


def test_replay_script_substitutes_observed_generated_codes():
    msgs = [
        ModelRequest(parts=[UserPromptPart(content="create customer")]),
        ModelResponse(parts=[ToolCallPart(
            tool_name="python", args={"code": "print('made')"},
            tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart(
            tool_name="python", content="Created customer 5550001234 ref C6900107",
            tool_call_id="c1")]),
        ModelResponse(parts=[ToolCallPart(
            tool_name="python",
            args={"code": "js(\"document.querySelector('#q').value='5550001234';"
                    "document.querySelector('#ref').value='C6900107'\")"},
            tool_call_id="c2")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="python", content="found",
                                           tool_call_id="c2")]),
        ModelResponse(parts=[TextPart(content="done")]),
    ]
    cells, outputs = runner.extract_turn_details(msgs, 0)
    assert len(cells) == 2
    script = runner.build_replay_script(cells, run_id="run-x",
                                         start_url="https://shop.test/",
                                         outputs=outputs)
    assert "5550001234" not in script
    assert "C6900107" not in script
    assert "__RW_CODE_1__" in script
    assert "__RW_REF_1__" in script
    assert "_capture_observed" in script
    compile(script, "exported.py", "exec")


def test_replay_script_retries_transient_lookup_errors():
    script = runner.build_replay_script(["print('x')"], run_id="run-x",
                                         start_url="https://shop.test/")
    assert "range(3)" in script
    assert "retrying" in script


def test_extract_code_block_from_agent_reply():
    text = "Here is the script:\n```python\nfrom playwright.sync_api import sync_playwright\nprint('hi')\n```\nDone."
    code = runner.extract_code_block(text)
    assert "sync_playwright" in code
    assert "Here is" not in code
    assert runner.extract_code_block("just prose, no code") == ""
    unfenced = "Here you go:\nfrom playwright.sync_api import sync_playwright\n\ndef main():\n    pass\n"
    assert runner.extract_code_block(unfenced).startswith("from playwright")


def test_runner_main_writes_ai_script_out(tmp_path, monkeypatch):
    async def fake_run_task(url, task, max_steps=50, headed=True, use_vision=True,
                            **kwargs):
        return {"url": url, "task": task, "successful": True,
                "final_result": "```python\nprint('ai-script-body')\n```",
                "steps": 1, "error": None}

    monkeypatch.setattr(runner, "run_task", fake_run_task)
    out = tmp_path / "out.json"
    script_out = tmp_path / "run-x-ai.py"
    code = runner.main(["--task", "write a script", "--out", str(out),
                        "--script-out", str(script_out)])
    assert code == 0
    assert script_out.read_text(encoding="utf-8") == "print('ai-script-body')\n"


def test_ai_script_creation_endpoint_removed(tmp_path, monkeypatch):
    # Standard pipeline only: AI must not create scripts (manual or auto).
    def boom(*a, **k):
        raise AssertionError("must not spawn an AI writer")

    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-src1.json").write_text(json.dumps(
        {"successful": True, "final_result": "ok", "steps": 3,
         "url": "https://shop.test/start"}), encoding="utf-8")
    monkeypatch.setattr(server_app, "_spawn_agent", boom)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/agent-runs/run-src1/ai-script").status_code == 404
    assert not hasattr(server_app, "_spawn_ai_script_writer")
    assert not hasattr(server_app, "_ai_script_task")


def test_auto_pipeline_begin_writes_codegen_without_spawning_writer(tmp_path, monkeypatch):
    recordings = tmp_path / "recordings"
    (recordings / "agent-runs").mkdir(parents=True)
    (recordings / "agent-profile").mkdir()
    (recordings / "agent-runs" / "run-src1.json").write_text(json.dumps(
        {"successful": True, "url": "https://shop.test/start"}), encoding="utf-8")
    bundle = recordings / "run-src1.record"
    bundle.mkdir()
    (bundle / "clicks.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"seq": 1, "type": "nav", "url": "https://shop.test/start",
         "t_offset_ms": 0, "viewport": {}},
        {"seq": 2, "type": "click", "selector": {"tag": "button", "text": "Go",
                "css": "#go", "role": "button", "ariaLabel": "Go"},
         "t_offset_ms": 10, "viewport": {}},
        {"seq": 3, "type": "click", "selector": {"tag": "a", "text": "Next",
                "css": "#next", "role": "link", "ariaLabel": "Next"},
         "t_offset_ms": 20, "viewport": {}},
    ]) + "\n", encoding="utf-8")
    seen = {}

    def fake_spawn(*a, **k):
        seen["called"] = True
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    state = {}
    assert server_app._auto_pipeline_begin(recordings, state, "run-src1") is True
    # codegen is written synchronously and the pipeline is usable right away;
    # the AI writer is NOT spawned upfront anymore
    assert not seen.get("called")
    recorded = recordings / "agent-runs" / "run-src1-recorded.py"
    assert recorded.is_file()
    assert "RecordWeb codegen-lite" in recorded.read_text(encoding="utf-8")[:500]
    assert state["pipeline"]["status"] == "ready"
    assert state["pipeline"]["background"] == "queued"
    assert state["pipeline"]["recorded"] == "run-src1-recorded.py"
    assert state.get("agent_proc") is None


def test_auto_pipeline_begin_skips_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("RW_AUTO_PIPELINE", "0")
    recordings = tmp_path / "recordings"
    (recordings / "agent-runs").mkdir(parents=True)
    (recordings / "run-src1.record").mkdir()

    def boom(*a, **k):
        raise AssertionError("must not spawn")

    monkeypatch.setattr(server_app, "_spawn_agent", boom)
    assert server_app._auto_pipeline_begin(recordings, {}, "run-src1") is False


def test_status_exposes_pipeline_idle_by_default(tmp_path):
    client = TestClient(create_app(tmp_path))
    st = client.get("/api/record/status").json()
    assert st["pipeline"]["status"] == "idle"


def test_run_script_prefers_recorded_over_legacy_ai(tmp_path):
    import time as _time

    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-rs1.json").write_text(json.dumps(
        {"successful": True, "final_result": "ok", "steps": 1}),
        encoding="utf-8")
    (runs / "run-rs1.py").write_text('print("cell-export-marker")\n',
                                     encoding="utf-8")
    (runs / "run-rs1-ai.py").write_text('print("ai-script-marker")\n',
                                        encoding="utf-8")
    (runs / "run-rs1-recorded.py").write_text(
        'print("recorded-marker")\n', encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-rs1/run-script?count=1")
    assert r.status_code == 200, r.text
    assert r.json()["script"] == "run-rs1-recorded.py"
    deadline = _time.time() + 15
    tail = ""
    while _time.time() < deadline:
        st = client.get("/api/record/status").json()
        tail = st.get("replay_log_tail") or ""
        if "recorded-marker" in tail and not st.get("replay_script_running"):
            break
        _time.sleep(0.3)
    assert "recorded-marker" in tail
    assert "ai-script-marker" not in tail
    assert "cell-export-marker" not in tail


def test_no_automatic_agent_repair_helpers_remain():
    # Automatic repair must never spawn a full-session agent: the pipeline
    # and schedules heal deterministically offline only. (Manual step-4
    # "ให้ AI ช่วยแก้" stays a user-initiated action.) AI script creation
    # is cut entirely too: codegen is the only script builder.
    assert not hasattr(server_app, "_codegen_repair_task")
    assert not hasattr(server_app, "_repair_task")
    assert not hasattr(server_app, "_spawn_ai_script_writer")
    assert not hasattr(server_app, "_ai_script_task")


def test_auto_pipeline_begin_no_codegen_fails_without_spawning_writer(tmp_path, monkeypatch):
    recordings = tmp_path / "recordings"
    (recordings / "agent-runs").mkdir(parents=True)
    (recordings / "agent-runs" / "run-sparse1.json").write_text(json.dumps(
        {"successful": True, "url": "https://shop.test/start"}), encoding="utf-8")
    bundle = recordings / "run-sparse1.record"
    bundle.mkdir()  # empty: no clicks/entries -> neither codegen nor network export
    seen = {}

    def fake_spawn(*a, **k):
        seen["called"] = True
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    # force the no-script branch (empty bundles otherwise still yield a
    # trivial network-export script from _write_recorded_export)
    monkeypatch.setattr(server_app, "_write_recorded_export", lambda *a, **k: None)
    state = {}
    assert server_app._auto_pipeline_begin(recordings, state, "run-sparse1") is False
    assert not seen.get("called")
    assert state["pipeline"]["status"] == "failed"


def _heal_bundle(tmp_path, dom_html):
    from recordweb.exporter.codegen import generate_codegen_script

    bundle = tmp_path / "run-h1.record"
    bundle.mkdir(parents=True)
    events = [
        {"seq": 1, "type": "nav", "url": "https://ex.test/login",
         "t_offset_ms": 100, "viewport": {}},
        {"seq": 2, "type": "click",
         "selector": {"tag": "button", "css": "#old-login-btn",
                      "id": "old-login-btn", "ariaLabel": "SIGN IN"},
         "point": {"x": 1, "y": 2}, "t_offset_ms": 200, "viewport": {}},
        {"seq": 3, "type": "input",
         "selector": {"tag": "input", "type": "password",
                      "css": "#old-pw", "id": "old-pw"},
         "input": {"value": None, "value_length": 9, "field_type": "password"},
         "t_offset_ms": 300, "viewport": {}},
    ]
    (bundle / "clicks.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events), encoding="utf-8")
    dom = bundle / "dom"
    dom.mkdir()
    (dom / "0001.html").write_text(dom_html, encoding="utf-8")
    script = tmp_path / "run-h1-recorded.py"
    script.write_text(generate_codegen_script(bundle), encoding="utf-8")
    return bundle, script


def test_pipeline_offline_heal_and_verify_repairs_script(tmp_path):
    bundle, script = _heal_bundle(
        tmp_path,
        "<html><body><form><label for='p1'>Password</label>"
        "<input id='p1' type='password'>"
        "<button id='new-login-btn' aria-label='SIGN IN'>›</button>"
        "</form></body></html>")
    result = server_app._offline_heal_and_verify(bundle, script)
    assert result["available"] is True
    assert result["verified"] is True
    assert result["heal_attempts"] >= 1
    compile(script.read_text(encoding="utf-8"), str(script), "exec")


def test_pipeline_should_detect_new_run_after_previous_done():
    f = server_app._pipeline_should_detect_new_run
    prev = {"status": "ready", "background": "done", "run_id": "run-old"}
    # a newer finished agent run must be detected even though the
    # previous pipeline is ready/done (regression: tick returned early)
    assert f(prev, "run-new", True) is True
    # same run already handled by that pipeline
    assert f({**prev, "run_id": "run-new"}, "run-new", True) is False
    # agent still working (not waiting-done) -> no detection yet
    assert f(prev, "run-new", False) is False
    # writer turns never trigger a fresh pipeline
    assert f(prev, "run-new-script", True) is False
    assert f(prev, "", True) is False
    assert f({}, "run-new", True) is True


def test_pipeline_offline_heal_and_verify_stops_when_unhealable(tmp_path):
    bundle, script = _heal_bundle(
        tmp_path, "<html><body><p>nothing here</p></body></html>")
    result = server_app._offline_heal_and_verify(bundle, script)
    assert result["available"] is True
    assert result["verified"] is False
    # bounded: deterministic passes only, never an unbounded/agent loop
    assert result["heal_attempts"] <= 3


def test_run_script_prefers_verified_codegen_then_recorded(tmp_path):
    import time as _time

    runs = tmp_path / "agent-runs"
    runs.mkdir()
    for rid in ("run-v1", "run-v2"):
        (runs / f"{rid}.json").write_text(json.dumps(
            {"successful": True, "final_result": "ok", "steps": 1}), encoding="utf-8")
        (runs / f"{rid}-ai.py").write_text(
            f'print("ai-marker-{rid}")\n', encoding="utf-8")
        (runs / f"{rid}-recorded.py").write_text(
            "# Generated by RecordWeb codegen-lite from recorded clicks.\n"
            f'print("recorded-marker-{rid}")\n', encoding="utf-8")
    (runs / "run-v1-codegen-verified.json").write_text(json.dumps(
        {"run_id": "run-v1", "exit_code": 0}), encoding="utf-8")
    client = TestClient(create_app(tmp_path))

    def _run_and_tail(rid):
        r = client.post(f"/api/agent-runs/{rid}/run-script?count=1")
        assert r.status_code == 200, r.text
        deadline = _time.time() + 20
        tail = ""
        while _time.time() < deadline:
            st = client.get("/api/record/status").json()
            tail = st.get("replay_log_tail") or ""
            if f"marker-{rid}" in tail and not st.get("replay_script_running"):
                break
            _time.sleep(0.3)
        return tail, r.json().get("script")

    tail, script = _run_and_tail("run-v1")
    assert script == "run-v1-recorded.py"
    assert "recorded-marker-run-v1" in tail
    tail, script = _run_and_tail("run-v2")
    # unverified: recorded codegen wins; legacy AI file ignored entirely
    assert script == "run-v2-recorded.py"
    assert "recorded-marker-run-v2" in tail
    assert "ai-marker-run-v2" not in tail


def test_agent_ui_ai_script_button_removed(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert "ให้ AI สร้างสคริปต์" not in html
    assert 'id="wf-export"' not in html
    js = client.get("/static/app.js").text
    assert "wfExportBtn" not in js


def test_make_agent_uses_cdp_url_when_recording(monkeypatch):
    import sys as _sys
    import types as _types

    captured = {}

    class FakeBrowserCls:
        def __init__(self, *a, **kw):
            captured["browser_args"] = a
            captured["browser_kwargs"] = kw
            self.name = None

    class FakeAgentCls:
        def __init__(self, task=None, llm=None, use_vision=True, **kw):
            captured["agent_kwargs"] = kw
            self.browser = FakeBrowserCls.instance if hasattr(FakeBrowserCls, "instance") else None

    bu = _types.ModuleType("browser_use")
    bu.Browser = FakeBrowserCls
    bu.Agent = FakeAgentCls
    monkeypatch.setitem(_sys.modules, "browser_use", bu)

    runner._make_agent("t", "https://x.test/", llm=object(),
                       cdp_url="http://127.0.0.1:9999")
    assert captured["browser_kwargs"].get("cdp_url") == "http://127.0.0.1:9999"
    assert "user_data_dir" not in captured["browser_kwargs"]


def test_sanitize_script_secrets_replaces_password_literals():
    code = (
        "import os\n"
        'MAKER_PASSWORD = "hunter2secret-value"\n'
        'pw = os.environ.get("RW_MAKER_PASSWORD", "")\n'
        'print("ok")\n'
    )
    out = runner._sanitize_script_secrets(code)
    assert "hunter2secret-value" not in out
    assert 'os.environ.get("RW_MAKER_PASSWORD", "")' in out
    # env-based line untouched and code still compiles
    assert 'os.environ.get("RW_MAKER_PASSWORD", "")' in out
    compile(out, "sanitized.py", "exec")
    from recordweb.analyzer.secret_scan import blocking_findings
    assert blocking_findings(out) == []
    # selector strings mentioning password must not be mangled
    sel_code = 'page.locator("#passwordInput").fill(password)\n'
    assert runner._sanitize_script_secrets(sel_code) == sel_code


def test_run_task_records_and_stops_recorder(tmp_path, monkeypatch):
    session_dir = tmp_path / "agent-session"
    made, _, _ = _patch_runner(monkeypatch)
    calls = {"request_stop": 0, "joined": 0}

    class FakeRecSession:
        def request_stop(self):
            calls["request_stop"] += 1

    class FakeThread:
        def __init__(self, proc):
            self._proc = proc

        def join(self, timeout=None):
            calls["joined"] += 1

    class FakeChromeProc:
        pid = 31337

        def poll(self):
            return None

    fake_recording = {
        "session": FakeRecSession(),
        "thread": FakeThread(FakeChromeProc()),
        "chrome_proc": FakeChromeProc(),
        "port": 9999,
        "bundle_dir": tmp_path / "run-1.record",
    }
    monkeypatch.setattr(runner, "_start_agent_recording",
                        lambda *a, **kw: fake_recording)
    r = asyncio.run(runner.run_task("https://shop.test/", "work",
                                    llm=object(), headed=True,
                                    session_dir=session_dir,
                                    out_path=tmp_path / "run-1.json"))
    assert r["successful"] is True
    assert calls["request_stop"] == 1
    assert calls["joined"] == 1
    assert made[-1].make_kwargs.get("cdp_url") == "http://127.0.0.1:9999"
    assert getattr(made[-1].browser, "_rw_chrome_proc", None) is fake_recording["chrome_proc"]


def test_start_agent_recording_falls_back_when_chrome_launch_fails(tmp_path, monkeypatch):
    import recordweb.recorder.chrome_launcher as launcher

    def boom(*a, **kw):
        raise FileNotFoundError("no chrome")

    monkeypatch.setattr(launcher, "launch_chrome", boom)
    out = runner._start_agent_recording(tmp_path / "agent-session",
                                        tmp_path / "run-1.json",
                                        headed=True,
                                        start_url="https://shop.test/")
    assert out is None


def test_replay_script_cleans_exploration_and_duplicate_cells():
    cells = [
        "print(js(\"document.title\"))",
        "js(\"document.querySelector('#submitBtn').click()\")",
        "js(\"document.querySelector('#submitBtn').click()\")",
        "js(\"document.querySelector('#searchInput').value='5550001234';"
        "document.querySelector('#searchBtn').click()\")",
    ]
    outputs = ["Replica Form", "Created 5550001234", "clicked", "found"]
    script = runner.build_replay_script(cells, run_id="run-x",
                                         start_url="https://shop.test/",
                                         outputs=outputs)
    # pure probe cell dropped; consecutive duplicate kept once (last wins
    # are the same text here); observed code tokenized in the search cell
    assert "document.title" not in script
    assert script.count("#submitBtn") == 1
    assert "__RW_CODE_1__" in script
    assert "5550001234" not in script
    compile(script, "exported.py", "exec")


def test_terminate_chrome_tree_kills_via_taskkill(monkeypatch):
    import types as _types

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    proc = _types.SimpleNamespace(pid=4242, terminate=lambda: None)
    runner._terminate_chrome(proc)
    assert calls and calls[0][:3] == ["taskkill", "/PID", "4242"]
    assert "/T" in calls[0] and "/F" in calls[0]


def test_chrome_watchdog_kills_chrome_when_runner_dies(tmp_path):
    import subprocess as _sp
    import sys as _sys
    import time as _time

    sess = tmp_path / "agent-session"
    sess.mkdir()
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        wd = runner._spawn_chrome_watchdog(sleeper.pid, sess, runner_pid=999999999)
        assert wd is not None
        deadline = _time.time() + 10
        while _time.time() < deadline and sleeper.poll() is None:
            _time.sleep(0.3)
        assert sleeper.poll() is not None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_chrome_watchdog_leaves_chrome_when_detached(tmp_path):
    import subprocess as _sp
    import sys as _sys
    import time as _time

    sess = tmp_path / "agent-session"
    sess.mkdir()
    (sess / "DETACHED_CHROME_PID").write_text("4242", encoding="utf-8")
    sleeper = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        runner._spawn_chrome_watchdog(sleeper.pid, sess, runner_pid=999999999)
        _time.sleep(2)
        assert sleeper.poll() is None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_agent_ui_keep_browser_checkbox_default_checked(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'id="agent-keep-open"' in html
    tag = html[html.index('id="agent-keep-open"') - 60:html.index('id="agent-keep-open"') + 30]
    assert "checked" in tag
    js = client.get("/static/app.js").text
    assert "keep_browser_open" in js
    assert "agent-keep-open" in js
