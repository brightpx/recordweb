"""Auto web scan mode: crawl one site page by page (BFS over same-site
links, every menu/page reached) and record EACH page as its own
sub-session bundle under the output directory, plus a scan.json
manifest indexing them. A single whole-site recording grows huge and
replays poorly; per-page bundles stay small and each one replays /
click-plays standalone, which is what downstream automation tests want.

Usage (CLI):
    recordweb scan --url https://example.com --max-pages 20 --max-depth 2
"""
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from recordweb.bundle.reader import read_bundle

_SKIP_PATH_WORDS = ("logout", "signout", "sign-out")
_FILE_EXTS = (".pdf", ".zip", ".gz", ".tgz", ".png", ".jpg", ".jpeg", ".gif",
              ".svg", ".webp", ".ico", ".css", ".js", ".mp3", ".mp4",
              ".woff", ".woff2", ".ttf", ".eot", ".rar", ".7z")
_LINK_JS = "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)"


@dataclass
class ScanConfig:
    seed_url: str
    out_dir: str | Path
    max_pages: int = 20
    max_depth: int = 2
    headed: bool = False
    settle_ms: int = 2500
    scroll: bool = True
    name_prefix: str = ""      # prepended to every sub-bundle filename
    manifest_name: str = "scan.json"


def reg_domain(host: str) -> str:
    parts = [p for p in (host or "").split(".") if p]
    return ".".join(parts[-2:]) if len(parts) > 2 else (host or "")


def normalize_url(url) -> str | None:
    """Canonical form for dedupe: http(s) only, fragment dropped,
    default port dropped, trailing slash trimmed, file downloads and
    logout-style paths excluded."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if len(url) > 300:
        return None
    try:
        p = urlsplit(url)
        port = p.port
    except Exception:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    path = p.path or "/"
    low = path.lower()
    if any(w in low for w in _SKIP_PATH_WORDS) or low.endswith(_FILE_EXTS):
        return None
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    netloc = p.hostname.lower()
    if port and not ((p.scheme == "https" and port == 443)
                     or (p.scheme == "http" and port == 80)):
        netloc = f"{netloc}:{port}"
    return urlunsplit((p.scheme, netloc, path, p.query, ""))


def same_site(url: str, seed_url: str) -> bool:
    return reg_domain(urlsplit(url).hostname or "") == \
        reg_domain(urlsplit(seed_url).hostname or "")


def slugify_url(url: str) -> str:
    raw = (urlsplit(url).hostname or "") + (urlsplit(url).path or "")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").lower()
    if len(slug) > 60:  # cut at a word boundary, never mid-word/trailing dash
        cut = slug[:60].rstrip("-")
        boundary = cut.rfind("-")
        if boundary > 20:
            cut = cut[:boundary]
        slug = cut
    return slug or "root"


def extract_links(page) -> list[str]:
    try:
        hrefs = page.evaluate(_LINK_JS) or []
    except Exception:
        return []
    return [h for h in hrefs if isinstance(h, str)]


def _default_session_factory(bundle, url, headed=False):
    from recordweb.recorder.playwright_recorder import RecorderSession
    return RecorderSession(bundle, url, headed=headed, click_mode=True)


def _record_page(bundle_path: Path, url: str, config: ScanConfig, session_factory):
    sess = session_factory(bundle_path, url, config.headed)
    result = {"url": url, "bundle": bundle_path.name, "status": "ok",
              "title": "", "entries": 0, "clicks": 0, "linksFound": 0,
              "_accepted": []}
    sess.start()
    try:
        page = sess.page
        try:
            page.wait_for_timeout(config.settle_ms)
        except Exception:
            pass
        if config.scroll:
            try:
                height = page.evaluate(
                    "() => document.body ? document.body.scrollHeight : 0") or 0
                for frac in (0.5, 1.0):
                    page.evaluate(f"window.scrollTo(0, {int(height * frac)})")
                    page.wait_for_timeout(450)
            except Exception:
                pass
        try:
            result["title"] = page.title() or ""
        except Exception:
            pass
        accepted = []
        for href in extract_links(page):
            n = normalize_url(href)
            if n and same_site(n, url):
                accepted.append(n)
        result["_accepted"] = accepted
        result["linksFound"] = len(set(accepted))
    finally:
        sess.stop()
    try:
        b = read_bundle(bundle_path)
        result["entries"] = len(b.entries())
        result["clicks"] = len(b.jsonl("clicks.jsonl"))
    except Exception:
        pass
    return result


def scan_site(config: ScanConfig, session_factory=None, log=print) -> dict:
    """BFS-crawl from the seed URL, one sub-session bundle per page."""
    factory = session_factory or _default_session_factory
    out = Path(config.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    seed = normalize_url(config.seed_url) or config.seed_url
    queue = deque([(seed, 0)])
    seen = {seed}
    pages: list[dict] = []
    idx = 0
    def _write_manifest(complete: bool):
        manifest = {
            "seed_url": seed,
            "started_at": started_at,
            "max_pages": config.max_pages,
            "max_depth": config.max_depth,
            "scanned": len([p for p in pages if p.get("status") == "ok"]),
            "total": len(pages),
            "complete": complete,
            "pages": pages,
        }
        (out / config.manifest_name).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest

    started_at = datetime.now(timezone.utc).isoformat()
    while queue and len(pages) < config.max_pages:
        url, depth = queue.popleft()
        idx += 1
        bundle = out / f"{config.name_prefix}{idx:03d}-{slugify_url(url)}.record"
        t0 = time.time()
        try:
            res = _record_page(bundle, url, config, factory)
        except Exception as ex:
            res = {"url": url, "bundle": bundle.name, "status": "error",
                   "error": str(ex)[:300], "title": "", "entries": 0,
                   "clicks": 0, "linksFound": 0, "_accepted": []}
        accepted = res.pop("_accepted", [])
        res["index"] = idx
        res["depth"] = depth
        res["seconds"] = round(time.time() - t0, 1)
        pages.append(res)
        log(f"[{idx}] {url} -> {res['status']} entries={res.get('entries')} "
            f"clicks={res.get('clicks')} links={res.get('linksFound')} "
            f"title={res.get('title')!r}")
        _write_manifest(complete=False)  # progress visible before the scan ends
        if depth < config.max_depth:
            for n in accepted:
                if n not in seen:
                    seen.add(n)
                    queue.append((n, depth + 1))
    return _write_manifest(complete=True)
