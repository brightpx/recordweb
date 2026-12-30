"""Live e2e: NEW AI agent session end-to-end (maker create -> submit ->
checker approve). Requires the RecordWeb server on 127.0.0.1:8765.

Env: RW_MAKER_PASSWORD (required), RW_MAKER_USER / RW_CHECKER_USER optional.
WARNING: creates real test data in the target system.
"""
import os, sys, time
from pathlib import Path
import httpx

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BASE = "http://127.0.0.1:8765"
MAKER_USER = os.environ.get("RW_MAKER_USER", "Karn_CC_Maker01")
CHECKER_USER = os.environ.get("RW_CHECKER_USER", "Karn_CC_Checker01")
PW = os.environ.get("RW_MAKER_PASSWORD", "")
if not PW:
    raise SystemExit("set RW_MAKER_PASSWORD env var first")

st = httpx.get(BASE + "/api/record/status", timeout=15).json()
print("before: agent_running=", st.get("agent_running"), "replay=", st.get("replay_script_running"),
      "orphans=", st.get("orphan_count"))
assert not st.get("agent_running") and not st.get("replay_script_running")

task = (
    f"เปิดเว็บแล้วlogin user : {MAKER_USER} pass:{PW}\n"
    "ไปที่เมนู (customer) → customer overview->create new customer->บุคคลธรรมดา→ กรอก ชื่อทดสอบ / เบอร์ / อีเมล ตามที่กำหนด อะไรไม่รู้สุ่มกรอกเลย → กด sent for approval->ดูว่า submit สำเร็จยัง ติด validate มั้ยให้เลื่อนไปดูบนสุด ถ้าไม่สำเร็จกลับไปซ่อม-> ต้องขึ้นว่าส่งขออนุมัติแล้ว->จากนั้น logout แล้วเข้า checker user:Karn_CC_Checker01 password เดียวกับ maker->ไปที่เมนู home->customer->taskpool รอดำเนินการ->pickup->ไปtab task assigned->เลือกงาน แล้ว approve → รายงานข้อความสำเร็จและหมายเลขลูกค้าใหม่ ห้ามแก้ไขหรือลบข้อมูลรายการอื่น\n"
    "ถ้า summit ไม่ผ่าน\n"
    "กรุณาตรวจสอบข้อมูล ต่อไปนี้\n"
    "● ข้อมูลที่อยู่\n"
    "ต้องประกอบด้วย \"ที่อยู่ตามทะเบียนบ้าน/Registered Address\"\n"
    "อย่างน้อย 1 รายการเสมอ\n"
    "● ข้อมูลที่อยู่\n"
    "ต้องประกอบด้วย \"ที่อยู่เพื่อส่งเอกสาร/Mailing Address\"\n"
    "ที่เป็น Default Address อย่างน้อย 1 รายการเสมอ"
)

r = httpx.post(BASE + "/api/agent/run", json={
    "url": "https://amc-core-dev.tbn.co.th/index.html",
    "task": task,
    "max_steps": 150,
    "headed": True,
    "session": "new",
    "keep_browser_open": True,
}, timeout=30)
print("spawn:", r.status_code, {k: r.json().get(k) for k in ("id", "session")})
assert r.status_code == 200, r.text[:300]
run_id = r.json().get("id")

deadline = time.time() + 1800
started = time.time()
last = None
finished = False
while time.time() < deadline:
    st = httpx.get(BASE + "/api/record/status", timeout=15).json()
    cur = (bool(st.get("agent_running")), bool(st.get("agent_waiting_close")))
    if cur != last:
        print(f"[{int(time.time()-started)}s] running={cur[0]} waiting={cur[1]}")
        last = cur
    if not st.get("agent_running"):
        finished = True
        break
    time.sleep(10)

print("poll finished:", finished, "elapsed sec:", int(time.time() - started))
st = httpx.get(BASE + "/api/record/status", timeout=15).json()
res = st.get("agent_result") or {}
print("run_id:", run_id)
print("successful:", res.get("successful"), "| steps:", res.get("steps"),
      "| error present:", bool(res.get("error")), "| needs_input:", res.get("needs_input"))
usage = res.get("usage") or {}
if usage:
    print("usage total:", usage.get("total"), "input:", usage.get("input"), "output:", usage.get("output"))
final = str(res.get("final_result") or "")
final = final.replace(PW, "<redacted>")
print("--- agent final_result ---")
print(final[:3500])
print("--- end final_result ---")

if run_id:
    bundle = Path(r"D:\recordweb\recordings") / f"{run_id}.record"
    print("recorded bundle exists:", bundle.exists())
    entries = bundle / "entries.jsonl"
    if entries.exists():
        print("bundle entries lines:", sum(1 for _ in entries.open(encoding="utf-8", errors="replace")))
    print("bundle clicks exists:", (bundle / "clicks.jsonl").exists())

# cleanup: close waiting browser (stop twice per established pattern)
for i in range(2):
    try:
        rr = httpx.post(BASE + "/api/agent/stop", timeout=60)
        print(f"stop#{i+1}:", rr.status_code, rr.json())
    except Exception as exc:
        print(f"stop#{i+1} error:", type(exc).__name__)
    time.sleep(2)
st = httpx.get(BASE + "/api/record/status", timeout=15).json()
print("after stop: running=", st.get("agent_running"), "orphans=", st.get("orphan_count"))
print("done")
