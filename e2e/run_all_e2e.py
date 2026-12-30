"""All-functions live e2e harness for RecordWeb.

Runs phased checks against a running server (default http://127.0.0.1:8765)
and/or the real dev target for explicitly gated phases. Reports contain
no secrets: details are masked (digit runs + env secrets) before writing.

Usage (from repo root):
  python e2e/run_all_e2e.py --list
  python e2e/run_all_e2e.py --phase 1
  python e2e/run_all_e2e.py            # all phases in order
Env gates: RW_E2E_ALLOW_CREATE_DATA=1, RW_E2E_ALLOW_TARGET_LOAD=1,
           RW_E2E_SPAWN_SERVER=1 (or --spawn-server)
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
REPO = Path(__file__).resolve().parent.parent
RECORDINGS = Path(os.environ.get("RW_RECORDINGS", REPO / "recordings"))
BASE = os.environ.get("RW_E2E_BASE_URL", "http://127.0.0.1:8765")
REPORTS = RECORDINGS / "e2e-reports"
STATE_PATH = REPORTS / "state.json"

RESULTS: list[dict] = []
_SERVER_PROC = None
_MASK_SECRET = os.environ.get("RW_MAKER_PASSWORD", "")


class SkipCheck(AssertionError):
    pass


def mask(text) -> str:
    s = str(text or "")
    if _MASK_SECRET:
        s = s.replace(_MASK_SECRET, "<redacted>")
    s = re.sub(r"\d{4,}", "<digits>", s)
    return s[:220]


def check(phase, name, fn):
    try:
        detail = fn()
        RESULTS.append({"phase": phase, "name": name, "status": "PASS",
                        "detail": mask(detail or "")})
        print(f"PASS  [phase {phase}] {name} {mask(detail or '')}")
    except SkipCheck as exc:
        RESULTS.append({"phase": phase, "name": name, "status": "SKIP",
                        "detail": mask(str(exc))})
        print(f"SKIP  [phase {phase}] {name} ({mask(str(exc))})")
    except Exception as exc:  # noqa: BLE001 - recorded as FAIL, suite continues
        RESULTS.append({"phase": phase, "name": name, "status": "FAIL",
                        "detail": mask(f"{type(exc).__name__}: {exc}")})
        print(f"FAIL  [phase {phase}] {name} ({mask(f'{type(exc).__name__}: {exc}')})")


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    REPORTS.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def snapshot_if_needed() -> Path:
    state = load_state()
    existing = state.get("snapshot_path")
    if existing and Path(existing).is_dir():
        return Path(existing)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = RECORDINGS / "backups" / ts
    dest.mkdir(parents=True, exist_ok=True)
    for fname in ("settings.json", "schedules.json"):
        src = RECORDINGS / fname
        if src.exists():
            shutil.copy2(src, dest / fname)
    sess = RECORDINGS / "agent-session"
    if sess.is_dir():
        shutil.copytree(sess, dest / "agent-session", dirs_exist_ok=True)
    state["snapshot_path"] = str(dest)
    save_state(state)
    return dest


def restore_snapshot() -> bool:
    state = load_state()
    snap = state.get("snapshot_path")
    if not snap or not Path(snap).is_dir():
        return False
    snap_path = Path(snap)
    for fname in ("settings.json", "schedules.json"):
        src = snap_path / fname
        if src.exists():
            shutil.copy2(src, RECORDINGS / fname)
        elif (RECORDINGS / fname).exists():
            (RECORDINGS / fname).unlink()
    src_sess = snap_path / "agent-session"
    if src_sess.is_dir():
        dst_sess = RECORDINGS / "agent-session"
        if dst_sess.exists():
            shutil.rmtree(dst_sess, ignore_errors=True)
        shutil.copytree(src_sess, dst_sess)
    return True


def get_status() -> dict:
    r = httpx.get(BASE + "/api/record/status", timeout=15)
    r.raise_for_status()
    return r.json()


def wait_agent_done(run_id, timeout=1500):
    deadline = time.time() + timeout
    saw_running = False
    while time.time() < deadline:
        st = get_status()
        if st.get("agent_id") == run_id and (st.get("agent_running")
                                             or st.get("agent_waiting_close")):
            saw_running = True
        rec = None
        try:
            rr = httpx.get(f"{BASE}/api/agent-runs/{run_id}", timeout=15)
            if rr.status_code == 200:
                rec = rr.json()
        except Exception:
            rec = None
        if saw_running and rec and rec.get("steps"):
            if not st.get("agent_running") or st.get("agent_waiting_close") \
                    or st.get("agent_id") != run_id:
                return rec
        time.sleep(5)
    raise AssertionError(f"agent run {run_id} not done within {timeout}s")


def wait_pipeline(run_id, timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        pipe = get_status().get("pipeline") or {}
        if pipe.get("run_id") == run_id and pipe.get("status") in ("ready", "failed"):
            return pipe
        time.sleep(5)
    raise AssertionError(f"pipeline for {run_id} not finished within {timeout}s")


def wait_replay_done(timeout=600):
    deadline = time.time() + timeout
    saw = False
    while time.time() < deadline:
        st = get_status()
        if st.get("replay_script_running"):
            saw = True
        elif saw:
            return st
        time.sleep(3)
    raise AssertionError(f"replay not done within {timeout}s")


def start_managed_server():
    global _SERVER_PROC, BASE
    env = {**os.environ}
    env.setdefault("RW_AGENT_PROVIDER", "opencode-go")
    _SERVER_PROC = subprocess.Popen(
        [sys.executable, "-m", "recordweb", "serve",
         "--host", "127.0.0.1", "--port", "8766"],
        cwd=str(REPO), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    BASE = "http://127.0.0.1:8766"
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            get_status()
            return
        except Exception:
            time.sleep(1)
    raise AssertionError("managed server did not come up on 8766")


def stop_managed_server():
    global _SERVER_PROC
    if _SERVER_PROC is not None:
        try:
            _SERVER_PROC.terminate()
            _SERVER_PROC.wait(timeout=10)
        except Exception:
            try:
                _SERVER_PROC.kill()
            except Exception:
                pass
        _SERVER_PROC = None


# ── phases (filled in by later tasks) ────────────────────────────────────
def phase0():
    def _server_reachable():
        st = get_status()
        assert isinstance(st, dict) and "pipeline" in st
        return f"pipeline={st['pipeline'].get('status')}"

    def _snapshot_ready():
        dest = snapshot_if_needed()
        assert dest.is_dir()
        return f"snapshot={dest.name}"

    check(0, "server reachable + pipeline field", _server_reachable)
    check(0, "snapshot ready", _snapshot_ready)


def _not_implemented():
    raise SkipCheck("phase not implemented yet")


PHASES = [
    (0, "harness + snapshot", phase0),
    (1, "record/replay/scan on local fixture", _not_implemented),
    (2, "bundle mgmt, exports, secret gate, visual diff", _not_implemented),
    (3, "settings and tokens", _not_implemented),
    (4, "AI agent read-only + recording + pipeline", _not_implemented),
    (5, "full business flow + workflow 1-4 (gated)", _not_implemented),
    (6, "api tests, loadtests, golden, schedules, storage", _not_implemented),
    (7, "resilience: busy guard, orphan restart, host guard", _not_implemented),
    (8, "report + restore + final state", _not_implemented),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="list phases and exit")
    ap.add_argument("--phase", type=int, default=None, help="run one phase only")
    ap.add_argument("--spawn-server", action="store_true",
                    help="harness owns the server on port 8766")
    ap.add_argument("--restore", action="store_true",
                    help="restore snapshot before exiting")
    args = ap.parse_args()

    if args.list:
        for num, name, _fn in PHASES:
            print(f"phase {num}: {name}")
        return 0

    spawn = args.spawn_server or os.environ.get("RW_E2E_SPAWN_SERVER") == "1"
    ran_ai_phases = False
    try:
        if spawn:
            start_managed_server()
        state = load_state()
        state["server_mode"] = "spawned" if spawn else "external"
        save_state(state)
        for num, _name, fn in PHASES:
            if args.phase is not None and num != args.phase:
                continue
            if num in (3, 4, 5):
                ran_ai_phases = True
                snapshot_if_needed()
            fn()
    finally:
        if args.restore or ran_ai_phases:
            restore_snapshot()
        if spawn:
            stop_managed_server()

    failed = [r for r in RESULTS if r["status"] == "FAIL"]
    print(f"\nsummary: PASS={sum(1 for r in RESULTS if r['status'] == 'PASS')} "
          f"FAIL={len(failed)} SKIP={sum(1 for r in RESULTS if r['status'] == 'SKIP')}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
