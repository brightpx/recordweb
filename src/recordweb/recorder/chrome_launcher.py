"""Launch a *normal* Chrome/Chromium window with a remote-debugging port,
so the recorder can attach via CDP instead of driving an automated
browser (many sites block Playwright-launched browsers).

The profile is a separate user-data-dir (persistent: logins survive
between runs, and Chrome >=136 refuses remote debugging on the default
profile). This is just a normal browser window the user drives by hand;
we deliberately do NOT add anti-detection spoofing of any kind.
"""
import os
import shutil
import subprocess
from pathlib import Path

_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_chrome() -> str | None:
    env = os.environ.get("CHROME_PATH")
    if env and Path(env).exists():
        return env
    for name in ("chrome", "google-chrome", "google-chrome-stable", "chromium", "msedge"):
        hit = shutil.which(name)
        if hit:
            return hit
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = list(_CANDIDATES)
    if local:
        candidates.append(str(Path(local) / r"Google\Chrome\Application\chrome.exe"))
        candidates.append(str(Path(local) / r"Microsoft\Edge\Application\msedge.exe"))
    for c in candidates:
        if Path(c).exists():
            return c
    return None


def build_chrome_command(exe, profile_dir, port=9222, url=None, proxy_server=None) -> list[str]:
    cmd = [
        str(exe),
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        # Absolute path required: with a relative one Chrome silently
        # delegates to the already-running default-profile instance and
        # ignores our flags (proxy / remote-debugging / profile).
        f"--user-data-dir={Path(profile_dir).resolve()}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1280,900",
    ]
    if proxy_server:
        cmd.append(f"--proxy-server={proxy_server}")
    # NOTE: `url` is deliberately NOT passed as a CLI argument. Chrome
    # launched with an initial URL makes Playwright's connect_over_cdp
    # handshake hang (verified empirically); callers navigate afterwards
    # via navigate_via_cdp() once the blank tab is attachable.
    return cmd


def _should_reuse_last_page(urls) -> bool:
    """True when the newest tab is a blank new-tab page — reuse it so the
    navigation lands in the window the user is actually looking at
    (reusing pages[0] navigates a hidden older window instead)."""
    if not urls:
        return False
    last = urls[-1] or ""
    return last in ("", "about:blank") or last.startswith("chrome://new-tab-page")


def navigate_via_cdp(port: int, url: str, timeout: int = 15000) -> None:
    """Open `url` in the Chrome already listening on `port`, then detach
    (the browser window stays open and uncontrolled afterwards)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=timeout)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        urls = []
        for pg in context.pages:
            try:
                urls.append(pg.url)
            except Exception:
                urls.append("")
        if context.pages and _should_reuse_last_page(urls):
            page = context.pages[-1]
        else:
            page = context.new_page()
        try:
            # Fresh fetches so the recorder behind this browser's proxy
            # actually sees every resource (disk-cache hits bypass it).
            cdp = context.new_cdp_session(page)
            cdp.send("Network.enable")
            cdp.send("Network.clearBrowserCache")
        except Exception:
            pass
        try:
            page.goto(url, wait_until="load", timeout=30000)
        except Exception:
            pass
        try:
            page.bring_to_front()
        except Exception:
            pass


def launch_chrome(profile_dir, port=9222, url=None, exe=None, proxy_server=None) -> subprocess.Popen:
    exe = exe or find_chrome()
    if not exe:
        raise FileNotFoundError(
            "Chrome/Chromium not found. Install Google Chrome or set CHROME_PATH.")
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(build_chrome_command(exe, profile_dir, port, url, proxy_server),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
