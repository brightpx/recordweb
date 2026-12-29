import socket
import subprocess
import time
import urllib.request

import httpx
import pytest
from fastapi.testclient import TestClient

from recordweb.recorder.chrome_launcher import build_chrome_command, find_chrome
from recordweb.recorder.playwright_recorder import RecorderSession
from recordweb.bundle.reader import read_bundle
from recordweb.server import app as server_app
from recordweb.server.app import create_app
from test_recorder import base_url  # noqa: F401  (shared fixture)


def test_build_chrome_command_uses_debug_port_and_separate_profile():
    cmd = build_chrome_command(r"C:\Chrome\chrome.exe", r"C:\prof", port=9223, url="http://x/")
    assert cmd[0] == r"C:\Chrome\chrome.exe"
    assert "--remote-debugging-port=9223" in cmd
    assert "--remote-debugging-address=127.0.0.1" in cmd
    assert any(str(a).startswith("--user-data-dir=") for a in cmd)
    # URL must NOT be a CLI argument: Chrome launched with an initial URL
    # makes Playwright's connect_over_cdp handshake hang; callers navigate
    # afterwards via CDP (navigate_via_cdp) instead.
    assert "http://x/" not in cmd


def test_should_reuse_last_page_only_when_blank_newtab():
    """navigate_via_cdp must target the newest blank tab (the window the
    user actually sees) instead of pages[0] hidden in an older window;
    when the last page has real content, open a fresh page instead."""
    from recordweb.recorder.chrome_launcher import _should_reuse_last_page
    assert _should_reuse_last_page(["https://shop.example/a", "chrome://new-tab-page/"]) is True
    assert _should_reuse_last_page(["https://shop.example/a", "about:blank"]) is True
    assert _should_reuse_last_page(["chrome://new-tab-page/", "https://shop.example/a"]) is False
    assert _should_reuse_last_page([]) is False


def test_build_chrome_command_with_proxy():
    cmd = build_chrome_command(r"C:\Chrome\chrome.exe", r"C:\prof", proxy_server="127.0.0.1:18080")
    assert "--proxy-server=127.0.0.1:18080" in cmd


def test_build_chrome_command_resolves_profile_to_absolute():
    from pathlib import Path
    cmd = build_chrome_command(r"C:\Chrome\chrome.exe", "recordings/chrome-profile")
    profile_args = [a for a in cmd if a.startswith("--user-data-dir=")]
    assert profile_args and Path(profile_args[0].split("=", 1)[1]).is_absolute()


def test_mitm_chrome_command_wires_proxy_and_stops(tmp_path, monkeypatch):
    import recordweb.recorder.chrome_launcher as launcher
    from recordweb import cli

    seen = {}
    bundle = tmp_path / "pop.record"

    class FakeMitm:
        pid = 31337
        def poll(self): return None
        def terminate(self): seen["terminated"] = True
        def wait(self, timeout=None): return 0

    fake = FakeMitm()
    monkeypatch.setattr("shutil.which", lambda name, path=None: "mitmdump")
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: fake)

    def fake_launch(profile_dir, port=9222, url=None, exe=None, proxy_server=None):
        seen["proxy"] = proxy_server
        seen["url"] = url
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "STOP").write_text("done", encoding="utf-8")  # simulate user finished
        return type("P", (), {"pid": 4242})()

    monkeypatch.setattr(launcher, "launch_chrome", fake_launch)
    monkeypatch.setattr(launcher, "navigate_via_cdp", lambda port, url: seen.__setitem__("nav", url))
    rc = cli.main(["mitm-chrome", "--bundle", str(bundle), "--listen-port", "18080",
                   "--url", "https://www.popmart.com/"])
    assert rc == 0
    assert seen["proxy"] == "127.0.0.1:18080"
    assert seen["url"] == "https://www.popmart.com/"
    assert seen["terminated"] is True


def test_find_chrome_returns_path_or_none():
    found = find_chrome()
    assert found is None or found.lower().endswith("chrome.exe")


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def _playwright_exe():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return p.chromium.executable_path


def test_cdp_attach_records_and_leaves_browser_running(base_url, tmp_path):
    port = _free_port()
    exe = _playwright_exe()
    proc = subprocess.Popen(
        [exe, f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
         f"--user-data-dir={tmp_path / 'ext-profile'}", "--no-first-run", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    endpoint = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(endpoint + "/json/version", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.3)
        else:
            pytest.fail("external chromium did not open debugging endpoint")

        root = tmp_path / "cdp.record"
        rec = RecorderSession(root, base_url, headed=True, cdp_url=endpoint)
        rec.start()
        try:
            # External/normal-browser mode must leave the page as untouched
            # as possible: no Playwright tracing injection, no collector.
            assert rec._tracing_started is False
            assert rec.page.evaluate("typeof window.__rwInstalled") == "undefined"
            rec.page.click("#login"); rec.page.wait_for_timeout(500)
            rec.page.click("#order"); rec.page.wait_for_timeout(700)
        finally:
            rec.stop()

        bundle = read_bundle(root)
        urls = [e["request"]["url"] for e in bundle.entries()]
        assert any("/api/login" in u for u in urls)
        assert any("/api/orders" in u for u in urls)
        # Browser must STILL be running after stop (we only detached)
        r = httpx.get(endpoint + "/json/version", timeout=5)
        assert r.status_code == 200
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def test_cdp_record_autolaunches_chrome_when_none_running(base_url, tmp_path):
    """Pressing record with CDP ticked (but no Chrome with a debugging
    port running) must launch Chrome itself instead of dying instantly."""
    if not find_chrome():
        pytest.skip("Chrome not installed on this machine")
    port = _free_port()
    root = tmp_path / "auto.record"
    rec = RecorderSession(root, base_url, headed=True,
                          cdp_url=f"http://127.0.0.1:{port}")
    try:
        rec.start()  # must auto-launch Chrome + attach, not raise
        assert rec.page.url.startswith(base_url.rstrip("/")), rec.page.url
        rec.page.wait_for_timeout(1500)
    finally:
        try:
            rec.stop()
        except Exception:
            pass
        launched = getattr(rec, "_launched_chrome_proc", None)
        if launched is not None:
            launched.terminate()
    bundle = read_bundle(root)
    assert len(bundle.entries()) >= 1


def test_initial_navigation_action_external_cases():
    """Attaching CDP to a page that already loaded (user opened the site
    first, then pressed record) must reload/navigate so the full HTML
    document is captured — otherwise the bundle has no document and
    browser replay cannot render the page."""
    from recordweb.recorder.playwright_recorder import _initial_navigation_action
    # already on the start URL -> reload to recapture the document load
    assert _initial_navigation_action("https://x/th", "https://x/th", external=True) == "reload"
    # blank/new-tab page -> goto start URL
    assert _initial_navigation_action("about:blank", "https://x/th", external=True) == "goto"
    assert _initial_navigation_action("chrome://new-tab-page/", "https://x/th", external=True) == "goto"
    # explicit start URL wins over whatever page is open
    assert _initial_navigation_action("https://x/other", "https://x/th", external=True) == "goto"
    # no start URL -> leave the user's page alone
    assert _initial_navigation_action("https://x/th", "", external=True) == "none"
    # launched (non-external) always goes to the start URL
    assert _initial_navigation_action("about:blank", "https://x/th", external=False) == "goto"


def test_server_record_start_cdp_passthrough(tmp_path, monkeypatch):
    seen = {}

    class FakeProc:
        pid = 777
        def poll(self): return None
        def wait(self, timeout=None): return 0
    def fake_spawn(recordings_dir, bundle_id, url, cdp=False, click_mode=False):
        seen["cdp"] = cdp
        (recordings_dir / bundle_id).mkdir(parents=True, exist_ok=True)
        return FakeProc()

    monkeypatch.setattr(server_app, "_spawn_recorder", fake_spawn)
    client = TestClient(create_app(tmp_path))
    r = client.post("/api/record/start", json={"url": "", "cdp": True})
    assert r.status_code == 200, r.text
    assert seen["cdp"] is True
