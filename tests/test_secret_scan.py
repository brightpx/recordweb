import json

from fastapi.testclient import TestClient

from recordweb.analyzer.secret_scan import blocking_findings, scan_secrets
from recordweb.server.app import create_app


def _thai_id_with_check_digit(first12):
    total = 0
    for i, ch in enumerate(first12):
        total += int(ch) * (13 - i)
    check = (11 - (total % 11)) % 10
    return first12 + str(check)


def test_scan_detects_password_literal_and_valid_thai_id():
    valid = _thai_id_with_check_digit("110370012345")
    text = (
        'password = "hunter2secret"\n'
        f'page.fill("#id", "{valid}")\n'
        'page.fill("#mail", "someone@example.com")\n'
        'page.fill("#tel", "0812345678")\n'
    )
    findings = scan_secrets(text)
    kinds = {f["kind"] for f in findings}
    assert "password_literal" in kinds
    assert "thai_id_valid" in kinds
    assert "email" in kinds
    assert "phone_thai" in kinds
    # findings must never echo the secret values themselves
    blob = json.dumps(findings)
    assert "hunter2secret" not in blob
    assert valid not in blob
    assert "0812345678" not in blob


def test_thai_id_without_id_context_is_warn_only():
    valid = _thai_id_with_check_digit("110370012345")
    text = f'headers = {{"x-client-data": "abc{valid}xyz"}}\n'
    finds = [f for f in scan_secrets(text) if f["kind"] == "thai_id_valid"]
    assert finds and finds[0]["severity"] == "warn"
    assert blocking_findings(text) == []
    id_text = f'page.fill("#id", "{valid}")\n'
    assert blocking_findings(id_text), "id-context thai number must block"


def test_password_labels_and_selectors_are_not_blocked():
    text = (
        'fill_field_any(page, ["Password", "รหัสผ่าน"], password)\n'
        'page.locator("#passwordInput").fill(password)\n'
        'page.wait_for_selector("input[type=\'password\']", state="visible", timeout=5000)\n'
        'page.locator("input[type=\'password\']").press("Enter")\n'
    )
    assert blocking_findings(text) == []


def test_scan_clean_code_has_no_blocking_findings():
    valid = _thai_id_with_check_digit("110370012345")
    bad_check = valid[:-1] + str((int(valid[-1]) + 1) % 10)
    text = (
        'pw = os.environ["RW_MAKER_PASSWORD"]\n'
        "page.set_default_timeout(30000)\n"
        f'page.fill("#id", "{bad_check}")\n'
    )
    findings = scan_secrets(text)
    blocking = [f for f in findings if f["severity"] == "blocking"]
    assert blocking == []


def test_ai_script_download_blocked_when_secret_literal(tmp_path):
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-x.json").write_text(json.dumps({"successful": True}), encoding="utf-8")
    (runs / "run-x-ai.py").write_text(
        'password = "hunter2secret"\nprint("hi")\n', encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.get("/api/agent-runs/run-x/ai-script/download")
    assert r.status_code == 422, r.text
    assert "hunter2secret" not in r.text
    assert "password_literal" in r.text


def test_ai_script_download_ok_when_clean(tmp_path):
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    (runs / "run-x.json").write_text(json.dumps({"successful": True}), encoding="utf-8")
    (runs / "run-x-ai.py").write_text(
        'import os\npw = os.environ["RW_MAKER_PASSWORD"]\nprint("ok")\n',
        encoding="utf-8")
    client = TestClient(create_app(tmp_path))
    r = client.get("/api/agent-runs/run-x/ai-script/download")
    assert r.status_code == 200, r.text
    assert "ok" in r.text
