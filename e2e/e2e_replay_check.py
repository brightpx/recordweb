"""Live e2e: rerun a run's exported script once via the API and poll the
replay log. Usage: python e2e/e2e_replay_check.py <run_id>
(or set RW_E2E_RUN_ID). Creates fresh test data in the target system.
"""
import os, re, sys, time
from pathlib import Path
import httpx

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BASE = "http://127.0.0.1:8765"
TARGET = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("RW_E2E_RUN_ID", "")
assert TARGET, "usage: python e2e/e2e_replay_check.py <run_id>"
LOGP = Path(rf"D:\recordweb\recordings\agent-runs\{TARGET}-replay.log")

st = httpx.get(BASE + "/api/record/status", timeout=15).json()
print("before: agent_running=", st.get("agent_running"), "replay=", st.get("replay_script_running"))
assert not st.get("agent_running") and not st.get("replay_script_running")

r = httpx.post(f"{BASE}/api/agent-runs/{TARGET}/run-script?count=1", timeout=30)
print("run-script:", r.status_code, {k: r.json().get(k) for k in ("started", "script", "count")})
assert r.status_code == 200

deadline = time.time() + 540
started = time.time()
last = None
while time.time() < deadline:
    st = httpx.get(BASE + "/api/record/status", timeout=15).json()
    cur = bool(st.get("replay_script_running"))
    if cur != last:
        print(f"[{int(time.time()-started)}s] replay_running={cur}")
        last = cur
    if not cur:
        break
    time.sleep(10)

text = LOGP.read_text(encoding="utf-8", errors="replace") if LOGP.exists() else ""
lines = [ln for ln in text.splitlines() if ln.strip()]
print("log lines:", len(lines))
print("last line:", lines[-1][:160] if lines else "")
print("has REPLAY OK:", "REPLAY OK" in text)
print("has exit 0:", "exit 0" in text)
print("customer-code-like digits in log:", bool(re.search(r"\b\d{10}\b", text)))
print("approved mentioned:", "approved" in text.lower())
print("elapsed sec:", int(time.time() - started))
