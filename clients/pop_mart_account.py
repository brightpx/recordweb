"""Fetch POP MART account state/page directly from a recorded session.

Reads the recorded bundle (default recordings/popmart2.record), extracts
the session cookie set by the recorded sign-in response, then calls
  GET https://prod-apac-api.popmart.com/api/auth/get-session
  GET https://www.popmart.com/en-TH/account
with that cookie. No browser and no fresh login are involved; if the
recorded session has expired the API returns an empty session and this
script reports it (re-record a login through the MITM flow to refresh).

Usage:  python clients/pop_mart_account.py [--bundle recordings/popmart2.record]
        [--out recordings/popmart-account.html]
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx

from recordweb.bundle.reader import read_bundle

API = "https://prod-apac-api.popmart.com"
WEB = "https://www.popmart.com"


def session_cookie_and_ua(bundle):
    cookie = None
    for e in reversed(bundle.entries()):
        resp = e.get("response") or {}
        for h in resp.get("headers") or []:
            if h.get("name", "").lower() == "set-cookie":
                first = h.get("value", "").split(";")[0].strip()
                if "session_token" in first.split("=")[0]:
                    cookie = first
                    break
        if cookie:
            break
    ua = None
    for e in reversed(bundle.entries()):
        if e["request"]["url"].rstrip("/").endswith("/api/auth/get-session"):
            ua = next((h["value"] for h in e["request"].get("headers") or []
                       if h["name"].lower() == "user-agent"), None)
            if ua:
                break
    return cookie, ua


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bundle", default="recordings/popmart2.record")
    ap.add_argument("--out", default="recordings/popmart-account.html")
    args = ap.parse_args()

    bundle = read_bundle(args.bundle)
    cookie, ua = session_cookie_and_ua(bundle)
    if not cookie:
        print("ไม่พบ session cookie ใน recording (ต้องมี flow login ที่สำเร็จอยู่ใน bundle)")
        return 2
    headers = {
        "Cookie": cookie,
        "Accept": "application/json, text/html;q=0.9",
        "Origin": WEB,
        "Referer": f"{WEB}/en-TH/account",
    }
    if ua:
        headers["User-Agent"] = ua

    with httpx.Client(timeout=30, follow_redirects=True, headers=headers) as client:
        session_resp = client.get(f"{API}/api/auth/get-session")
        body = session_resp.content
        keys = []
        has_session = False
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                keys = sorted(parsed.keys())
                has_session = bool(parsed.get("session"))
        except Exception:
            pass
        print(f"get-session: HTTP {session_resp.status_code}, {len(body)} bytes, "
              f"keys={keys}, logged_in={has_session}")
        if not has_session:
            print("session ที่บันทึกไว้หมดอายุ/ไม่ถูกต้องแล้ว — บันทึก login ใหม่ (โหมด MITM) แล้วรันอีกครั้ง")
            return 3

        page = client.get(f"{WEB}/en-TH/account")
        Path(args.out).write_bytes(page.content)
        is_login_form = b"account-pw" in page.content
        print(f"account page: HTTP {page.status_code}, {len(page.content)} bytes, "
              f"final_url={page.url.path}, login_form_present={is_login_form}")
        print("บันทึกหน้าเว็บไว้ที่:", args.out)
        return 0 if page.status_code == 200 else 4


if __name__ == "__main__":
    raise SystemExit(main())
