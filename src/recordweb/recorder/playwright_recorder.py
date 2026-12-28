"""Playwright-driven recorder: incremental bundle, redundant HAR layer.

Two capture layers write to the same bundle:
 1. Playwright request/response events -> entries.jsonl + blobs (immediate)
 2. Native recordHar file -> copied to har.json at stop (raw evidence)
Plus tracing, video, screenshots, DOM snapshots, console, websocket frames,
user actions (collector.js) and storage state.
"""
import json
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import sync_playwright

from recordweb.bundle.writer import BundleWriter
from .cdp_capture import CdpCapture

_COLLECTOR = Path(__file__).with_name("collector.js").read_text(encoding="utf-8")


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
                 profile_dir=None, viewport=(1280, 800)):
        self.root = Path(bundle_dir)
        self.start_url = start_url
        self.headed = headed
        self.profile_dir = Path(profile_dir) if profile_dir else self.root.parent / "profile"
        self.viewport = {"width": viewport[0], "height": viewport[1]}
        self.writer = BundleWriter(self.root, meta={
            "start_url": start_url,
            "browser": "chromium (playwright)",
            "started_at": datetime.now(timezone.utc).isoformat(),
        })
        self._pw = None
        self.context = None
        self.page = None
        self._seq = 0
        self._lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._cdp: CdpCapture | None = None
        self._shot = 0
        self.stopped = False

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        self._pw = sync_playwright().start()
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
        self.context.tracing.start(screenshots=True, snapshots=True)
        self.context.add_init_script(_COLLECTOR)
        self.context.on("page", self._bind_page)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        if self.page not in self.context.pages:
            self._bind_page(self.page)
        self._bind_page(self.page)
        try:
            cdp = self.context.new_cdp_session(self.page)
            self._cdp = CdpCapture(cdp, on_event=lambda e: self.writer.append_jsonl("cdp.jsonl", e))
            self._cdp.enable()
        except Exception:
            self._cdp = None
        try:
            self.page.goto(self.start_url, wait_until="load", timeout=30000)
        except Exception:
            pass  # user may still be navigating; recording continues
        return self

    def _next_seq(self):
        with self._lock:
            self._seq += 1
            return self._seq

    def _bind_page(self, page):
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
            "request": {"method": req.method, "url": req.url,
                        "httpVersion": "",
                        "headers": [{"name": k, "value": v} for k, v in headers.items()],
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

    def _on_finished(self, req, failed: bool):
        st = self._pending.pop(id(req), None)
        if st is None:
            return
        resp = st.pop("_resp", None)
        req_body = st.pop("_req_body", None)
        resp_body, truncated = None, False
        response = None
        if resp is not None:
            try:
                resp_body = resp.body()
            except Exception:
                truncated = True
                if self._cdp:
                    resp_body = self._cdp.try_get_body(req.url)
                    truncated = resp_body is None
            headers = resp.headers
            response = {"status": resp.status, "statusText": resp.ok and "OK" or "",
                        "httpVersion": "", "headers": [{"name": k, "value": v} for k, v in headers.items()],
                        "cookies": [], "redirectURL": resp.header_value("location") or "",
                        "content": {"mimeType": (headers.get("content-type") or "").split(";")[0].strip(),
                                    "size": len(resp_body) if resp_body is not None else 0}}
        st.update({"response": response, "truncated": truncated,
                   "duration_ms": None,
                   "serverIPAddress": ""})
        if failed:
            st["error"] = req.failure or "requestfailed"
        try:
            self.writer.append_entry(st, req_body=req_body, resp_body=resp_body)
        except Exception:
            pass  # a single broken entry must never kill a one-shot recording

    def _on_console(self, msg):
        text = msg.text
        if text.startswith("__RW__"):
            try:
                self.writer.append_jsonl("events.jsonl", json.loads(text[len("__RW__"):]))
                return
            except Exception:
                pass
        self.writer.append_jsonl("console.jsonl",
                                  {"type": msg.type, "text": text, "location": str(msg.location)})

    def _on_ws(self, ws):
        ws.on("framesent", lambda f: self.writer.append_jsonl(
            "ws.jsonl", {"url": ws.url, "direction": "sent", "payload": str(f)}))
        ws.on("framereceived", lambda f: self.writer.append_jsonl(
            "ws.jsonl", {"url": ws.url, "direction": "received", "payload": str(f)}))

    def _on_navigated(self, page, frame):
        try:
            if frame.parent_frame is not None:
                return
            self._shot += 1
            page.screenshot(path=str(self.root / "screenshots" / f"{self._shot:04d}.png"))
            (self.root / "dom" / f"{self._shot:04d}.html").write_text(
                page.content(), encoding="utf-8", errors="replace")
        except Exception:
            pass

    def wait_until_stopped(self, poll_interval=0.5):
        """Block until STOP file appears or all pages close (CLI interactive use)."""
        stop_file = self.root / "STOP"
        while not self.stopped:
            if stop_file.exists():
                break
            try:
                if not self.context.pages:
                    break
            except Exception:
                break
            time.sleep(poll_interval)

    def request_stop(self):
        (self.root / "STOP").write_text("stop", encoding="utf-8")

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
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
            self.context.tracing.stop(path=str(self.root / "trace.zip"))
        except Exception:
            pass
        try:
            self.context.close()
        except Exception:
            pass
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


def _is_textual(mime: str) -> bool:
    mime = mime.lower()
    return mime.startswith(("text/", "application/json", "application/javascript",
                            "application/x-www-form", "application/xml"))
