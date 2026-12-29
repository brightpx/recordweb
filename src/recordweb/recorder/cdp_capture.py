"""Best-effort CDP fallback. Non-fatal by design: if CDP disagrees with
Playwright's own capture, the bundle merely loses a redundant layer."""
import base64
from collections import defaultdict, deque


class CdpCapture:
    def __init__(self, session, on_event=None):
        self.session = session
        self.on_event = on_event
        self._by_url = defaultdict(deque)  # url -> queue of CDP requestIds

    def enable(self):
        try:
            self.session.send("Network.enable")
            try:
                # Force fresh fetches through the recorder/proxy instead of
                # cache hits, which would leave resources missing from the
                # bundle (a reused profile's disk cache hides them).
                self.session.send("Network.clearBrowserCache")
            except Exception:
                pass
            self.session.on("Network.responseReceived", self._on_response)
        except Exception:
            pass

    def _on_response(self, params):
        try:
            resp = params.get("response") or {}
            url = resp.get("url")
            rid = params.get("requestId")
            if url and rid:
                self._by_url[url].append(rid)
            if self.on_event:
                self.on_event({"type": "responseReceived", "url": url,
                               "status": resp.get("status"), "mimeType": resp.get("mimeType")})
        except Exception:
            pass

    def discard(self, url: str):
        """Drop the oldest queued requestId for url (its body was already
        captured via Playwright), so a later fallback never pops a stale id."""
        q = self._by_url.get(url)
        if q:
            q.popleft()

    def try_get_body(self, url: str) -> bytes | None:
        try:
            q = self._by_url.get(url)
            if not q:
                return None
            rid = q.popleft()
            out = self.session.send("Network.getResponseBody", {"requestId": rid})
            body = out.get("body") or ""
            return base64.b64decode(body) if out.get("base64Encoded") else body.encode()
        except Exception:
            return None
