"""FastAPI app: bundle browser, recorder control, export, replay, import."""
import copy
import json
import socket
import subprocess
import sys
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from recordweb.analyzer.catalog import build_catalog
from recordweb.analyzer.redact import redact_entry, redact_text
from recordweb.analyzer.variables import find_variables
from recordweb.bundle.reader import read_bundle
from recordweb.exporter.render import render_export

_STATIC = Path(__file__).parent / "static"
EXPORT_FORMATS = {"curl", "python", "js", "postman", "openapi", "wiremock", "har", "zip", "catalog"}


class RecordStart(BaseModel):
    url: str
    headed: bool = True


def _spawn_recorder(recordings_dir: Path, bundle_id: str, url: str):
    bundle = recordings_dir / bundle_id
    cmd = [sys.executable, "-m", "recordweb", "record", "--url", url, "--bundle", str(bundle)]
    return subprocess.Popen(cmd)


def _spawn_replay(recordings_dir: Path, bundle_id: str, port: int, strict_sequence: bool):
    cmd = [sys.executable, "-m", "recordweb", "replay", str(recordings_dir / bundle_id),
           "--host", "127.0.0.1", "--port", str(port)]
    if strict_sequence:
        cmd.append("--strict-sequence")
    return subprocess.Popen(cmd)


def _free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def create_app(recordings_dir) -> FastAPI:
    recordings = Path(recordings_dir).resolve()
    recordings.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="RecordWeb")
    state = {"recorder": None, "recorder_id": None, "replay": None, "replay_port": None}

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

    def entry_view(bundle, entry, redacted=True):
        view = redact_entry(entry) if redacted else copy.deepcopy(entry)
        for which, key in (("request", "request_body"), ("response", "response_body")):
            raw = bundle.body_text(entry, which)
            node = ((view.get("request") or {}).get("postData") if which == "request"
                    else (view.get("response") or {}).get("content")) or {}
            view[key] = redact_text(raw, node.get("mimeType", "")) if (raw and redacted) else raw
        return view

    @app.get("/", response_class=PlainTextResponse)
    def index():
        return FileResponse(_STATIC / "index.html", media_type="text/html")

    for asset in ("app.js", "style.css"):
        def _asset(name=asset):
            return FileResponse(_STATIC / name)
        app.get(f"/static/{asset}")(_asset)

    @app.get("/api/bundles")
    def list_bundles():
        out = []
        for d in sorted(recordings.iterdir(), key=lambda p: p.name):
            if d.is_dir() and d.name.endswith(".record"):
                b = read_bundle(d)
                out.append({"id": d.name, "created_at": b.manifest.get("created_at"),
                            "start_url": b.manifest.get("start_url"),
                            "stats": b.manifest.get("stats", {})})
        return out

    @app.get("/api/bundles/{bundle_id}")
    def bundle_detail(bundle_id: str):
        bundle = get_bundle(bundle_id)
        return {"id": bundle_id, "manifest": bundle.manifest,
                "entries_count": len(bundle.entries())}

    @app.get("/api/bundles/{bundle_id}/entries")
    def list_entries(bundle_id: str, kind: str | None = None, q: str | None = None,
                     redacted: bool = True):
        bundle = get_bundle(bundle_id)
        views = [entry_view(bundle, e, redacted) for e in bundle.entries()]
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

    @app.get("/api/bundles/{bundle_id}/catalog")
    def catalog(bundle_id: str):
        bundle = get_bundle(bundle_id)
        variables = [{k: v for k, v in var.items() if k != "value"}
                     for var in find_variables(bundle)]
        return {**build_catalog(bundle), "variables": variables}

    @app.get("/api/bundles/{bundle_id}/export/{fmt}")
    def export(bundle_id: str, fmt: str, seq: int | None = Query(default=None),
               redacted: bool = True):
        if fmt not in EXPORT_FORMATS:
            raise HTTPException(400, f"unknown format {fmt}")
        bundle = get_bundle(bundle_id)
        try:
            data, media, filename = render_export(bundle, fmt, seq=seq, redacted=redacted)
        except KeyError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return Response(content=data, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.post("/api/record/start")
    def record_start(body: RecordStart):
        proc = state.get("recorder")
        if proc is not None and proc.poll() is None:
            raise HTTPException(409, "a recording is already running")
        bundle_id = "sess-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6] + ".record"
        state["recorder"] = _spawn_recorder(recordings, bundle_id, body.url)
        state["recorder_id"] = bundle_id
        return {"id": bundle_id, "pid": getattr(state["recorder"], "pid", None)}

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

    @app.post("/api/bundles/{bundle_id}/replay")
    def replay_start(bundle_id: str, strict_sequence: bool = False):
        get_bundle(bundle_id)  # 404 check
        proc = state.get("replay")
        if proc is not None and proc.poll() is None:
            raise HTTPException(409, "replay already running")
        port = _free_port()
        state["replay"] = _spawn_replay(recordings, bundle_id, port, strict_sequence)
        state["replay_port"] = port
        return {"port": port, "url": f"http://127.0.0.1:{port}"}

    @app.post("/api/bundles/{bundle_id}/replay/stop")
    def replay_stop(bundle_id: str):
        proc = state.get("replay")
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            state["replay"] = None
        return {"stopped": proc is not None}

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
