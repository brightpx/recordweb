"""POP MART POP NOW hint bot: drive the recorded draw API flow
(assignSet -> checkSetBoxLock -> enterBox -> getPropStatus -> useTipCard)
without a browser.

Two transports:
- bundle (default, offline): every POST is answered from a recording by
  BundleMatcher — safe, touches nothing real. Proves the flow end to end.
- live (--live): real POSTs to prod-apac-api.popmart.com using a session
  cookie. The cookie comes from `--cookie NAME=VALUE` or from a
  session_token Set-Cookie captured in a bundle that recorded a sign-in.
  Note: a bundle recorded with an already-logged-in profile (like
  popmart-full-loop3) contains no usable session cookie, and the daily
  free-hint quota (3/day) may already be exhausted — getPropStatus in
  the flow reports both before useTipCard is attempted live... (it still
  calls useTipCard so the server's own quota error is surfaced verbatim).

Usage:
  python clients/pop_mart_hint_bot.py [--bundle recordings/popmart-full-loop3.record]
  python clients/pop_mart_hint_bot.py --live --cookie 'name=value' [--no-tip]
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx

from recordweb.bundle.reader import read_bundle
from recordweb.replay.browser_replay import BundleMatcher

API = "https://prod-apac-api.popmart.com"
WEB = "https://www.popmart.com"
SPU_ID = "e001701c-bc46-41a2-9117-a5c8c416b675"  # Hirono Little Mischief Series


class HintBotError(RuntimeError):
    pass


def _compact(payload: dict) -> bytes:
    return json.dumps({"json": payload}, separators=(",", ":")).encode()


class BundleTransport:
    """Answer POSTs from the recording (offline)."""

    def __init__(self, bundle):
        self.bundle = bundle if hasattr(bundle, "entries") else read_bundle(bundle)
        self.matcher = BundleMatcher(self.bundle)

    def post(self, path: str, payload: dict) -> dict:
        entry = self.matcher.match("POST", API + path, {}, _compact(payload),
                                    resource_type="fetch")
        if entry is None:
            raise HintBotError(f"no recorded response for POST {path}")
        raw = self.matcher.bundle.blob_for(entry, "response") or b""
        try:
            data = json.loads(raw)
        except Exception as exc:
            raise HintBotError(f"bad recorded response for {path}: {exc}") from exc
        return data.get("json", data)


def extract_session_cookie(bundle) -> str | None:
    """Session cookie from the bundle: cookies.json captured at record
    time (all modes) first, else the last session_token Set-Cookie
    seen in recorded traffic."""
    try:
        captured = bundle.cookies() or []
    except Exception:
        captured = []
    for wanted in ("session_token", "session"):
        for c in captured:
            if wanted in (c.get("name") or "").lower() and c.get("value"):
                return f"{c['name']}={c['value']}"
    cookie = None
    for e in bundle.entries():
        for h in (e.get("response") or {}).get("headers") or []:
            if str(h.get("name", "")).lower() == "set-cookie":
                first = str(h.get("value", "")).split(";")[0].strip()
                if "session_token" in first.split("=")[0]:
                    cookie = first
    return cookie


class LiveTransport:
    """Real API calls with a caller-supplied session cookie."""

    def __init__(self, cookie: str, user_agent: str | None = None):
        headers = {
            "Cookie": cookie,
            "Origin": WEB,
            "Referer": f"{WEB}/th",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if user_agent:
            headers["User-Agent"] = user_agent
        self.client = httpx.Client(base_url=API, timeout=30, headers=headers)

    def get_session_logged_in(self) -> bool:
        r = self.client.get("/api/auth/get-session")
        try:
            data = r.json()
        except Exception:
            return False
        return bool(isinstance(data, dict) and data.get("session"))

    def post(self, path: str, payload: dict) -> dict:
        r = self.client.post(path, json={"json": payload})
        try:
            data = r.json()
        except Exception as exc:
            raise HintBotError(f"{path}: HTTP {r.status_code} non-JSON") from exc
        out = data.get("json", data) if isinstance(data, dict) else data
        return out


def choose_box(boxes: list, box_index: int | None = None) -> dict:
    if box_index is not None:
        if not (0 <= box_index < len(boxes)):
            raise HintBotError(f"box-index {box_index} out of range (0..{len(boxes) - 1})")
        return boxes[box_index]
    for b in boxes:
        if b.get("status") == "available" and not b.get("isLocked"):
            return b
    raise HintBotError("no available box in assignSet response")


def run_hint_flow(transport, spu_id: str = SPU_ID, box_index: int | None = None,
                  use_tip: bool = True) -> dict:
    assign = transport.post("/rpc/draw/set/public_assignSet", {"spuId": spu_id})
    set_no = assign.get("setNo")
    if not set_no:
        raise HintBotError(f"public_assignSet returned no setNo: {str(assign)[:200]}")
    box = choose_box(assign.get("boxes") or [], box_index)
    box_no = box.get("boxNo")
    if not box_no:
        raise HintBotError(f"chosen box has no boxNo: {box}")

    lock = transport.post("/rpc/draw/set/public_checkSetBoxLock",
                          {"spuId": spu_id, "boxNo": box_no})
    if lock.get("isLockedByOther"):
        raise HintBotError(f"box {box_no} is locked by another user "
                           f"({lock.get('lockRemainingSeconds')}s remaining)")

    entered = transport.post("/rpc/draw/box/enterBox",
                             {"spuId": spu_id, "setNo": set_no, "boxNos": [box_no]})
    boxes_now = transport.post("/rpc/draw/set/public_getSetBoxesNoLock",
                               {"spuId": spu_id, "setNo": set_no})
    status = transport.post("/rpc/draw/boxProp/getPropStatus",
                            {"spuId": spu_id, "setNo": set_no, "boxNo": box_no})
    result = {
        "setNo": set_no,
        "boxNo": box_no,
        "boxPosition": box.get("position"),
        "excludedTips": boxes_now.get("excludedTips"),
        "tipCardAllowed": status.get("tipCardAllowed"),
        "remain": status.get("remain"),
        "step": status.get("step"),
    }
    if not use_tip:
        result["tip"] = None
        return result
    tip = transport.post("/rpc/draw/boxProp/useTipCard",
                         {"spuId": spu_id, "setNo": set_no, "boxNo": box_no,
                          "type": "system_free"})
    result["tip"] = tip
    if tip.get("code"):
        result["error"] = f"{tip.get('code')}: {tip.get('message')}"
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bundle", default="recordings/popmart-full-loop3.record")
    ap.add_argument("--spu-id", default=SPU_ID)
    ap.add_argument("--box-index", type=int, default=None)
    ap.add_argument("--live", action="store_true",
                    help="call the real API (needs a session cookie; mutates box/hint state)")
    ap.add_argument("--cookie", default="",
                    help="session cookie 'name=value' for --live (else taken from bundle Set-Cookie)")
    ap.add_argument("--no-tip", action="store_true",
                    help="stop after getPropStatus, do not call useTipCard")
    args = ap.parse_args()

    bundle = read_bundle(args.bundle)
    if args.live:
        cookie = args.cookie.strip() or extract_session_cookie(bundle)
        if not cookie:
            print("ไม่พบ session cookie ที่ใช้ได้ — bundle นี้ไม่ได้บันทึกจังหวะ sign-in "
                  "(เช่น popmart-full-loop3 ที่ login ค้างในโพรไฟล์อยู่ก่อนแล้ว) "
                  "ให้บันทึก flow login ใหม่ด้วยโหมด MITM หรือส่ง --cookie มาเอง")
            return 2
        ua = None
        for e in reversed(bundle.entries()):
            if "/api/auth/get-session" in (e["request"]["url"]):
                ua = next((h["value"] for h in e["request"].get("headers") or []
                           if h["name"].lower() == "user-agent"), None)
                if ua:
                    break
        transport = LiveTransport(cookie, ua)
        if not transport.get_session_logged_in():
            print("session หมดอายุ/ใช้ไม่ได้แล้ว — get-session ไม่คืน session")
            return 3
        print("live: session OK")
    else:
        transport = BundleTransport(bundle)

    try:
        result = run_hint_flow(transport, spu_id=args.spu_id,
                               box_index=args.box_index, use_tip=not args.no_tip)
    except HintBotError as exc:
        print(f"hint bot ไม่สำเร็จ: {exc}")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("error"):
        print(f"หมายเหตุ: {result['error']}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
