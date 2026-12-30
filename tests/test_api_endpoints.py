import json
import time

from fastapi.testclient import TestClient

from recordweb.server import app as server_app
from recordweb.server.app import create_app
from test_api_runner import _make_bundle


def _poll_until(client, pred, timeout=20):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = pred(client)
        if last:
            return last
        time.sleep(0.3)
    return last


def test_test_cases_generate_and_get(tmp_path):
    root = _make_bundle(tmp_path)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/api.record/test-cases", json={"negatives": True})
    assert r.status_code == 200, r.text
    assert r.json()["cases"] >= 2
    got = client.get("/api/bundles/api.record/test-cases")
    assert got.status_code == 200
    doc = got.json()
    assert any(c["kind"] == "negative" for c in doc["cases"])
    assert len(doc["datasets"]) == 3
    assert (root.parent / "test-cases" / "api.record" / "cases.json").is_file()


def test_api_test_start_and_junit(tmp_path, monkeypatch):
    _make_bundle(tmp_path)
    fake_report = {"mode": "regression",
                   "summary": {"total": 1, "ok": 1, "error_rate": 0.0,
                               "status_counts": {"200": 1},
                               "p50_ms": 1.0, "p95_ms": 1.0, "p99_ms": 1.0,
                               "rps": 10.0, "duration_s": 0.1},
                   "checks": [{"case_id": "req-1", "kind": "regression",
                               "method": "GET", "path": "/api/items",
                               "status": 200, "expected_status": 200,
                               "ok": True, "ms": 1.0, "error": None}]}
    monkeypatch.setattr(server_app, "run_api_checks", lambda *a, **k: fake_report)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/api.record/api-test", json={"mode": "regression"})
    assert r.status_code == 200, r.text
    test_id = r.json()["id"]

    def done(c):
        d = c.get(f"/api/api-tests/{test_id}").json()
        return d if d.get("report") else None

    got = _poll_until(client, done)
    assert got is not None
    assert got["report"]["summary"]["ok"] == 1
    j = client.get(f"/api/api-tests/{test_id}/junit")
    assert j.status_code == 200
    assert "<testsuite" in j.text


def test_visual_diff_endpoint_and_traversal(tmp_path):
    from PIL import Image

    shots = tmp_path / "run-v.record" / "screenshots"
    shots.mkdir(parents=True)
    Image.new("RGB", (8, 8), (0, 0, 0)).save(shots / "a.png")
    Image.new("RGB", (8, 8), (255, 255, 255)).save(shots / "b.png")
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/visual-diff", json={
        "a": "run-v.record/screenshots/a.png",
        "b": "run-v.record/screenshots/b.png"})
    assert r.status_code == 200, r.text
    assert r.json()["ratio"] == 1.0
    bad = client.post("/api/visual-diff", json={"a": "../secret.png", "b": "x.png"})
    assert bad.status_code == 400


def test_loadtest_endpoint_with_fake_runner(tmp_path, monkeypatch):
    _make_bundle(tmp_path)
    fake = {"summary": {"total": 2, "ok": 2, "error_rate": 0.0,
                        "p50_ms": 5.0, "p95_ms": 9.0, "p99_ms": 9.0,
                        "rps": 3.0, "duration_s": 0.7},
            "iterations": []}
    monkeypatch.setattr(server_app, "run_loadtest", lambda *a, **k: fake)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/api.record/loadtest",
                    json={"users": 2, "iterations": 1, "mode": "replay"})
    assert r.status_code == 200, r.text

    def done(c):
        d = c.get("/api/bundles/api.record/loadtest").json()
        return d if d.get("report") else None

    got = _poll_until(client, done)
    assert got is not None
    assert got["report"]["summary"]["total"] == 2


def _setup_golden(client, tmp_path, script_text):
    runs = tmp_path / "agent-runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "run-g1.json").write_text(json.dumps(
        {"successful": True, "url": "https://shop.test/", "steps": 1}), encoding="utf-8")
    (runs / "run-g1-ai.py").write_text(script_text, encoding="utf-8")
    r = client.post("/api/agent-runs/run-g1/golden", json={})
    assert r.status_code == 200, r.text


def test_schedule_crud_and_manual_golden_run(tmp_path):
    client = TestClient(create_app(tmp_path))
    _setup_golden(client, tmp_path, 'print("sched-ok-marker")\n')
    r = client.post("/api/schedules", json={
        "name": "nightly", "kind": "golden", "target": "run-g1",
        "interval_minutes": 1440, "enabled": True, "max_repair_attempts": 0})
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert client.post(f"/api/schedules/{sid}/run").status_code == 200

    def done(c):
        for s in c.get("/api/schedules").json():
            if s["id"] == sid and s.get("last_status") == "success":
                return s
        return None

    got = _poll_until(client, done)
    assert got is not None
    assert client.delete(f"/api/schedules/{sid}").status_code == 200
    assert client.get("/api/schedules").json() == []


def test_schedule_failure_notifies_webhook(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path))
    _setup_golden(client, tmp_path, 'print("boom")\nraise SystemExit(3)\n')
    sent = []

    class _Resp:
        status_code = 200

    def fake_post(url, json=None, timeout=None):
        sent.append((url, json))
        return _Resp()

    monkeypatch.setattr(server_app.httpx, "post", fake_post)
    r = client.post("/api/schedules", json={
        "name": "failer", "kind": "golden", "target": "run-g1",
        "interval_minutes": 60, "enabled": True, "max_repair_attempts": 0,
        "webhook_url": "https://hooks.test/abc"})
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert client.post(f"/api/schedules/{sid}/run").status_code == 200

    def done(c):
        for s in c.get("/api/schedules").json():
            if s["id"] == sid and s.get("last_status") == "failed":
                return s
        return None

    assert _poll_until(client, done) is not None
    assert sent and sent[-1][0] == "https://hooks.test/abc"
    assert sent[-1][1]["status"] == "failed"
    assert sent[-1][1]["exit_code"] == 3


def test_schedule_golden_failure_never_spawns_agent_repair(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path))
    _setup_golden(client, tmp_path, 'raise SystemExit(3)\n')
    spawned = []

    class _FakeProc:
        def poll(self):
            return 0

    def fake_spawn(*a, **k):
        spawned.append((a, k))
        return _FakeProc()

    monkeypatch.setattr(server_app, "_spawn_agent", fake_spawn)
    r = client.post("/api/schedules", json={
        "name": "no-agent-repair", "kind": "golden", "target": "run-g1",
        "interval_minutes": 60, "enabled": True, "max_repair_attempts": 2})
    assert r.status_code == 200, r.text
    # auto agent repair is banned: stored attempts are forced to zero
    assert r.json()["max_repair_attempts"] == 0
    sid = r.json()["id"]
    assert client.post(f"/api/schedules/{sid}/run").status_code == 200

    def done(c):
        for s in c.get("/api/schedules").json():
            if s["id"] == sid and s.get("last_status") == "failed":
                return s
        return None

    assert _poll_until(client, done) is not None
    assert spawned == []


def test_api_test_defaults_align_with_ui_buttons(tmp_path, monkeypatch):
    _make_bundle(tmp_path)
    seen = {}

    def fake_run(*a, **k):
        seen.update(k)
        return {"summary": {"total": 0, "ok": 0}, "checks": []}

    monkeypatch.setattr(server_app, "run_api_checks", fake_run)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/bundles/api.record/api-test", json={"mode": "load"})
    assert r.status_code == 200, r.text
    test_id = r.json()["id"]

    def done(c):
        d = c.get(f"/api/api-tests/{test_id}").json()
        return d if not d.get("running") else None

    assert _poll_until(client, done) is not None
    assert seen["users"] == 5
    assert seen["duration_s"] == 15


def test_ui_groups_schedule_form_and_pipeline_line(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    for element_id in ("pipeline-status", "sched-name", "sched-interval",
                       "sched-webhook", "sched-repair", "sched-create",
                       "sched-golden", "schedules-list"):
        assert f'id="{element_id}"' in html, element_id
    js = client.get("/static/app.js").text
    for label in ("ส่งออกไฟล์", "ทดสอบ API", "โหลดแบบเล่นหน้าเว็บ",
                  "รัน test cases", "เทียบภาพล่าสุด"):
        assert label in js, label


def test_screenshots_list_and_visual_diff_download(tmp_path):
    from PIL import Image

    root = _make_bundle(tmp_path)
    shots = root / "screenshots"
    shots.mkdir(exist_ok=True)
    Image.new("RGB", (8, 8), (0, 0, 0)).save(shots / "a.png")
    Image.new("RGB", (8, 8), (255, 255, 255)).save(shots / "b.png")
    client = TestClient(create_app(tmp_path))
    r = client.get("/api/bundles/api.record/screenshots")
    assert r.status_code == 200, r.text
    items = r.json()["screenshots"]
    assert len(items) == 2
    d = client.post("/api/visual-diff", json={"a": items[0], "b": items[1]})
    assert d.status_code == 200, d.text
    diff_id = d.json()["diff"].split("/")[-1].rsplit(".", 1)[0]
    img = client.get(f"/api/visual-diff/{diff_id}")
    assert img.status_code == 200
    assert img.content[:4] == b"\x89PNG"
