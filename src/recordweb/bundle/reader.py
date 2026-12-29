import json
from pathlib import Path

from .blobstore import BlobStore


class Bundle:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.blobs = BlobStore(self.root / "blobs")
        mp = self.root / "manifest.json"
        self.manifest = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else {}
        self._entries = None

    def entries(self, order: str = "seq") -> list[dict]:
        if self._entries is None:
            self._entries = []
            p = self.root / "entries.jsonl"
            if p.exists():
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        self._entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue  # torn last line from a kill: skip, keep the rest
            self._entries.sort(key=lambda e: e.get("seq") or 0)
        return list(self._entries)

    def blob_for(self, entry: dict, which: str) -> bytes | None:
        if which == "response":
            h = ((entry.get("response") or {}).get("content") or {}).get("blobHash")
        else:
            h = ((entry.get("request") or {}).get("postData") or {}).get("blobHash")
        return self.blobs.get(h) if h and self.blobs.exists(h) else None

    def body_text(self, entry: dict, which: str) -> str | None:
        data = self.blob_for(entry, which)
        if data is not None:
            return data.decode("utf-8", errors="replace")
        node = (entry.get("response") or {}).get("content") if which == "response" else (entry.get("request") or {}).get("postData")
        return (node or {}).get("text")

    def jsonl(self, name: str) -> list[dict]:
        p = self.root / name
        if not p.exists():
            return []
        out = []
        for l in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if not l.strip():
                continue
            try:
                out.append(json.loads(l))
            except json.JSONDecodeError:
                continue
        return out

    def cookies(self) -> list[dict]:
        """Session cookies captured at record time: cookies.json (all
        modes) preferred, else Playwright storage-state.json cookies."""
        for name, getter in (
                ("cookies.json", lambda d: d if isinstance(d, list) else []),
                ("storage-state.json", lambda d: d.get("cookies") or [])):
            p = self.root / name
            if p.exists():
                try:
                    return getter(json.loads(p.read_text(encoding="utf-8", errors="replace"))) or []
                except Exception:
                    continue
        return []


def read_bundle(root) -> Bundle:
    return Bundle(Path(root))
