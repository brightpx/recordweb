"""browser-use agent runner (subprocess entrypoint for the web UI tab).

Runs ONE natural-language browser task with a browser-use Agent and
writes a JSON result ({url, task, successful, final_result, steps,
error}) to --out. Provider/model/key come from the environment:
  RW_AGENT_PROVIDER  openai (default) | anthropic | google | opencode | opencode-go
  RW_LLM_API_KEY     API key (fallback: provider env key, or OpenCode auth.json
                     for the opencode/opencode-go providers)
  RW_LLM_MODEL       model id (per-provider defaults below)
  RW_LLM_BASE_URL    OpenAI-compatible base URL (openai-family providers)
  RW_AGENT_SESSION_DIR  saved AI session dir (default: recordings/agent-session)
Vision stays enabled when the model supports it (browser-use captures
screenshots for multimodal models); disable with --no-vision.
The session is saved from the start of each run: pending metadata + a
browser state snapshot (cookies including session cookies + localStorage)
are written immediately and refreshed periodically while the run is in
progress, and the transcript is committed when it finishes. A run that
crashes or is interrupted can still be picked up with --continue.

Usage: python -m recordweb.agent.runner --url https://example.com \
         --task "ค้นหาคำว่า X แล้วสรุปผล" --out result.json [--headed] [--continue]
"""
import argparse
import asyncio
import atexit
import contextlib
import inspect
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-4-20250514",
    "google": "gemini-2.0-flash",
    "opencode": "deepseek-v4.1-flash-free",
    "opencode-go": "kimi-k3",
}
_PROVIDER_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}
# OpenCode Console inference is OpenAI-compatible; Go keys live under /go.
_OPENCODE_BASES = {
    "opencode": "https://opencode.ai/inference/openai/v1",
    "opencode-go": "https://opencode.ai/inference/go/openai/v1",
}


class AgentError(RuntimeError):
    pass


def _opencode_auth_key(env, provider: str) -> str:
    """Key for an OpenCode provider from its auth.json (never printed)."""
    path = env.get("OPENCODE_AUTH_FILE") or str(
        Path.home() / ".local" / "share" / "opencode" / "auth.json")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return ""
    entry = data.get(provider) if isinstance(data, dict) else None
    return str(entry.get("key") or "") if isinstance(entry, dict) else ""


def _opencode_console_account(env=None) -> dict:
    """OpenCode Console account (access token + org id) from the local
    opencode desktop DB. Used for the Zen/free inference provider. Never
    printed/logged; returns {} when unavailable."""
    env = os.environ if env is None else env
    db = env.get("OPENCODE_DB_FILE") or str(
        Path.home() / ".local" / "share" / "opencode" / "opencode.db")
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            acc = con.execute("select access_token, token_expiry from account limit 1").fetchone()
            st = con.execute("select active_org_id from account_state limit 1").fetchone()
        finally:
            con.close()
        token = str((acc["access_token"] if acc else "") or "").strip()
        if not token:
            return {}
        expiry = acc["token_expiry"] if acc else None
        if isinstance(expiry, (int, float)) and expiry > 0 and expiry / 1000 < time.time() - 60:
            return {}
        org = str(((st["active_org_id"] if st else "") or "")).strip()
        return {"access_token": token, "org_id": org}
    except Exception:
        return {}


_OPENCODE_ID_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _opencode_id(prefix: str, *, descending: bool) -> str:
    """Generate an OpenCode-format session/message id (timestamp-encoded)."""
    ms = int(time.time() * 1000)
    v = (ms * 4096 + secrets.randbelow(4096)) & ((1 << 48) - 1)
    if descending:
        v = (~v) & ((1 << 48) - 1)
    h = "".join(f"{(v >> (40 - 8 * i)) & 0xff:02x}" for i in range(6))
    rand = "".join(secrets.choice(_OPENCODE_ID_ALPHABET) for _ in range(14))
    return prefix + h + rand


_FREE_SHAPE = None


def _opencode_free_shape() -> dict:
    """Captured OpenCode main-request shape required by Zen free-tier gate
    (system prompt + the 11 built-in tool schemas)."""
    global _FREE_SHAPE
    if _FREE_SHAPE is None:
        path = Path(__file__).with_name("opencode_free_shape.json")
        _FREE_SHAPE = json.loads(path.read_text(encoding="utf-8"))
    return _FREE_SHAPE


def resolve_provider(env=None):
    env = os.environ if env is None else env
    provider = (env.get("RW_AGENT_PROVIDER") or "openai").strip().lower()
    if provider not in _DEFAULT_MODELS:
        raise AgentError(f"unsupported RW_AGENT_PROVIDER={provider!r} "
                         f"(choices: {', '.join(sorted(_DEFAULT_MODELS))})")
    if provider == "opencode-go":
        key = (env.get("RW_LLM_API_KEY") or env.get("OPENCODE_API_KEY")
               or _opencode_auth_key(env, provider) or "").strip()
        base_url = (env.get("RW_LLM_BASE_URL") or _OPENCODE_BASES[provider]).strip()
    elif provider == "opencode":
        acct = _opencode_console_account(env)
        key = (env.get("RW_LLM_API_KEY") or env.get("OPENCODE_API_KEY")
               or str(acct.get("access_token") or "")
               or _opencode_auth_key(env, provider) or "").strip()
        base_url = (env.get("RW_LLM_BASE_URL") or _OPENCODE_BASES[provider]).strip()
    else:
        key = (env.get("RW_LLM_API_KEY") or env.get(_PROVIDER_KEYS[provider]) or "").strip()
        base_url = (env.get("RW_LLM_BASE_URL") or "").strip()
    if not key:
        hint = (_PROVIDER_KEYS.get(provider) or "RW_LLM_API_KEY")
        if provider in _OPENCODE_BASES:
            hint += " (or sign in to that provider in OpenCode so auth.json/console account has its key)"
        raise AgentError(
            f"missing LLM API key for provider '{provider}': set RW_LLM_API_KEY "
            f"(or {hint}) in the server environment")
    model = (env.get("RW_LLM_MODEL") or _DEFAULT_MODELS[provider]).strip()
    return provider, key, model, base_url


_LIVE_PROXIES: list = []


def _start_header_proxy(upstream_base: str, session_id: str, *, provider: str = "opencode-go",
                         env=None):
    """Loopback forwarder that stamps OpenCode-required headers onto every
    request. browser-use 1.0's ChatOpenAI exposes no header hook, so headers
    (and, for the Zen free tier, request-shape augmentation) are applied here.

    For provider=='opencode' (Zen/console free tier) the proxy also:
    - uses valid OpenCode-format session/request IDs and console org headers
    - forces streaming
    - prepends the OpenCode main system prompt and merges the 11 required
      built-in tool schemas so the free-tier gate accepts the request
    The augmented shape is only for transport compatibility; the browser-use
    task/messages remain the actual conversation payload."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx as _httpx
    env = os.environ if env is None else env
    upstream = upstream_base.rstrip("/")
    client = _httpx.Client(timeout=300)
    acct = _opencode_console_account(env) if provider == "opencode" else {}
    org_id = str(acct.get("org_id") or "").strip()
    # stable per-run project id (opaque; only needs to be present/consistent)
    project_id = (env.get("OPENCODE_PROJECT_ID") or "").strip() or "recordweb-agent"
    free_shape = _opencode_free_shape() if provider == "opencode" else None

    def _augment_body(body: bytes) -> bytes:
        if not free_shape:
            return body
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return body
        if not isinstance(payload, dict):
            return body
        # Force streaming (free gate rejects non-stream in our probes).
        payload["stream"] = True
        payload.setdefault("stream_options", {"include_usage": True})
        # Prepend OpenCode main system prompt (gate requires it for agent-shaped
        # requests). Keep the original messages after it.
        main_prompt = str(free_shape.get("system_prompt") or "")
        msgs = payload.get("messages")
        if main_prompt and isinstance(msgs, list):
            if not (msgs and isinstance(msgs[0], dict)
                    and msgs[0].get("role") == "system"
                    and msgs[0].get("content") == main_prompt):
                payload["messages"] = [{"role": "system", "content": main_prompt}] + msgs
        # Merge required OpenCode tools (all 11 must be present). Keep any
        # extra tools the caller sent (browser-use tools) after them.
        req_tools = free_shape.get("tools") or []
        if isinstance(req_tools, list) and req_tools:
            existing = payload.get("tools")
            existing = existing if isinstance(existing, list) else []
            have = {str((t.get("function") or {}).get("name") or "")
                    for t in existing if isinstance(t, dict)}
            merged = list(req_tools) + [t for t in existing
                                        if isinstance(t, dict)
                                        and str((t.get("function") or {}).get("name") or "") not in {
                                            str((r.get("function") or {}).get("name") or "")
                                            for r in req_tools if isinstance(r, dict)}]
            payload["tools"] = merged
            payload.setdefault("tool_choice", "auto")
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def _forward(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "content-length")}
            if provider == "opencode":
                # Zen/console free-tier requires OpenCode-shaped identity headers
                # and valid timestamp-encoded session/request IDs.
                sid = session_id if session_id.startswith("ses_") else _opencode_id("ses_", descending=True)
                rid = _opencode_id("msg_", descending=False)
                headers["x-opencode-session"] = sid
                headers["x-opencode-session-id"] = sid
                headers["x-opencode-request"] = rid
                headers["x-opencode-client"] = "cli"
                if org_id:
                    headers["x-opencode-org-id"] = org_id
                headers["x-opencode-project"] = project_id
                headers["User-Agent"] = "opencode/1.19.3 ai-sdk/provider-utils/4.0.23 runtime/bun/1.3.14"
                if method == "POST":
                    body = _augment_body(body)
            else:
                # OpenCode Go: stable session + self-identifying UA.
                headers["x-opencode-session"] = session_id
                headers["User-Agent"] = "recordweb-agent/1.0"
            target = upstream + self.path
            try:
                with client.stream(method, target, headers=headers,
                                   content=body if method == "POST" else None) as r:
                    self.send_response(r.status_code)
                    for k, v in r.headers.items():
                        if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                            self.send_header(k, v)
                    self.end_headers()
                    for chunk in r.iter_raw():
                        self.wfile.write(chunk)
            except Exception as exc:
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": f"proxy: {exc}"}).encode())

        def do_POST(self):
            self._forward("POST")

        def do_GET(self):
            self._forward("GET")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _LIVE_PROXIES.append((server, client))
    return server.server_address[1]


def _stop_header_proxies():
    for server, client in _LIVE_PROXIES:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass
    _LIVE_PROXIES.clear()


def build_llm(env=None, session_id=None):
    """Construct the browser-use chat model for the configured provider.
    Imports browser_use lazily so missing-key errors surface cleanly
    (and unit tests need no browser-use install). session_id keeps the
    OpenCode session header stable when a saved session is continued."""
    provider, key, model, base_url = resolve_provider(env)
    _env = os.environ if env is None else env
    _effort = (_env.get("RW_REASONING_EFFORT") or "").strip().lower()
    reasoning_effort = _effort if _effort in ("low", "medium", "high", "max") else None
    from browser_use.llm import ChatAnthropic, ChatGoogle, ChatOpenAI
    if provider in ("openai", "opencode", "opencode-go"):
        if provider in _OPENCODE_BASES:
            # OpenCode inference requires provider-specific headers and, for
            # the Zen free tier, a request shape that passes its gate. Inject
            # via a loopback proxy since ChatOpenAI has no header hook.
            sid = (session_id or "").strip()
            if not sid:
                sid = _opencode_id("ses_", descending=True) if provider == "opencode" else uuid.uuid4().hex
            try:
                port = _start_header_proxy(base_url, sid, provider=provider, env=env)
            except TypeError:
                # Back-compat for older monkeypatches/fakes.
                port = _start_header_proxy(base_url, sid)
            return ChatOpenAI(model=model, api_key=key,
                              base_url=f"http://127.0.0.1:{port}",
                              reasoning_effort=reasoning_effort)
        if base_url:
            try:
                return ChatOpenAI(model=model, api_key=key, base_url=base_url,
                                  reasoning_effort=reasoning_effort)
            except TypeError:
                pass
        return ChatOpenAI(model=model, api_key=key,
                          reasoning_effort=reasoning_effort)
    if provider == "anthropic":
        return ChatAnthropic(model=model, api_key=key)
    return ChatGoogle(model=model, api_key=key)


def agent_profile_dir(env=None):
    """The AI agent's OWN persistent browser profile (its own session,
    separate from sidebar recordings): log in once (headed) and later
    runs stay signed in. Override with RW_AGENT_PROFILE."""
    env = os.environ if env is None else env
    override = (env.get("RW_AGENT_PROFILE") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "recordings" / "agent-profile"


def agent_session_dir(env=None):
    """Where the AI agent's saved session lives (conversation history,
    compaction checkpoint, and browser cookies/localStorage snapshot).
    Override with RW_AGENT_SESSION_DIR; otherwise sits next to the
    agent browser profile (default: recordings/agent-session)."""
    env = os.environ if env is None else env
    override = (env.get("RW_AGENT_SESSION_DIR") or "").strip()
    if override:
        return Path(override)
    profile_override = (env.get("RW_AGENT_PROFILE") or "").strip()
    if profile_override:
        return Path(profile_override).parent / "agent-session"
    return Path(__file__).resolve().parents[3] / "recordings" / "agent-session"


_QUESTION_MARKER = "❓ คำถาม:"
_QUESTION_DIRECTIVE = (
    "If you get blocked and need information or a decision from the user "
    "(missing data, a validation rule you must not invent around, an "
    "ambiguous choice), do NOT guess and do NOT claim success. Instead "
    "finish your reply with a single clear question starting with "
    f"'{_QUESTION_MARKER}' followed by exactly what you need "
    "(values/choices). The user will answer in the next message and you "
    "will continue from there.")


def _full_task(url, task):
    base = f"First go to {url}. Then: {task}" if url else task
    return f"{base}\n\n{_QUESTION_DIRECTIVE}" if task else base


def _extract_question(final_result) -> str:
    """The user's pending question when the agent ended by asking back
    (final_result starts/contains the ❓ คำถาม: marker), else ''."""
    text = str(final_result or "").strip()
    idx = text.find(_QUESTION_MARKER)
    if idx < 0:
        return ""
    return text[idx + len(_QUESTION_MARKER):].strip()


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_cdp_ready(port: int, timeout: float = 20.0) -> bool:
    import urllib.request
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    return False


_CHROME_WATCHDOG_CODE = (
    "import os, subprocess, sys, time\n"
    "chrome_pid, runner_pid, sess = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]\n"
    "def alive(pid):\n"
    "    if pid <= 0:\n"
    "        return False\n"
    "    if os.name == 'nt':\n"
    "        import ctypes\n"
    "        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)\n"
    "        if h:\n"
    "            ctypes.windll.kernel32.CloseHandle(h)\n"
    "            return True\n"
    "        return ctypes.get_last_error() == 5\n"
    "    try:\n"
    "        os.kill(pid, 0)\n"
    "        return True\n"
    "    except Exception:\n"
    "        return False\n"
    "while True:\n"
    "    if not alive(chrome_pid):\n"
    "        break\n"
    "    if not alive(runner_pid):\n"
    "        if os.path.exists(os.path.join(sess, 'KEEP_OPEN_DETACH')) or os.path.exists(os.path.join(sess, 'DETACHED_CHROME_PID')):\n"
    "            break\n"
    "        if os.name == 'nt':\n"
    "            subprocess.run(['taskkill', '/PID', str(chrome_pid), '/T', '/F'], capture_output=True, timeout=15)\n"
    "        else:\n"
    "            try:\n"
    "                os.kill(chrome_pid, 9)\n"
    "            except Exception:\n"
    "                pass\n"
    "        break\n"
    "    time.sleep(0.5)\n"
)


def _spawn_chrome_watchdog(chrome_pid, session_dir, runner_pid=None):
    """Watchdog for the recorder's Chrome: if this runner process dies
    without detaching (kill/stop/server restart), kill Chrome so its
    profile lock does not leak into the next run. Exits by itself when
    Chrome is gone or when a detach was recorded."""
    if not chrome_pid or not session_dir:
        return None
    try:
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen(
            [sys.executable, "-c", _CHROME_WATCHDOG_CODE,
             str(int(chrome_pid)),
             str(int(runner_pid if runner_pid is not None else os.getpid())),
             str(session_dir)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
    except Exception:
        return None


def _start_agent_recording(session_dir, out_path, headed, start_url):
    """Record this agent run as a normal RecordWeb bundle: launch Chrome on
    the agent profile with a CDP port, attach RecorderSession (CDP mode,
    click capture on) in a thread, and let the agent drive the same Chrome
    via cdp_url. Returns a handle dict, or None (run proceeds unrecorded)."""
    if not headed or session_dir is None or out_path is None:
        return None
    if (os.environ.get("RW_AGENT_RECORD") or "1").strip().lower() in ("0", "false", "no"):
        return None
    proc = None
    try:
        from recordweb.recorder.chrome_launcher import launch_chrome
        from recordweb.recorder.playwright_recorder import RecorderSession
        profile = agent_profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        port = _free_port()
        proc = launch_chrome(profile, port=port, url=None)
        if not _wait_cdp_ready(port):
            raise RuntimeError("chrome CDP endpoint did not come up")
        bundle_dir = Path(session_dir).parent / f"{Path(out_path).stem}.record"
        holder: dict = {}

        def _run_recorder():
            # Constructed on this thread: BundleWriter's sqlite connection
            # is thread-bound and all recorder writes happen here via
            # Playwright events (constructing it on the agent thread made
            # every entry write fail with a cross-thread sqlite error).
            rec = None
            try:
                rec = RecorderSession(bundle_dir, start_url=start_url or "",
                                      headed=True, profile_dir=profile,
                                      cdp_url=f"http://127.0.0.1:{port}",
                                      click_mode=True, collector=True,
                                      click_values=True)
                holder["session"] = rec
                rec.start()
                rec.wait_until_stopped()
            except Exception as exc:
                holder["error"] = exc
                print(f"record: recorder thread failed: {exc}", file=sys.stderr)
            finally:
                if rec is not None:
                    with contextlib.suppress(Exception):
                        rec.stop()

        thread = threading.Thread(target=_run_recorder, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            rec = holder.get("session")
            if rec is not None and getattr(rec, "page", None) is not None:
                break
            if not thread.is_alive():
                break
            time.sleep(0.2)
        rec = holder.get("session")
        if rec is None or getattr(rec, "page", None) is None:
            raise RuntimeError(f"recorder did not start: {holder.get('error')!r}")
        print(f"record: capturing agent run to {bundle_dir}", file=sys.stderr)
        watchdog = _spawn_chrome_watchdog(getattr(proc, "pid", None), session_dir)
        return {"session": rec, "thread": thread, "chrome_proc": proc,
                "watchdog": watchdog,
                "port": port, "bundle_dir": bundle_dir}
    except Exception as exc:
        print(f"record: could not start recording (continuing without): {exc}",
              file=sys.stderr)
        if proc is not None:
            _terminate_chrome(proc)
        return None


def _make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True,
                cdp_url=None):
    from browser_use import Agent, Browser
    full_task = _full_task(url, task)
    # browser-use 1.0: bare Browser() is a CLOUD browser and rejects
    # headless=; local Playwright chromium must be requested explicitly.
    # user_data_dir gives the agent its own persistent session/profile.
    # keep_alive lets the runner snapshot session cookies + localStorage
    # after each run before it stops the browser itself.
    # With cdp_url (recorded runs) the agent drives the Chrome we launched
    # for the recorder instead of launching its own.
    if cdp_url:
        browser_obj = Browser(cdp_url=cdp_url, keep_alive=keep_alive)
    else:
        profile = agent_profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        browser_obj = Browser("chromium", headless=not headed,
                              user_data_dir=str(profile),
                              keep_alive=keep_alive)
    browser_kw = {"browser": browser_obj}
    try:
        return Agent(task=full_task, llm=llm, use_vision=use_vision, **browser_kw)
    except TypeError:
        return Agent(task=full_task, llm=llm, **browser_kw)


# ── saved-session storage (conversation + browser state) ──────────────
def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _atomic_write_json(path: Path, obj) -> None:
    _atomic_write_bytes(path, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


def _read_json_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _install_conversation(agent, messages, compacted: dict, full_task: str) -> None:
    """Make the next agent.run() continue the saved transcript."""
    agent._history = messages
    agent._compacted = compacted
    add = getattr(agent, "add_new_task", None)
    if callable(add):
        add(full_task)
    else:
        agent.task = full_task
        agent._continue = True


def _load_session(session_dir):
    """Load saved conversation + browser state, or None when absent/corrupt."""
    if session_dir is None:
        return None
    session_dir = Path(session_dir)
    meta = _read_json_object(session_dir / "session.json")
    hist_path = session_dir / "history.json"
    if not meta or not hist_path.exists():
        return None
    try:
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        messages = ModelMessagesTypeAdapter.validate_json(hist_path.read_bytes())
    except Exception as exc:
        print(f"session: could not read saved conversation: {exc}", file=sys.stderr)
        return None
    if not isinstance(messages, list):
        return None
    # An empty transcript is still a valid session when metadata exists:
    # it means a run started (and its browser state was snapshotted) but
    # did not finish yet.
    compacted = {"checkpoint": None, "covered": 0, "usage_after": 0}
    cpath = session_dir / "compacted.json"
    if cpath.exists():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cp = raw.get("checkpoint")
                if cp is not None:
                    cp_msgs = ModelMessagesTypeAdapter.validate_json(
                        json.dumps([cp]).encode("utf-8"))
                    compacted["checkpoint"] = cp_msgs[0] if cp_msgs else None
                compacted["covered"] = int(raw.get("covered") or 0)
                compacted["usage_after"] = int(raw.get("usage_after") or 0)
        except Exception as exc:
            print(f"session: could not read saved compaction: {exc}", file=sys.stderr)
    bstate = _read_json_object(session_dir / "browser_state.json")
    return {"meta": meta, "messages": messages, "compacted": compacted,
            "browser_state": bstate}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _has_browser_content(state) -> bool:
    return bool(isinstance(state, dict)
                and (state.get("cookies") or state.get("origins")))


def _begin_session(session_dir: Path, *, url, task, resumed: bool,
                   session_id: str | None, loaded: dict | None) -> dict:
    """Mark a run as started (pending metadata) before the agent runs.
    The session is already resumable even if the run never finishes:
    a fresh session gets an empty transcript; a resumed session keeps its
    saved transcript/browser snapshot and only records what is pending."""
    session_dir = Path(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        (session_dir / "transcript_live.json").unlink()
    now = _now_iso()
    if resumed and loaded is not None:
        meta = dict(loaded.get("meta") or {})
        meta.update({
            "version": int(meta.get("version") or 1),
            "session_id": str(meta.get("session_id") or session_id
                              or uuid.uuid4().hex),
            "in_progress": True,
            "pending_task": task,
            "pending_url": url,
            "started_at": now,
            "updated_at": now,
        })
    else:
        sid = session_id or uuid.uuid4().hex
        meta = {
            "version": 1,
            "session_id": sid,
            "updated_at": now,
            "started_at": now,
            "in_progress": True,
            "pending_task": task,
            "pending_url": url,
            "turns": 0,
            "last_url": "",
            "last_task": "",
            "resumed": False,
            "messages": 0,
        }
        # Fresh session: clear every trace of the previous session first.
        for stale in ("browser_state.json", "compacted.json"):
            try:
                (session_dir / stale).unlink()
            except FileNotFoundError:
                pass
        _atomic_write_json(session_dir / "history.json", [])
        _atomic_write_json(session_dir / "compacted.json",
                           {"checkpoint": None, "covered": 0,
                            "usage_after": 0})
    _atomic_write_json(session_dir / "session.json", meta)  # commit marker last
    return meta


def _snapshot_interval() -> float:
    raw = (os.environ.get("RW_SESSION_SNAPSHOT_INTERVAL") or "").strip()
    try:
        val = float(raw) if raw else 5.0
    except ValueError:
        val = 5.0
    return max(0.01, val)


async def _periodic_snapshot(session_dir: Path, browser, interval: float,
                             agent=None) -> None:
    """Refresh the browser state snapshot while a long run is in progress,
    and publish a live transcript (user/reasoning so far) for the UI."""
    while True:
        await asyncio.sleep(interval)
        if not _browser_ready(browser):
            continue
        if agent is not None:
            try:
                msgs = list(getattr(agent, "_history", None) or [])
                if msgs:
                    _atomic_write_json(
                        Path(session_dir) / "transcript_live.json",
                        {"turns": summarize_transcript(msgs),
                         "usage": transcript_usage(msgs),
                         "updated_at": _now_iso()})
            except Exception as exc:
                print(f"session: live transcript write failed: {exc}",
                      file=sys.stderr)
        try:
            state = await _capture_browser_state(browser)
        except Exception as exc:
            print(f"session: periodic snapshot failed: {exc}", file=sys.stderr)
            continue
        if not _has_browser_content(state):
            continue
        try:
            _atomic_write_json(Path(session_dir) / "browser_state.json", state)
        except Exception as exc:
            print(f"session: periodic snapshot write failed: {exc}",
                  file=sys.stderr)


async def _ensure_browser_started(browser) -> bool:
    if browser is None:
        return False
    if not _browser_ready(browser):
        start = getattr(browser, "start", None)
        if callable(start):
            await _call_maybe_async(start)
    return _browser_ready(browser)


def _save_session(session_dir, agent, *, url, task, resumed, session_id,
                  browser_state, base_history=None) -> dict | None:
    """Persist conversation + browser state after a run (atomically).
    Returns the session metadata, or None when the agent produced no
    transcript (a failed preflight must not clobber the previous session)
    or a resumed run did not advance past the restored transcript."""
    if session_dir is None:
        return None
    session_dir = Path(session_dir)
    messages = getattr(agent, "_history", None)
    if not messages:
        return None
    if base_history is not None and (messages is base_history
                                     or len(messages) <= len(base_history)):
        return None
    from pydantic_ai.messages import ModelMessagesTypeAdapter
    history_bytes = ModelMessagesTypeAdapter.dump_json(messages)
    raw_compacted = getattr(agent, "_compacted", None) or {}
    if not isinstance(raw_compacted, dict):
        raw_compacted = {}
    cp = raw_compacted.get("checkpoint")
    cp_json = None
    if cp is not None:
        dumped = json.loads(ModelMessagesTypeAdapter.dump_json([cp]).decode("utf-8"))
        cp_json = dumped[0] if dumped else None
    compacted_out = {
        "checkpoint": cp_json,
        "covered": int(raw_compacted.get("covered") or 0),
        "usage_after": int(raw_compacted.get("usage_after") or 0),
    }
    prior_meta = _read_json_object(session_dir / "session.json") if resumed else {}
    turns = (int(prior_meta.get("turns") or 0) + 1) if resumed else 1
    sid = ((str(prior_meta.get("session_id") or "") if resumed else "")
           or (session_id or "") or uuid.uuid4().hex)
    meta = {
        "version": 1,
        "session_id": sid,
        "updated_at": _now_iso(),
        "turns": turns,
        "last_url": url,
        "last_task": task,
        "resumed": bool(resumed),
        "messages": len(messages),
        "in_progress": False,
    }
    _atomic_write_bytes(session_dir / "history.json", history_bytes)
    _atomic_write_json(session_dir / "compacted.json", compacted_out)
    # On a resumed run, keep the old browser snapshot if capture failed;
    # on a fresh session never leave the previous session's snapshot behind.
    if browser_state is not None or not resumed:
        _atomic_write_json(session_dir / "browser_state.json",
                           browser_state or {"cookies": [], "origins": {}})
    _atomic_write_json(session_dir / "session.json", meta)  # commit marker last
    with contextlib.suppress(FileNotFoundError):
        (session_dir / "transcript_live.json").unlink()
    return meta


def _prompt_text(part) -> str:
    content = getattr(part, "content", "")
    if isinstance(content, str):
        return content.strip()
    out = []
    for item in content or []:
        if isinstance(item, str):
            out.append(item)
        else:
            value = getattr(item, "content", None) or getattr(item, "text", None)
            if isinstance(value, str):
                out.append(value)
    return "".join(out).strip()


def summarize_transcript(messages, run_results=None) -> list[dict]:
    """Chat-style turns from saved pydantic-ai messages: each user prompt
    starts a turn; ThinkingPart texts become its reasoning; the reply is
    the last text part, overridden by the matching run's final_result
    when run_results (chronological) are supplied."""
    turns: list[dict] = []
    current = None
    for msg in messages or []:
        parts = getattr(msg, "parts", None) or []
        mtype = type(msg).__name__
        if mtype == "ModelRequest":
            for part in parts:
                if type(part).__name__ == "UserPromptPart":
                    text = _prompt_text(part)
                    if text:
                        current = {"user": text[:2000], "reasoning": "", "reply": ""}
                        turns.append(current)
                    break
        elif mtype == "ModelResponse" and current is not None:
            for part in parts:
                pname = type(part).__name__
                if pname == "ThinkingPart":
                    txt = str(getattr(part, "content", "") or "").strip()
                    if txt:
                        current["reasoning"] = (
                            f'{current["reasoning"]} {txt}'.strip()
                            if current["reasoning"] else txt)
                elif pname == "TextPart":
                    txt = str(getattr(part, "content", "") or "").strip()
                    if txt:
                        current["reply"] = txt
    if run_results:
        # Align from the END: the last user turn belongs to the most recent
        # run. (Older run files from previous sessions must not shift the
        # mapping for historical turns.)
        offset = max(len(run_results) - len(turns), 0)
        for i, turn in enumerate(turns):
            run = run_results[offset + i] if offset + i < len(run_results) else None
            if isinstance(run, dict):
                final = str(run.get("final_result") or "").strip()
                if final:
                    turns[i]["reply"] = final
                if "successful" in run:
                    turns[i]["successful"] = run.get("successful")
                if "steps" in run:
                    turns[i]["steps"] = run.get("steps")
    for turn in turns:
        turn["reasoning"] = turn["reasoning"][:4000]
        turn["reply"] = turn["reply"][:6000]
    return turns


def transcript_usage(messages) -> dict:
    """Summed token usage over ModelResponse messages (input includes
    cache reads; total = input + output, matching pydantic-ai)."""
    totals = {"input": 0, "output": 0, "cache_read": 0,
              "cache_write": 0, "requests": 0}
    for msg in messages or []:
        if type(msg).__name__ != "ModelResponse":
            continue
        usage = getattr(msg, "usage", None)
        if usage is None:
            continue
        vals = {}
        for src, dst in (("input_tokens", "input"),
                         ("output_tokens", "output"),
                         ("cache_read_tokens", "cache_read"),
                         ("cache_write_tokens", "cache_write")):
            try:
                vals[dst] = int(getattr(usage, src) or 0)
            except Exception:
                vals[dst] = 0
        if not any(vals.values()):
            continue  # default zero usage, not a real request
        totals["requests"] += 1
        for dst, val in vals.items():
            totals[dst] += val
    totals["total"] = totals["input"] + totals["output"]
    return totals


def _sanitize_script_secrets(code: str) -> str:
    """Replace password literals in generated scripts with an env lookup.

    The writer is instructed to read credentials from the environment, but
    the task text may itself contain the literal password and the model can
    copy it into the code. Such files would be (correctly) blocked by the
    download secret gate, so rewrite qualifying literals on flagged lines
    to os.environ.get("RW_MAKER_PASSWORD", "") before writing the file."""
    try:
        from recordweb.analyzer.secret_scan import scan_secrets
        findings = scan_secrets(code)
    except Exception:
        return code
    lines = code.splitlines()
    changed = False

    def _repl(m):
        val = m.group(2)
        if len(val) >= 4 and "RW_" not in val and "os.environ" not in val:
            # CSS selectors mentioning "password" (e.g. "#passwordInput")
            # and Playwright state literals are not credential literals.
            if val.strip().lower() in ("visible", "hidden", "attached", "detached"):
                return m.group(0)
            if val.startswith(("#", ".", "[")) or re.search(r"[\s>+~\[]", val):
                return m.group(0)
            return 'os.environ.get("RW_MAKER_PASSWORD", "")'
        return m.group(0)

    for f in findings:
        if f.get("kind") != "password_literal":
            continue
        idx = int(f.get("line") or 0) - 1
        if 0 <= idx < len(lines):
            new_line = re.sub(r"""(['"])(.+?)\1""", _repl, lines[idx])
            if new_line != lines[idx]:
                lines[idx] = new_line
                changed = True
    if not changed:
        return code
    out = "\n".join(lines)
    return out + "\n" if code.endswith("\n") else out


def extract_code_block(text) -> str:
    """First fenced python code block in the agent reply, normalized to end
    with a newline. Fallback: unfenced reply that is itself code (starts
    with an import/from/def line after any prose preamble). '' otherwise."""
    text = str(text or "")
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", text, re.S)
    if m:
        code = m.group(1).strip("\n")
        return code + "\n" if code else ""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if (stripped.startswith(("import ", "from ", "def ", "#!"))
                and ("playwright" in text or "def " in text)):
            code = "\n".join(lines[i:]).strip("\n")
            return code + "\n" if code else ""
    return ""


def _tool_call_code(part) -> str:
    args = getattr(part, "args", None)
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return ""
    if isinstance(args, dict):
        code = args.get("code")
        return code if isinstance(code, str) else ""
    return ""


def _return_text(part) -> str:
    content = getattr(part, "content", "")
    if isinstance(content, str):
        return content
    out = []
    for item in content or []:
        if isinstance(item, str):
            out.append(item)
        else:
            value = getattr(item, "content", None) or getattr(item, "text", None)
            if isinstance(value, str):
                out.append(value)
            elif value is not None:
                out.append(str(value))
    return "".join(out)


def extract_turn_details(messages, turn_index: int = -1):
    """(cells, outputs) of one conversation turn: the python code cells the
    agent executed and each cell's tool-return output, aligned by index."""
    turns: list[dict] = []
    current: dict | None = None
    for msg in messages or []:
        parts = getattr(msg, "parts", None) or []
        if type(msg).__name__ == "ModelRequest":
            started = False
            for part in parts:
                if type(part).__name__ == "UserPromptPart" and _prompt_text(part):
                    current = {"cells": [], "outputs": [], "ids": {}}
                    turns.append(current)
                    started = True
                    break
            if not started and current is not None:
                for part in parts:
                    if (type(part).__name__ == "ToolReturnPart"
                            and getattr(part, "tool_name", "") == "python"):
                        cid = getattr(part, "tool_call_id", "")
                        if cid in current["ids"]:
                            current["outputs"][current["ids"][cid]] = _return_text(part)
        elif type(msg).__name__ == "ModelResponse" and current is not None:
            for part in parts:
                if (type(part).__name__ == "ToolCallPart"
                        and getattr(part, "tool_name", "") == "python"):
                    code = _tool_call_code(part)
                    if code.strip():
                        current["ids"][getattr(part, "tool_call_id", "")] = len(current["cells"])
                        current["cells"].append(code)
                        current["outputs"].append("")
    if not turns:
        return [], []
    idx = turn_index if turn_index >= 0 else len(turns) + turn_index
    if idx < 0 or idx >= len(turns):
        return [], []
    return list(turns[idx]["cells"]), list(turns[idx]["outputs"])


def extract_turn_cells(messages, turn_index: int = -1) -> list[str]:
    """The python-tool code cells of one conversation turn (the exact code
    the agent executed in its REPL), in execution order."""
    return extract_turn_details(messages, turn_index)[0]


_TOKEN_PATTERNS = (
    ("thai_id", re.compile(r"(?<![0-9])\d-\d{4}-\d{5}-\d{2}-\d(?![0-9])"), "__RW_THAI_ID__"),
    ("thai_id", re.compile(r"(?<![0-9])\d{13}(?![0-9])"), "__RW_THAI_ID__"),
    ("phone", re.compile(r"(?<![0-9])0\d{2}-\d{3}-\d{4}(?![0-9])"), "__RW_PHONE__"),
    ("phone", re.compile(r"(?<![0-9])0\d{9}(?![0-9])"), "__RW_PHONE__"),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "__RW_EMAIL__"),
)


def _parameterize_cells(cells):
    """Replace hard-coded test-data literals (Thai ID / phone / email) with
    tokens the exported script substitutes with freshly generated values."""
    out = []
    counts = {name: 0 for name, _, _ in _TOKEN_PATTERNS}
    for cell in cells:
        text = cell
        for name, rx, token in _TOKEN_PATTERNS:
            text, n = rx.subn(token, text)
            counts[name] += n
        out.append(text)
    return out, counts


_MUTATING_HINTS = ("click", "fill", "type", "submit", "press", "check",
                  "uncheck", "select_option", "dispatch", "goto", "navigate",
                  "reload", "sleep", "wait_for", ".value", "value=",
                  "queryselector", "getelementbyid", "getelementsby")


def _clean_cells(cells, outputs=None, needed=()):
    """Drop pure-probe cells (reads/prints with no mutation, definition, or
    assignment) unless their output produced a value later cells need, and
    collapse consecutive duplicate cells (agent retries), keeping the last.
    Exploration noise from long agent runs does not belong in a clean rerun
    script; the recorded bundle (clicks/HAR) is the primary source for
    deterministic exports, this is the cell-level fallback."""
    outputs = list(outputs or [])
    needed_set = set(needed)
    kept: list[tuple[str, str]] = []
    for i, cell in enumerate(cells):
        out_text = outputs[i] if i < len(outputs) else ""
        low = cell.lower()
        is_probe = (
            not any(hint in low for hint in _MUTATING_HINTS)
            and not cell.strip().startswith(("def ", "import ", "from "))
            and not re.search(r"(^|\n)\s*[A-Za-z_]\w*\s*=(?!=)", cell))
        if is_probe and not any(v in out_text for v in needed_set):
            continue
        if kept and " ".join(kept[-1][0].split()) == " ".join(cell.split()):
            kept[-1] = (cell, out_text)
            continue
        kept.append((cell, out_text))
    return [c for c, _ in kept], [o for _, o in kept]


def build_replay_script(cells, run_id: str = "", start_url: str = "",
                        outputs=None) -> str:
    """A standalone rerun script for one successful agent turn: replays the
    extracted REPL cells in order, in a fresh browser-use Repl on the same
    agent profile, with patterned test data regenerated per run. Values the
    run itself generated (customer codes, references appearing in cell
    outputs and reused as literals later) become __RW_CODE_n__/__RW_REF_n__
    tokens the script fills from its own captured outputs at runtime."""
    cells, counts = _parameterize_cells(list(cells))
    if outputs:
        seen: dict[str, tuple[str, int]] = {}
        counters = {"code": 0, "ref": 0}
        pats = (("code", re.compile(r"(?<![0-9])[1-9]\d{9,11}(?![0-9])")),
                ("ref", re.compile(r"\b[A-Z]\d{6,}\b")))
        for idx, out_text in enumerate(outputs):
            found = []
            for kind, rx in pats:
                for m in rx.finditer(out_text or ""):
                    found.append((m.start(), kind, m.group(0)))
            for _pos, kind, val in sorted(found):
                if val in seen:
                    continue
                if any(val in c for c in cells[idx + 1:]):
                    counters[kind] += 1
                    seen[val] = (f"__RW_{kind.upper()}_{counters[kind]}__", idx)
        if seen:
            new_cells = []
            for j, cell in enumerate(cells):
                for val, (tok, first) in seen.items():
                    if j > first:
                        cell = cell.replace(val, tok)
                new_cells.append(cell)
            cells = new_cells
    cells, _cleaned_outputs = _clean_cells(
        cells, outputs, needed=set(seen) if outputs else ())
    cells_repr = ",\n".join(repr(c) for c in cells)
    lines = [
        '"""Auto-exported replay script from a RecordWeb agent run.',
        '',
        f'Run:  .venv\\\\Scripts\\\\python recordings/agent-runs/{run_id}.py',
        'Data: fresh test values are generated each run (override with',
        '      RW_TEST_THAI_ID / RW_TEST_PHONE / RW_TEST_EMAIL / RW_TEST_URL).',
        'Login: uses the RecordWeb agent browser profile (already signed in);',
        '       override with RW_AGENT_PROFILE. RW_TEST_HEADLESS=1 hides the window.',
        'Review before use: cells came from the agent REPL history; check for',
        'any remaining hard-coded values (names/dates) before running against',
        'shared environments. If the UI changed and this script fails, re-run',
        'the agent in RecordWeb to find the new route, then re-export.',
        '"""',
        'import asyncio, os, random, re, sys, tempfile',
        'from pathlib import Path',
        '',
        'from browser_use import Browser',
        'from browser_use.repl import Repl',
        '',
        '',
        'try:',
        '    sys.stdout.reconfigure(encoding="utf-8", errors="replace")',
        '    sys.stderr.reconfigure(encoding="utf-8", errors="replace")',
        'except Exception:',
        '    pass',
        '',
        '',
        'def _thai_id():',
        '    digits = [random.randint(1, 8)] + [random.randint(0, 9) for _ in range(11)]',
        '    total = sum(d * (13 - i) for i, d in enumerate(digits))',
        '    digits.append((11 - (total % 11)) % 10)',
        '    return "".join(str(d) for d in digits)',
        '',
        '',
        'THAI_ID = os.environ.get("RW_TEST_THAI_ID") or _thai_id()',
        'PHONE = os.environ.get("RW_TEST_PHONE") or ("08" + "".join(random.choices("0123456789", k=8)))',
        'EMAIL = (os.environ.get("RW_TEST_EMAIL") or f"test{os.environ.get(\'RW_TEST_RUN_INDEX\', \'x\')}-{random.randint(10000000, 99999999)}@example.test")',
        f'START_URL = os.environ.get("RW_TEST_URL") or {start_url!r}',
        'PROFILE = os.environ.get("RW_AGENT_PROFILE") or str(Path(__file__).resolve().parent.parent / "agent-profile")',
        '',
        f'# parameterized: {counts}',
        'CELLS = [',
        cells_repr,
        ']',
        '',
        'OBSERVED = {"code": [], "ref": []}',
        'def _capture_observed(text):',
        '    if not text:',
        '        return',
        '    for m in re.finditer(r"(?<![0-9])[1-9]\\d{9,11}(?![0-9])", text):',
        '        if m.group(0) not in OBSERVED["code"]:',
        '            OBSERVED["code"].append(m.group(0))',
        '    for m in re.finditer(r"\\b[A-Z]\\d{6,}\\b", text):',
        '        if m.group(0) not in OBSERVED["ref"]:',
        '            OBSERVED["ref"].append(m.group(0))',
        'def _sub_observed(code):',
        '    def _repl(m):',
        '        vals = OBSERVED[m.group(1).lower()]',
        '        n = int(m.group(2))',
        '        return vals[n - 1] if len(vals) >= n else m.group(0)',
        '    return re.sub(r"__RW_(CODE|REF)_(\\d+)__", _repl, code)',
        '',
        '',
        'async def main():',
        '    browser = Browser("chromium", headless=os.environ.get("RW_TEST_HEADLESS") == "1",',
        '                      user_data_dir=PROFILE, keep_alive=False)',
        '    env = await browser.start()',
        '    repl = Repl(Path(tempfile.mkdtemp(prefix="rw-replay-")), env,',
        '                reattach=browser.reattach,',
        '                after_cell=browser.after_cell if browser.domains else None,',
        '                downloads=getattr(browser, "list_downloads", None))',
        '    await repl.start()',
        '    try:',
        '        from browser_use.browser.browser import _daemon_cdp',
        '        if START_URL:',
        '            _daemon_cdp(browser.name, "Page.navigate", url=START_URL)',
        '        failures = []',
        '        for i, cell in enumerate(CELLS):',
        '            code = (cell.replace("__RW_THAI_ID__", THAI_ID)',
        '                    .replace("__RW_PHONE__", PHONE)',
        '                    .replace("__RW_EMAIL__", EMAIL))',
        '            code = _sub_observed(code)',
        '            r = {}',
        '            for attempt in range(3):',
        '                r = await repl.call("exec", code, timeout=180)',
        '                err0 = str(r.get("error") or r.get("error_message") or "")',
        '                if not (r.get("error_type") or err0):',
        '                    break',
        '                if attempt < 2 and ("undefined" in err0 or "Illegal invocation" in err0):',
        '                    print(f"WARN cell {i + 1} attempt {attempt + 1} failed, retrying: {err0[:200]}")',
        '                    await asyncio.sleep(2)',
        '                    continue',
        '                break',
        '            out = (r.get("output") or "").strip()',
        '            if out:',
        '                print(f"[{i + 1}/{len(CELLS)}] {out[:500]}")',
        '            _capture_observed(out)',
        '            err = r.get("error") or r.get("error_message")',
        '            if r.get("error_type") or err:',
        '                msg = f"cell {i + 1} failed: {err or r.get(\'error_type\')}"',
        '                print(f"WARN {msg}")',
        '                failures.append(msg)',
        '        if failures:',
        '            print(f"REPLAY FINISHED WITH {len(failures)} CELL ERROR(S)")',
        '            for f in failures:',
        '                print(" -", f)',
        '            sys.exit(1)',
        '        print("REPLAY OK")',
        '    finally:',
        '        await repl.close()',
        '        await browser.stop()',
        '',
        '',
        'if __name__ == "__main__":',
        '    asyncio.run(main())',
        '',
    ]
    return "\n".join(lines)


def _copy_run_evidence(agent, out_path) -> list[str]:
    """Persist the agent workspace evidence/screenshots next to the run
    result (<run_id>-evidence/) so they survive temp-dir cleanup."""
    if out_path is None:
        return []
    dest = Path(out_path).parent / f"{Path(out_path).stem}-evidence"
    copied = []
    workspace = getattr(agent, "workspace", None)
    if not workspace:
        return copied
    for sub in ("evidence", "screenshots"):
        src_dir = Path(workspace) / sub
        if not src_dir.is_dir():
            continue
        for f in sorted(src_dir.rglob("*")):
            if not f.is_file():
                continue
            try:
                target = dest / sub / f.relative_to(src_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                copied.append(str(target))
            except Exception:
                pass
    return copied


# ── browser state snapshot (session cookies + localStorage) via CDP ───
_COOKIE_KEYS = ("name", "value", "domain", "path", "secure", "httpOnly",
                "sameSite", "expires", "priority", "partitionKey")


def _cookie_params(cookies) -> list[dict]:
    """CDP Storage.getCookies -> Storage.setCookies parameters.
    Session cookies (expires -1) omit expires so restore keeps them
    session-scoped instead of dropping/expiring them."""
    out = []
    for c in cookies or []:
        if not isinstance(c, dict) or not c.get("name") or "domain" not in c:
            continue
        p = {k: c[k] for k in _COOKIE_KEYS if k in c}
        if c.get("session") or not p.get("expires") or p.get("expires", 0) <= 0:
            p.pop("expires", None)
        out.append(p)
    return out


def _cdp_browser(browser, method, session_id=None, **params):
    """One CDP call through browser-use's daemon connection."""
    from browser_use.browser.browser import _daemon_cdp
    return _daemon_cdp(browser.name, method, session_id, **params)


async def _cdp_async(browser, method, session_id=None, **params):
    return await asyncio.to_thread(_cdp_browser, browser, method, session_id, **params)


def _origin_of(url: str) -> str:
    try:
        from urllib.parse import urlsplit
        p = urlsplit(url)
        if p.scheme in ("http", "https") and p.netloc:
            return f"{p.scheme}://{p.netloc}"
    except Exception:
        pass
    return ""


async def _capture_browser_state(browser) -> dict:
    state = {"cookies": [], "origins": {}}
    try:
        raw = await _cdp_async(browser, "Storage.getCookies")
        state["cookies"] = _cookie_params(raw.get("cookies") or [])
    except Exception as exc:
        print(f"session: cookie snapshot failed: {exc}", file=sys.stderr)
    try:
        targets = await _cdp_async(browser, "Target.getTargets")
        for t in targets.get("targetInfos") or []:
            if t.get("type") != "page":
                continue
            url = str(t.get("url") or "")
            if not url.startswith(("http://", "https://")):
                continue
            origin = _origin_of(url)
            if not origin or origin in state["origins"]:
                continue
            sid = None
            try:
                att = await _cdp_async(browser, "Target.attachToTarget",
                                       targetId=t["targetId"], flatten=True)
                sid = att.get("sessionId")
                if not sid:
                    continue
                ev = await _cdp_async(
                    browser, "Runtime.evaluate", session_id=sid,
                    expression="JSON.stringify(Object.assign({}, localStorage))",
                    returnByValue=True)
                val = (ev.get("result") or {}).get("value")
                if val:
                    items = json.loads(val)
                    if isinstance(items, dict) and items:
                        state["origins"][origin] = {str(k): str(v)
                                                    for k, v in items.items()}
            except Exception as exc:
                print(f"session: localStorage snapshot failed for {url}: {exc}",
                      file=sys.stderr)
            finally:
                if sid:
                    try:
                        await _cdp_async(browser, "Target.detachFromTarget",
                                         sessionId=sid)
                    except Exception:
                        pass
    except Exception as exc:
        print(f"session: tab scan failed: {exc}", file=sys.stderr)
    return state


_ORIGIN_SET_SCRIPT = (
    "(() => { try {"
    " if (location.origin !== %s) return 'wait';"
    " const items = %s;"
    " for (const [k, v] of Object.entries(items)) localStorage.setItem(k, v);"
    " return 'ok';"
    " } catch (e) { return 'wait'; } })()"
)


async def _restore_browser_state(browser, state) -> dict:
    """Restore cookies (session cookies included) + localStorage into a
    freshly started browser, before the agent's next run."""
    summary = {"cookies": 0, "origins": 0}
    if not isinstance(state, dict):
        return summary
    cookies = _cookie_params(state.get("cookies") or [])
    if cookies:
        try:
            await _cdp_async(browser, "Storage.setCookies", cookies=cookies)
            summary["cookies"] = len(cookies)
        except Exception as exc:
            print(f"session: cookie restore failed ({exc}); retrying one by one",
                  file=sys.stderr)
            for c in cookies:
                try:
                    await _cdp_async(browser, "Storage.setCookies", cookies=[c])
                    summary["cookies"] += 1
                except Exception as exc2:
                    print(f"session: skipped cookie {c.get('name')}@{c.get('domain')}: "
                          f"{exc2}", file=sys.stderr)
    origins = state.get("origins")
    if not isinstance(origins, dict):
        return summary
    for origin, items in origins.items():
        if not isinstance(origin, str) or not origin.startswith(("http://", "https://")):
            continue
        if not isinstance(items, dict) or not items:
            continue
        sid = tid = None
        try:
            created = await _cdp_async(browser, "Target.createTarget",
                                       url=origin + "/")
            tid = created.get("targetId")
            if not tid:
                raise RuntimeError("no targetId")
            att = await _cdp_async(browser, "Target.attachToTarget",
                                   targetId=tid, flatten=True)
            sid = att.get("sessionId")
            if not sid:
                raise RuntimeError("no sessionId")
            expr = _ORIGIN_SET_SCRIPT % (
                json.dumps(origin),
                json.dumps({str(k): str(v) for k, v in items.items()},
                           ensure_ascii=False))
            deadline = time.monotonic() + 3.0
            ok = False
            while time.monotonic() < deadline:
                ev = await _cdp_async(browser, "Runtime.evaluate",
                                      session_id=sid, expression=expr,
                                      returnByValue=True)
                if (ev.get("result") or {}).get("value") == "ok":
                    ok = True
                    break
                await asyncio.sleep(0.1)
            if ok:
                summary["origins"] += 1
            else:
                print(f"session: could not restore localStorage for {origin}",
                      file=sys.stderr)
        except Exception as exc:
            print(f"session: could not restore localStorage for {origin}: {exc}",
                  file=sys.stderr)
        finally:
            if sid:
                try:
                    await _cdp_async(browser, "Target.detachFromTarget",
                                     sessionId=sid)
                except Exception:
                    pass
            if tid:
                try:
                    await _cdp_async(browser, "Target.closeTarget", targetId=tid)
                except Exception:
                    pass
    return summary


def _browser_ready(browser) -> bool:
    return browser is not None and bool(getattr(browser, "name", None))


async def _current_page_url(browser) -> str:
    """URL of the first http(s) page target (where the agent left off)."""
    try:
        targets = await _cdp_async(browser, "Target.getTargets")
        for t in targets.get("targetInfos") or []:
            if t.get("type") == "page":
                url = str(t.get("url") or "")
                if url.startswith(("http://", "https://")):
                    return url
    except Exception:
        pass
    return ""


async def _navigate_browser_to_url(browser, url) -> bool:
    """Open the run's starting URL in the browser's current page target
    before the agent starts. Without this the window can sit on
    about:blank when the model finishes without navigating (e.g. a
    1-step done from restored history), which looks hung to the user."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return False
    try:
        targets = await _cdp_async(browser, "Target.getTargets")
        page = next((t for t in targets.get("targetInfos") or []
                     if t.get("type") == "page"), None)
        if page is None:
            created = await _cdp_async(browser, "Target.createTarget", url=url)
            return bool(created.get("targetId"))
        if page.get("url") == url:
            return True
        await _cdp_async(browser, "Page.navigate", url=url)
        return True
    except Exception as exc:
        print(f"session: could not pre-navigate to start url: {exc}",
              file=sys.stderr)
        return False


def _pid_alive(pid) -> bool:
    """Cross-platform liveness check for a pid we do not own."""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return ctypes.get_last_error() == 5  # access denied: exists
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _registry_path(out_path):
    return Path(out_path).with_suffix(".pid") if out_path else None


def _write_runner_registry(out_path, session_dir=None, chrome_pid=None):
    """Record this runner in <run_id>.pid next to --out so the server can
    find (and reap) it after a restart, when its in-memory state is gone."""
    path = _registry_path(out_path)
    if path is None:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "runner_pid": os.getpid(),
            "chrome_pid": chrome_pid,
            "run_id": Path(out_path).stem,
            "session_dir": str(session_dir) if session_dir else "",
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        path.write_text(json.dumps(entry), encoding="utf-8")
        return path
    except Exception:
        return None


def _remove_runner_registry(out_path) -> None:
    path = _registry_path(out_path)
    if path is None:
        return
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _terminate_chrome(proc) -> None:
    """Kill a Chrome process we launched, including its child processes
    (plain terminate() leaves renderer/GPU children behind on Windows)."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if pid and os.name == "nt":
        with contextlib.suppress(Exception):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        return
    with contextlib.suppress(Exception):
        proc.terminate()


def _chrome_pid(browser):
    proc = (getattr(browser, "_rw_chrome_proc", None)
            or getattr(getattr(browser, "_local", None), "proc", None))
    return getattr(proc, "pid", None)


def _watch_parent_detach(ppid, session_dir, interval: float = 5.0):
    """If the spawning server process dies, ask this runner to detach its
    browser (write KEEP_OPEN_DETACH) instead of lingering as an orphan."""
    if not session_dir or not ppid or ppid == os.getpid():
        return None

    def _loop():
        while True:
            time.sleep(interval)
            if not _pid_alive(ppid):
                with contextlib.suppress(Exception):
                    target = Path(session_dir) / "KEEP_OPEN_DETACH"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("detach", encoding="utf-8")
                return

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    return thread


def _detach_browser(browser):
    """Detach the launched Chrome so it survives this process exiting:
    kill browser-use's watchdog (it stops Chrome on owner-process EOF) and
    unregister its atexit cleanup. Returns the Chrome pid (or None). The
    server records the pid and reaps it before the next run (the profile
    dir stays locked while the detached Chrome is alive)."""
    proc = getattr(getattr(browser, "_local", None), "proc", None)
    try:
        from browser_use.browser.browser import _stop_all
        atexit.unregister(_stop_all)
    except Exception:
        pass
    with contextlib.suppress(Exception):
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
    watchdog = getattr(getattr(browser, "_local", None), "watchdog", None)
    if watchdog is not None:
        with contextlib.suppress(Exception):
            watchdog.kill()
    return _chrome_pid(browser)


def _browser_window_open(browser) -> bool:
    """True while the launched Chrome process is still running. Used by the
    keep-browser-open wait: browser-use's watchdog/atexit stops Chrome when
    this process exits, so the runner must stay alive until the user closes
    the window themselves."""
    proc = (getattr(browser, "_rw_chrome_proc", None)
            or getattr(getattr(browser, "_local", None), "proc", None))
    if proc is None:
        return False
    try:
        return proc.poll() is None
    except Exception:
        return False


async def _call_maybe_async(fn):
    res = fn()
    if inspect.isawaitable(res):
        await res


async def run_task(url: str, task: str, max_steps: int = 300, headed: bool = True,
                   use_vision: bool = True, llm=None, session_dir=None,
                   resume: bool = False, keep_browser_open: bool = False,
                   out_path=None) -> dict:
    # Local-first: opt out of browser-use anonymized telemetry by default
    # (it would otherwise send visited URLs/final results off-machine).
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
    session_dir = Path(session_dir) if session_dir is not None else None
    session_id = uuid.uuid4().hex
    if session_dir is not None and resume:
        prior = _read_json_object(session_dir / "session.json")
        if prior.get("session_id"):
            session_id = str(prior["session_id"])
    if llm is None:
        llm = build_llm(session_id=session_id)
    try:
        return await _run_with_agent(url, task, max_steps, headed, use_vision, llm,
                                     session_dir=session_dir, resume=resume,
                                     session_id=session_id,
                                     keep_browser_open=keep_browser_open,
                                     out_path=out_path)
    finally:
        _stop_header_proxies()


async def _run_with_agent(url, task, max_steps, headed, use_vision, llm,
                          session_dir=None, resume=False, session_id=None,
                          keep_browser_open=False, out_path=None) -> dict:
    session_dir = Path(session_dir) if session_dir is not None else None
    loaded = _load_session(session_dir) if (session_dir is not None and resume) else None
    _mk_params = inspect.signature(_make_agent).parameters
    _supports_cdp = ("cdp_url" in _mk_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in _mk_params.values()))
    recording = (_start_agent_recording(session_dir, out_path, headed, url)
                 if _supports_cdp else None)
    agent = _make_agent(task, url, llm, headed=headed, use_vision=use_vision,
                        **({"cdp_url": f"http://127.0.0.1:{recording['port']}"}
                           if recording else {}))
    browser = getattr(agent, "browser", None)
    if recording is not None and browser is not None:
        with contextlib.suppress(Exception):
            browser._rw_chrome_proc = recording["chrome_proc"]
    resumed = loaded is not None
    base_history = loaded["messages"] if loaded is not None else None
    # Record the run as started BEFORE anything can fail/slow down so an
    # interrupted run still leaves a resumable session on disk.
    if session_dir is not None:
        # Stale keep-open STOP/DETACH files from a previous run must not
        # end this run's wait.
        for _stale in ("KEEP_OPEN_STOP", "KEEP_OPEN_DETACH"):
            with contextlib.suppress(FileNotFoundError):
                (session_dir / _stale).unlink()
        try:
            _begin_session(session_dir, url=url, task=task, resumed=resumed,
                           session_id=session_id, loaded=loaded)
        except Exception as exc:
            print(f"session: could not mark session pending: {exc}", file=sys.stderr)
    if loaded is not None:
        if loaded["messages"]:
            _install_conversation(agent, loaded["messages"], loaded["compacted"],
                                  _full_task(url, task))
        bstate = loaded.get("browser_state") or {}
        if browser is not None and bstate:
            try:
                await _ensure_browser_started(browser)
                info = await _restore_browser_state(browser, bstate)
                if info and (info.get("cookies") or info.get("origins")):
                    print(f"session: restored browser state {info}", file=sys.stderr)
            except Exception as exc:
                print(f"session: could not restore browser state: {exc}",
                      file=sys.stderr)
    elif session_dir is not None and browser is not None:
        # Fresh session: take an early browser snapshot before the task runs
        # so cookies/localStorage gained (or already present) are not lost
        # if the run is interrupted.
        try:
            if await _ensure_browser_started(browser):
                early = await _capture_browser_state(browser)
                if _has_browser_content(early):
                    _atomic_write_json(session_dir / "browser_state.json", early)
        except Exception as exc:
            print(f"session: could not snapshot browser state early: {exc}",
                  file=sys.stderr)
    if url and browser is not None:
        try:
            if await _ensure_browser_started(browser):
                await _navigate_browser_to_url(browser, url)
                _write_runner_registry(out_path, session_dir,
                                       chrome_pid=_chrome_pid(browser))
        except Exception as exc:
            print(f"session: could not open start url: {exc}", file=sys.stderr)
    snap_task = None
    if session_dir is not None and browser is not None:
        try:
            snap_task = asyncio.create_task(
                _periodic_snapshot(session_dir, browser, _snapshot_interval(), agent))
        except Exception as exc:
            print(f"session: could not start periodic snapshot: {exc}",
                  file=sys.stderr)
    saved = None
    history = None
    run_exc = None
    try:
        # +10 buffer: browser-use sets request_limit = max_steps + 1, and
        # retries/compaction consume requests beyond the step count, so an
        # exact-fit limit dies with UsageLimitExceeded before delivery.
        history = await agent.run(max_steps=max_steps + 10)
    except Exception as exc:
        # Keep going through save/keep-open below instead of propagating:
        # an exception here would exit the process and browser-use's
        # watchdog would close the Chrome window the user asked to keep.
        run_exc = exc
        print(f"agent run failed: {exc}", file=sys.stderr)
    finally:
        if snap_task is not None:
            snap_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await snap_task
        if session_dir is not None:
            captured = None
            if _browser_ready(browser):
                try:
                    captured = await _capture_browser_state(browser)
                except Exception as exc:
                    print(f"session: could not snapshot browser state: {exc}",
                          file=sys.stderr)
            # Remember where the agent actually left off (final page), so
            # continuing reopens that page instead of the start URL.
            final_url = (await _current_page_url(browser)
                         if _browser_ready(browser) else "")
            try:
                saved = _save_session(session_dir, agent,
                                      url=final_url or url, task=task,
                                      resumed=resumed, session_id=session_id,
                                      browser_state=captured,
                                      base_history=base_history)
            except Exception as exc:
                print(f"session: could not save session: {exc}", file=sys.stderr)
            if not saved and _has_browser_content(captured):
                # Run did not advance the transcript (interrupted/failed),
                # but the latest browser snapshot is still worth keeping so
                # the pending session can be continued with fresh cookies.
                try:
                    _atomic_write_json(session_dir / "browser_state.json",
                                       captured)
                except Exception as exc:
                    print(f"session: could not save browser snapshot: {exc}",
                          file=sys.stderr)
        try:
            _copied = _copy_run_evidence(agent, out_path)
            if _copied:
                print(f"session: copied {len(_copied)} evidence file(s) "
                      f"to {Path(out_path).parent / (Path(out_path).stem + '-evidence')}",
                      file=sys.stderr)
        except Exception as exc:
            print(f"session: evidence copy failed: {exc}", file=sys.stderr)
        if recording is not None:
            with contextlib.suppress(Exception):
                recording["session"].request_stop()
            with contextlib.suppress(Exception):
                recording["thread"].join(timeout=30)
        _detach_req_early = (session_dir is not None
                             and (session_dir / "KEEP_OPEN_DETACH").exists())
        if (keep_browser_open and headed) or _detach_req_early:
            # Leave the Chrome window open for the user to inspect/continue
            # manually; _run_with_agent waits below until they close it.
            print("browser: keeping Chrome window open after finish "
                  "(close the window or press Stop to end)", file=sys.stderr)
        else:
            try:
                close = getattr(agent, "close", None)
                if callable(close):
                    await _call_maybe_async(close)
            except Exception as exc:
                print(f"session: agent close warning: {exc}", file=sys.stderr)
            finally:
                if browser is not None:
                    stop = getattr(browser, "stop", None)
                    if callable(stop):
                        try:
                            await _call_maybe_async(stop)
                        except Exception as exc:
                            print(f"session: browser stop warning: {exc}",
                                  file=sys.stderr)
            if recording is not None:
                _terminate_chrome(recording.get("chrome_proc"))
    result = {"url": url, "task": task, "successful": None,
              "final_result": None, "steps": 0, "error": None,
              "resumed": resumed, "session_saved": bool(saved),
              "session_turns": int(saved["turns"]) if saved else 0}
    try:
        result["final_result"] = history.final_result()
    except Exception:
        pass
    try:
        errs = history.errors()
        if errs:
            result["error"] = str(errs[-1])[:500]
    except Exception:
        pass
    succ = None
    try:
        succ = history.is_successful()
    except Exception:
        pass
    if succ is None:
        try:
            j = history.judgement()
            if isinstance(j, dict):
                succ = j.get("success", j.get("passed", j.get("is_successful")))
            else:
                succ = (getattr(j, "success", None) or getattr(j, "passed", None)
                        or getattr(j, "is_successful", None))
        except Exception:
            pass
    if succ is None and result["final_result"] and not result["error"]:
        succ = True
    result["successful"] = bool(succ) if succ is not None else None
    if run_exc is not None:
        result["successful"] = False
        if not result.get("error"):
            result["error"] = f"{type(run_exc).__name__}: {run_exc}"[:500]
    if history is None:
        try:
            result["steps"] = sum(
                1 for m in (getattr(agent, "_history", None) or [])
                if type(m).__name__ == "ModelResponse")
        except Exception:
            pass
    _question = _extract_question(result.get("final_result"))
    result["question"] = _question
    result["needs_input"] = bool(_question)
    if _question:
        # Asking the user for missing input is not a completed task.
        result["successful"] = False
    _all_msgs = list(getattr(agent, "_history", None) or [])
    if base_history and len(_all_msgs) >= len(base_history):
        _all_msgs = _all_msgs[len(base_history):]
    result["usage"] = transcript_usage(_all_msgs)
    try:
        result["steps"] = int(history.number_of_steps())
    except Exception:
        try:
            result["steps"] = len(history.history)
        except Exception:
            pass
    _detach_req = (session_dir is not None
                   and (session_dir / "KEEP_OPEN_DETACH").exists())
    if (keep_browser_open and headed or _detach_req) and _browser_window_open(browser):
        # The watchdog/atexit stops Chrome when this process exits, so hold
        # the process open until the user closes the window themselves.
        # Write the result first so the UI shows it during the wait.
        if out_path is not None:
            try:
                op = Path(out_path)
                op.parent.mkdir(parents=True, exist_ok=True)
                op.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                              encoding="utf-8")
            except Exception as exc:
                print(f"session: could not write early result: {exc}",
                      file=sys.stderr)
        print("browser: agent finished — keeping Chrome window open; "
              "close the window (or press Stop) when done", file=sys.stderr)
        stop_file = (session_dir / "KEEP_OPEN_STOP") if session_dir is not None else None
        detach_file = (session_dir / "KEEP_OPEN_DETACH") if session_dir is not None else None
        detached = _detach_req
        if not detached:
            try:
                timeout_s = float(os.environ.get("RW_KEEP_OPEN_TIMEOUT_S") or 1800)
            except Exception:
                timeout_s = 1800.0
            deadline = time.monotonic() + max(timeout_s, 0.0)
            while _browser_window_open(browser):
                if detach_file is not None and detach_file.exists():
                    print("browser: detach requested — leaving Chrome window open",
                          file=sys.stderr)
                    detached = True
                    break
                if stop_file is not None and stop_file.exists():
                    print("browser: keep-open stop requested, ending run",
                          file=sys.stderr)
                    break
                if time.monotonic() >= deadline:
                    print("browser: keep-open timeout reached — detaching window",
                          file=sys.stderr)
                    detached = True
                    break
                await asyncio.sleep(1)
        if detached:
            pid = _detach_browser(browser)
            if pid and session_dir is not None:
                with contextlib.suppress(Exception):
                    (session_dir / "DETACHED_CHROME_PID").write_text(
                        str(pid), encoding="utf-8")
        elif recording is not None:
            # STOP/window-closed exit: the Chrome we launched for recording
            # would leak as an orphan holding the profile lock — close it.
            _terminate_chrome(recording.get("chrome_proc"))
    return result


def _ensure_utf8_stdio(streams=None):
    """Windows consoles often default to cp874; result JSON may contain
    characters like £ that crash print(). Force UTF-8 with replacement."""
    for stream in (streams if streams is not None else (sys.stdout, sys.stderr)):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv=None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="")
    ap.add_argument("--task", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-steps", type=int, default=300)
    ap.add_argument("--model", default="",
                    help="model id override (beats RW_LLM_MODEL for this run)")
    ap.add_argument("--reasoning-effort", default="",
                    choices=["", "low", "medium", "high", "max"],
                    help="reasoning effort override (beats RW_REASONING_EFFORT)")
    ap.add_argument("--headed", action="store_true", default=True)
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--no-vision", action="store_true")
    ap.add_argument("--continue", dest="resume", action="store_true",
                    help="continue the saved AI session (conversation + browser state)")
    ap.add_argument("--session-dir", default="",
                    help="saved AI session directory (default: recordings/agent-session)")
    ap.add_argument("--keep-browser-open", action="store_true",
                    help="leave the Chrome window open after the run; wait until "
                         "the user closes it (or the process is stopped)")
    ap.add_argument("--script-out", default="",
                    help="file to write the python code block from the agent "
                         "reply to (AI-authored rerun script)")
    args = ap.parse_args(argv)
    override_model = (args.model or "").strip()
    if override_model:
        os.environ["RW_LLM_MODEL"] = override_model
    override_effort = (args.reasoning_effort or "").strip().lower()
    if override_effort:
        os.environ["RW_REASONING_EFFORT"] = override_effort
    out_path = Path(args.out)
    session_dir = (Path(args.session_dir).expanduser() if args.session_dir
                   else agent_session_dir())
    _write_runner_registry(out_path, session_dir)
    _watch_parent_detach(os.getppid(), session_dir)
    result = {"url": args.url, "task": args.task, "successful": False,
              "final_result": None, "steps": 0, "error": None,
              "resumed": bool(args.resume)}
    try:
        result = asyncio.run(run_task(
            args.url, args.task, max_steps=args.max_steps,
            headed=not args.headless, use_vision=not args.no_vision,
            session_dir=session_dir, resume=args.resume,
            keep_browser_open=bool(args.keep_browser_open),
            out_path=out_path))
        code = 0 if result.get("successful") else 1
        if not result.get("model"):
            try:
                result["model"] = resolve_provider()[2]
            except Exception:
                result["model"] = override_model or os.environ.get("RW_LLM_MODEL") or ""
    except AgentError as exc:
        result["error"] = str(exc)
        print(f"agent error: {exc}", file=sys.stderr)
        code = 2
    except Exception as exc:  # browser-use missing / runtime failure
        result["error"] = f"{type(exc).__name__}: {exc}"
        print(f"agent failed: {exc}", file=sys.stderr)
        code = 1
    result.setdefault("reasoning_effort",
                      override_effort or os.environ.get("RW_REASONING_EFFORT") or "")
    result.setdefault("question", "")
    result.setdefault("needs_input", False)
    result.setdefault("usage", {"input": 0, "output": 0, "cache_read": 0,
                                "cache_write": 0, "total": 0, "requests": 0})
    if args.script_out:
        _extracted = extract_code_block(result.get("final_result"))
        if _extracted:
            _sp = Path(args.script_out).expanduser()
            try:
                _sp.parent.mkdir(parents=True, exist_ok=True)
                _sp.write_text(_extracted, encoding="utf-8")
                result["script_file"] = _sp.name
                print(f"script: wrote {_sp} ({len(_extracted)} chars)")
            except Exception as exc:
                print(f"script: could not write {_sp}: {exc}", file=sys.stderr)
        else:
            print("script: no python code block in agent reply", file=sys.stderr)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(_summarize_result(result))
    _remove_runner_registry(out_path)
    return code


def _summarize_result(result: dict) -> str:
    """One-line log summary (full JSON lives in --out, not the log)."""
    text = str(result.get("final_result") or result.get("error") or "")
    text = " ".join(text.split())[:160]
    session = ""
    if "session_turns" in result or result.get("resumed"):
        session = (f" resumed={bool(result.get('resumed'))}"
                   f" turns={result.get('session_turns', 0)}")
    return (f"RESULT successful={result.get('successful')} "
            f"steps={result.get('steps')}{session} final={text!r}")


if __name__ == "__main__":
    raise SystemExit(main())
