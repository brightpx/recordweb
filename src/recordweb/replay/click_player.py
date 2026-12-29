"""Play back recorded clicks (clicks.jsonl) on a live page object.

Works the same against a bundle-replay page (route-intercepted) and a
real website: steps are located selector-first (id/css/text), falling
back to recorded coordinates scaled by viewport. A visible cursor ring
follows the mouse so a human watching sees every move/click.
"""
import re
import time
from dataclasses import dataclass

_ID_SAFE = re.compile(r"^[\w-]+$")
_CLICK_TYPES = ("click", "input", "submit", "nav", "scroll")


@dataclass
class StepResult:
    seq: int
    type: str
    ok: bool
    ms: float
    error: str = ""


class ClickPlayer:
    def __init__(self, page, clicks: list[dict], speed: float = 1.0):
        self.page = page
        self.clicks = [c for c in clicks if c.get("type") in _CLICK_TYPES]
        self.speed = speed if speed and speed > 0 else 1.0
        self.results: list[StepResult] = []

    # ── cursor ring ──────────────────────────────────────────────────
    def ensure_cursor(self):
        try:
            self.page.evaluate("""() => {
              if (document.getElementById('rw-cursor')) return;
              const d = document.createElement('div');
              d.id = 'rw-cursor';
              d.style.cssText = 'position:fixed;left:0;top:0;width:26px;height:26px;margin:-13px 0 0 -13px;' +
                'border:2px solid #38bdf8;border-radius:50%;pointer-events:none;z-index:2147483647;' +
                'transition:transform .25s ease;box-shadow:0 0 0 2px rgba(56,189,248,.35)';
              document.documentElement.appendChild(d);
              window.__rwMove = (x, y, pulse) => {
                d.style.transform = `translate(${x}px,${y}px) scale(${pulse ? 1.5 : 1})`;
              };
            }""")
        except Exception:
            pass

    def _move_cursor(self, x: float, y: float, pulse: bool = False):
        try:
            self.page.evaluate(f"window.__rwMove && window.__rwMove({x:.1f},{y:.1f},{str(pulse).lower()})")
        except Exception:
            pass
        try:
            self.page.mouse.move(x, y, steps=10)
        except Exception:
            pass

    # ── targeting ────────────────────────────────────────────────────
    def _scaled_point(self, click: dict):
        point = click.get("point") or {}
        x, y = float(point.get("x", 0) or 0), float(point.get("y", 0) or 0)
        recorded_vp = click.get("viewport") or {}
        current = self.page.viewport_size or {}
        if recorded_vp.get("w") and current.get("width"):
            x *= current["width"] / recorded_vp["w"]
        if recorded_vp.get("h") and current.get("height"):
            y *= current["height"] / recorded_vp["h"]
        return x, y

    def _find(self, selector: dict):
        if not selector:
            return None
        candidates = []
        if selector.get("id") and _ID_SAFE.match(str(selector["id"])):
            candidates.append(f"#{selector['id']}")
        if selector.get("css"):
            candidates.append(selector["css"])
        for sel in candidates:
            try:
                loc = self.page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first
            except Exception:
                continue
        if selector.get("text"):
            try:
                loc = self.page.get_by_text(str(selector["text"])[:40], exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first
            except Exception:
                pass
        return None

    def _target_point(self, click: dict):
        loc = self._find(click.get("selector") or {})
        if loc is not None:
            try:
                box = loc.bounding_box()
                if box:
                    return loc, (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            except Exception:
                pass
            return loc, self._scaled_point(click)
        return None, self._scaled_point(click)

    # ── playback ─────────────────────────────────────────────────────
    def play(self) -> list[StepResult]:
        self.ensure_cursor()
        prev_offset = 0
        for click in self.clicks:
            offset = int(click.get("t_offset_ms") or 0)
            delay_ms = min(max(0, offset - prev_offset) / self.speed, 2000)
            prev_offset = offset
            if delay_ms > 30:
                try:
                    self.page.wait_for_timeout(delay_ms)
                except Exception:
                    pass
            started = time.monotonic()
            ctype = click.get("type", "")
            try:
                if ctype == "click":
                    _loc, (x, y) = self._target_point(click)
                    self._move_cursor(x, y, pulse=True)
                    self.page.mouse.click(x, y)
                elif ctype == "input":
                    loc, (x, y) = self._target_point(click)
                    self._move_cursor(x, y)
                    value = ((click.get("input") or {}).get("value"))
                    if loc is not None and value is not None:
                        loc.fill(str(value))
                    else:
                        self.page.mouse.click(x, y)
                elif ctype == "submit":
                    loc, (x, y) = self._target_point(click)
                    if loc is not None:
                        self._move_cursor(x, y, pulse=True)
                        self.page.mouse.click(x, y)
                    else:
                        self.page.keyboard.press("Enter")
                elif ctype == "nav":
                    url = click.get("url") or ""
                    if url and url != self.page.url and not url.startswith("data:"):
                        self.page.goto(url, wait_until="load", timeout=20000)
                        self.ensure_cursor()
                elif ctype == "scroll":
                    self.page.evaluate(
                        f"window.scrollTo({int(click.get('scroll_x') or 0)},{int(click.get('scroll_y') or 0)})")
                if ctype in ("click", "submit", "nav"):
                    try:
                        self.page.wait_for_load_state("load", timeout=3000)
                    except Exception:
                        pass
                    try:  # let fetch handlers from the click settle
                        self.page.wait_for_timeout(min(250 / self.speed, 250))
                    except Exception:
                        pass
                    self.ensure_cursor()
                self.results.append(StepResult(click.get("seq", 0), ctype, True,
                                               round((time.monotonic() - started) * 1000, 1)))
            except Exception as ex:
                self.results.append(StepResult(click.get("seq", 0), ctype, False,
                                               round((time.monotonic() - started) * 1000, 1),
                                               str(ex)[:200]))
        return self.results
