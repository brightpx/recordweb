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
                for line in p.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        self._entries.append(json.loads(line))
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
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def read_bundle(root) -> Bundle:
    return Bundle(Path(root))
