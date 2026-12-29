"""browser-use agent runner (subprocess entrypoint for the web UI tab).

Runs ONE natural-language browser task with a browser-use Agent and
writes a JSON result ({url, task, successful, final_result, steps,
error}) to --out. Provider/model/key come from the environment:
  RW_AGENT_PROVIDER  openai (default) | anthropic | google | opencode | opencode-go
  RW_LLM_API_KEY     API key (fallback: provider env key, or OpenCode auth.json
                     for the opencode/opencode-go providers)
  RW_LLM_MODEL       model id (per-provider defaults below)
  RW_LLM_BASE_URL    OpenAI-compatible base URL (openai-family providers)
Vision stays enabled when the model supports it (browser-use captures
screenshots for multimodal models); disable with --no-vision.

Usage: python -m recordweb.agent.runner --url https://example.com \
         --task "ค้นหาคำว่า X แล้วสรุปผล" --out result.json [--headed]
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-4-20250514",
    "google": "gemini-2.0-flash",
    "opencode": "kimi-k3",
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


def resolve_provider(env=None):
    env = os.environ if env is None else env
    provider = (env.get("RW_AGENT_PROVIDER") or "openai").strip().lower()
    if provider not in _DEFAULT_MODELS:
        raise AgentError(f"unsupported RW_AGENT_PROVIDER={provider!r} "
                         f"(choices: {', '.join(sorted(_DEFAULT_MODELS))})")
    if provider in _OPENCODE_BASES:
        key = (env.get("RW_LLM_API_KEY") or env.get("OPENCODE_API_KEY")
               or _opencode_auth_key(env, provider) or "").strip()
        base_url = (env.get("RW_LLM_BASE_URL") or _OPENCODE_BASES[provider]).strip()
    else:
        key = (env.get("RW_LLM_API_KEY") or env.get(_PROVIDER_KEYS[provider]) or "").strip()
        base_url = (env.get("RW_LLM_BASE_URL") or "").strip()
    if not key:
        hint = (_PROVIDER_KEYS.get(provider) or "RW_LLM_API_KEY")
        if provider in _OPENCODE_BASES:
            hint += " (or sign in to that provider in OpenCode so auth.json has its key)"
        raise AgentError(
            f"missing LLM API key for provider '{provider}': set RW_LLM_API_KEY "
            f"(or {hint}) in the server environment")
    model = (env.get("RW_LLM_MODEL") or _DEFAULT_MODELS[provider]).strip()
    return provider, key, model, base_url


_LIVE_PROXIES: list = []


def _start_header_proxy(upstream_base: str, session_id: str):
    """Loopback forwarder that stamps OpenCode's required headers
    (x-opencode-session + own User-Agent) onto every request.
    browser-use 1.0's ChatOpenAI exposes no header hook (its kwargs are
    validated away), so headers must be added at the transport edge."""
    import threading
    import uuid
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx as _httpx
    upstream = upstream_base.rstrip("/")
    client = _httpx.Client(timeout=300)

    class Handler(BaseHTTPRequestHandler):
        def _forward(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "content-length")}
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


def build_llm(env=None):
    """Construct the browser-use chat model for the configured provider.
    Imports browser_use lazily so missing-key errors surface cleanly
    (and unit tests need no browser-use install)."""
    import uuid
    provider, key, model, base_url = resolve_provider(env)
    from browser_use.llm import ChatAnthropic, ChatGoogle, ChatOpenAI
    if provider in ("openai", "opencode", "opencode-go"):
        if provider in _OPENCODE_BASES:
            # Go requires a stable per-conversation session header and a
            # self-identifying user agent (docs: console/go); inject them
            # via a loopback proxy since ChatOpenAI has no header hook.
            port = _start_header_proxy(base_url, uuid.uuid4().hex)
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


def _make_agent(task, url, llm, headed=True, use_vision=True):
    from browser_use import Agent, Browser
    full_task = f"First go to {url}. Then: {task}" if url else task
    # browser-use 1.0: bare Browser() is a CLOUD browser and rejects
    # headless=; local Playwright chromium must be requested explicitly.
    # user_data_dir gives the agent its own persistent session/profile.
    profile = agent_profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    browser_kw = {"browser": Browser("chromium", headless=not headed,
                                     user_data_dir=str(profile))}
    try:
        return Agent(task=full_task, llm=llm, use_vision=use_vision, **browser_kw)
    except TypeError:
        return Agent(task=full_task, llm=llm, **browser_kw)


async def run_task(url: str, task: str, max_steps: int = 50, headed: bool = True,
                   use_vision: bool = True, llm=None) -> dict:
    # Local-first: opt out of browser-use anonymized telemetry by default
    # (it would otherwise send visited URLs/final results off-machine).
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
    llm = llm if llm is not None else build_llm()
    try:
        return await _run_with_agent(url, task, max_steps, headed, use_vision, llm)
    finally:
        _stop_header_proxies()


async def _run_with_agent(url, task, max_steps, headed, use_vision, llm) -> dict:
    agent = _make_agent(task, url, llm, headed=headed, use_vision=use_vision)
    history = await agent.run(max_steps=max_steps)
    result = {"url": url, "task": task, "successful": None,
              "final_result": None, "steps": 0, "error": None}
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
    args = ap.parse_args(argv)
    override_model = (args.model or "").strip()
    if override_model:
        os.environ["RW_LLM_MODEL"] = override_model
    out_path = Path(args.out)
    result = {"url": args.url, "task": args.task, "successful": False,
              "final_result": None, "steps": 0, "error": None}
    try:
        result = asyncio.run(run_task(
            args.url, args.task, max_steps=args.max_steps,
            headed=not args.headless, use_vision=not args.no_vision))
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
    return (f"RESULT successful={result.get('successful')} "
            f"steps={result.get('steps')} final={text!r}")


if __name__ == "__main__":
    raise SystemExit(main())
