"""Playwright-driven recorder: incremental bundle, redundant HAR layer.

Two capture layers write to the same bundle:
 1. Playwright request/response events -> entries.jsonl + blobs (immediate)
 2. Native recordHar file -> copied to har.json at stop (raw evidence)
Plus tracing, video, screenshots, DOM snapshots, console, websocket frames,
user actions (collector.js) and storage state.
"""
import json
import queue
import shutil
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import sync_playwright

from recordweb.bundle.writer import BundleWriter, existing_max_seq
from .cdp_capture import CdpCapture

_COLLECTOR = Path(__file__).with_name("collector.js").read_text(encoding="utf-8")


def _start_beacon_server(q):
    """Tiny loopback HTTP receiver for collector beacon payloads.

    Fetch-with-keepalive survives page navigations (unlike the in-page
    queue or console messages sent during unload), so click/input events
    are not lost when the user navigates right after acting. Payloads land
    in a thread-safe queue drained by the recorder's own thread."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "POST,OPTIONS")
            self.end_headers()

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except Exception:
                length = 0

            def _discard(n):
                remaining = n
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)

            if self.path != "/clicks":
                _discard(length)
                self.send_response(404)
                self._cors()
                self.end_headers()
                return
            if length > 1_000_000:
                _discard(length)
                self.send_response(413)
                self._cors()
                self.end_headers()
                return
            try:
                raw = self.rfile.read(length) if length else b""
                q.put(json.loads(raw.decode("utf-8", "replace")))
            except Exception:
                pass
            self.send_response(204)
            self._cors()
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]
_RRW_PTR = Path(__file__).parent / "vendor" / "rrweb.min.js"
RRWEB_VENDOR = Path(__file__).parent / "vendor"
_RRWEB_START = """
// Start rrweb only after load: starting record() at document-start makes
// its snapshot/mutation observer fight the HTML parser and can spin the
// main thread (observed: page.evaluate never returns).
window.__rw_rrweb_start = function () {
  try {
    if (window.rrweb && window.rrweb.record && !window.__rw_rrweb_started) {
      window.__rw_rrweb_started = true;
      // Capture the pristine console.log BEFORE record(): rrweb's console
      // plugin monkey-patches console.log, so emitting through the patched
      // one re-enters rrweb forever and spins the main thread. The captured
      // original bypasses the plugin.
      const origLog = console.log.bind(console);
      window.__rw_rrweb_stop = window.rrweb.record({
        emit: (e) => { try { origLog('__RRW__' + JSON.stringify(e)); } catch (_) {} },
        checkoutEveryNms: 5000,
      });
    }
  } catch (_) {}
};
if (document.readyState === 'complete') { window.__rw_rrweb_start(); }
else { window.addEventListener('load', window.__rw_rrweb_start); }
"""


def _initial_navigation_action(page_url: str, start_url: str, external: bool) -> str:
    """Decide the first navigation after binding handlers on attach.

    - no start URL: leave the page alone ("none")
    - external + already on the start URL: "reload" (recapture document)
    - otherwise: "goto" the start URL (launched mode always goes)
    """
    if not start_url:
        return "none"
    if external and page_url == start_url:
        return "reload"
    return "goto"


def _cookies_from_header(headers: dict) -> list[dict]:
    out = []
    for part in (headers.get("cookie") or "").split(";"):
        part = part.strip()
        if "=" in part:
            n, v = part.split("=", 1)
            out.append({"name": n.strip(), "value": v.strip()})
    return out


class RecorderSession:
    def __init__(self, bundle_dir, start_url: str, headed: bool = True,
                 profile_dir=None, viewport=(1280, 800), rrweb: bool = False,
                 cdp_url: str | None = None, collector: bool = True,
                 click_mode: bool = False, click_values: bool = False):
        self.root = Path(bundle_dir)
        self.start_url = start_url
        self.headed = headed
        self.rrweb = rrweb
        self.collector = collector
        self.click_mode = click_mode
        self.click_values = click_values
        self._start_mono = None
        self._click_seq = 0
        # When set, attach to an already-running normal Chrome (launched by
        # the user / `recordweb chrome`) via CDP instead of launching an
        # automated browser that many sites block.
        self.cdp_url = cdp_url
        self._external = cdp_url is not None
        self._tracing_started = False
        self._profile_explicit = profile_dir is not None
        self.profile_dir = Path(profile_dir) if profile_dir else self.root.parent / "profile"
        self._launched_chrome_proc = None
        self.viewport = {"width": viewport[0], "height": viewport[1]}
        self.writer = BundleWriter(self.root, meta={
            "start_url": start_url,
            "browser": "external chrome via CDP" if cdp_url else "chromium (playwright)",
            "cdp_url": cdp_url or "",
            "collector_injected": bool((collector and not cdp_url) or click_mode),
            "click_mode": click_mode,
            "click_values": click_values,
            "started_at": datetime.now(timezone.utc).isoformat(),
        })
        # Resume click numbering on existing bundles too
        _clicks_file = self.root / "clicks.jsonl"
        if _clicks_file.exists():
            for _line in _clicks_file.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    self._click_seq = max(self._click_seq, int(json.loads(_line).get("seq") or 0))
                except Exception:
                    continue
        self._pw = None
        self.context = None
        self.page = None
        self._seq = existing_max_seq(self.root)  # resume numbering on existing bundles
        self._lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._cdp: CdpCapture | None = None
        self._cdps: list = []
        self._bound_pages: set[int] = set()
        self._shot = 0
        self.stopped = False

    def _connect_cdp(self):
        """Attach to a running Chrome via CDP; if none is listening on the
        port yet, launch a normal Chrome window (own profile) ourselves
        and retry — pressing record with CDP ticked must not just die."""
        try:
            return self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=30000)
        except Exception:
            pass
        from recordweb.recorder.chrome_launcher import launch_chrome
        parsed = urlsplit(self.cdp_url)
        port = parsed.port or 9222
        profile = self.profile_dir if self._profile_explicit else self.root.parent / "chrome-profile"
        # Launch with a blank tab on purpose: if Chrome opens the start
        # URL immediately, the first page load finishes before we attach
        # and bind request handlers, losing every initial request. The
        # caller navigates after binding (see start()).
        self._launched_chrome_proc = launch_chrome(profile, port=port, url=None)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(self.cdp_url.rstrip("/") + "/json/version", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        return self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=30000)

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        self._start_mono = time.monotonic()
        self._pw = sync_playwright().start()
        if self._external:
            self.browser = self._connect_cdp()
            contexts = self.browser.contexts
            self.context = contexts[0] if contexts else self.browser.new_context()
        else:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            video_dir = self.root / "video-temp"
            self.context = self._pw.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=not self.headed,
                viewport=self.viewport,
                record_har_path=str(self.root / "har-raw.har"),
                record_har_content="embed",
                record_har_mode="full",
                record_video_dir=str(video_dir),
                record_video_size={"width": self.viewport["width"], "height": self.viewport["height"]},
            )
            self.browser = None
        # External (normal Chrome via CDP) mode: inject as little as
        # possible. Playwright tracing and our collector both put JS into
        # the page, which anti-bot checks on login flows can detect (e.g.
        # POP MART rejecting the login request). Network capture via CDP
        # events does not need either. Trade-off: no user-action timeline
        # and no trace.zip in external mode.
        # Click Mode is an explicit opt-in: it injects the collector even
        # on an external (CDP-attached) browser, overriding the stealthy
        # default of injecting nothing there.
        self._collector_enabled = self.click_mode or (self.collector and not self._external)
        if not self._external:
            try:
                self.context.tracing.start(screenshots=True, snapshots=True)
                self._tracing_started = True
            except Exception:
                self._tracing_started = False
        if self._collector_enabled:
            self._beacon_queue = queue.Queue()
            self._collector_seen = {}
            try:
                self._beacon_server, _beacon_port = _start_beacon_server(self._beacon_queue)
                opts = (f'window.__rwClickOptions={{values:{str(self.click_values).lower()},'
                        f'transport:"beacon",beacon_url:"http://127.0.0.1:{_beacon_port}/clicks"}};')
            except Exception as exc:
                # Queue-only fallback: the drain thread still recovers every
                # event except those lost with a document on fast navigation.
                print(f"record: collector beacon unavailable ({exc}); queue-only mode",
                      file=sys.stderr)
                self._beacon_server = None
                opts = (f'window.__rwClickOptions={{values:{str(self.click_values).lower()},'
                        f'transport:"queue"}};')
            self._collector_script = opts + _COLLECTOR
            self.context.add_init_script(self._collector_script)
        if self.rrweb:
            if not _RRW_PTR.exists():
                raise FileNotFoundError(f"rrweb vendor bundle missing: {_RRW_PTR}")
            # rrweb v1 UMD declares `var rrweb` scoped to the init-script
            # evaluation; assign to window in the same script (v2's record()
            # hangs on load in headless Chromium, hence the v1 pin).
            vendor = _RRW_PTR.read_text(encoding="utf-8") + \
                "\n;window.rrweb = window.rrweb || (typeof rrweb !== 'undefined' ? rrweb : undefined);"
            self.context.add_init_script(vendor)
            self.context.add_init_script(_RRWEB_START)
        self.context.on("page", self._bind_page)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self._bind_page(self.page)  # guarded against double-binding inside
        # External browser: an explicit start URL wins — navigate to it (or
        # reload it when the page is already there) so the full document
        # load is captured. Without this, attaching mid-session yields a
        # bundle with no HTML document and replay cannot render any page.
        action = _initial_navigation_action(self.page.url, self.start_url, self._external)
        if action != "none":
            try:
                if action == "reload":
                    self.page.reload(wait_until="load", timeout=30000)
                else:
                    self.page.goto(self.start_url, wait_until="load", timeout=30000)
            except Exception:
                pass  # user may still be navigating; recording continues
        return self

    def _next_seq(self):
        with self._lock:
            self._seq += 1
            return self._seq

    def _attach_cdp(self, page):
        try:
            cap = CdpCapture(self.context.new_cdp_session(page),
                             on_event=lambda e: self.writer.append_jsonl("cdp.jsonl", e))
            cap.enable()
            self._cdps.append(cap)
            if self._cdp is None:
                self._cdp = cap
        except Exception:
            pass

    def _cdp_try_body(self, url):
        for cap in reversed(self._cdps):
            body = cap.try_get_body(url)
            if body is not None:
                return body
        return None

    def _bind_page(self, page):
        if id(page) in self._bound_pages:
            return
        self._bound_pages.add(id(page))
        self._attach_cdp(page)
        page.on("request", lambda r: self._on_request(page, r))
        page.on("response", lambda r: self._on_response(r))
        page.on("requestfinished", lambda r: self._on_finished(r, failed=False))
        page.on("requestfailed", lambda r: self._on_finished(r, failed=True))
        page.on("console", lambda m: self._on_console(m))
        page.on("websocket", lambda ws: self._on_ws(ws))
        page.on("framenavigated", lambda f: self._on_navigated(page, f))

    # -- event handlers ----------------------------------------------------
    def _on_request(self, page, req):
        headers = req.headers
        pd = None
        body = req.post_data_buffer
        if body:
            pd = {"mimeType": headers.get("content-type", ""),
                  "text": body.decode("utf-8", errors="replace") if _is_textual(headers.get("content-type", "")) else None}
        self._pending[id(req)] = {
            "id": str(uuid.uuid4()), "seq": self._next_seq(),
            "startedDateTime": datetime.now(timezone.utc).isoformat(),
            "started_offset_ms": int(time.time() * 1000),
            "_t0": time.monotonic(),
            "request": {"method": req.method, "url": req.url,
                        "httpVersion": "",
                        "headers": _headers_array(req),
                        "cookies": _cookies_from_header(headers),
                        "queryString": [{"name": k, "value": v} for k, v in parse_qsl(urlsplit(req.url).query)],
                        "postData": pd},
            "resourceType": req.resource_type,
            "pageId": f"page-{id(page) % 100000}",
            "frameId": (req.frame.name if req.frame else "") or "",
            "fromServiceWorker": req.service_worker is not None,
            "_req_body": body, "_resp": None,
        }

    def _on_response(self, resp):
        st = self._pending.get(id(resp.request))
        if st is not None:
            st["_resp"] = resp

    def _write_entry(self, st, req_body, resp_body):
        st.pop("_t0", None)
        try:
            self.writer.append_entry(st, req_body=req_body, resp_body=resp_body)
        except Exception as exc:  # never kill a one-shot recording, but never silent
            import sys
            print(f"recordweb: failed to write entry seq={st.get('seq')}: {exc}", file=sys.stderr)
            try:
                self.writer.append_jsonl("errors.jsonl",
                                         {"seq": st.get("seq"), "error": str(exc)})
            except Exception:
                pass

    def _on_finished(self, req, failed: bool):
        st = self._pending.pop(id(req), None)
        if st is None:
            return
        resp = st.pop("_resp", None)
        req_body = st.pop("_req_body", None)
        t0 = st.pop("_t0", None)
        resp_body, truncated = None, False
        response = None
        if resp is not None:
            try:
                resp_body = resp.body()
                for cap in self._cdps:  # consume stale CDP ids for this URL
                    cap.discard(req.url)
            except Exception:
                truncated = True
                resp_body = self._cdp_try_body(req.url)
                truncated = resp_body is None
            headers = resp.headers
            response = {"status": resp.status, "statusText": getattr(resp, "status_text", "") or "",
                        "httpVersion": "", "headers": _headers_array(resp),
                        "cookies": [], "redirectURL": resp.header_value("location") or "",
                        "content": {"mimeType": (headers.get("content-type") or "").split(";")[0].strip(),
                                    "size": len(resp_body) if resp_body is not None else 0}}
        else:
            truncated = True  # failed before response / SW-served: say so, never silent
        st.update({"response": response, "truncated": truncated,
                   "duration_ms": round((time.monotonic() - t0) * 1000, 1) if t0 else None,
                   "serverIPAddress": ""})
        if failed:
            st["error"] = req.failure or "requestfailed"
        self._write_entry(st, req_body, resp_body)

    def _flush_pending(self):
        """Write truncated stubs for requests still in flight at stop
        (SSE/long-polling/slow requests must not vanish silently)."""
        for key, st in list(self._pending.items()):
            resp = st.pop("_resp", None)
            req_body = st.pop("_req_body", None)
            t0 = st.pop("_t0", None)
            resp_body = None
            if resp is not None:
                try:
                    resp_body = resp.body()
                except Exception:
                    resp_body = None
            truncated = resp_body is None
            response = None
            if resp is not None:
                headers = resp.headers
                response = {"status": resp.status,
                            "statusText": getattr(resp, "status_text", "") or "",
                            "httpVersion": "", "headers": _headers_array(resp),
                            "cookies": [], "redirectURL": resp.header_value("location") or "",
                            "content": {"mimeType": (headers.get("content-type") or "").split(";")[0].strip(),
                                        "size": len(resp_body) if resp_body is not None else 0}}
            st.update({"response": response, "truncated": truncated,
                       "duration_ms": round((time.monotonic() - t0) * 1000, 1) if t0 else None,
                       "serverIPAddress": "", "in_flight_at_stop": True})
            self._write_entry(st, req_body, resp_body)
        self._pending.clear()

    def _on_console(self, msg):
        text = msg.text
        if text.startswith("__RRW__"):
            try:
                self.writer.append_jsonl("rrweb.jsonl", json.loads(text[len("__RRW__"):]))
                return
            except Exception:
                pass
        if text.startswith("__RW__"):
            try:
                payload = json.loads(text[len("__RW__"):])
                self._handle_collector_payload(payload)
                return
            except Exception:
                pass
        self.writer.append_jsonl("console.jsonl",
                                  {"type": msg.type, "text": text, "location": str(msg.location)})

    def _handle_collector_payload(self, payload):
        if not isinstance(payload, dict):
            return
        # The same event can arrive via beacon fetch, in-page queue drain
        # and the pagehide console flush — deliver each exactly once.
        # dict used as an insertion-ordered set for oldest-first eviction
        seen = getattr(self, "_collector_seen", None)
        if seen is None:
            seen = self._collector_seen = {}
        sel = payload.get("selector") if isinstance(payload.get("selector"), dict) else {}
        point = payload.get("point") or {}
        inp = payload.get("input") if isinstance(payload.get("input"), dict) else {}
        key = (payload.get("t"), payload.get("type"),
               sel.get("css") or sel.get("id") or "",
               point.get("x"), point.get("y"),
               payload.get("scroll_x"), payload.get("scroll_y"),
               payload.get("key"),
               inp.get("value_length"))
        if key in seen:
            return
        seen[key] = None
        while len(seen) > 20000:
            seen.pop(next(iter(seen)))
        self.writer.append_jsonl("events.jsonl", payload)
        if payload.get("type") in ("click", "input", "key"):
            try:
                self._snapshot_dirty = True
            except Exception:
                pass
        if self.click_mode and payload.get("type") in ("click", "input", "submit", "nav", "scroll", "key"):
            self._click_seq += 1
            row = {k: v for k, v in payload.items() if k != "t"}
            row["seq"] = self._click_seq
            row["t_offset_ms"] = int((time.monotonic() - self._start_mono) * 1000) if self._start_mono else 0
            self.writer.append_jsonl("clicks.jsonl", row)

    def _drain_collector(self):
        """Pull queued collector events (window.__rwQueue) out of every
        page/frame — including pages the agent opened in other contexts on
        the same browser — binding late pages and installing the collector
        there so their clicks/inputs are captured too."""
        if not getattr(self, "_collector_enabled", False):
            return
        beacon_q = getattr(self, "_beacon_queue", None)
        if beacon_q is not None:
            while True:
                try:
                    payload = beacon_q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_collector_payload(payload)
                except Exception:
                    pass
        try:
            if self._external and self.browser is not None:
                contexts = list(self.browser.contexts)
            elif self.context is not None:
                contexts = [self.context]
            else:
                return
        except Exception:
            return
        collector_script = getattr(self, "_collector_script", "") or _COLLECTOR
        seen_ctx = getattr(self, "_collector_contexts", None)
        if seen_ctx is None:
            seen_ctx = self._collector_contexts = set()
        seen_frames = getattr(self, "_collector_frames", None)
        if seen_frames is None:
            seen_frames = self._collector_frames = set()
        for ctx in contexts:
            if id(ctx) not in seen_ctx:
                try:
                    ctx.add_init_script(collector_script)
                except Exception:
                    pass
                seen_ctx.add(id(ctx))
            try:
                pages = list(ctx.pages)
            except Exception:
                continue
            for page in pages:
                if id(page) not in self._bound_pages:
                    try:
                        self._bind_page(page)
                    except Exception:
                        pass
                try:
                    frames = list(page.frames)
                except Exception:
                    continue
                for frame in frames:
                    if id(frame) not in seen_frames:
                        seen_frames.add(id(frame))
                        try:
                            frame.evaluate(collector_script)
                        except Exception:
                            pass
                    try:
                        payloads = frame.evaluate(
                            "() => (window.__rwQueue ? "
                            "window.__rwQueue.splice(0, window.__rwQueue.length) : [])")
                    except Exception:
                        continue
                    for payload in payloads or []:
                        try:
                            self._handle_collector_payload(payload)
                        except Exception:
                            pass

    def _on_ws(self, ws):
        def record(direction, frame):
            row = {"url": ws.url, "direction": direction,
                   "t": datetime.now(timezone.utc).isoformat()}
            if isinstance(frame, (bytes, bytearray)):
                import base64
                row["payload_b64"] = base64.b64encode(bytes(frame)).decode()
                row["payload_encoding"] = "base64"
            else:
                row["payload"] = str(frame)
            self.writer.append_jsonl("ws.jsonl", row)
        ws.on("framesent", lambda f: record("sent", f))
        ws.on("framereceived", lambda f: record("received", f))

    def _snapshot_index_row(self, name, trigger, url=""):
        try:
            row = {"file": name,
                   "t_offset_ms": int((time.monotonic() - self._start_mono) * 1000)
                   if getattr(self, "_start_mono", None) else 0,
                   "seq": getattr(self, "_click_seq", 0),
                   "trigger": trigger, "url": url}
            self.writer.append_jsonl("dom/index.jsonl", row)
        except Exception:
            pass

    def _snapshot_now(self, page, trigger="action"):
        self._shot += 1
        name = f"{self._shot:04d}.html"
        (self.root / "dom" / name).write_text(
            page.content(), encoding="utf-8", errors="replace")
        self._snapshot_index_row(name, trigger, page.url or "")

    def _maybe_snapshot_action(self, pages):
        if not getattr(self, "_snapshot_dirty", False):
            return
        now = time.monotonic()
        if now - getattr(self, "_last_snapshot_at", 0.0) < 1.0:
            return
        target = None
        for pg in pages:
            try:
                if pg.url.startswith(("http://", "https://")):
                    target = pg
                    break
            except Exception:
                continue
        if target is None:
            return
        self._snapshot_dirty = False
        self._last_snapshot_at = now
        try:
            self._snapshot_now(target, "action")
        except Exception as exc:
            self._snapshot_error = repr(exc)
            print(f"record: action snapshot failed: {exc!r}", file=sys.stderr)

    def _on_navigated(self, page, frame):
        try:
            if frame.parent_frame is not None:
                return
            self._shot += 1
            page.screenshot(path=str(self.root / "screenshots" / f"{self._shot:04d}.png"))
            _name = f"{self._shot:04d}.html"
            (self.root / "dom" / _name).write_text(
                page.content(), encoding="utf-8", errors="replace")
            self._snapshot_index_row(_name, "nav", page.url or "")
        except Exception:
            pass

    def wait_until_stopped(self, poll_interval=0.5):
        """Block until STOP file appears or all pages close (CLI interactive use).

        Critical: with the sync API, request/response events are only
        dispatched while the main thread makes a sync API call. A plain
        time.sleep() loop would silently drop *every* completed entry if
        the process is killed/download-crashes mid-flow (the one-shot
        case). page.wait_for_timeout() pumps the event loop instead.
        """
        stop_file = self.root / "STOP"
        while not self.stopped:
            if stop_file.exists():
                break
            try:
                pages = [p for p in self.context.pages
                         if p.url.startswith(("http://", "https://", "about:blank"))]
            except Exception:
                break
            if not pages:
                break
            pumped = False
            for candidate in pages:
                try:
                    candidate.wait_for_timeout(int(poll_interval * 1000))
                    pumped = True
                    break
                except Exception:
                    continue
            if not pumped:
                break
            self._drain_collector()
            self._maybe_snapshot_action(pages)

    def request_stop(self):
        (self.root / "STOP").write_text("stop", encoding="utf-8")

    def _capture_cookies(self):
        """Persist session cookies to cookies.json (all modes: Playwright
        own browser and CDP-attached Chrome alike). Browser-context
        cookies (storage-state, includes cookies set before recording
        started) win; traffic-harvested cookies fill the gaps."""
        from recordweb.recorder.cookies import harvest_from_entries, merge_cookies, write_cookies
        stored = []
        state_path = self.root / "storage-state.json"
        if state_path.exists():
            try:
                stored = json.loads(state_path.read_text(encoding="utf-8")).get("cookies") or []
            except Exception:
                stored = []
        harvested = []
        try:
            from recordweb.bundle.reader import read_bundle
            harvested = harvest_from_entries(read_bundle(self.root).entries())
        except Exception:
            harvested = []
        merged = merge_cookies(stored, harvested)
        if merged:
            write_cookies(self.root, merged)

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        self._flush_pending()
        try:
            self._drain_collector()
        except Exception:
            pass
        _beacon_srv = getattr(self, "_beacon_server", None)
        if _beacon_srv is not None:
            self._beacon_server = None
            try:
                _beacon_srv.shutdown()
            except Exception:
                pass
            try:
                self._drain_collector()
            except Exception:
                pass
        try:
            if getattr(self, "_snapshot_dirty", False):
                self._snapshot_dirty = False
                _pg = getattr(self, "page", None)
                if _pg is not None:
                    self._snapshot_now(_pg, "action")
        except Exception:
            pass
        try:
            snapshot = self.page.evaluate(
                """() => ({url: location.href,
                            local: Object.entries(localStorage),
                            session: Object.entries(sessionStorage)})""")
            (self.root / "storage-snapshot.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        try:
            self.page.screenshot(path=str(self.root / "screenshots" / "final.png"))
        except Exception:
            pass
        try:
            self.context.storage_state(path=str(self.root / "storage-state.json"))
        except Exception:
            pass
        try:
            self._capture_cookies()
        except Exception:
            pass
        if self._tracing_started:
            try:
                self.context.tracing.stop(path=str(self.root / "trace.zip"))
            except Exception:
                pass
        if not self._external:
            try:
                self.context.close()
            except Exception:
                pass
        # External browser: never close it — pw.stop() only disconnects
        # our driver connection, the user's Chrome keeps running.
        if self._pw:
            self._pw.stop()
        raw_har = self.root / "har-raw.har"
        if raw_har.exists():
            shutil.copyfile(raw_har, self.root / "har.json")
        vids = sorted((self.root / "video-temp").glob("*.webm")) if (self.root / "video-temp").exists() else []
        if vids:
            shutil.copyfile(vids[0], self.root / "video.webm")
        self.writer.finalize()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False


def _headers_array(obj) -> list[dict]:
    """Preserve duplicate headers (Playwright .headers dict collapses them)."""
    try:
        arr = obj.headers_array
        return [{"name": h["name"], "value": h["value"]} for h in arr]
    except Exception:
        return [{"name": k, "value": v} for k, v in (obj.headers or {}).items()]


def _is_textual(mime: str) -> bool:
    mime = mime.lower()
    return mime.startswith(("text/", "application/json", "application/javascript",
                            "application/x-www-form", "application/xml"))
