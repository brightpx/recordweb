"""Generate a runnable Playwright test from a bundle's clicks.jsonl.

Deterministic core (selector-first from the recorded selector, recorded
coordinates as fallback, title assertion from the recorded HTML) works
fully offline. With `llm=True` and an OpenAI-compatible API key in the
environment (RW_LLM_API_KEY / RW_LLM_MODEL / RW_LLM_BASE_URL), a handful
of extra final-state assertions are requested from the LLM, filtered
through a strict whitelist, and appended — failures never break the
deterministic test.
"""
import html as _html
import json
import os
import re

_ID_SAFE = re.compile(r"^[\w-]+$")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def _lit(s) -> str:
    return json.dumps(str(s), ensure_ascii=False)


def _text_of(sel: dict) -> str:
    text = str(sel.get("text") or "").strip().splitlines()
    return text[0].strip()[:40] if text else ""


def _locator(sel: dict, lang: str):
    """(expression, strong) or (None, False). Strong = id/text based."""
    if sel.get("id") and _ID_SAFE.match(str(sel["id"])):
        return f"page.{'locator' if lang == 'python' else 'locator'}({_lit('#' + str(sel['id']))})", True
    text = _text_of(sel)
    if text:
        fn = "get_by_text" if lang == "python" else "getByText"
        return f"page.{fn}({_lit(text)}, exact=False)" if lang == "python" \
            else f"page.{fn}({_lit(text)})", True
    if sel.get("css"):
        return f"page.locator({_lit(sel['css'])})", False
    return None, False


def _recorded_title(bundle) -> str:
    for e in bundle.entries():
        raw = bundle.blob_for(e, "response") or b""
        if b"<title" not in raw[:65536].lower():
            continue
        m = _TITLE_RE.search(raw[:65536].decode("utf-8", "replace"))
        if m:
            return _html.unescape(m.group(1)).strip()[:120]
    return ""


def filter_llm_assertions(lines) -> list[str]:
    """Whitelist: single-line assert/expect statements only, no dunder
    tricks, no statement separators — LLM output never becomes imports
    or arbitrary code in the generated test."""
    out = []
    for ln in lines or []:
        s = str(ln).strip()
        if not s or len(s) > 300 or "__" in s or ";" in s or "\n" in s or "\r" in s:
            continue
        if s.startswith(("assert ", "expect(", "await expect(")):
            out.append(s)
    return out


def llm_final_assertions(steps_summary: list, lang: str = "python",
                         api_key: str = "", model: str = "gpt-4o-mini",
                         base_url: str = "https://api.openai.com/v1") -> list[str]:
    import httpx
    style = ("Playwright Python (sync API): lines like "
             "`expect(page.get_by_text(\"Saved\")).to_be_visible()` or "
             "`assert \"text\" in page.inner_text(\"body\")`"
             if lang == "python" else
             "Playwright TypeScript: lines like "
             "`await expect(page.getByText('Saved')).toBeVisible()`")
    prompt = (
        "You are given the steps of a recorded browser flow (JSON). "
        "Reply with ONLY a JSON array of at most 5 strings: extra final-state "
        f"assertions to append at the end of the generated test. Style: {style}. "
        "Assert on visible outcomes of the final page only. No other text.\n"
        f"Steps: {json.dumps(steps_summary, ensure_ascii=False)[:3000]}")
    r = httpx.post(f"{base_url.rstrip('/')}/chat/completions",
                   headers={"Authorization": f"Bearer {api_key}"},
                   json={"model": model,
                         "messages": [{"role": "user", "content": prompt}]},
                   timeout=60)
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\[.*\]", content, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return []
    return filter_llm_assertions([str(x) for x in arr][:5])


def build_playwright_test(bundle, lang: str = "python", llm: bool = False,
                          redacted: bool = False) -> str:
    lang = "ts" if lang == "ts" else "python"
    py = lang == "python"
    from collections import Counter
    from urllib.parse import urlsplit
    from recordweb.recorder.scanner import reg_domain
    clicks = [c for c in bundle.jsonl("clicks.jsonl")
              if c.get("type") in ("nav", "click", "input", "submit", "scroll")]
    # Main domain = most frequent among click urls; nav steps to other
    # domains are iframe noise (e.g. Stripe) and would derail the test.
    domains = Counter(reg_domain(urlsplit(c.get("url") or "").hostname or "")
                      for c in clicks if c.get("url"))
    main_domain = domains.most_common(1)[0][0] if domains else ""
    if main_domain:
        clicks = [c for c in clicks if not (
            c.get("type") == "nav"
            and reg_domain(urlsplit(c.get("url") or "").hostname or "") != main_domain)]
    lines: list[str] = []
    aw = "" if py else "await "

    def emit(code: str):
        lines.append(code)

    prev_url = None
    for c in clicks:
        ctype = c.get("type")
        url = c.get("url") or ""
        if ctype == "nav":
            if url and url != prev_url and not url.startswith("data:"):
                emit(f"{aw}page.goto({_lit(url)})")
            prev_url = url
            continue
        prev_url = url or prev_url
        sel = c.get("selector") or {}
        loc, _strong = _locator(sel, lang)
        point = c.get("point") or {}
        x, y = point.get("x", 0), point.get("y", 0)
        if ctype == "click":
            # Generic css chains match many elements — recorded coordinates
            # are the safer replay (same rule as ClickPlayer).
            if loc and _strong:
                emit(f"{aw}expect({loc}).{'to_be_visible()' if py else 'toBeVisible()'}")
                emit(f"{aw}{loc}.click()")
            else:
                emit(f"{aw}page.mouse.click({float(x):g}, {float(y):g})")
        elif ctype == "input":
            value = (c.get("input") or {}).get("value") if not redacted else None
            if loc:
                if value is None:
                    emit("# NOTE: value masked at record time — fill manually")
                    emit(f"{aw}{loc}.fill(\"\")")
                else:
                    emit(f"{aw}{loc}.fill({_lit(value)})")
            else:
                emit(f"{aw}page.mouse.click({float(x):g}, {float(y):g})")
                if value:
                    emit(f"{aw}page.keyboard.type({_lit(value)})")
        elif ctype == "submit":
            if loc:
                emit(f"{aw}{loc}.press(\"Enter\")")
            else:
                emit(f"{aw}page.keyboard.press(\"Enter\")")
        elif ctype == "scroll":
            sx = int(c.get("scroll_x") or 0)
            sy = int(c.get("scroll_y") or 0)
            emit(f"{aw}page.evaluate({_lit(f'window.scrollTo({sx}, {sy})')})")

    title = _recorded_title(bundle)
    if title:
        emit(f"{aw}expect(page).{'to_have_title' if py else 'toHaveTitle'}({_lit(title)})")

    if llm:
        key = os.environ.get("RW_LLM_API_KEY", "")
        if key:
            summary = [{"type": c.get("type"), "url": (c.get("url") or "")[:120],
                        "text": _text_of(c.get("selector") or {})} for c in clicks]
            try:
                extra = llm_final_assertions(
                    summary, lang=lang, api_key=key,
                    model=os.environ.get("RW_LLM_MODEL", "gpt-4o-mini"),
                    base_url=os.environ.get("RW_LLM_BASE_URL", "https://api.openai.com/v1"))
            except Exception:
                extra = []
            for line in extra:
                emit(line)

    src = bundle.root.name if hasattr(bundle, "root") else "bundle"
    if py:
        body = "\n".join(f"    {ln}" for ln in lines)
        return (f"# Generated by RecordWeb from bundle {src} — review selectors "
                f"and assertions before CI use.\n"
                f"from playwright.sync_api import expect\n\n\n"
                f"def test_recorded_flow(page):\n{body}\n")
    body = "\n".join(f"  {ln}" for ln in lines)
    return (f"// Generated by RecordWeb from bundle {src} — review selectors "
            f"and assertions before CI use.\n"
            f"import {{ test, expect }} from '@playwright/test';\n\n"
            f"test('recorded flow', async ({{ page }}) => {{\n{body}\n}});\n")
