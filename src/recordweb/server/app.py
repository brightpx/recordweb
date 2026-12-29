"""FastAPI app: bundle browser, recorder control, export, replay, import."""
import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from recordweb.agent.presets import (
    OPENCODE_GO_PRESETS,
    OPENCODE_ZEN_PRESETS,
    fetch_opencode_go_models as _fetch_opencode_go_models,
)
from recordweb.analyzer.catalog import build_catalog
from recordweb.analyzer.redact import redact_entry, redact_text
from recordweb.analyzer.variables import find_variables
from recordweb.bundle.reader import read_bundle
from recordweb.exporter.render import render_export

_STATIC = Path(__file__).parent / "static"
EXPORT_FORMATS = {"curl", "python", "js", "postman", "openapi", "wiremock", "har", "zip", "catalog",
                  "playwright", "playwright-ts"}


class RecordStart(BaseModel):
    url: str = ""
    headed: bool = True
    cdp: bool = False
    mode: str = "playwright"  # playwright | cdp | mitm
    click_mode: bool = False


class RecordResume(BaseModel):
    id: str
    mode: str = "mitm"  # mitm | cdp | playwright
    url: str = ""
    click_mode: bool = False


class ScanStart(BaseModel):
    url: str = ""
    max_pages: int = 20
    max_depth: int = 2
    headed: bool = False


class AgentStart(BaseModel):
    url: str = ""
    task: str = ""
    max_steps: int = 50
    headed: bool = True
    session: str = "new"  # new | continue (saved AI session)


class SettingsUpdate(BaseModel):
    model: str = ""


class ReplayBrowserStart(BaseModel):
    url: str = ""
    play_clicks: bool = False
    speed: float = 1.0
    live_images: bool = False
    live_assets: bool = False


class BundleRename(BaseModel):
    name: str = ""


_RESERVED_BASENAMES = {"con", "prn", "aux", "nul",
                       *(f"com{i}" for i in range(1, 10)),
                       *(f"lpt{i}" for i in range(1, 10))}


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_GO_MODELS_TTL = 600.0


def _settings_path(recordings: Path) -> Path:
    return recordings / "settings.json"


def _read_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_settings(recordings: Path) -> dict:
    return _read_json_file(_settings_path(recordings))


def _save_settings(recordings: Path, data: dict) -> None:
    path = _settings_path(recordings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _current_provider(env=None) -> str:
    env = os.environ if env is None else env
    return (env.get("RW_AGENT_PROVIDER") or "openai").strip().lower() or "openai"


def _effective_agent_model(recordings: Path, env=None) -> tuple[str, str]:
    """(model, source) for the next agent run. A model saved in the Settings
    tab applies to OpenCode providers (opencode / opencode-go) and overrides
    RW_LLM_MODEL there because the tab is the user-facing control."""
    from recordweb.agent.runner import _DEFAULT_MODELS
    env = os.environ if env is None else env
    provider = _current_provider(env)
    saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
    if provider in ("opencode-go", "opencode") and saved:
        return saved, "settings"
    env_model = (env.get("RW_LLM_MODEL") or "").strip()
    if env_model:
        return env_model, "env"
    return _DEFAULT_MODELS.get(provider, ""), "default"


def _safe_new_bundle_id(name: str) -> str:
    """Validate a user-chosen bundle name -> '<base>.record' or 400."""
    raw = (name or "").strip()
    base = raw[:-7] if raw.lower().endswith(".record") else raw
    base = base.strip().rstrip(". ")
    if not base or base.lower() in _RESERVED_BASENAMES \
            or any(c in base for c in '<>:"/\\|?*') \
            or any(ord(c) < 32 for c in base):
        raise HTTPException(400, "invalid bundle name")
    return base + ".record"


def _spawn_recorder(recordings_dir: Path, bundle_id: str, url: str, cdp: bool = False,
                    click_mode: bool = False):
    bundle = recordings_dir / bundle_id
    cmd = [sys.executable, "-m", "recordweb", "record", "--url", url, "--bundle", str(bundle)]
    if cdp:
        cmd.append("--cdp")
    if click_mode:
        cmd.append("--click-mode")
    bundle.mkdir(parents=True, exist_ok=True)
    log = open(bundle / "recorder.log", "ab")
    try:
        return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    finally:
        log.close()


def _spawn_mitm_chrome(recordings_dir: Path, bundle_id: str, url: str, click_mode: bool = False):
    """Resume into an existing bundle via mitmproxy + normal Chrome."""
    bundle = recordings_dir / bundle_id
    cmd = [sys.executable, "-m", "recordweb", "mitm-chrome",
           "--bundle", str(bundle), "--listen-port", "8080"]
    if url:
        cmd += ["--url", url]
    if click_mode:
        cmd.append("--click-mode")
    return subprocess.Popen(cmd)


def _spawn_scan(recordings_dir: Path, prefix: str, url: str,
                max_pages: int, max_depth: int, headed: bool = False):
    """Run the auto-scan CLI as a subprocess; sub-bundles land flattened
    in the recordings dir with a shared name prefix (+ <prefix>scan.json)."""
    cmd = [sys.executable, "-m", "recordweb", "scan", "--url", url,
           "--out", str(recordings_dir), "--max-pages", str(max_pages),
           "--max-depth", str(max_depth), "--prefix", prefix,
           "--manifest", f"{prefix}scan.json"]
    if headed:
        cmd.append("--headed")
    log = open(recordings_dir / f"{prefix}scan.log", "ab")
    try:
        return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    finally:
        log.close()


def _spawn_agent(recordings_dir: Path, run_id: str, url: str, task: str,
                 max_steps: int, headed: bool = True, model: str | None = None,
                 resume: bool = False):
    """Run one browser-use agent task as a subprocess (runner CLI)."""
    runs_dir = recordings_dir / "agent-runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    out_path = runs_dir / f"{run_id}.json"
    cmd = [sys.executable, "-m", "recordweb.agent.runner", "--url", url,
           "--task", task, "--out", str(out_path),
           "--max-steps", str(max_steps),
           "--session-dir", str(recordings_dir / "agent-session")]
    if model:
        cmd += ["--model", model]
    if resume:
        cmd.append("--continue")
    if not headed:
        cmd.append("--headless")
    log = open(runs_dir / f"{run_id}.log", "ab")
    try:
        return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    finally:
        log.close()


def _spawn_browser_replay(recordings_dir: Path, bundle_id: str, url: str,
                          play_clicks: bool = False, speed: float = 1.0,
                          live_images: bool = False, live_assets: bool = False):
    """Open a headed Chromium replaying the recorded site (HTML, clickable)."""
    bundle = recordings_dir / bundle_id
    cmd = [sys.executable, "-m", "recordweb", "replay-browser",
           "--bundle", str(bundle)]
    if url:
        cmd += ["--url", url]
    if play_clicks:
        cmd += ["--play-clicks", "--speed", str(speed)]
    if live_images:
        cmd.append("--live-images")
    if live_assets:
        cmd.append("--live-assets")
    return subprocess.Popen(cmd)


def _start_replay_inprocess(bundle_root: Path, strict_sequence: bool):
    """Run the mock server in a thread bound to port 0 (OS-assigned).

    Eliminates the free-port race entirely: no close-then-rebind window,
    and the OS-chosen port is read back from the listening socket.
    """
    from recordweb.replay.mock_server import ReplayConfig, create_app as mock_app
    cfg = ReplayConfig(strict_sequence=strict_sequence)
    server = uvicorn.Server(uvicorn.Config(mock_app(bundle_root, cfg),
                                           host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("replay server failed to start")
    port = server.servers[0].sockets[0].getsockname()[1]
    return {"server": server, "thread": thread, "port": port}


def create_app(recordings_dir) -> FastAPI:
    recordings = Path(recordings_dir).resolve()
    recordings.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="RecordWeb")
    state = {"recorder": None, "recorder_id": None, "replay": None, "replay_port": None,
             "go_models_cache": None, "settings_lock": threading.Lock()}

    @app.middleware("http")
    async def _localhost_only(request: Request, call_next):
        # DNS-rebinding guard: this API can read raw secrets and start
        # recordings, so only serve browsers whose Host is local.
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host and host not in {"localhost", "127.0.0.1", "::1", "testserver"}:
            return JSONResponse(status_code=403, content={"detail": "local Host only"})
        return await call_next(request)

    def get_bundle(bundle_id: str):
        if not bundle_id or "/" in bundle_id or "\\" in bundle_id or ".." in bundle_id \
                or not bundle_id.endswith(".record"):
            raise HTTPException(404, "bundle not found")
        root = recordings / bundle_id
        if not root.is_dir():
            raise HTTPException(404, "bundle not found")
        return read_bundle(root)

    def entry_view(bundle, entry, redacted=True, include_bodies=True):
        view = redact_entry(entry) if redacted else copy.deepcopy(entry)
        if include_bodies:
            for which, key in (("request", "request_body"), ("response", "response_body")):
                raw = bundle.body_text(entry, which)
                node = ((view.get("request") or {}).get("postData") if which == "request"
                        else (view.get("response") or {}).get("content")) or {}
                view[key] = redact_text(raw, node.get("mimeType", "")) if (raw and redacted) else raw
        return view

    def _reg_domain(host: str) -> str:
        parts = [p for p in (host or "").split(".") if p]
        return ".".join(parts[-2:]) if len(parts) > 2 else (host or "")

    def _main_domain(entries) -> str:
        """Registrable domain with the most entries (all subdomains vote
        together: www + api + cdn of the real site beat tracker hosts)."""
        from collections import Counter
        counts = Counter()
        for e in entries:
            u = (e.get("request") or {}).get("url") or ""
            if u.startswith(("http://", "https://")):
                host = urlsplit(u).hostname or ""
                if host:
                    counts[_reg_domain(host)] += 1
        return counts.most_common(1)[0][0] if counts else ""

    def bundle_start_url(bundle):
        """Original page URL for display: manifest value, or derived from
        the first HTML document entry (MITM bundles leave it empty).
        Metadata-only derivation — no blob reads, safe for list views."""
        url = bundle.manifest.get("start_url") or ""
        if url:
            return url
        try:
            entries = bundle.entries()
            cands = []
            for e in entries:
                req = e.get("request") or {}
                if (req.get("method") or "").upper() != "GET":
                    continue
                mime = (((e.get("response") or {}).get("content") or {}).get("mimeType") or "").lower()
                if "html" not in mime and (e.get("resourceType") or "").lower() != "document":
                    continue
                u = req.get("url") or ""
                if not u.startswith(("http://", "https://")):
                    continue
                parsed = urlsplit(u)
                depth = len([s for s in parsed.path.split("/") if s])
                cands.append((depth, e.get("seq", 0), u, parsed.hostname or ""))
            if cands:
                # Main site = registrable domain with most entries overall
                # (its API/CDN subdomains included; tracker pixels on
                # their own domain can outnumber real HTML documents).
                domain = _main_domain(entries)
                pool = [c for c in cands if _reg_domain(c[3]) == domain] or cands
                # Shallowest clean URL first (query-laden tracker/beacon
                # URLs lose to plain page paths at the same depth).
                pool.sort(key=lambda c: (c[0], 1 if urlsplit(c[2]).query else 0, c[1]))
                return pool[0][2]
            return ((entries[0].get("request") or {}).get("url") or "") if entries else ""
        except Exception:
            return ""

    def _last_page_url(bundle):
        """URL of the most recent HTML document of the bundle's main
        domain — where a resumed session should reopen the browser
        (จุดเดิมที่ค้างไว้). Tracker pixels recorded afterwards (e.g.
        Google conversion beacons on another domain) must not win."""
        try:
            entries = bundle.entries()
            domain = _main_domain(entries)
            best_url, best_seq = "", -1
            for e in entries:
                req = e.get("request") or {}
                if (req.get("method") or "").upper() != "GET":
                    continue
                mime = (((e.get("response") or {}).get("content") or {}).get("mimeType") or "").lower()
                if "html" not in mime and (e.get("resourceType") or "").lower() != "document":
                    continue
                u = req.get("url") or ""
                if not u.startswith(("http://", "https://")):
                    continue
                if domain and _reg_domain(urlsplit(u).hostname or "") != domain:
                    continue
                seq = e.get("seq", 0)
                if seq >= best_seq:
                    best_url, best_seq = u, seq
            return best_url
        except Exception:
            return ""

    @app.get("/", response_class=PlainTextResponse)
    def index():
        return FileResponse(_STATIC / "index.html", media_type="text/html")

    for asset in ("app.js", "style.css"):
        def _asset(name=asset):
            return FileResponse(_STATIC / name)
        app.get(f"/static/{asset}")(_asset)

    @app.get("/static/vendor/rrweb.min.js")
    def _rrweb_vendor():
        from recordweb.recorder.playwright_recorder import RRWEB_VENDOR
        return FileResponse(RRWEB_VENDOR / "rrweb.min.js", media_type="application/javascript")

    @app.get("/api/bundles")
    def list_bundles():
        """Unified sidebar list: recorded bundles (origin record/scan) plus
        AI-agent entries (origin agent). Agent entries are metadata-only —
        run task/result text is never included in this list payload."""
        out = []
        for d in sorted(recordings.iterdir(), key=lambda p: p.name):
            if d.is_dir() and d.name.endswith(".record"):
                b = read_bundle(d)
                out.append({"id": d.name, "kind": "bundle",
                            "origin": "scan" if d.name.startswith("scan-") else "record",
                            "created_at": b.manifest.get("created_at"),
                            "start_url": bundle_start_url(b),
                            "stats": b.manifest.get("stats", {})})
        # Saved AI session (single persistent conversation) as one entry.
        try:
            sess = _agent_session_info()
        except Exception:
            sess = {"exists": False}
        if sess.get("exists"):
            out.append({
                "id": "agent-session", "kind": "agent-session", "origin": "agent",
                "created_at": sess.get("updated_at"),
                "start_url": sess.get("last_url") or "",
                "stats": {"entries": sess.get("turns") or 0,
                          "turns": sess.get("turns") or 0},
                "in_progress": bool(sess.get("in_progress")),
                "has_browser_state": bool(sess.get("has_browser_state")),
            })
        # Past AI agent runs (newest first), metadata only.
        runs_dir = recordings / "agent-runs"
        if runs_dir.is_dir():
            run_files = sorted(
                (p for p in runs_dir.glob("run-*.json") if p.is_file()),
                key=lambda p: p.stat().st_mtime, reverse=True)
            for p in run_files:
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                try:
                    steps = int(data.get("steps") or 0)
                except Exception:
                    steps = 0
                out.append({
                    "id": p.stem, "kind": "agent-run", "origin": "agent",
                    "created_at": datetime.fromtimestamp(
                        p.stat().st_mtime, tz=timezone.utc).isoformat(),
                    "start_url": str(data.get("url") or ""),
                    "stats": {"entries": steps, "steps": steps},
                    "successful": bool(data.get("successful")),
                    "error": str(data.get("error") or "")[:200],
                    "model": str(data.get("model") or ""),
                })
        return out

    @app.get("/api/bundles/{bundle_id}")
    def bundle_detail(bundle_id: str):
        bundle = get_bundle(bundle_id)
        return {"id": bundle_id, "manifest": bundle.manifest,
                "start_url": bundle_start_url(bundle),
                "entries_count": len(bundle.entries())}

    @app.get("/api/bundles/{bundle_id}/entries")
    def list_entries(bundle_id: str, kind: str | None = None, q: str | None = None,
                     redacted: bool = True, with_bodies: bool = False):
        bundle = get_bundle(bundle_id)
        # List view: metadata only by default (full bodies made this
        # endpoint >100MB / tens of seconds on large bundles).
        views = [entry_view(bundle, e, redacted, include_bodies=with_bodies)
                 for e in bundle.entries()]
        if kind:
            from recordweb.analyzer.catalog import classify
            views = [v for v in views if classify(v) == kind]
        if q:
            views = [v for v in views if q.lower() in ((v.get("request") or {}).get("url", "").lower())]
        return views

    @app.get("/api/bundles/{bundle_id}/entries/{seq}")
    def get_entry(bundle_id: str, seq: int, redacted: bool = True):
        bundle = get_bundle(bundle_id)
        e = next((x for x in bundle.entries() if x.get("seq") == seq), None)
        if e is None:
            raise HTTPException(404, "entry not found")
        return entry_view(bundle, e, redacted)

    @app.get("/api/bundles/{bundle_id}/rrweb-events")
    def rrweb_events(bundle_id: str):
        return get_bundle(bundle_id).jsonl("rrweb.jsonl")

    @app.get("/api/bundles/{bundle_id}/rrweb-player")
    def rrweb_player(bundle_id: str):
        get_bundle(bundle_id)  # 404 check
        from fastapi.responses import HTMLResponse
        html = """<!doctype html><meta charset=utf-8><title>rrweb replay</title>
<script src="/static/vendor/rrweb.min.js"></script>
<div id="stage"></div><p id="msg">loading rrweb events…</p>
<script>
fetch("/api/bundles/""" + bundle_id + """/rrweb-events").then(r=>r.json()).then(events=>{
  if(!events.length){document.getElementById('msg').textContent='no rrweb events in this bundle (record with rrweb enabled)';return;}
  if(window.rrweb && rrweb.Replayer){
    const replayer = new rrweb.Replayer(events,{root:document.getElementById('stage')});
    document.getElementById('msg').textContent='rrweb replay — ' + events.length + ' events';
    replayer.play();
  } else {
    document.getElementById('msg').textContent = events.length + ' rrweb events loaded (Replayer unavailable in this bundle build)';
  }
});
</script>"""
        return HTMLResponse(html)

    @app.get("/api/bundles/{bundle_id}/catalog")
    def catalog(bundle_id: str):
        bundle = get_bundle(bundle_id)
        variables = [{k: v for k, v in var.items() if k != "value"}
                     for var in find_variables(bundle)]
        return {**build_catalog(bundle), "variables": variables}

    @app.get("/api/bundles/{bundle_id}/export/{fmt}")
    def export(bundle_id: str, fmt: str, seq: int | None = Query(default=None),
               redacted: bool = True, llm: bool = False):
        if fmt not in EXPORT_FORMATS:
            raise HTTPException(400, f"unknown format {fmt}")
        bundle = get_bundle(bundle_id)
        try:
            data, media, filename = render_export(bundle, fmt, seq=seq, redacted=redacted, llm=llm)
        except KeyError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return Response(content=data, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def _scan_proc():
        proc = state.get("scan_proc")
        if proc is not None and proc.poll() is not None:
            state["scan_proc"] = None  # finished on its own
            return None
        return proc

    def _agent_proc():
        proc = state.get("agent_proc")
        if proc is not None and proc.poll() is not None:
            state["agent_proc"] = None  # finished on its own
            return None
        return proc

    def _agent_log_tail(max_lines: int = 25) -> str:
        lp = state.get("agent_log")
        if not lp:
            return ""
        try:
            lines = Path(lp).read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max_lines:])
        except Exception:
            return ""

    def _agent_result():
        op = state.get("agent_out")
        if not op:
            return None
        try:
            return json.loads(Path(op).read_text(encoding="utf-8"))
        except Exception:
            return None

    def _agent_session_info() -> dict:
        """Saved AI session metadata for the UI (conversation + browser state)."""
        d = recordings / "agent-session"
        meta = _read_json_file(d / "session.json")
        hist = d / "history.json"
        exists = bool(meta) and hist.exists() and hist.stat().st_size > 0
        if not exists:
            return {"exists": False}
        bstate = d / "browser_state.json"
        has_browser = False
        if bstate.exists() and bstate.stat().st_size > 0:
            try:
                st = json.loads(bstate.read_text(encoding="utf-8"))
                has_browser = bool(isinstance(st, dict)
                                   and (st.get("cookies") or st.get("origins")))
            except Exception:
                has_browser = False
        try:
            turns = int(meta.get("turns") or 0)
        except Exception:
            turns = 0
        return {
            "exists": True,
            "in_progress": bool(meta.get("in_progress")),
            "turns": turns,
            "updated_at": meta.get("updated_at"),
            "last_task": str(meta.get("last_task")
                             or meta.get("pending_task") or "")[:300],
            "last_url": str(meta.get("last_url")
                            or meta.get("pending_url") or ""),
            "has_browser_state": has_browser,
        }

    def _scan_pages_done() -> int:
        mp = state.get("scan_manifest")
        if not mp:
            return 0
        try:
            return len(json.loads(Path(mp).read_text(encoding="utf-8")).get("pages") or [])
        except Exception:
            return 0

    @app.post("/api/record/start")
    def record_start(body: RecordStart):
        mode = "cdp" if body.cdp else body.mode
        if mode not in ("mitm", "cdp", "playwright"):
            raise HTTPException(400, f"unknown record mode {mode}")
        proc = state.get("recorder")
        if proc is not None and proc.poll() is None:
            raise HTTPException(409, "a recording is already running")
        if _scan_proc() is not None:
            raise HTTPException(409, "a scan is already running")
        if _agent_proc() is not None:
            raise HTTPException(409, "an AI agent run is already running")
        bundle_id = "sess-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6] + ".record"
        if mode == "mitm":
            # New bundle via mitmproxy + normal Chrome (mitm-chrome creates
            # the bundle dir itself; same spawn as resume-into-existing).
            state["recorder"] = _spawn_mitm_chrome(recordings, bundle_id, body.url, body.click_mode)
        else:
            state["recorder"] = _spawn_recorder(recordings, bundle_id, body.url,
                                                 mode == "cdp", body.click_mode)
        state["recorder_id"] = bundle_id
        return {"id": bundle_id, "mode": mode,
                "pid": getattr(state["recorder"], "pid", None)}

    @app.post("/api/record/stop")
    def record_stop():
        proc = state.get("recorder")
        bundle_id = state.get("recorder_id")
        if proc is None:
            return {"stopped": False}
        bundle = recordings / bundle_id
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "STOP").write_text("stop", encoding="utf-8")
        try:
            proc.wait(timeout=20)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        state["recorder"] = None
        state["recorder_id"] = None
        return {"stopped": True, "id": bundle_id}

    @app.post("/api/record/scan")
    def scan_start(body: ScanStart):
        from recordweb.recorder.scanner import reg_domain
        url = (body.url or "").strip()
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(400, "scan requires an http(s) URL")
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None:
            raise HTTPException(409, "a recording, scan or agent run is already running")
        prefix = (f"scan-{reg_domain(parsed.hostname)}-"
                  f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-")
        max_pages = min(max(int(body.max_pages or 20), 1), 200)
        max_depth = min(max(int(body.max_depth), 0), 5)
        proc = _spawn_scan(recordings, prefix, url, max_pages, max_depth, body.headed)
        state["scan_proc"] = proc
        state["scan_prefix"] = prefix
        state["scan_url"] = url
        state["scan_manifest"] = str(recordings / f"{prefix}scan.json")
        return {"prefix": prefix, "url": url, "pid": getattr(proc, "pid", None)}

    @app.post("/api/record/scan/stop")
    def scan_stop():
        proc = _scan_proc()
        if proc is None:
            return {"stopped": False}
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        state["scan_proc"] = None
        return {"stopped": True, "prefix": state.get("scan_prefix")}

    def _settings_payload():
        provider = _current_provider()
        saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
        effective, source = _effective_agent_model(recordings)
        cache = state.get("go_models_cache")
        if provider == "opencode":
            presets = OPENCODE_ZEN_PRESETS
            models_source = "preset"
        else:
            presets = cache["models"] if cache else OPENCODE_GO_PRESETS
            models_source = cache["source"] if cache else "preset"
        return {
            "provider": provider,
            "selected_model": saved,
            "effective_model": effective,
            "effective_source": source,
            "presets": presets,
            "models_source": models_source,
        }

    @app.get("/api/settings")
    def settings_get():
        return _settings_payload()

    @app.post("/api/settings")
    def settings_post(body: SettingsUpdate):
        model = (body.model or "").strip()
        if model and not _MODEL_ID_RE.match(model):
            raise HTTPException(400, "invalid model id")
        with state["settings_lock"]:
            data = _load_settings(recordings)
            if model:
                data["opencode_go_model"] = model
            else:
                data.pop("opencode_go_model", None)
            _save_settings(recordings, data)
        return _settings_payload()

    @app.get("/api/settings/models")
    def settings_models(refresh: bool = Query(default=False)):
        if _current_provider() == "opencode":
            return {"models": OPENCODE_ZEN_PRESETS, "source": "preset",
                    "cached": False, "error": None}
        cache = state.get("go_models_cache")
        now = time.time()
        if cache and not refresh and now - cache["ts"] < _GO_MODELS_TTL:
            return {"models": cache["models"], "source": cache["source"],
                    "cached": True, "error": cache.get("error")}
        try:
            models = _fetch_opencode_go_models()
            state["go_models_cache"] = {"models": models, "source": "live",
                                        "ts": now, "error": None}
            return {"models": models, "source": "live", "cached": False, "error": None}
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"[:200]
            if cache:
                return {"models": cache["models"], "source": cache["source"],
                        "cached": True, "error": err}
            return {"models": OPENCODE_GO_PRESETS, "source": "preset",
                    "cached": False, "error": err}

    @app.post("/api/agent/run")
    def agent_run(body: AgentStart):
        task = (body.task or "").strip()
        if not task:
            raise HTTPException(400, "task is required")
        url = (body.url or "").strip()
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise HTTPException(400, "url must be http(s)")
        session_mode = (body.session or "new").strip().lower()
        if session_mode not in ("new", "continue"):
            raise HTTPException(400, "session must be 'new' or 'continue'")
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None:
            raise HTTPException(409, "a recording, scan or agent run is already running")
        run_id = ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                  + "-" + uuid.uuid4().hex[:6])
        max_steps = min(max(int(body.max_steps or 50), 1), 200)
        provider = _current_provider()
        saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
        model = saved if (provider in ("opencode-go", "opencode") and saved) else None
        resume = session_mode == "continue"
        proc = _spawn_agent(recordings, run_id, url, task, max_steps, body.headed,
                            model, resume=resume)
        runs_dir = recordings / "agent-runs"
        state["agent_proc"] = proc
        state["agent_id"] = run_id
        state["agent_url"] = url
        state["agent_task"] = task
        state["agent_out"] = str(runs_dir / f"{run_id}.json")
        state["agent_log"] = str(runs_dir / f"{run_id}.log")
        return {"id": run_id, "pid": getattr(proc, "pid", None), "url": url,
                "model": _effective_agent_model(recordings)[0],
                "session": session_mode}

    @app.post("/api/agent/stop")
    def agent_stop():
        proc = _agent_proc()
        if proc is None:
            return {"stopped": False}
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        state["agent_proc"] = None
        return {"stopped": True, "id": state.get("agent_id")}

    @app.post("/api/record/resume")
    def record_resume(body: RecordResume):
        """Continue recording into an existing bundle (seq numbering resumes
        from the bundle's last entry in all three modes)."""
        if body.mode not in ("mitm", "cdp", "playwright"):
            raise HTTPException(400, f"unknown resume mode {body.mode}")
        bundle = get_bundle(body.id)  # 404 + .record validation
        proc = state.get("recorder")
        if proc is not None and proc.poll() is None:
            raise HTTPException(409, "a recording is already running")
        if _scan_proc() is not None:
            raise HTTPException(409, "a scan is already running")
        if _agent_proc() is not None:
            raise HTTPException(409, "an AI agent run is already running")
        url = body.url or _last_page_url(bundle) or bundle_start_url(bundle)
        stop = recordings / body.id / "STOP"
        if stop.exists():
            stop.unlink()  # stale STOP from the previous session
        if body.mode == "mitm":
            proc = _spawn_mitm_chrome(recordings, body.id, url, body.click_mode)
        elif body.mode == "cdp":
            proc = _spawn_recorder(recordings, body.id, url, True, body.click_mode)
        else:
            proc = _spawn_recorder(recordings, body.id, url, False, body.click_mode)
        state["recorder"] = proc
        state["recorder_id"] = body.id
        return {"id": body.id, "pid": getattr(proc, "pid", None),
                "mode": body.mode, "resumed": True}

    @app.post("/api/record/status")
    @app.get("/api/record/status")
    def record_status():
        proc = state.get("recorder")
        running = proc is not None and proc.poll() is None
        if proc is not None and not running:
            state["recorder"] = None  # died on its own: UI must not show running
            state["recorder_id"] = None
        replay = state.get("replay")
        replay_running = bool(replay and replay["thread"].is_alive())
        browser = state.get("browser_replay") or {}
        browser_proc = browser.get("proc") if isinstance(browser, dict) else None
        browser_running = bool(browser_proc is not None and browser_proc.poll() is None)
        if browser and not browser_running:
            state["browser_replay"] = None
            state["browser_replay_bundle"] = None
            state["browser_replay_url"] = None
        scan_proc_live = _scan_proc() is not None
        return {"running": running, "id": state.get("recorder_id"),
                "pid": getattr(proc, "pid", None), "replay_running": replay_running,
                "scan_running": scan_proc_live, "scan_url": state.get("scan_url"),
                "scan_prefix": state.get("scan_prefix"),
                "scan_pages": _scan_pages_done(),
                "agent_running": _agent_proc() is not None,
                "agent_id": state.get("agent_id"), "agent_url": state.get("agent_url"),
                "agent_task": (state.get("agent_task") or "")[:120],
                "agent_model": _effective_agent_model(recordings)[0],
                "agent_log_tail": _agent_log_tail(),
                "agent_result": _agent_result(),
                "agent_session": _agent_session_info(),
                "replay_port": replay["port"] if replay_running else None,
                "replay_bundle": state.get("replay_bundle") if replay_running else None,
                "browser_replay_running": browser_running,
                "browser_replay_bundle": state.get("browser_replay_bundle") if browser_running else None,
                "browser_replay_url": state.get("browser_replay_url") if browser_running else None}

    @app.post("/api/bundles/{bundle_id}/replay")
    def replay_start(bundle_id: str, strict_sequence: bool = False):
        get_bundle(bundle_id)  # 404 check
        current = state.get("replay")
        if current is not None and current["thread"].is_alive():
            raise HTTPException(409, "replay already running")
        state["replay"] = _start_replay_inprocess(recordings / bundle_id, strict_sequence)
        state["replay_bundle"] = bundle_id
        port = state["replay"]["port"]
        return {"port": port, "url": f"http://127.0.0.1:{port}"}

    @app.post("/api/bundles/{bundle_id}/replay/stop")
    def replay_stop(bundle_id: str):
        current = state.get("replay")
        stopped = current is not None
        if current is not None:
            current["server"].should_exit = True
            current["thread"].join(timeout=5)
            state["replay"] = None
            state["replay_bundle"] = None
        return {"stopped": stopped}

    @app.post("/api/bundles/{bundle_id}/replay-browser")
    def replay_browser_start(bundle_id: str, body: ReplayBrowserStart = ReplayBrowserStart()):
        """Open the recorded site in a real browser window (HTML, clickable)."""
        bundle = get_bundle(bundle_id)  # 404 check
        current = state.get("browser_replay") or {}
        proc = current.get("proc") if isinstance(current, dict) else None
        if proc is not None and proc.poll() is None:
            raise HTTPException(409, "browser replay already running")
        start_url = body.url or bundle.manifest.get("start_url") or ""
        if not start_url:
            from recordweb.replay.browser_replay import default_start_url
            start_url = default_start_url(bundle)
        stop = recordings / bundle_id / "REPLAY_STOP"
        if stop.exists():
            stop.unlink()
        proc = _spawn_browser_replay(recordings, bundle_id, start_url,
                                     body.play_clicks, body.speed, body.live_images,
                                     body.live_assets)
        parsed = urlsplit(start_url)
        path = parsed.path or "/"
        query = f"?{parsed.query}" if parsed.query else ""
        display_url = f"http://127.0.0.1:8766{path}{query}"
        state["browser_replay"] = {"proc": proc, "bundle": bundle_id}
        state["browser_replay_bundle"] = bundle_id
        state["browser_replay_url"] = display_url
        return {"pid": getattr(proc, "pid", None), "bundle": bundle_id, "url": display_url}

    @app.post("/api/bundles/{bundle_id}/replay-browser/stop")
    def replay_browser_stop(bundle_id: str):
        current = state.get("browser_replay") or {}
        proc = current.get("proc") if isinstance(current, dict) else None
        if proc is None or proc.poll() is not None:
            state["browser_replay"] = None
            state["browser_replay_bundle"] = None
            state["browser_replay_url"] = None
            return {"stopped": False}
        bundle_dir = recordings / bundle_id
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "REPLAY_STOP").write_text("stop", encoding="utf-8")
        try:
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        state["browser_replay"] = None
        state["browser_replay_bundle"] = None
        state["browser_replay_url"] = None
        return {"stopped": True}

    def _assert_bundle_not_in_use(bundle_id: str):
        rec = state.get("recorder")
        if state.get("recorder_id") == bundle_id and rec is not None and rec.poll() is None:
            raise HTTPException(409, "bundle is currently being recorded")
        replay = state.get("replay")
        if state.get("replay_bundle") == bundle_id and replay is not None and replay["thread"].is_alive():
            raise HTTPException(409, "bundle is currently being replayed")
        browser = state.get("browser_replay") or {}
        browser_proc = browser.get("proc") if isinstance(browser, dict) else None
        if state.get("browser_replay_bundle") == bundle_id and browser_proc is not None and browser_proc.poll() is None:
            raise HTTPException(409, "bundle is currently being replayed in a browser")

    @app.delete("/api/bundles/{bundle_id}")
    def delete_bundle(bundle_id: str):
        get_bundle(bundle_id)  # 404 + .record/traversal validation
        _assert_bundle_not_in_use(bundle_id)
        import shutil
        shutil.rmtree(recordings / bundle_id)
        return {"deleted": True, "id": bundle_id}

    @app.post("/api/bundles/{bundle_id}/rename")
    def rename_bundle(bundle_id: str, body: BundleRename):
        get_bundle(bundle_id)  # 404 + .record/traversal validation
        new_id = _safe_new_bundle_id(body.name)
        if new_id == bundle_id:
            return {"id": bundle_id, "new_id": new_id}
        _assert_bundle_not_in_use(bundle_id)
        target = recordings / new_id
        if target.exists():
            raise HTTPException(409, "a bundle with that name already exists")
        (recordings / bundle_id).rename(target)
        return {"id": bundle_id, "new_id": new_id}

    @app.post("/api/bundles/import")
    async def import_zip(file: UploadFile = File(...)):
        data = await file.read()
        import io
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except Exception:
            raise HTTPException(400, "not a zip file")
        members = [m for m in zf.namelist() if not m.endswith("/")]
        tops = {m.split("/")[0] for m in members}
        if len(tops) == 1 and next(iter(tops)).endswith(".record"):
            target_id = next(iter(tops))
            strip = target_id + "/"
        else:
            target_id = "imported-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6] + ".record"
            strip = ""
        target = (recordings / target_id).resolve()
        if (recordings / target_id).exists():
            raise HTTPException(409, f"bundle {target_id} already exists")
        # Validate EVERY member against the target bundle dir BEFORE writing
        # anything, so a bad zip leaves nothing (and no sibling) behind.
        planned = []
        for name in members:
            rel = name[len(strip):] if strip and name.startswith(strip) else name
            if not rel or rel.startswith(("/", "\\")) or ":" in rel.split("/")[0]:
                raise HTTPException(400, f"unsafe path in zip: {name}")
            dest = (target / rel).resolve()
            if dest != target and target not in dest.parents:
                raise HTTPException(400, f"unsafe path in zip: {name}")
            planned.append((name, dest))
        for name, dest in planned:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(name))
        return {"id": target_id}

    return app


def serve(recordings_dir="recordings", host="127.0.0.1", port=8765):
    uvicorn.run(create_app(recordings_dir), host=host, port=port)
