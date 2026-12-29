"""Parallel click-playback loadtest over a recorded bundle.

Each virtual user replays the bundle's clicks.jsonl in its own browser
context (own BundleMatcher state in replay mode, so sequence/stateful
matching cannot leak between users). Modes:
  replay — every request fulfilled from the bundle (offline, default)
  live   — clicks are played on the real website (own/staging sites only)
"""
import math
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from recordweb.bundle.reader import read_bundle
from recordweb.replay.browser_replay import BrowserReplaySession

MAX_USERS = 50


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, math.ceil(pct / 100 * len(ordered)) - 1)
    return round(ordered[idx], 1)


def run_loadtest(bundle_root, users: int = 3, iterations: int = 2,
                 mode: str = "replay", speed: float = 1.0,
                 headless: bool = True, url: str | None = None,
                 stagger_ms: int = 250) -> dict:
    if mode not in ("replay", "live"):
        raise ValueError(f"unknown mode {mode!r} (expected replay|live)")
    if not (1 <= users <= MAX_USERS):
        raise ValueError(f"users must be 1..{MAX_USERS}")
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    bundle = read_bundle(bundle_root)
    clicks = bundle.jsonl("clicks.jsonl")
    if not clicks:
        raise ValueError("bundle has no clicks.jsonl — record with --click-mode first")

    def run_vu(vu_id: int) -> list[dict]:
        if stagger_ms and vu_id > 0:
            time.sleep(vu_id * stagger_ms / 1000)
        out = []
        for it in range(iterations):
            started = time.monotonic()
            steps, ok = [], False
            session = BrowserReplaySession(
                bundle, start_url=url or None, headed=not headless,
                localhost_port=None if mode == "live" else 8766,
                intercept=(mode != "live"))
            try:
                session.start()
                results = session.play_clicks(speed=speed)
                ok = bool(results) and all(r.ok for r in results)
                steps = [{"seq": r.seq, "type": r.type, "ok": r.ok, "ms": r.ms,
                          **({"error": r.error} if r.error else {})} for r in results]
            except Exception as ex:
                steps = [{"seq": 0, "type": "session", "ok": False, "ms": 0,
                          "error": str(ex)[:200]}]
            finally:
                try:
                    session.stop()
                except Exception:
                    pass
            out.append({"vu": vu_id, "iteration": it + 1, "ok": ok,
                        "ms": round((time.monotonic() - started) * 1000, 1),
                        "steps": steps})
        return out

    all_iterations: list[dict] = []
    with ThreadPoolExecutor(max_workers=users) as pool:
        for vu_out in pool.map(run_vu, range(users)):
            all_iterations.extend(vu_out)
    all_iterations.sort(key=lambda r: (r["vu"], r["iteration"]))

    durations = [r["ms"] for r in all_iterations]
    ok_count = sum(1 for r in all_iterations if r["ok"])
    total = len(all_iterations)
    summary = {
        "users": users, "iterations_per_user": iterations, "total": total,
        "ok": ok_count, "failed": total - ok_count,
        "error_rate": round((total - ok_count) / total, 4) if total else 0.0,
        "p50_ms": _percentile(durations, 50),
        "p95_ms": _percentile(durations, 95),
        "max_ms": round(max(durations), 1) if durations else 0.0,
        "median_ms": round(statistics.median(durations), 1) if durations else 0.0,
    }
    return {
        "config": {"bundle": str(bundle_root), "mode": mode, "speed": speed,
                   "users": users, "iterations": iterations},
        "summary": summary,
        "iterations": all_iterations,
    }
