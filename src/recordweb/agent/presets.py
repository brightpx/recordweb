"""OpenCode Go model presets for the Settings tab.

The built-in list works offline and is also used to mark curated
"recommended for browser-use" models (vision + tools capable, cheap).
When the server can reach OpenCode Go with the local key it fetches the
live catalogue and normalises it to the same shape.
"""
from __future__ import annotations

import os

GO_MODELS_URL = "https://opencode.ai/inference/go/openai/v1/models"

# Curated OpenCode Zen (free-tier) presets. These use the local OpenCode
# console account (opencode.db) and require request-shape augmentation to pass
# the free-tier gate; they are subject to OpenCode free quota limits.
OPENCODE_ZEN_PRESETS = [
    {
        "id": "deepseek-v4.1-flash-free", "name": "DeepSeek V4.1 Flash 1214 Free",
        "description": "ฟรีผ่าน OpenCode Zen — ใช้บัญชี OpenCode ที่ login ไว้ (มีโควตาฟรี)",
        "price_in": 0.0, "price_out": 0.0, "context": 1048576,
        "vision": True, "tools": True, "recommended": True,
    },
]

# Curated presets (prices = USD per 1M tokens, snapshot 2026-12).
OPENCODE_GO_PRESETS = [
    {
        "id": "glm-5.3-flash", "name": "GLM-5.3-Flash",
        "description": "มัลติโมดัล เร็วและประหยัด เหมาะกับ browser-use",
        "price_in": 0.15, "price_out": 0.5, "context": 1000000,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "qwen3.8-flash", "name": "Qwen3.8 Flash",
        "description": "Qwen vision-language เก่ง visual reasoning และ agent",
        "price_in": 0.15, "price_out": 0.47, "context": 1000000,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "kimi-k3.2-flash", "name": "Kimi K3.2 Flash",
        "description": "Kimi Flash รุ่นใหม่ ดูภาพได้ 1M context ถูกกว่า kimi-k3 หลายเท่า",
        "price_in": 0.3, "price_out": 1.2, "context": 1048576,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "claude-haiku-5-5", "name": "Claude Haiku 5.5",
        "description": "Claude Haiku เร็ว ประหยัด ดูภาพได้",
        "price_in": 0.1, "price_out": 0.5, "context": 1000000,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "gpt-6-luna", "name": "GPT-6 Luna",
        "description": "GPT-6 Luna สายประหยัดของ OpenAI ดูภาพได้",
        "price_in": 0.1, "price_out": 0.5, "context": 1050000,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "minimax-m3.1-flash", "name": "MiniMax M3.1 Flash",
        "description": "MiniMax Flash 1M context ปรับระดับ thinking ได้",
        "price_in": 0.15, "price_out": 0.6, "context": 1000000,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "hy4-flash", "name": "Hy4.1 flash",
        "description": "ถูกที่สุดตัวหนึ่ง ดูภาพและเรียกเครื่องมือได้",
        "price_in": 0.07, "price_out": 0.281, "context": 1048576,
        "vision": True, "tools": True, "recommended": True,
    },
    {
        "id": "kimi-k3", "name": "Kimi K3",
        "description": "ค่าเริ่มต้นเดิม — always-on thinking ราคาสูงมาก",
        "price_in": 3.0, "price_out": 15.0, "context": 1048576,
        "vision": True, "tools": True, "recommended": False,
    },
]

_PRESET_BY_ID = {p["id"]: p for p in OPENCODE_GO_PRESETS}
_REC_ORDER = {p["id"]: i for i, p in enumerate(OPENCODE_GO_PRESETS) if p.get("recommended")}


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def normalize_go_models(payload, presets=None) -> list[dict]:
    """Normalise an OpenCode Go /models payload into preset entries.

    Keeps only chat models that support tools and image input (browser-use
    takes screenshots). Curated presets stay first in their listed order,
    remaining models are sorted by input price.
    """
    preset_by_id = {p["id"]: p for p in (presets or OPENCODE_GO_PRESETS)}
    rec_order = {pid: i for i, (pid, p) in enumerate(
        (pid, p) for pid, p in preset_by_id.items() if p.get("recommended"))}
    out = []
    for m in (payload or {}).get("data") or []:
        if not isinstance(m, dict) or m.get("type") != "chat":
            continue
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        caps = m.get("capabilities") or {}
        tools = bool((caps.get("tools") or {}).get("supported"))
        mods = ((m.get("modalities") or {}).get("input")) or []
        vision = any(str(x).lower().startswith("image/") for x in mods)
        if not (tools and vision):
            continue
        preset = preset_by_id.get(mid, {})
        cost = ((m.get("cost") or {}).get("text") or {})
        pin = _num((cost.get("input") or {}).get("price"))
        pout = _num((cost.get("output") or {}).get("price"))
        if pin is None:
            pin = preset.get("price_in")
        if pout is None:
            pout = preset.get("price_out")
        ctx = _num((m.get("limit") or {}).get("context"))
        if ctx is None:
            ctx = preset.get("context")
        out.append({
            "id": mid,
            "name": str(m.get("name") or preset.get("name") or mid),
            "description": str(preset.get("description") or m.get("description") or ""),
            "price_in": pin,
            "price_out": pout,
            "context": ctx,
            "vision": True,
            "tools": True,
            "recommended": bool(preset.get("recommended")),
        })

    def _sort_key(m):
        if m.get("recommended") and m["id"] in rec_order:
            return (0, rec_order[m["id"]], m["id"])
        return (1, m.get("price_in") if m.get("price_in") is not None else 1e9, m["id"])

    out.sort(key=_sort_key)
    return out


def fetch_opencode_go_models(env=None, timeout: float = 15.0) -> list[dict]:
    """Fetch the live OpenCode Go model catalogue (raises on failure)."""
    import httpx

    from recordweb.agent.runner import _opencode_auth_key

    env = os.environ if env is None else env
    key = (env.get("RW_LLM_API_KEY") or env.get("OPENCODE_API_KEY")
           or _opencode_auth_key(env, "opencode-go") or "").strip()
    if not key:
        raise RuntimeError("missing OpenCode Go key")
    r = httpx.get(GO_MODELS_URL, timeout=timeout, headers={
        "Authorization": f"Bearer {key}",
        "User-Agent": "recordweb-agent/1.0",
    })
    r.raise_for_status()
    models = normalize_go_models(r.json())
    if not models:
        raise RuntimeError("OpenCode Go returned no vision+tools chat models")
    return models
