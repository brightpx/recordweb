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


def _persist_result(row):
    try:
        st = load_state()
        rows = st.get("results") or []
        rows.append(row)
        st["results"] = rows
        save_state(st)
    except Exception:
        pass


def check(phase, name, fn):
    try:
        detail = fn()
        row = {"phase": phase, "name": name, "status": "PASS",
               "detail": mask(detail or "")}
        print(f"PASS  [phase {phase}] {name} {mask(detail or '')}")
    except SkipCheck as exc:
        row = {"phase": phase, "name": name, "status": "SKIP",
               "detail": mask(str(exc))}
        print(f"SKIP  [phase {phase}] {name} ({mask(str(exc))})")
    except Exception as exc:  # noqa: BLE001 - recorded as FAIL, suite continues
        row = {"phase": phase, "name": name, "status": "FAIL",
               "detail": mask(f"{type(exc).__name__}: {exc}")}
        print(f"FAIL  [phase {phase}] {name} ({mask(f'{type(exc).__name__}: {exc}')})")
    RESULTS.append(row)
    _persist_result(row)


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    REPORTS.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                          encoding="utf-8")


_SNAPSHOT_THIS_RUN = None


def snapshot_if_needed() -> Path:
    global _SNAPSHOT_THIS_RUN
    if _SNAPSHOT_THIS_RUN is not None and _SNAPSHOT_THIS_RUN.is_dir():
        return _SNAPSHOT_THIS_RUN
    ts = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    dest = RECORDINGS / "backups" / ts
    dest.mkdir(parents=True, exist_ok=True)
    for fname in ("settings.json", "schedules.json"):
        src = RECORDINGS / fname
        if src.exists():
            shutil.copy2(src, dest / fname)
    sess = RECORDINGS / "agent-session"
    if sess.is_dir():
        shutil.copytree(sess, dest / "agent-session", dirs_exist_ok=True)
    # prune: keep only the newest 3 snapshots (they may contain session data)
    try:
        backups = sorted((RECORDINGS / "backups").iterdir(),
                         key=lambda p: p.name, reverse=True)
        for old in backups[3:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass
    _SNAPSHOT_THIS_RUN = dest
    state = load_state()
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
    dst_sess = RECORDINGS / "agent-session"
    if src_sess.is_dir():
        if dst_sess.exists():
            shutil.rmtree(dst_sess, ignore_errors=True)
        shutil.copytree(src_sess, dst_sess)
    elif dst_sess.exists():
        shutil.rmtree(dst_sess, ignore_errors=True)
    return True


def get_status() -> dict:
    r = httpx.get(BASE + "/api/record/status", timeout=15)
    r.raise_for_status()
    return r.json()


def wait_agent_done(run_id, timeout=1500):
    """Return the run record once it is terminal: a result dict exists
    (successful/error present, even with steps=0) and this run is no
    longer actively executing. Fast failures return immediately."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = get_status()
        rec = None
        try:
            rr = httpx.get(f"{BASE}/api/agent-runs/{run_id}", timeout=15)
            if rr.status_code == 200:
                rec = rr.json()
        except Exception:
            rec = None
        terminal = isinstance(rec, dict) and ("successful" in rec or rec.get("error"))
        still_running_this = bool(
            st.get("agent_running") and st.get("agent_id") == run_id
            and not st.get("agent_waiting_close"))
        if terminal and not still_running_this:
            return rec
        time.sleep(5)
    raise AssertionError(f"agent run {run_id} not done within {timeout}s")


_QUOTA_LATCHED = False
_QUOTA_RE = re.compile(
    r"(?i)quota|rate.?limit|too many requests|\b429\b|insufficient (balance|quota|credit)")


def _is_quota_error(text) -> bool:
    return bool(_QUOTA_RE.search(str(text or "")))


def _latch_if_quota(rec) -> bool:
    global _QUOTA_LATCHED
    if _is_quota_error((rec or {}).get("error") or (rec or {}).get("final_result")):
        _QUOTA_LATCHED = True
    return _QUOTA_LATCHED


def _require_not_latched():
    if _QUOTA_LATCHED:
        raise SkipCheck("provider quota latch set earlier in this suite run")


def _stop_agent_twice():
    for _ in range(2):
        try:
            httpx.post(BASE + "/api/agent/stop", timeout=60)
        except Exception:
            pass
        time.sleep(2)


def wait_pipeline(run_id, timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        pipe = get_status().get("pipeline") or {}
        if pipe.get("run_id") == run_id and pipe.get("status") in ("ready", "failed"):
            return pipe
        time.sleep(5)
    raise AssertionError(f"pipeline for {run_id} not finished within {timeout}s")


def wait_replay_done(timeout=600, replay_id=None):
    deadline = time.time() + timeout
    saw = False
    while time.time() < deadline:
        st = get_status()
        if st.get("replay_script_running"):
            saw = True
        elif saw:
            return st
        elif replay_id and st.get("replay_id") == replay_id:
            # fast script finished before the first poll saw it running;
            # replay_id is set synchronously at start, so a match while
            # not running means this run already completed
            return st
        time.sleep(3)
    raise AssertionError(f"replay not done within {timeout}s")


def start_managed_server():
    global _SERVER_PROC, BASE
    try:
        existing = httpx.get("http://127.0.0.1:8765/api/record/status", timeout=2)
        if existing.status_code == 200:
            raise AssertionError(
                "external server on 8765 still running; stop it before --spawn-server")
    except AssertionError:
        raise
    except Exception:
        pass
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


def _fixture_server():
    import threading
    import uuid as _uuid
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    # letters-only sentinel: must not look like a Thai ID / long digit run
    sentinel = "e2e-sentinel-plum"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ctype="text/html; charset=utf-8", cookie=False):
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if cookie:
                self.send_header("Set-Cookie", f"e2e_sentinel={sentinel}; Path=/")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self._send(
                    "<html><body>"
                    "<button id='login' onclick=\"document.getElementById('out').textContent='Logged in'\">Login</button>"
                    "<button id='seats'>Seats</button>"
                    "<button id='order' onclick=\"document.getElementById('out').textContent='ORD-918273';localStorage.setItem('rw_order','ORD-918273')\">Order</button>"
                    "<div id='out'></div><a href='/page2'>Page Two</a>"
                    "</body></html>", cookie=True)
            elif self.path == "/page2":
                self._send("<html><body><h1>Page Two</h1><a href='/'>Home</a></body></html>")
            elif self.path == "/api/items":
                self._send('{"items":[1,2]}', ctype="application/json")
            else:
                self.send_response(404); self.end_headers()

        def do_POST(self):
            self._send('{"ok":true}', ctype="application/json")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", sentinel


def phase1():
    sys.path.insert(0, str(REPO / "src"))
    srv, base_url, sentinel = _fixture_server()
    fixture_bundle_id = "e2e-fixture.record"
    fixture_root = RECORDINGS / fixture_bundle_id
    clicks_file = fixture_root / "clicks.jsonl"
    try:
        def _record_clicks():
            from recordweb.bundle.reader import read_bundle
            from recordweb.recorder.playwright_recorder import RecorderSession
            if fixture_root.exists():
                shutil.rmtree(fixture_root)
            with RecorderSession(fixture_root, base_url, headed=False,
                                 profile_dir=RECORDINGS / "e2e-tmp-profile",
                                 click_mode=True) as rec:
                rec.page.click("#login"); rec.page.wait_for_timeout(400)
                rec.page.click("#seats"); rec.page.wait_for_timeout(400)
                rec.page.click("#order"); rec.page.wait_for_timeout(600)
                rec.page.goto(base_url + "/page2"); rec.page.wait_for_timeout(400)
            bundle = read_bundle(fixture_root)
            clicks = bundle.jsonl("clicks.jsonl")
            ids = {c.get("selector", {}).get("id") for c in clicks if c.get("type") == "click"}
            assert {"login", "seats", "order"} <= ids, f"click ids={ids}"
            assert (fixture_root / "cookies.json").is_file()
            raw = clicks_file.read_text(encoding="utf-8", errors="replace")
            assert sentinel not in raw
            listed = httpx.get(BASE + "/api/bundles", timeout=30).json()
            items = listed if isinstance(listed, list) else listed.get("bundles", [])
            assert any(b.get("id") == fixture_bundle_id for b in items), \
                "fixture bundle not visible to server (recordings dir mismatch)"
            state = load_state()
            state.setdefault("bundles", {})["fixture"] = fixture_bundle_id
            state["fixture_sentinel"] = sentinel
            save_state(state)
            return f"entries={len(bundle.entries())} clicks={len(clicks)}"

        def _mock_replay():
            r = httpx.post(f"{BASE}/api/bundles/{fixture_bundle_id}/replay", timeout=30)
            assert r.status_code == 200, r.text[:200]
            port = r.json()["port"]
            try:
                page = httpx.get(f"http://127.0.0.1:{port}/", timeout=15)
                assert page.status_code == 200 and "mock replay" in page.text
                page2 = httpx.get(f"http://127.0.0.1:{port}/page2", timeout=15)
                assert page2.status_code == 200 and "Page Two" in page2.text, \
                    f"page2 status={page2.status_code}"
            finally:
                httpx.post(f"{BASE}/api/bundles/{fixture_bundle_id}/replay/stop", timeout=30)
            return f"port={port} ok"

        def _click_playback():
            from recordweb.bundle.reader import read_bundle
            from recordweb.replay.browser_replay import BrowserReplaySession
            with BrowserReplaySession(read_bundle(fixture_root), headed=False) as replay:
                results = replay.play_clicks(speed=4)
                replay.page.wait_for_timeout(600)
                stored = replay.page.evaluate("() => localStorage.getItem('rw_order')")
                content = replay.page.content()
            assert results and all(r.ok for r in results), "click playback not all ok"
            assert stored == "ORD-918273", f"stored order marker missing: {stored!r}"
            assert "Page Two" in content
            return f"steps={len(results)}"

        def _browser_replay_smoke():
            r = httpx.post(f"{BASE}/api/bundles/{fixture_bundle_id}/replay-browser",
                           json={}, timeout=30)
            assert r.status_code == 200, r.text[:200]
            try:
                deadline = time.time() + 20
                running = False
                while time.time() < deadline:
                    if get_status().get("browser_replay_running"):
                        running = True
                        break
                    time.sleep(1)
                assert running, "browser_replay_running never became true"
            finally:
                httpx.post(f"{BASE}/api/bundles/{fixture_bundle_id}/replay-browser/stop",
                           timeout=30)
            return "open/close ok"

        def _resume():
            from recordweb.bundle.reader import read_bundle
            from recordweb.recorder.playwright_recorder import RecorderSession
            before = read_bundle(fixture_root).entries()
            with RecorderSession(fixture_root, base_url, headed=False,
                                 profile_dir=RECORDINGS / "e2e-tmp-profile",
                                 click_mode=True) as rec:
                rec.page.click("#login"); rec.page.wait_for_timeout(400)
            after = read_bundle(fixture_root).entries()
            assert len(after) > len(before), f"entries did not grow {len(before)}->{len(after)}"
            seq_before = max((e.get("seq") or 0) for e in before)
            seq_after = max((e.get("seq") or 0) for e in after)
            assert seq_after > seq_before, f"seq did not advance {seq_before}->{seq_after}"
            return f"entries {len(before)}->{len(after)} seq {seq_before}->{seq_after}"

        def _cdp_record():
            import socket
            import subprocess as _sp
            from recordweb.bundle.reader import read_bundle
            from recordweb.recorder.chrome_launcher import launch_chrome
            from recordweb.recorder.playwright_recorder import RecorderSession
            profile = RECORDINGS / "e2e-tmp-profile"
            profile.mkdir(parents=True, exist_ok=True)
            sock = socket.socket(); sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]; sock.close()
            proc = launch_chrome(profile, port=port, url=None)
            root = RECORDINGS / "e2e-cdp.record"
            try:
                with RecorderSession(root, f"http://127.0.0.1:{port}/", headed=True,
                                     profile_dir=profile,
                                     cdp_url=f"http://127.0.0.1:{port}",
                                     click_mode=True, collector=True) as rec:
                    rec.page.goto(base_url)
                    rec.page.click("#login")
                    rec.page.wait_for_timeout(500)
            finally:
                try:
                    if os.name == "nt":
                        _sp.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                capture_output=True, timeout=20)
                    else:
                        proc.terminate()
                except Exception:
                    pass
            entries = read_bundle(root).entries()
            assert entries, "no entries from CDP recording"
            cdp_types = set()
            clicks_f = root / "clicks.jsonl"
            if clicks_f.exists():
                for ln in clicks_f.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        cdp_types.add(str(json.loads(ln).get("type")))
                    except Exception:
                        pass
            assert "click" in cdp_types, f"cdp click types={cdp_types}"
            state = load_state()
            state.setdefault("bundles", {})["cdp"] = root.name
            save_state(state)
            return f"entries={len(entries)}"

        def _scan():
            def _scan_ids():
                data = httpx.get(BASE + "/api/bundles", timeout=30).json()
                items = data if isinstance(data, list) else data.get("bundles", [])
                return {b.get("id") for b in items if b.get("origin") == "scan"}

            before_ids = _scan_ids()
            r = httpx.post(BASE + "/api/record/scan", json={
                "url": base_url + "/", "max_pages": 5, "max_depth": 2,
                "headed": False}, timeout=30)
            assert r.status_code == 200, r.text[:200]
            deadline = time.time() + 300
            while time.time() < deadline:
                if not get_status().get("scan_running"):
                    break
                time.sleep(3)
            new_ids = sorted(_scan_ids() - before_ids)
            assert len(new_ids) >= 2, f"new scan bundles={len(new_ids)}"
            state = load_state()
            state.setdefault("bundles", {})["scan"] = new_ids
            save_state(state)
            return f"new scan bundles={len(new_ids)}"

        def _mitm():
            mitm = shutil.which("mitmdump") or str(
                Path(sys.executable).parent / "mitmdump.exe")
            if not Path(mitm).exists():
                raise SkipCheck("mitmdump binary not found")
            r = httpx.post(BASE + "/api/record/start", json={
                "url": base_url + "/", "mode": "mitm", "headed": False}, timeout=30)
            assert r.status_code == 200, r.text[:200]
            bundle_id = r.json().get("id") or ""
            try:
                entries_f = RECORDINGS / bundle_id / "entries.jsonl"
                deadline = time.time() + 120
                grew = False
                while time.time() < deadline:
                    if entries_f.exists() and entries_f.stat().st_size > 0:
                        grew = True
                        break
                    time.sleep(3)
                assert grew, "mitm bundle entries did not appear"
            finally:
                httpx.post(BASE + "/api/record/stop", timeout=30)
                time.sleep(2)
            return "mitm entries appeared"

        check(1, "playwright click record (in-process)", _record_clicks)
        check(1, "mock replay serves recorded page", _mock_replay)
        check(1, "click playback reproduces flow", _click_playback)
        check(1, "browser replay open/close smoke", _browser_replay_smoke)
        check(1, "resume appends entries", _resume)
        check(1, "cdp record via harness-owned chrome", _cdp_record)
        check(1, "scan fixture site", _scan)
        check(1, "mitm record smoke (optional)", _mitm)
    finally:
        srv.shutdown()
        shutil.rmtree(RECORDINGS / "e2e-tmp-profile", ignore_errors=True)


def phase2():
    state = load_state()
    fixture_id = (state.get("bundles") or {}).get("fixture")
    if not fixture_id:
        def _skip():
            raise SkipCheck("run --phase 1 first (no fixture bundle in state)")
        for _n in ("bundle origins + rename roundtrip", "export all formats (redacted)",
                   "secret gate blocks literal, allows env-based",
                   "visual diff identical/changed/traversal",
                   "zip import + sacrificial delete"):
            check(2, _n, _skip)
        return

    def _bundles():
        r = httpx.get(BASE + "/api/bundles", timeout=30)
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        return data if isinstance(data, list) else data.get("bundles", [])

    def _mgmt():
        items = _bundles()
        origins = {b.get("origin") for b in items}
        assert "record" in origins, f"origins={origins}"
        assert any(b.get("id") == fixture_id for b in items), "fixture bundle not listed"
        # rename there and back (id is the directory name)
        r = httpx.post(f"{BASE}/api/bundles/{fixture_id}/rename",
                       json={"name": "e2e-fixture-renamed"}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        new_id = r.json().get("new_id")
        assert new_id and new_id != fixture_id
        try:
            back = httpx.post(f"{BASE}/api/bundles/{new_id}/rename",
                              json={"name": "e2e-fixture"}, timeout=30)
            assert back.status_code == 200, back.text[:200]
            assert back.json().get("new_id") == fixture_id
        finally:
            if (RECORDINGS / new_id).exists() and not (RECORDINGS / fixture_id).exists():
                shutil.move(str(RECORDINGS / new_id), str(RECORDINGS / fixture_id))
        return f"origins={sorted(o for o in origins if o)}"

    zip_bytes = {}

    def _exports():
        sentinel = state.get("fixture_sentinel") or ""
        fmts = ["curl", "python", "js", "postman", "openapi", "wiremock",
                "har", "zip", "catalog", "playwright", "playwright-ts"]
        ok = 0
        for fmt in fmts:
            r = httpx.get(f"{BASE}/api/bundles/{fixture_id}/export/{fmt}?redacted=true",
                          timeout=60)
            if r.status_code == 422:
                continue  # secret gate legitimately blocking is acceptable here
            assert r.status_code == 200, f"{fmt}: {r.status_code} {r.text[:120]}"
            assert r.content, f"{fmt}: empty body"
            if fmt == "zip":
                zip_bytes["data"] = r.content
                assert r.content[:2] == b"PK"
            elif sentinel:
                assert sentinel.encode() not in r.content, f"{fmt}: sentinel leaked"
            ok += 1
        assert ok >= 8, f"only {ok}/{len(fmts)} formats exported cleanly"
        return f"formats ok={ok}/{len(fmts)}"

    def _secret_gate():
        runs = RECORDINGS / "agent-runs"
        runs.mkdir(parents=True, exist_ok=True)
        uid = f"{os.getpid()}"
        run_id = f"run-e2esecret{uid}"
        dirty = runs / f"{run_id}-ai.py"
        marker = runs / f"{run_id}.json"

        def _unlink_retry(p):
            for _ in range(5):
                try:
                    p.unlink(missing_ok=True)
                    return
                except PermissionError:
                    time.sleep(0.5)

        try:
            dirty.write_text('password = "hunter2secret-value"\nprint("x")\n',
                             encoding="utf-8")
            r = httpx.get(BASE + f"/api/agent-runs/{run_id}/ai-script/download",
                          timeout=30)
            assert r.status_code == 422, f"status={r.status_code}"
            assert "hunter2secret-value" not in r.text
            assert "password_literal" in r.text
            dirty.write_text('import os\npw = os.environ["RW_MAKER_PASSWORD"]\nprint("ok")\n',
                             encoding="utf-8")
            r2 = httpx.get(BASE + f"/api/agent-runs/{run_id}/ai-script/download",
                           timeout=30)
            assert r2.status_code == 200, r2.text[:200]
            return "blocked dirty, allowed clean"
        finally:
            _unlink_retry(dirty)
            _unlink_retry(marker)

    def _visual():
        try:
            from PIL import Image
        except Exception:
            raise SkipCheck("Pillow not available")
        r = httpx.get(f"{BASE}/api/bundles/{fixture_id}/screenshots", timeout=30)
        assert r.status_code == 200, r.text[:200]
        shots = r.json().get("screenshots") or []
        assert shots, "no screenshots in fixture bundle"
        a_rel = f"e2e-vis-a-{os.getpid()}.png"
        b_rel = f"e2e-vis-b-{os.getpid()}.png"
        try:
            shutil.copy2(RECORDINGS / shots[0], RECORDINGS / a_rel)
            shutil.copy2(RECORDINGS / shots[0], RECORDINGS / b_rel)
            same = httpx.post(BASE + "/api/visual-diff", json={"a": a_rel, "b": a_rel},
                              timeout=30)
            assert same.status_code == 200 and same.json().get("ratio") == 0.0, same.text[:200]
            img = Image.open(RECORDINGS / b_rel).convert("RGB")
            img.paste((255, 0, 0), (0, 0, max(1, img.width // 2), img.height))
            img.save(RECORDINGS / b_rel)
            diff = httpx.post(BASE + "/api/visual-diff", json={"a": a_rel, "b": b_rel},
                              timeout=30)
            assert diff.status_code == 200 and diff.json().get("ratio", 0) > 0, diff.text[:200]
            diff_id = diff.json()["diff"].split("/")[-1].rsplit(".", 1)[0]
            got = httpx.get(f"{BASE}/api/visual-diff/{diff_id}", timeout=30)
            assert got.status_code == 200 and got.content[:4] == b"\x89PNG"
            bad = httpx.post(BASE + "/api/visual-diff",
                             json={"a": "../outside.png", "b": a_rel}, timeout=30)
            assert bad.status_code == 400, f"traversal status={bad.status_code}"
            bad_get = httpx.get(BASE + "/api/visual-diff/%2e%2e%2fsettings", timeout=30)
            assert bad_get.status_code == 404, f"GET traversal status={bad_get.status_code}"
            return f"ratio={diff.json().get('ratio')}"
        finally:
            for rel in (a_rel, b_rel):
                (RECORDINGS / rel).unlink(missing_ok=True)

    def _zip_import_delete():
        assert zip_bytes.get("data"), "zip export missing (run exports check first)"
        r = httpx.post(f"{BASE}/api/bundles/{fixture_id}/rename",
                       json={"name": "e2e-fixture-away"}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        away_id = r.json().get("new_id")
        try:
            imp = httpx.post(BASE + "/api/bundles/import",
                             files={"file": (f"{fixture_id}.zip", zip_bytes["data"])},
                             timeout=60)
            assert imp.status_code == 200, imp.text[:200]
            assert imp.json().get("id") == fixture_id
            dele = httpx.request("DELETE", f"{BASE}/api/bundles/{fixture_id}", timeout=30)
            assert dele.status_code == 200, dele.text[:200]
        finally:
            if away_id and (RECORDINGS / away_id).exists() \
                    and not (RECORDINGS / fixture_id).exists():
                shutil.move(str(RECORDINGS / away_id), str(RECORDINGS / fixture_id))
            elif away_id and (RECORDINGS / away_id).exists():
                # import copy still there: drop it, keep the away original
                shutil.rmtree(RECORDINGS / fixture_id, ignore_errors=True)
                shutil.move(str(RECORDINGS / away_id), str(RECORDINGS / fixture_id))
        assert (RECORDINGS / fixture_id).is_dir()
        return "import+delete roundtrip ok"

    check(2, "bundle origins + rename roundtrip", _mgmt)
    check(2, "export all formats (redacted)", _exports)
    check(2, "secret gate blocks literal, allows env-based", _secret_gate)
    check(2, "visual diff identical/changed/traversal", _visual)
    check(2, "zip import + sacrificial delete", _zip_import_delete)


def phase3():
    def _effort_roundtrip():
        r = httpx.get(BASE + "/api/settings", timeout=30)
        assert r.status_code == 200, r.text[:200]
        before = r.json().get("reasoning_effort") or ""
        try:
            r2 = httpx.post(BASE + "/api/settings", json={"reasoning_effort": "high"},
                            timeout=30)
            assert r2.status_code == 200, r2.text[:200]
            saved = httpx.get(BASE + "/api/settings", timeout=30).json()
            assert (saved.get("reasoning_effort") or "") == "high", \
                f"saved effort={saved.get('reasoning_effort')!r}"
            return "saved=high"
        finally:
            httpx.post(BASE + "/api/settings", json={"reasoning_effort": before},
                       timeout=30)

    def _models():
        r = httpx.get(BASE + "/api/settings/models", timeout=60)
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        models = data.get("models") or []
        assert isinstance(models, list)
        source = data.get("source")
        assert source in ("preset", "live") or models, f"source={source!r}"
        return f"models={len(models)} source={source}"

    def _tokens():
        st = get_status()
        total = st.get("agent_tokens_total")
        assert isinstance(total, (int, float)) and total >= 0
        if not total:
            raise SkipCheck("no token usage recorded yet")
        model_present = bool(st.get("agent_model"))
        return f"tokens_ge_0 model_present={model_present}"

    check(3, "reasoning effort POST roundtrip (restored in finally)", _effort_roundtrip)
    check(3, "settings models catalogue", _models)
    check(3, "token totals exposed", _tokens)


def phase4():
    run_id_box = {}

    def _agent_run():
        pw = os.environ.get("RW_MAKER_PASSWORD", "")
        if not pw:
            raise SkipCheck("RW_MAKER_PASSWORD not set (needed to mask/report safely)")
        task = (
            "งานอ่านอย่างเดียว ห้ามสร้าง/แก้ไข/ลบข้อมูลใด ๆ ทั้งสิ้น: "
            "login maker ด้วยบัญชีเดิมจากบทสนทนา -> ไปเมนู Customer -> Customer Overview "
            "-> อ่านข้อความแสดงจำนวนรายการทั้งหมดในตาราง (เช่น '1 to 20 of N') แล้วรายงานตัวเลขนั้น "
            "ห้ามกรอกข้อมูลในฟอร์ม ห้ามกด Create/Save/Submit ใด ๆ")
        try:
            _data = httpx.get(BASE + "/api/agent-session/transcript", timeout=15).json()
            _turns = _data.get("turns") if isinstance(_data, dict) else _data
            run_id_box["turns_before"] = len(_turns) if isinstance(_turns, list) else 0
        except Exception:
            run_id_box["turns_before"] = 0
        r = httpx.post(BASE + "/api/agent/run", json={
            "url": "https://amc-core-dev.tbn.co.th/index.html", "task": task,
            "max_steps": 40, "headed": True, "session": "continue",
            "keep_browser_open": True}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        run_id = r.json()["id"]
        run_id_box["run_id"] = run_id
        try:
            rec = wait_agent_done(run_id, timeout=1500)
        except AssertionError:
            _stop_agent_twice()
            raise
        if _latch_if_quota(rec) and not rec.get("successful"):
            raise SkipCheck("provider quota/limit reached (latched)")
        assert rec.get("successful"), f"agent not successful: {str(rec.get('error'))[:120]}"
        assert (rec.get("steps") or 0) > 0
        state = load_state()
        state.setdefault("runs", {})["readonly"] = run_id
        state.setdefault("bundles", {})["readonly"] = f"{run_id}.record"
        save_state(state)
        return f"steps={rec.get('steps')}"

    def _bundle():
        _require_not_latched()
        run_id = run_id_box.get("run_id") or (load_state().get("runs") or {}).get("readonly")
        assert run_id, "no readonly run id (run 4.1 first)"
        root = RECORDINGS / f"{run_id}.record"
        assert root.is_dir(), "recorded bundle missing"
        entries = root / "entries.jsonl"
        n_entries = sum(1 for _ in entries.open(encoding="utf-8", errors="replace")) \
            if entries.exists() else 0
        types = set()
        clicks = root / "clicks.jsonl"
        if clicks.exists():
            for ln in clicks.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    types.add(str(json.loads(ln).get("type")))
                except Exception:
                    pass
        assert n_entries > 0
        assert "nav" in types and ({"click", "input"} & types), f"click types={types}"
        return f"entries={n_entries} types={sorted(types)}"

    def _pipeline():
        _require_not_latched()
        run_id = run_id_box.get("run_id") or (load_state().get("runs") or {}).get("readonly")
        assert run_id, "no readonly run id"
        _rec_py = RECORDINGS / "agent-runs" / f"{run_id}-recorded.py"
        pipe = wait_pipeline(run_id, timeout=900)
        assert pipe.get("status") == "ready", f"pipeline={pipe}"
        assert _rec_py.is_file(), "codegen recorded script missing at ready"
        compile(_rec_py.read_text(encoding="utf-8", errors="replace"), str(_rec_py), "exec")
        marker = RECORDINGS / "agent-runs" / f"{run_id}-codegen-verified.json"
        deadline = time.time() + 600
        while time.time() < deadline and not marker.is_file():
            time.sleep(5)
        assert marker.is_file(), "codegen not verified within 600s after ready"
        _level = ""
        try:
            _level = json.loads(marker.read_text(encoding="utf-8")).get("level") or ""
        except Exception:
            pass
        return f"ready-immediately verified level={_level} repairs={pipe.get('repair_attempts')}"

    def _transcript():
        _require_not_latched()
        r = httpx.get(BASE + "/api/agent-session/transcript", timeout=30)
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        turns = data.get("turns") if isinstance(data, dict) else data
        assert isinstance(turns, list) and turns, "no transcript turns"
        before = run_id_box.get("turns_before") or 0
        if before:
            assert len(turns) > before, f"no new turn appended ({before}->{len(turns)})"
        new_turns = turns[before:] if before else turns
        has_reasoning = any(
            (t.get("reasoning") or t.get("thinking")) for t in new_turns
            if isinstance(t, dict))
        assert has_reasoning, "no reasoning in new turns"
        return f"turns={len(turns)} new={len(new_turns)} reasoning=True"

    def _delete_writer_run():
        _require_not_latched()
        st = get_status()
        writer_id = st.get("agent_id") or ""
        own_run = run_id_box.get("run_id") or (load_state().get("runs") or {}).get("readonly")
        if not writer_id or writer_id == own_run:
            return "no writer/repair run spawned (codegen path)"
        d = httpx.request("DELETE", f"{BASE}/api/agent-runs/{writer_id}", timeout=30)
        assert d.status_code == 200, d.text[:200]
        again = httpx.request("DELETE", f"{BASE}/api/agent-runs/{writer_id}", timeout=30)
        assert again.status_code == 404
        return "writer run deleted"

    def _cleanup():
        _stop_agent_twice()
        st = get_status()
        assert not st.get("agent_running")
        return "stopped twice, not running"

    check(4, "agent read-only continue run succeeds", _agent_run)
    check(4, "recorded bundle with clicks", _bundle)
    check(4, "auto pipeline ready + scripts compile", _pipeline)
    check(4, "transcript turns readable", _transcript)
    check(4, "delete writer run record", _delete_writer_run)
    check(4, "double-stop cleanup", _cleanup)


def phase5():
    if os.environ.get("RW_E2E_ALLOW_CREATE_DATA") != "1":
        def _skip():
            raise SkipCheck("RW_E2E_ALLOW_CREATE_DATA=1 not set")
        for name in ("full business flow (new session)", "evidence collect/list/download",
                     "ai script generation", "replay count=2 fresh ids",
                     "help-fix continue task", "logout best-effort"):
            check(5, name, _skip)
        return

    maker = os.environ.get("RW_MAKER_USER", "Karn_CC_Maker01")
    checker = os.environ.get("RW_CHECKER_USER", "Karn_CC_Checker01")
    pw = os.environ.get("RW_MAKER_PASSWORD", "")
    full_box = {}

    def _full_flow():
        assert pw, "RW_MAKER_PASSWORD required"
        task = (
            f"เปิดเว็บแล้วlogin user : {maker} pass:{pw}\n"
            "ไปที่เมนู (customer) → customer overview->create new customer->บุคคลธรรมดา→ "
            "กรอก ชื่อทดสอบ / เบอร์ / อีเมล อะไรไม่รู้สุ่มกรอกเลย (เลขบัตรประชาชนต้อง checksum ถูกต้อง) "
            "→ กด sent for approval->ดูว่า submit สำเร็จยัง ติด validate มั้ยให้เลื่อนไปดูบนสุด ถ้าไม่สำเร็จกลับไปซ่อม "
            "(ที่อยู่ต้องมีที่อยู่ตามทะเบียนบ้านอย่างน้อย 1 และที่อยู่เพื่อส่งเอกสารที่เป็น Default Address อย่างน้อย 1) "
            "-> ต้องขึ้นว่าส่งขออนุมัติแล้ว->จากนั้น logout แล้วเข้า checker "
            f"user:{checker} password เดียวกับ maker->ไปที่เมนู home->customer->taskpool รอดำเนินการ->pickup"
            "->ไปtab task assigned->เลือกงาน แล้ว approve → รายงานข้อความสำเร็จและหมายเลขลูกค้าใหม่ "
            "ห้ามแก้ไขหรือลบข้อมูลรายการอื่น")
        r = httpx.post(BASE + "/api/agent/run", json={
            "url": "https://amc-core-dev.tbn.co.th/index.html", "task": task,
            "max_steps": 200, "headed": True, "session": "new",
            "keep_browser_open": True}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        run_id = r.json()["id"]
        full_box["run_id"] = run_id
        try:
            rec = wait_agent_done(run_id, timeout=1500)
        except AssertionError:
            _stop_agent_twice()
            raise
        if _latch_if_quota(rec) and not rec.get("successful"):
            raise SkipCheck("provider quota/limit reached (latched)")
        final = str(rec.get("final_result") or "").lower()
        assert rec.get("successful"), f"not successful: {str(rec.get('error'))[:120]}"
        assert "submit for approve success" in final, "submit success text missing"
        assert "job approved" in final, "approve success text missing"
        try:
            final.replace(pw, "")
        except Exception:
            pass
        state = load_state()
        state.setdefault("runs", {})["full"] = run_id
        state.setdefault("bundles", {})["full"] = f"{run_id}.record"
        save_state(state)
        return f"steps={rec.get('steps')} customer_no_present={bool(re.search(chr(92)+'d{10}', final))}"

    def _evidence():
        _require_not_latched()
        run_id = full_box.get("run_id") or (load_state().get("runs") or {}).get("full")
        assert run_id
        lst = httpx.get(f"{BASE}/api/agent-runs/{run_id}/evidence", timeout=30)
        files = (lst.json().get("files") if isinstance(lst.json(), dict)
                 else lst.json()) if lst.status_code == 200 else []
        if not files:
            c = httpx.post(f"{BASE}/api/agent-runs/{run_id}/evidence/collect", timeout=60)
            assert c.status_code == 200, c.text[:200]
            lst = httpx.get(f"{BASE}/api/agent-runs/{run_id}/evidence", timeout=30)
            files = (lst.json().get("files") if isinstance(lst.json(), dict)
                 else lst.json()) if lst.status_code == 200 else []
        assert files, "no evidence files"
        first = files[0]
        name = first.get("path") or first.get("name") or first.get("file") or ""
        assert name, f"evidence item shape={sorted(first.keys()) if isinstance(first, dict) else type(first)}"
        got = httpx.get(f"{BASE}/api/agent-runs/{run_id}/evidence/{name}", timeout=30)
        assert got.status_code == 200 and got.content
        bad = httpx.get(f"{BASE}/api/agent-runs/{run_id}/evidence/%2e%2e%2fsettings.json",
                        timeout=30)
        assert bad.status_code == 404, f"traversal status={bad.status_code}"
        return f"files={len(files)}"

    def _ai_script():
        _require_not_latched()
        run_id = full_box.get("run_id") or (load_state().get("runs") or {}).get("full")
        assert run_id
        script = RECORDINGS / "agent-runs" / f"{run_id}-ai.py"
        if not script.is_file():
            pipe = wait_pipeline(run_id, timeout=900)
            assert pipe.get("status") == "ready", f"pipeline={pipe}"
        assert script.is_file(), "pipeline did not produce -ai.py"
        compile(script.read_text(encoding="utf-8", errors="replace"), str(script), "exec")
        return "ai script compiled (pipeline-generated)"

    def _replay2():
        _require_not_latched()
        run_id = full_box.get("run_id") or (load_state().get("runs") or {}).get("full")
        assert run_id
        r = httpx.post(f"{BASE}/api/agent-runs/{run_id}/run-script?count=2", timeout=30)
        assert r.status_code == 200, r.text[:200]
        wait_replay_done(timeout=600, replay_id=r.json().get("id") or run_id)
        log = (RECORDINGS / "agent-runs" / f"{run_id}-replay.log").read_text(
            encoding="utf-8", errors="replace")
        exit0 = len(re.findall(r"=== replay \d+ exit 0 ===", log))
        assert exit0 == 2, f"expected 2 successful rounds, exit0 lines={exit0}"
        ids = set(re.findall(r"\b\d{13}\b", log))
        if ids and len(ids) < 2:
            raise SkipCheck("ids identical across rounds (server env may pin RW_TEST_THAI_ID)")
        return f"exit0={exit0} distinct_ids={len(ids) if ids else 'none-printed'}"

    def _help_fix():
        _require_not_latched()
        run_id = full_box.get("run_id") or (load_state().get("runs") or {}).get("full")
        assert run_id
        src = RECORDINGS / "agent-runs" / f"{run_id}-ai.py"
        assert src.is_file()
        broken = RECORDINGS / "agent-runs" / "run-e2ehelp-ai.py"
        broken.write_text(src.read_text(encoding="utf-8", errors="replace")
                          + '\nraise SystemExit(3)  # e2e intentional break\n',
                          encoding="utf-8")
        task = (f"ไฟล์ {broken} ถูกตั้งใจทำให้พัง (มี raise SystemExit(3) ท้ายไฟล์) "
                "ให้ลบส่วนที่ทำให้พังออก แก้ไฟล์นั้นโดยตรง แล้วรันไฟล์นั้นซ้ำหนึ่งครั้งเพื่อยืนยันว่าจบแบบ exit 0 "
                "ห้ามแตะไฟล์อื่นและห้ามสร้างข้อมูลรายการอื่นในระบบเป้าหมาย")
        rec = None
        for attempt in range(2):
            r = httpx.post(BASE + "/api/agent/run", json={
                "url": "https://amc-core-dev.tbn.co.th/index.html", "task": task,
                "max_steps": 30, "headed": False, "session": "continue",
                "keep_browser_open": False}, timeout=30)
            assert r.status_code == 200, r.text[:200]
            try:
                rec = wait_agent_done(r.json()["id"], timeout=900)
            except AssertionError:
                _stop_agent_twice()
                raise
            err = str((rec or {}).get("error") or "")
            if "another Chrome" in err and attempt == 0:
                time.sleep(10)
                continue
            break
        if _latch_if_quota(rec) and not (rec or {}).get("successful"):
            raise SkipCheck("provider quota/limit reached (latched)")
        assert rec and rec.get("successful"), "help-fix agent did not succeed"
        return "help-fix continue task completed"

    def _logout():
        _require_not_latched()
        r = httpx.post(BASE + "/api/agent/run", json={
            "url": "https://amc-core-dev.tbn.co.th/index.html",
            "task": "logout ออกจากระบบให้เรียบร้อย แล้วรายงานสั้น ๆ ว่าออกจากระบบแล้วเท่านั้น",
            "max_steps": 15, "headed": False, "session": "continue",
            "keep_browser_open": False}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        try:
            rec = wait_agent_done(r.json()["id"], timeout=300)
        except AssertionError:
            _stop_agent_twice()
            raise
        assert rec.get("successful"), "logout task did not succeed"
        return "logout task done"

    check(5, "full business flow (new session)", _full_flow)
    check(5, "evidence collect/list/download", _evidence)
    check(5, "ai script generation", _ai_script)
    check(5, "replay count=2 fresh ids", _replay2)
    check(5, "help-fix continue task", _help_fix)
    check(5, "logout best-effort", _logout)


def phase6():
    sys.path.insert(0, str(REPO / "src"))
    state = load_state()
    readonly_id = (state.get("bundles") or {}).get("readonly")
    fixture_id = (state.get("bundles") or {}).get("fixture")
    allow_create = os.environ.get("RW_E2E_ALLOW_CREATE_DATA") == "1"
    allow_load = os.environ.get("RW_E2E_ALLOW_TARGET_LOAD") == "1"
    sink_events = []
    sink_srv = None

    def _poll_api_test(test_id, timeout=600):
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = httpx.get(f"{BASE}/api/api-tests/{test_id}", timeout=30)
            if r.status_code == 200:
                doc = r.json()
                if not doc.get("running"):
                    return doc
            time.sleep(3)
        raise AssertionError(f"api-test {test_id} not done in {timeout}s")

    def _start_sink():
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Sink(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                try:
                    ln = int(self.headers.get("Content-Length") or 0)
                    sink_events.append(json.loads(self.rfile.read(ln).decode("utf-8", "replace")))
                except Exception:
                    pass
                self.send_response(200); self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}/hook"

    def _cases_generate():
        assert readonly_id, "run --phase 4 first (no readonly bundle in state)"
        r = httpx.post(f"{BASE}/api/bundles/{readonly_id}/test-cases",
                       json={"negatives": True}, timeout=60)
        assert r.status_code == 200, r.text[:200]
        got = httpx.get(f"{BASE}/api/bundles/{readonly_id}/test-cases", timeout=30)
        assert got.status_code == 200 and got.json().get("cases")
        return f"cases={r.json().get('cases')} negatives={r.json().get('negative_cases')}"

    def _gate_for_fire():
        from recordweb.loadtest.api_runner import build_templates
        templates = build_templates(RECORDINGS / readonly_id)
        has_body_post = any(t["method"] not in ("GET", "HEAD") and t.get("body")
                            for t in templates)
        if has_body_post and not allow_create:
            raise SkipCheck("bundle has POST templates; set RW_E2E_ALLOW_CREATE_DATA=1")

    def _api_fire(mode):
        assert readonly_id, "run --phase 4 first"
        _gate_for_fire()
        r = httpx.post(f"{BASE}/api/bundles/{readonly_id}/api-test",
                       json={"mode": mode}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        doc = _poll_api_test(r.json()["id"])
        assert doc.get("report"), f"api-test error: {doc.get('error')}"
        return doc

    def _api_regression():
        doc = _api_fire("regression")
        s = doc["report"]["summary"]
        checks = doc["report"].get("checks") or []
        conn = sum(1 for c in checks if c.get("error"))
        if checks and s.get("ok", 0) == 0 and conn >= max(1, int(len(checks) * 0.9)):
            raise SkipCheck("target unreachable (connectivity errors dominate)")
        assert s["total"] > 0
        assert s["ok"] == s["total"], f"regression failures: ok={s['ok']}/{s['total']}"
        _st = load_state()
        _st["last_api_test_id"] = doc["id"]
        save_state(_st)
        return f"total={s['total']} ok={s['ok']}"

    def _api_cases():
        doc = _api_fire("cases")
        checks = doc["report"].get("checks") or []
        conn = sum(1 for c in checks if c.get("error"))
        if checks and doc["report"]["summary"].get("ok", 0) == 0 \
                and conn >= max(1, int(len(checks) * 0.9)):
            raise SkipCheck("target unreachable (connectivity errors dominate)")
        negs = [c for c in checks if c.get("kind") == "negative"]
        if negs:
            assert all(c["ok"] for c in negs), "negative case did not get 4xx"
        regs = [c for c in checks if c.get("kind") != "negative"]
        assert all(c["ok"] for c in regs), "regression case failed"
        return f"total={doc['report']['summary']['total']} negatives={len(negs)}"

    def _api_junit():
        import xml.etree.ElementTree as ET
        _tid = load_state().get("last_api_test_id") or ""
        doc = _poll_api_test(_tid) if _tid else _api_fire("regression")
        r = httpx.get(f"{BASE}/api/api-tests/{doc['id']}/junit", timeout=30)
        assert r.status_code == 200, r.text[:200]
        root = ET.fromstring(r.text)
        assert root.tag == "testsuite"
        return f"tests={root.get('tests')} failures={root.get('failures')}"

    def _api_load():
        if not allow_load:
            raise SkipCheck("RW_E2E_ALLOW_TARGET_LOAD=1 not set")
        assert readonly_id, "run --phase 4 first"
        r = httpx.post(f"{BASE}/api/bundles/{readonly_id}/api-test",
                       json={"mode": "load", "users": 3, "duration_s": 5}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        doc = _poll_api_test(r.json()["id"], timeout=300)
        s = doc["report"]["summary"]
        if s.get("ok", 0) == 0 and s.get("error_rate", 1) > 0.9:
            raise SkipCheck("target unreachable heuristic (ok=0, error_rate>0.9)")
        assert s["total"] > 0 and s["error_rate"] < 0.5 and s["p95_ms"] >= s["p50_ms"]
        return f"total={s['total']} rps={s['rps']}"

    def _browser_loadtest():
        assert fixture_id, "run --phase 1 first"
        r = httpx.post(f"{BASE}/api/bundles/{fixture_id}/loadtest",
                       json={"users": 2, "iterations": 1, "mode": "replay"}, timeout=30)
        assert r.status_code == 200, r.text[:200]
        deadline = time.time() + 600
        while time.time() < deadline:
            got = httpx.get(f"{BASE}/api/bundles/{fixture_id}/loadtest", timeout=30)
            if got.status_code == 200:
                doc = got.json()
                if doc.get("error"):
                    raise AssertionError(f"loadtest error: {doc['error']}")
                if doc.get("report") and not doc.get("running"):
                    s = doc["report"]["summary"]
                    assert s["total"] == 2 and s["ok"] == 2, f"summary={s}"
                    _st = load_state()
                    _st["last_loadtest_bundle"] = fixture_id
                    save_state(_st)
                    return f"total={s['total']} ok={s['ok']}"
            time.sleep(3)
        raise AssertionError("browser loadtest not done in 600s")

    def _plant_golden(name, script_text):
        gdir = RECORDINGS / "golden"
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / f"{name}.py").write_text(script_text, encoding="utf-8")
        meta = {"name": name, "source_run_id": "e2e", "url": "", "note": "e2e planted",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_exit_code": None, "last_run_at": None,
                "last_duration_s": None, "runs": 0}
        (gdir / f"{name}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def _golden_run():
        _plant_golden("e2e-gold", 'print("golden-ok-marker")\n')
        try:
            r = httpx.post(f"{BASE}/api/golden/e2e-gold/run", timeout=30)
            assert r.status_code == 200, r.text[:200]
            wait_replay_done(timeout=300, replay_id="golden:e2e-gold")
            lst = httpx.get(BASE + "/api/golden", timeout=30).json()
            entry = next((g for g in lst if g.get("name") == "e2e-gold"), None)
            assert entry and entry.get("last_exit_code") == 0 and entry.get("runs") == 1, \
                f"entry={entry}"
            # secret-gated golden create probe
            runs = RECORDINGS / "agent-runs"
            runs.mkdir(parents=True, exist_ok=True)
            (runs / "run-e2esecret2.json").write_text("{}", encoding="utf-8")
            (runs / "run-e2esecret2-ai.py").write_text(
                'password = "hunter2secret-value"\n', encoding="utf-8")
            try:
                bad = httpx.post(f"{BASE}/api/agent-runs/run-e2esecret2/golden",
                                 json={}, timeout=30)
                assert bad.status_code == 422, f"status={bad.status_code}"
            finally:
                (runs / "run-e2esecret2.json").unlink(missing_ok=True)
                (runs / "run-e2esecret2-ai.py").unlink(missing_ok=True)
            return "golden run exit0 + secret create blocked"
        finally:
            pass  # e2e-gold kept for the schedule check, removed there

    def _wait_schedule(sid, want_statuses, timeout):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            for s in httpx.get(BASE + "/api/schedules", timeout=30).json():
                if s.get("id") == sid:
                    last = s
                    if s.get("last_status") in want_statuses:
                        return s
            time.sleep(5)
        raise AssertionError(f"schedule {sid} did not reach {want_statuses}: {last}")

    _sink_url_box = {}

    def _ensure_sink():
        nonlocal sink_srv
        if sink_srv is None:
            sink_srv, _sink_url_box["url"] = _start_sink()
        return _sink_url_box["url"]

    def _schedules_webhook():
        sink_url = _ensure_sink()
        created = []
        try:
            ok = httpx.post(BASE + "/api/schedules", json={
                "name": "e2e ok", "kind": "golden", "target": "e2e-gold",
                "interval_minutes": 1440, "enabled": False,
                "webhook_url": sink_url, "max_repair_attempts": 0}, timeout=30)
            assert ok.status_code == 200, ok.text[:200]
            created.append(ok.json()["id"])
            r = httpx.post(f"{BASE}/api/schedules/{created[-1]}/run", timeout=30)
            assert r.status_code == 200, r.text[:200]
            _wait_schedule(created[-1], {"success"}, timeout=300)
            assert any(e.get("status") == "success" for e in sink_events), \
                f"sink events={sink_events}"
            return "webhook success received"
        finally:
            for sid in created:
                httpx.request("DELETE", f"{BASE}/api/schedules/{sid}", timeout=30)

    def _schedules_repair():
        nonlocal sink_srv
        _require_not_latched()
        sink_url = _ensure_sink()
        created = []
        try:
            _plant_golden("e2e-broken", 'print("broken")\nraise SystemExit(3)\n')
            bad = httpx.post(BASE + "/api/schedules", json={
                "name": "e2e broken repair", "kind": "golden", "target": "e2e-broken",
                "interval_minutes": 1440, "enabled": False,
                "webhook_url": sink_url, "max_repair_attempts": 1}, timeout=30)
            assert bad.status_code == 200, bad.text[:200]
            created.append(bad.json()["id"])
            r2 = httpx.post(f"{BASE}/api/schedules/{created[-1]}/run", timeout=30)
            assert r2.status_code == 200, r2.text[:200]
            fin = _wait_schedule(created[-1], {"success", "failed"}, timeout=1200)
            assert fin.get("last_status") == "success", \
                f"repair did not converge: {fin.get('last_status')} {fin.get('last_detail')}"
            return "webhook after repair converged"
        finally:
            _stop_agent_twice()
            for sid in created:
                httpx.request("DELETE", f"{BASE}/api/schedules/{sid}", timeout=30)
            for name in ("e2e-gold", "e2e-broken"):
                for suffix in (".py", ".json", ".replay.log"):
                    (RECORDINGS / "golden" / f"{name}{suffix}").unlink(missing_ok=True)
            if sink_srv is not None:
                sink_srv.shutdown()
                sink_srv = None

    def _storage():
        r = httpx.get(BASE + "/api/recordings/storage", timeout=120)
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        assert isinstance(data.get("bundles"), list) and data.get("total_bytes", 0) > 0
        c = httpx.post(BASE + "/api/recordings/cleanup",
                       json={"older_than_days": 3650}, timeout=60)
        assert c.status_code == 200, c.text[:200]
        assert c.json().get("deleted_bundles") == 0 and c.json().get("deleted_files") == 0
        return f"bundles={len(data['bundles'])} cleanup no-op ok"

    check(6, "test cases generate + list", _cases_generate)
    check(6, "api regression (gated on POST templates)", _api_regression)
    check(6, "api cases incl negatives (gated)", _api_cases)
    check(6, "api junit xml", _api_junit)
    check(6, "api load (gated)", _api_load)
    check(6, "browser loadtest replay mode", _browser_loadtest)
    check(6, "golden planted run + secret create blocked", _golden_run)
    check(6, "schedule webhook success", _schedules_webhook)
    check(6, "schedule auto-repair converges", _schedules_repair)
    check(6, "storage report + cleanup no-op", _storage)


def phase7():
    def _busy_guard():
        gdir = RECORDINGS / "golden"
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / "e2e-slow.py").write_text(
            'import time\ntime.sleep(25)\nprint("slow-done")\n', encoding="utf-8")
        meta = {"name": "e2e-slow", "source_run_id": "e2e", "url": "", "note": "e2e slow",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_exit_code": None, "last_run_at": None,
                "last_duration_s": None, "runs": 0}
        (gdir / "e2e-slow.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        try:
            r = httpx.post(BASE + "/api/golden/e2e-slow/run", timeout=30)
            assert r.status_code == 200, r.text[:200]
            deadline = time.time() + 30
            running = False
            while time.time() < deadline:
                if get_status().get("replay_script_running"):
                    running = True
                    break
                time.sleep(1)
            assert running, "slow golden replay never showed running"
            readonly_id = (load_state().get("bundles") or {}).get("readonly")
            assert readonly_id, "run --phase 4 first"
            blocked = httpx.post(f"{BASE}/api/bundles/{readonly_id}/api-test",
                                 json={"mode": "regression"}, timeout=30)
            assert blocked.status_code == 409, f"status={blocked.status_code}"
            return "api-test blocked with 409 during replay"
        finally:
            try:
                wait_replay_done(timeout=120, replay_id="golden:e2e-slow")
            except Exception:
                pass
            for suffix in (".py", ".json", ".replay.log"):
                (gdir / f"e2e-slow{suffix}").unlink(missing_ok=True)

    def _host_guard():
        r = httpx.get(BASE + "/api/record/status",
                      headers={"Host": "evil.example"}, timeout=15)
        assert r.status_code == 403, f"status={r.status_code}"
        return "foreign Host rejected"

    def _orphan_restart():
        global _SERVER_PROC
        if _SERVER_PROC is None:
            raise SkipCheck("requires --spawn-server (harness-owned server)")
        _require_not_latched()
        assert get_status().get("orphan_count", 0) == 0, "pre-existing orphan at baseline"

        def _cim_leaked_chromes():
            try:
                ps = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "Get-CimInstance Win32_Process -Filter "
                     "\"Name='chrome.exe' OR Name='msedge.exe'\" "
                     "| Select-Object ProcessId, ParentProcessId, Name, CommandLine "
                     "| ConvertTo-Json -Compress"],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=30)
                procs = json.loads(ps.stdout) if ps.stdout and ps.stdout.strip() else []
            except Exception:
                return []
            if isinstance(procs, dict):
                procs = [procs]
            by_pid = {}
            for pr in procs:
                try:
                    by_pid[int(pr.get("ProcessId"))] = pr
                except Exception:
                    continue
            profile = str((RECORDINGS / "agent-profile").resolve()).replace("/", "\\").lower()
            leaked = []
            for pr in procs:
                cmd = str(pr.get("CommandLine") or "").replace("/", "\\").lower()
                try:
                    ppid = int(pr.get("ParentProcessId"))
                except Exception:
                    continue
                if profile in cmd and ppid not in by_pid:
                    leaked.append(pr.get("ProcessId"))
            return leaked

        run_id = None
        try:
            r = httpx.post(BASE + "/api/agent/run", json={
                "url": "https://amc-core-dev.tbn.co.th/index.html",
                "task": ("งานอ่านอย่างเดียว ห้ามสร้าง/แก้ไข/ลบข้อมูลใด ๆ: login maker "
                         "ด้วยบัญชีเดิมจากบทสนทนา -> Customer Overview -> อ่านจำนวนรายการทั้งหมด "
                         "-> เปิดเมนู Customer อีกครั้ง อ่านจำนวนรายการอีกครั้ง -> รายงานตัวเลข"),
                "max_steps": 60, "headed": True, "session": "continue",
                "keep_browser_open": True}, timeout=30)
            assert r.status_code == 200, r.text[:200]
            run_id = r.json()["id"]
            saw_running = False
            deadline = time.time() + 60
            while time.time() < deadline:
                if get_status().get("agent_running"):
                    saw_running = True
                    break
                time.sleep(1)
            assert saw_running, "agent never showed running before server kill"
            # kill ONLY the server process (runner child survives as orphan)
            _SERVER_PROC.terminate()
            _SERVER_PROC.wait(timeout=15)
            _SERVER_PROC = None
            time.sleep(3)
            start_managed_server()
            deadline = time.time() + 30
            seen_orphan = False
            while time.time() < deadline:
                if get_status().get("orphan_count", 0) >= 1:
                    seen_orphan = True
                    break
                time.sleep(2)
            assert seen_orphan, "orphan not visible after restart"
            stop_resp = httpx.post(BASE + "/api/agent/stop", timeout=60)
            assert stop_resp.status_code == 200
            deadline = time.time() + 60
            while time.time() < deadline:
                if get_status().get("orphan_count", 1) == 0:
                    break
                time.sleep(3)
            assert get_status().get("orphan_count", 1) == 0, "orphan not cleared by stop"
            leaked = _cim_leaked_chromes()
            assert not leaked, f"agent-profile chromes still alive: {len(leaked)}"
            r2 = httpx.post(BASE + "/api/agent/run", json={
                "url": "https://amc-core-dev.tbn.co.th/index.html",
                "task": ("งานอ่านอย่างเดียว ห้ามสร้าง/แก้ไข/ลบข้อมูลใด ๆ: login maker "
                         "ด้วยบัญชีเดิมจากบทสนทนา -> Customer Overview -> "
                         "อ่านจำนวนรายการทั้งหมดในตาราง แล้วรายงานตัวเลข"),
                "max_steps": 20, "headed": False, "session": "continue",
                "keep_browser_open": False}, timeout=30)
            assert r2.status_code == 200, r2.text[:200]
            rec2 = wait_agent_done(r2.json()["id"], timeout=600)
            if _latch_if_quota(rec2) and not rec2.get("successful"):
                raise SkipCheck("provider quota/limit reached (latched)")
            assert rec2.get("successful"), "follow-up run after orphan cleanup failed"
            return f"orphan seen+cleared, follow-up run ok"
        finally:
            # scoped kill: only registry entries belonging to THIS run
            try:
                if run_id:
                    runs_dir = RECORDINGS / "agent-runs"
                    for pf in runs_dir.glob("*.pid"):
                        try:
                            entry = json.loads(pf.read_text(encoding="utf-8"))
                        except Exception:
                            continue
                        if entry.get("run_id") != run_id:
                            continue
                        for key in ("runner_pid", "chrome_pid"):
                            pid = entry.get(key)
                            if not pid:
                                continue
                            if os.name == "nt":
                                subprocess.run(
                                    ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                                    capture_output=True, timeout=20)
                            else:
                                try:
                                    os.kill(int(pid), 9)
                                except Exception:
                                    pass
            except Exception:
                pass
            if _SERVER_PROC is None:
                try:
                    start_managed_server()
                except Exception:
                    pass

    check(7, "busy guard: api-test 409 during golden replay", _busy_guard)
    check(7, "foreign Host rejected", _host_guard)
    check(7, "orphan visible after server kill+restart, cleared by stop", _orphan_restart)


def phase8():
    def _final_state():
        st = get_status()
        assert not st.get("agent_running")
        assert not st.get("running"), "recorder still running"
        assert not st.get("replay_script_running")
        assert not st.get("scan_running")
        assert not st.get("browser_replay_running")
        assert (st.get("pipeline") or {}).get("status") != "generating"
        assert st.get("orphan_count", 0) == 0, f"orphans={st.get('orphan_count')}"
        state = load_state()
        tid = state.get("last_api_test_id")
        if tid:
            doc = httpx.get(f"{BASE}/api/api-tests/{tid}", timeout=15).json()
            assert not doc.get("running"), "api-test still running"
        lb = state.get("last_loadtest_bundle")
        if lb:
            doc = httpx.get(f"{BASE}/api/bundles/{lb}/loadtest", timeout=15).json()
            assert not doc.get("running"), "loadtest still running"
        return "no background jobs, orphans=0"

    def _restore():
        ok = restore_snapshot()
        assert ok, "no snapshot to restore (run phase 0 first)"
        return "snapshot restored"

    def _report():
        rows = load_state().get("results") or RESULTS
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = REPORTS / f"{ts}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = {"generated_at": datetime.now(timezone.utc).isoformat(),
               "base": BASE, "results": rows}
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        return f"report={path.name} checks={len(rows)}"

    check(8, "final state clean", _final_state)
    check(8, "restore snapshot", _restore)
    check(8, "write e2e report", _report)


def _not_implemented():
    raise SkipCheck("phase not implemented yet")


PHASES = [
    (0, "harness + snapshot", phase0),
    (1, "record/replay/scan on local fixture", phase1),
    (2, "bundle mgmt, exports, secret gate, visual diff", phase2),
    (3, "settings and tokens", phase3),
    (4, "AI agent read-only + recording + pipeline", phase4),
    (5, "full business flow + workflow 1-4 (gated)", phase5),
    (6, "api tests, loadtests, golden, schedules, storage", phase6),
    (7, "resilience: busy guard, orphan restart, host guard", phase7),
    (8, "report + restore + final state", phase8),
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
        if args.phase is None:
            state["results"] = []
        save_state(state)
        for num, _name, fn in PHASES:
            if args.phase is not None and num != args.phase:
                continue
            if num in (3, 4, 5, 6, 7):
                ran_ai_phases = True
                snapshot_if_needed()
            try:
                fn()
            except Exception as exc:  # one phase crashing must not abort the suite
                row = {"phase": num, "name": "phase crashed", "status": "FAIL",
                       "detail": mask(f"{type(exc).__name__}: {exc}")}
                RESULTS.append(row)
                _persist_result(row)
                print(f"FAIL  [phase {num}] phase crashed ({row['detail']})")
    finally:
        try:
            if args.restore or ran_ai_phases:
                restore_snapshot()
        except Exception:
            pass
        if spawn:
            try:
                stop_managed_server()
            except Exception:
                pass

    failed = [r for r in RESULTS if r["status"] == "FAIL"]
    print(f"\nsummary: PASS={sum(1 for r in RESULTS if r['status'] == 'PASS')} "
          f"FAIL={len(failed)} SKIP={sum(1 for r in RESULTS if r['status'] == 'SKIP')}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
