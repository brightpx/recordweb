"""Incremental bundle writer: each entry hits disk immediately (crash-safe)."""
import copy
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from recordweb import SCHEMA_VERSION
from .blobstore import BlobStore


def existing_max_seq(root) -> int:
    """Highest seq already in entries.jsonl (0 if none) — for resuming a
    stopped bundle without seq collisions."""
    p = Path(root) / "entries.jsonl"
    if not p.exists():
        return 0
    best = 0
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            best = max(best, int(json.loads(line).get("seq") or 0))
        except Exception:
            continue  # torn line from a kill
    return best


def _index_row(entry: dict) -> tuple:
    req = entry.get("request") or {}
    resp = entry.get("response") or {}
    return (
        entry.get("id"), entry.get("seq"), entry.get("startedDateTime"),
        req.get("method"), req.get("url"), entry.get("resourceType"),
        resp.get("status"),
        (resp.get("content") or {}).get("mimeType"),
        (resp.get("content") or {}).get("blobHash"),
        (req.get("postData") or {}).get("blobHash"),
        entry.get("pageId"), bool(entry.get("truncated", False)),
    )


class BundleWriter:
    def __init__(self, root: Path, meta: dict | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "screenshots").mkdir(exist_ok=True)
        (self.root / "dom").mkdir(exist_ok=True)
        self.blobs = BlobStore(self.root / "blobs")
        self.meta = dict(meta or {})
        existing = self.root / "entries.jsonl"
        self._count = len(existing.read_text(encoding="utf-8").splitlines()) if existing.exists() else 0
        self._seq = 0
        self._conn = sqlite3.connect(self.root / "index.sqlite")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS entries(
               id TEXT, seq INTEGER PRIMARY KEY, started TEXT, method TEXT, url TEXT,
               resource_type TEXT, status INTEGER, mime TEXT,
               resp_blob TEXT, req_blob TEXT, page_id TEXT, truncated INTEGER)"""
        )
        self._conn.commit()
        self.manifest_path = self.root / "manifest.json"
        self._write_manifest(stats={"entries": self._count})

    def _write_manifest(self, stats: dict | None = None):
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "created_at": self.meta.get("created_at") or datetime.now(timezone.utc).isoformat(),
            "app": {"name": "recordweb"},
            **self.meta,
            "stats": stats or {"entries": self._count},
        }
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.manifest_path)

    def append_entry(self, entry: dict, req_body: bytes | None = None, resp_body: bytes | None = None) -> str:
        e = copy.deepcopy(entry)
        self._seq = max(self._seq, int(e.get("seq") or 0))
        if req_body is not None:
            h = self.blobs.put(req_body)
            pd = e.setdefault("request", {}).setdefault("postData", {}) or {}
            pd["blobHash"] = h
            pd["size"] = len(req_body)
            e["request"]["postData"] = pd
        if resp_body is not None:
            h = self.blobs.put(resp_body)
            content = e.setdefault("response", {}).setdefault("content", {}) or {}
            content["blobHash"] = h
            content["size"] = len(resp_body)
            e["response"]["content"] = content
        with open(self.root / "entries.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self._count += 1
        self._conn.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", _index_row(e))
        self._conn.commit()
        self._write_manifest()  # stats correct even if killed before finalize()
        return e.get("id") or ""

    def append_jsonl(self, name: str, obj: dict):
        with open(self.root / name, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def finalize(self):
        self._conn.commit()
        self._conn.close()
        self._write_manifest()
