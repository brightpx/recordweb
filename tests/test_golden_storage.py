import json
import os
import time

from fastapi.testclient import TestClient

from recordweb.server.app import create_app


def _setup_run(tmp_path, script_text='print("golden-ok-marker")\n'):
    runs = tmp_path / "agent-runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "run-g1.json").write_text(json.dumps(
        {"successful": True, "url": "https://shop.test/start", "steps": 3}),
        encoding="utf-8")
    (runs / "run-g1-ai.py").write_text(script_text, encoding="utf-8")
    return runs


def test_golden_create_list_and_run(tmp_path):
    _setup_run(tmp_path)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/agent-runs/run-g1/golden", json={"note": "verified flow"})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "run-g1"
    lst = client.get("/api/golden").json()
    assert [g["name"] for g in lst] == ["run-g1"]
    assert lst[0]["source_run_id"] == "run-g1"
    assert lst[0]["url"] == "https://shop.test/start"
    assert lst[0]["note"] == "verified flow"

    r = client.post("/api/golden/run-g1/run")
    assert r.status_code == 200, r.text
    deadline = time.time() + 20
    tail = ""
    while time.time() < deadline:
        st = client.get("/api/record/status").json()
        tail = st.get("replay_log_tail") or ""
        if "golden-ok-marker" in tail and not st.get("replay_script_running"):
            break
        time.sleep(0.3)
    assert "golden-ok-marker" in tail
    lst = client.get("/api/golden").json()
    assert lst[0]["last_exit_code"] == 0
    assert lst[0]["runs"] == 1


def test_golden_create_missing_and_secret_blocked(tmp_path):
    _setup_run(tmp_path, script_text='password = "hunter2secret"\n')
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/agent-runs/run-nope/golden", json={}).status_code == 404
    r = client.post("/api/agent-runs/run-g1/golden", json={})
    assert r.status_code == 422, r.text
    assert "hunter2secret" not in r.text
    assert client.get("/api/golden").json() == []


def test_golden_delete(tmp_path):
    _setup_run(tmp_path)
    client = TestClient(create_app(tmp_path))
    assert client.post("/api/agent-runs/run-g1/golden", json={}).status_code == 200
    assert client.delete("/api/golden/run-g1").status_code == 200
    assert client.get("/api/golden").json() == []
    assert client.delete("/api/golden/run-g1").status_code == 404
    assert client.post("/api/golden/run-g1/run").status_code == 404


def test_storage_report_and_cleanup_by_age(tmp_path):
    old_ts = time.time() - 40 * 86400
    for name, age in (("run-old.record", old_ts), ("run-new.record", time.time())):
        b = tmp_path / name
        b.mkdir()
        f = b / "entries.jsonl"
        f.write_text("x\n" * 10, encoding="utf-8")
        os.utime(f, (age, age))
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    old_run = runs / "run-old.json"
    old_run.write_text("{}", encoding="utf-8")
    os.utime(old_run, (old_ts, old_ts))
    sess = tmp_path / "agent-session"
    sess.mkdir()
    sess_file = sess / "history.json"
    sess_file.write_text("[]", encoding="utf-8")
    os.utime(sess_file, (old_ts, old_ts))
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")

    client = TestClient(create_app(tmp_path))
    st = client.get("/api/recordings/storage").json()
    ids = {b["id"] for b in st["bundles"]}
    assert {"run-old.record", "run-new.record"} <= ids
    assert st["total_bytes"] > 0

    r = client.post("/api/recordings/cleanup", json={"older_than_days": 30})
    assert r.status_code == 200, r.text
    assert r.json()["deleted_bundles"] >= 1
    assert not (tmp_path / "run-old.record").exists()
    assert (tmp_path / "run-new.record").exists()
    assert not old_run.exists()
    assert sess_file.exists()
    assert (tmp_path / "settings.json").exists()
