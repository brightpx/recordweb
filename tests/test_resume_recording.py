"""Resuming an existing bundle must continue seq numbering, not restart at 1."""
from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter
from recordweb.recorder.mitm_addon import BundleAddon


def _entry(seq):
    return {"id": str(seq), "seq": seq, "startedDateTime": "t",
            "request": {"method": "GET", "url": "http://o/x", "headers": []},
            "response": {"status": 200, "headers": [], "content": {"mimeType": "text/plain"}},
            "resourceType": "document"}


class _Req:
    method = "GET"; url = "http://o/next"; content = b""
    headers = {"Accept": "text/html"}; timestamp_start = 1700000000.0


class _Resp:
    status_code = 200; reason = "OK"; content = b"hi"
    headers = {"Content-Type": "text/plain"}


class _Flow:
    request = _Req(); response = _Resp()


def test_mitm_addon_resumes_seq_from_existing_bundle(tmp_path):
    root = tmp_path / "b.record"
    w = BundleWriter(root, meta={})
    w.append_entry(_entry(41), resp_body=b"old")
    w.finalize()

    addon = BundleAddon(root)
    addon.response(_Flow())
    addon.done()

    bundle = read_bundle(root)
    assert [e["seq"] for e in bundle.entries()] == [41, 42]
    assert bundle.entries()[-1]["request"]["url"] == "http://o/next"


def test_recorder_session_resumes_seq(tmp_path):
    from recordweb.recorder.playwright_recorder import RecorderSession
    root = tmp_path / "b.record"
    w = BundleWriter(root, meta={})
    w.append_entry(_entry(7), resp_body=b"old")
    w.finalize()
    rec = RecorderSession(root, "http://o/", headed=False, profile_dir=tmp_path / "prof")
    assert rec._next_seq() == 8
