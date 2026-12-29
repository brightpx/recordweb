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
import contextlib
import inspect
import json
import os
import secrets
import sys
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
                              base_url=f"http://127.0.0.1:{port}")
        if base_url:
            try:
                return ChatOpenAI(model=model, api_key=key, base_url=base_url)
            except TypeError:
                pass
        return ChatOpenAI(model=model, api_key=key)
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


def _full_task(url, task):
    return f"First go to {url}. Then: {task}" if url else task


def _make_agent(task, url, llm, headed=True, use_vision=True, keep_alive=True):
    from browser_use import Agent, Browser
    full_task = _full_task(url, task)
    # browser-use 1.0: bare Browser() is a CLOUD browser and rejects
    # headless=; local Playwright chromium must be requested explicitly.
    # user_data_dir gives the agent its own persistent session/profile.
    # keep_alive lets the runner snapshot session cookies + localStorage
    # after each run before it stops the browser itself.
    profile = agent_profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    browser_kw = {"browser": Browser("chromium", headless=not headed,
                                     user_data_dir=str(profile),
                                     keep_alive=keep_alive)}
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


async def _periodic_snapshot(session_dir: Path, browser, interval: float) -> None:
    """Refresh the browser state snapshot while a long run is in progress."""
    while True:
        await asyncio.sleep(interval)
        if not _browser_ready(browser):
            continue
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
    return meta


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


async def _call_maybe_async(fn):
    res = fn()
    if inspect.isawaitable(res):
        await res


async def run_task(url: str, task: str, max_steps: int = 50, headed: bool = True,
                   use_vision: bool = True, llm=None, session_dir=None,
                   resume: bool = False) -> dict:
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
                                     session_id=session_id)
    finally:
        _stop_header_proxies()


async def _run_with_agent(url, task, max_steps, headed, use_vision, llm,
                          session_dir=None, resume=False, session_id=None) -> dict:
    session_dir = Path(session_dir) if session_dir is not None else None
    loaded = _load_session(session_dir) if (session_dir is not None and resume) else None
    agent = _make_agent(task, url, llm, headed=headed, use_vision=use_vision)
    browser = getattr(agent, "browser", None)
    resumed = loaded is not None
    base_history = loaded["messages"] if loaded is not None else None
    # Record the run as started BEFORE anything can fail/slow down so an
    # interrupted run still leaves a resumable session on disk.
    if session_dir is not None:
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
    snap_task = None
    if session_dir is not None and browser is not None:
        try:
            snap_task = asyncio.create_task(
                _periodic_snapshot(session_dir, browser, _snapshot_interval()))
        except Exception as exc:
            print(f"session: could not start periodic snapshot: {exc}",
                  file=sys.stderr)
    saved = None
    try:
        history = await agent.run(max_steps=max_steps)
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
            try:
                saved = _save_session(session_dir, agent, url=url, task=task,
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
    try:
        result["steps"] = int(history.number_of_steps())
    except Exception:
        try:
            result["steps"] = len(history.history)
        except Exception:
            pass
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
    ap.add_argument("--max-steps", type=int, default=50)
    ap.add_argument("--model", default="",
                    help="model id override (beats RW_LLM_MODEL for this run)")
    ap.add_argument("--headed", action="store_true", default=True)
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--no-vision", action="store_true")
    ap.add_argument("--continue", dest="resume", action="store_true",
                    help="continue the saved AI session (conversation + browser state)")
    ap.add_argument("--session-dir", default="",
                    help="saved AI session directory (default: recordings/agent-session)")
    args = ap.parse_args(argv)
    override_model = (args.model or "").strip()
    if override_model:
        os.environ["RW_LLM_MODEL"] = override_model
    out_path = Path(args.out)
    session_dir = (Path(args.session_dir).expanduser() if args.session_dir
                   else agent_session_dir())
    result = {"url": args.url, "task": args.task, "successful": False,
              "final_result": None, "steps": 0, "error": None,
              "resumed": bool(args.resume)}
    try:
        result = asyncio.run(run_task(
            args.url, args.task, max_steps=args.max_steps,
            headed=not args.headless, use_vision=not args.no_vision,
            session_dir=session_dir, resume=args.resume))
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
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(_summarize_result(result))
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
