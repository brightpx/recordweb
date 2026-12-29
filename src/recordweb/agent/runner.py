"""browser-use agent runner (subprocess entrypoint for the web UI tab).

Runs ONE natural-language browser task with a browser-use Agent and
writes a JSON result ({url, task, successful, final_result, steps,
error}) to --out. Provider/model/key come from the environment:
  RW_AGENT_PROVIDER  openai (default) | anthropic | google
  RW_LLM_API_KEY     API key (fallback: OPENAI_API_KEY / ANTHROPIC_API_KEY / GOOGLE_API_KEY)
  RW_LLM_MODEL       model id (per-provider defaults below)
  RW_LLM_BASE_URL    OpenAI-compatible base URL (openai provider)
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
}
_PROVIDER_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}


class AgentError(RuntimeError):
    pass


def resolve_provider(env=None):
    env = os.environ if env is None else env
    provider = (env.get("RW_AGENT_PROVIDER") or "openai").strip().lower()
    if provider not in _DEFAULT_MODELS:
        raise AgentError(f"unsupported RW_AGENT_PROVIDER={provider!r} "
                         f"(choices: {', '.join(sorted(_DEFAULT_MODELS))})")
    key = (env.get("RW_LLM_API_KEY") or env.get(_PROVIDER_KEYS[provider]) or "").strip()
    if not key:
        raise AgentError(
            f"missing LLM API key for provider '{provider}': set RW_LLM_API_KEY "
            f"(or {_PROVIDER_KEYS[provider]}) in the server environment")
    model = (env.get("RW_LLM_MODEL") or _DEFAULT_MODELS[provider]).strip()
    base_url = (env.get("RW_LLM_BASE_URL") or "").strip()
    return provider, key, model, base_url


def build_llm(env=None):
    """Construct the browser-use chat model for the configured provider.
    Imports browser_use lazily so missing-key errors surface cleanly
    (and unit tests need no browser-use install)."""
    provider, key, model, base_url = resolve_provider(env)
    from browser_use.llm import ChatAnthropic, ChatGoogle, ChatOpenAI
    if provider == "openai":
        kwargs = {"model": model, "api_key": key}
        if base_url:
            try:
                return ChatOpenAI(base_url=base_url, **kwargs)
            except TypeError:
                pass
        return ChatOpenAI(**kwargs)
    if provider == "anthropic":
        return ChatAnthropic(model=model, api_key=key)
    return ChatGoogle(model=model, api_key=key)


def _make_agent(task, url, llm, headed=True, use_vision=True):
    from browser_use import Agent, Browser
    full_task = f"First go to {url}. Then: {task}" if url else task
    # browser-use 1.0: bare Browser() is a CLOUD browser and rejects
    # headless=; local Playwright chromium must be requested explicitly.
    browser_kw = {"browser": Browser("chromium", headless=not headed)}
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
    agent = _make_agent(task, url, llm, headed=headed, use_vision=use_vision)
    history = await agent.run(max_steps=max_steps)
    result = {"url": url, "task": task, "successful": None,
              "final_result": None, "steps": 0, "error": None}
    try:
        result["successful"] = bool(history.is_successful())
    except Exception:
        pass
    try:
        result["final_result"] = history.final_result()
    except Exception:
        pass
    try:
        result["steps"] = len(history.history)
    except Exception:
        pass
    try:
        errs = history.errors()
        if errs:
            result["error"] = str(errs[-1])[:500]
    except Exception:
        pass
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="")
    ap.add_argument("--task", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-steps", type=int, default=50)
    ap.add_argument("--headed", action="store_true", default=True)
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--no-vision", action="store_true")
    args = ap.parse_args(argv)
    out_path = Path(args.out)
    result = {"url": args.url, "task": args.task, "successful": False,
              "final_result": None, "steps": 0, "error": None}
    try:
        result = asyncio.run(run_task(
            args.url, args.task, max_steps=args.max_steps,
            headed=not args.headless, use_vision=not args.no_vision))
        code = 0 if result.get("successful") else 1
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
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
