import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "clients"))

from pop_mart_hint_bot import BundleTransport, HintBotError, run_hint_flow  # noqa: E402
from recordweb.bundle.writer import BundleWriter  # noqa: E402

API = "https://prod-apac-api.popmart.com"
SPU = "e001701c-bc46-41a2-9117-a5c8c416b675"


def _entry(seq, path, req_json, resp_json):
    entry = {"id": str(seq), "seq": seq, "startedDateTime": "t",
             "request": {"method": "POST", "url": API + path, "headers": []},
             "response": {"status": 200,
                          "headers": [{"name": "Content-Type", "value": "application/json"}],
                          "content": {"mimeType": "application/json"}},
             "resourceType": "fetch"}
    return entry, json.dumps({"json": req_json}, separators=(",", ":")).encode(), \
        json.dumps({"json": resp_json}, separators=(",", ":")).encode()


def _bundle(tmp_path, locked_by_other=False, remain=1):
    w = BundleWriter(tmp_path / "bot.record", meta={})
    specs = [
        ("/rpc/draw/set/public_assignSet", {"spuId": SPU},
         {"setNo": "setAAA", "isLastBox": False, "boxes": [
             {"boxNo": "boxLocked", "position": 1, "status": "available",
              "isLocked": True, "isLockedByMe": False, "tipsUsedByMe": False},
             {"boxNo": "boxFree", "position": 2, "status": "available",
              "isLocked": False, "isLockedByMe": False, "tipsUsedByMe": False}]}),
        ("/rpc/draw/set/public_checkSetBoxLock", {"spuId": SPU, "boxNo": "boxFree"},
         {"isLockedByOther": locked_by_other, "isLockedByMe": False,
          "lockRemainingSeconds": 280 if locked_by_other else 0}),
        ("/rpc/draw/box/enterBox",
         {"spuId": SPU, "setNo": "setAAA", "boxNos": ["boxFree"]},
         {"setNo": "setAAA", "name_trans": {"th": "X"}}),
        ("/rpc/draw/set/public_getSetBoxesNoLock", {"spuId": SPU, "setNo": "setAAA"},
         {"setNo": "setAAA", "boxes": [], "excludedTips": []}),
        ("/rpc/draw/boxProp/getPropStatus",
         {"spuId": SPU, "setNo": "setAAA", "boxNo": "boxFree"},
         {"tipCardAllowed": True, "remain": {"systemFreeRemaining": remain},
          "step": "available"}),
        ("/rpc/draw/boxProp/useTipCard",
         {"spuId": SPU, "setNo": "setAAA", "boxNo": "boxFree", "type": "system_free"},
         {"skuIds": ["s1", "s2", "s3"], "propType": "free_tips", "isExchange": False}),
    ]
    for i, (path, req, resp) in enumerate(specs, start=1):
        entry, req_body, resp_body = _entry(i, path, req, resp)
        w.append_entry(entry, req_body=req_body, resp_body=resp_body)
    w.finalize()
    return tmp_path / "bot.record"


def test_hint_bot_bundle_flow_skips_locked_box(tmp_path):
    transport = BundleTransport(_bundle(tmp_path))
    result = run_hint_flow(transport, spu_id=SPU)
    assert result["setNo"] == "setAAA"
    assert result["boxNo"] == "boxFree"  # first box isLocked -> skipped
    assert result["boxPosition"] == 2
    assert result["tip"]["skuIds"] == ["s1", "s2", "s3"]
    assert "error" not in result


def test_hint_bot_extracts_session_cookie_from_cookies_json(tmp_path):
    from pop_mart_hint_bot import extract_session_cookie
    from recordweb.bundle.reader import read_bundle
    root = _bundle(tmp_path)
    (root / "cookies.json").write_text(json.dumps(
        [{"name": "better-auth.session_token", "value": "tok123",
          "domain": ".popmart.com", "path": "/", "expires": -1,
          "httpOnly": True, "secure": True, "sameSite": "Lax"}]))
    bundle = read_bundle(root)
    assert extract_session_cookie(bundle) == "better-auth.session_token=tok123"


def test_hint_bot_no_tip_stops_at_status(tmp_path):
    transport = BundleTransport(_bundle(tmp_path))
    result = run_hint_flow(transport, spu_id=SPU, use_tip=False)
    assert result["tip"] is None
    assert result["remain"] == {"systemFreeRemaining": 1}


def test_hint_bot_aborts_when_box_locked_by_other(tmp_path):
    transport = BundleTransport(_bundle(tmp_path, locked_by_other=True))
    with pytest.raises(HintBotError, match="locked by another"):
        run_hint_flow(transport, spu_id=SPU)
