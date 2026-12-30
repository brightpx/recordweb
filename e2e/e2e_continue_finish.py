"""Live e2e: continue the saved session to finish submit + checker approve
for an existing draft. Assumes credentials are already in the saved
session context (see e2e_new_session.py).

Env: RW_MAKER_PASSWORD optional (only used to redact output).
"""
import os, sys, time
from pathlib import Path
import httpx

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BASE = "http://127.0.0.1:8765"
PW = os.environ.get("RW_MAKER_PASSWORD", "")

st = httpx.get(BASE + "/api/record/status", timeout=15).json()
print("before: agent_running=", st.get("agent_running"), "replay=", st.get("replay_script_running"),
      "orphans=", st.get("orphan_count"))
assert not st.get("agent_running") and not st.get("replay_script_running")

task = (
    "ทำต่อจากงานเดิม: ระบบค้างที่กล่อง Confirmation \"Submit for approve ?\" ของร่างลูกค้าเลขที่อ้างอิง C6900132 (Draft) แต่หน้าต่างถูกปิดแล้ว\n"
    "ให้ login maker ด้วยบัญชีเดิมจากบทสนทนา -> Customer Overview -> เปิดร่างเลขที่อ้างอิง C6900132 (ค้นหาจากตาราง/ตัวกรอง) "
    "-> ตรวจว่าข้อมูลยังครบ (ที่อยู่ตามทะเบียนบ้าน 1 รายการ, ที่อยู่เพื่อส่งเอกสารที่เป็น Default Address 1 รายการ, contact 2 รายการ, consent เลือกครบ, error เป็น 0) "
    "-> กด Submit for Approval -> คลิก Proceed ในกล่อง Confirmation "
    "-> ต้องเห็นข้อความส่งขออนุมัติสำเร็จ -> logout -> login checker ด้วยบัญชีเดิมจากบทสนทนา "
    "-> Home -> Customer -> Task Pool (รอดำเนินการ) -> Pick-up งาน C6900132 -> ไปแท็บ Task Assigned -> เลือกงาน -> View -> Approve (กดยืนยันตาม dialog จนจบ) "
    "-> อ่านข้อความสำเร็จและหมายเลขลูกค้าใหม่มารายงาน ห้ามแก้ไข/ลบข้อมูลรายการอื่น และห้ามสร้างลูกค้าใหม่เพิ่ม"
)

r = httpx.post(BASE + "/api/agent/run", json={
    "url": "https://amc-core-dev.tbn.co.th/index.html",
    "task": task,
    "max_steps": 100,
    "headed": True,
    "session": "continue",
    "keep_browser_open": True,
}, timeout=30)
print("spawn:", r.status_code, {k: r.json().get(k) for k in ("id", "session")})
assert r.status_code == 200, r.text[:300]
run_id = r.json().get("id")

deadline = time.time() + 1500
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
final = final.replace(PW, "<redacted>") if PW else final
print("--- agent final_result ---")
print(final[:3500])
print("--- end final_result ---")

if run_id:
    bundle = Path(r"D:\recordweb\recordings") / f"{run_id}.record"
    print("recorded bundle exists:", bundle.exists())
    entries = bundle / "entries.jsonl"
    if entries.exists():
        print("bundle entries lines:", sum(1 for _ in entries.open(encoding="utf-8", errors="replace")))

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
