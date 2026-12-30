import subprocess
import sys
import time

import pytest

from recordweb.bundle.reader import read_bundle
from recordweb.recorder.playwright_recorder import RecorderSession
from test_recorder import base_url  # noqa: F401  (shared module fixture)


def test_in_flight_request_flushed_as_truncated_on_stop(base_url, tmp_path):
    root = tmp_path / "sess.record"
    rec = RecorderSession(root, base_url, headed=False, profile_dir=tmp_path / "prof")
    rec.start()
    rec.page.evaluate("() => { window.__p = fetch('/api/slow?ms=4000'); }")
    rec.page.wait_for_timeout(400)
    rec.stop()
    bundle = read_bundle(root)
    slow = [e for e in bundle.entries() if "/api/slow" in (e.get("request") or {}).get("url", "")]
    assert slow, "in-flight /api/slow must be flushed, not dropped"
    assert slow[0]["truncated"] is True
    assert slow[0].get("in_flight_at_stop") is True


def test_cli_recording_pumps_events_then_kill_keeps_entries(base_url, tmp_path):
    """Regression for the idle-wait bug: entries must appear while the CLI
    is merely waiting (no page driving), and survive a hard kill."""
    root = tmp_path / "kill.record"
    proc = subprocess.Popen(
        [sys.executable, "-m", "recordweb", "record", "--headless",
         "--url", base_url, "--bundle", str(root)],
    )
    try:
        deadline = time.time() + 90  # generous under full-suite machine load
        entries_file = root / "entries.jsonl"
        while time.time() < deadline:
            if entries_file.exists() and entries_file.stat().st_size > 0:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.3)
        assert entries_file.exists(), "no entries while CLI idle-waiting (sync pump bug)"
        text = entries_file.read_text(encoding="utf-8", errors="replace")
        assert "logo.png" in text or '"/"' in text or base_url.rstrip("/") in text
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    bundle = read_bundle(root)  # readable after hard kill (torn-line tolerant)
    assert len(bundle.entries()) >= 1
    assert bundle.manifest["stats"]["entries"] >= 1
