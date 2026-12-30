"""FastAPI app: bundle browser, recorder control, export, replay, import."""
import copy
import json
import os
import re
import httpx
import shutil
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
from recordweb.analyzer.secret_scan import scan_secrets
from recordweb.analyzer.visual_diff import compare_images
from recordweb.loadtest.api_runner import generate_cases, run_api_checks, to_junit
from recordweb.loadtest.runner import run_loadtest
from recordweb.analyzer.variables import find_variables
from recordweb.bundle.reader import read_bundle
from recordweb.exporter.codegen import generate_codegen_script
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
    max_steps: int = 300
    headed: bool = True
    session: str = "new"  # new | continue (saved AI session)
    keep_browser_open: bool = True  # leave Chrome window open after the run


class GoldenCreate(BaseModel):
    name: str = ""
    note: str = ""


class CleanupRequest(BaseModel):
    older_than_days: int = 30


class ApiTestRequest(BaseModel):
    mode: str = "regression"  # regression | load | cases
    users: int = 5
    duration_s: float = 15
    base_url: str = ""


class TestCasesRequest(BaseModel):
    negatives: bool = True


class VisualDiffRequest(BaseModel):
    a: str = ""
    b: str = ""


class LoadtestRequest(BaseModel):
    users: int = 3
    iterations: int = 2
    mode: str = "replay"  # replay | live
    speed: float = 1.0
    url: str = ""


class ScheduleCreate(BaseModel):
    name: str = ""
    kind: str = ""  # golden | agent
    target: str = ""
    url: str = ""
    task: str = ""
    interval_minutes: int = 60
    enabled: bool = True
    webhook_url: str = ""
    max_repair_attempts: int = 1
    max_steps: int = 100


class SettingsUpdate(BaseModel):
    # None = leave unchanged; "" = clear back to the server default.
    model: str | None = None
    reasoning_effort: str | None = None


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
_REASONING_EFFORTS = {"low", "medium", "high", "max"}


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


def _effective_reasoning_effort(recordings: Path, env=None) -> tuple[str, str]:
    """(effort, source) for the next agent run. A level saved in the Settings
    tab applies to OpenCode providers (opencode / opencode-go); otherwise
    RW_REASONING_EFFORT from the server environment, else "" (model default)."""
    env = os.environ if env is None else env
    provider = _current_provider(env)
    saved = str(_load_settings(recordings).get("reasoning_effort") or "").strip().lower()
    if provider in ("opencode-go", "opencode") and saved in _REASONING_EFFORTS:
        return saved, "settings"
    env_effort = (env.get("RW_REASONING_EFFORT") or "").strip().lower()
    if env_effort in _REASONING_EFFORTS:
        return env_effort, "env"
    return "", "default"


def _pid_alive(pid) -> bool:
    """Cross-platform liveness check for a pid we do not own."""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return ctypes.get_last_error() == 5  # access denied: exists
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _kill_pid(pid) -> None:
    """Best-effort force-kill of a runner/chrome pid we do not own."""
    try:
        pid = int(pid)
    except Exception:
        return
    if pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, timeout=15)
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _stale_profile_chrome_pids(processes, profile_dir) -> list[int]:
    """Pids of Chrome *main* processes holding `profile_dir` whose parent
    is gone (leaked recorder/agent Chrome from a finished run). Children
    of a live Chrome, Chromes with a live non-Chrome parent (an active
    runner), and Chromes on other profiles are excluded."""
    profile = str(profile_dir).replace("/", "\\").rstrip("\\").lower()
    by_pid = {}
    for p in processes or []:
        try:
            by_pid[int(p.get("ProcessId"))] = p
        except Exception:
            continue
    out = []
    for p in processes or []:
        try:
            pid = int(p.get("ProcessId"))
            ppid = int(p.get("ParentProcessId"))
        except Exception:
            continue
        name = str(p.get("Name") or "").lower()
        if not (name.startswith("chrome") or name.startswith("msedge")):
            continue
        cmd = str(p.get("CommandLine") or "").replace("/", "\\").lower()
        if profile not in cmd:
            continue
        if ppid in by_pid:
            continue  # parent alive: active runner or another Chrome
        out.append(pid)
    return out


def _reap_stale_profile_chromes(recordings: Path) -> None:
    """Kill leaked agent-profile Chrome mains (parent already dead) so a
    stale profile lock cannot kill the next run at browser launch.
    Windows-only best-effort sweep; the pid-file reap covers the detached
    case, this covers runs that exited without writing that file."""
    if os.name != "nt":
        return
    profile_dir = recordings / "agent-profile"
    if not profile_dir.is_dir():
        return
    profile = str(profile_dir.resolve())
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" "
             "| Select-Object ProcessId, ParentProcessId, Name, CommandLine "
             "| ConvertTo-Json -Compress"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30)
        procs = json.loads(ps.stdout) if ps.stdout and ps.stdout.strip() else []
    except Exception:
        return
    if isinstance(procs, dict):
        procs = [procs]
    for pid in _stale_profile_chrome_pids(procs, profile):
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        except Exception:
            pass


def _path_size_and_mtime(p: Path):
    """(total bytes, latest mtime) for a file or directory tree."""
    total = 0
    latest = 0.0
    try:
        if p.is_file():
            st = p.stat()
            return st.st_size, st.st_mtime
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    st = (Path(root) / f).stat()
                except Exception:
                    continue
                total += st.st_size
                latest = max(latest, st.st_mtime)
    except Exception:
        pass
    return total, latest


def _schedule_due(sched: dict, now_ts: float) -> bool:
    if not sched.get("enabled", True):
        return False
    last = sched.get("last_run_at")
    if not last:
        return True
    try:
        return now_ts - float(last) >= float(sched.get("interval_minutes") or 60) * 60
    except Exception:
        return True


def _schedule_notify_payload(sched: dict, status: str, detail: str = "",
                             exit_code=None) -> dict:
    return {
        "schedule_id": sched.get("id"), "name": sched.get("name"),
        "kind": sched.get("kind"), "target": sched.get("target"),
        "status": status, "exit_code": exit_code,
        "detail": str(detail)[:300],
        "at": datetime.now(timezone.utc).isoformat(),
    }


def _repair_task(golden_name: str, script_path: str, log_tail: str) -> str:
    tail = re.sub(r"\d{4,}", "<digits>", log_tail or "")[-1500:]
    return (
        f"สคริปต์ทอง {golden_name} รันไม่สำเร็จ ให้แก้ไฟล์ {script_path} โดยตรง "
        "(อ่านไฟล์สคริปต์และ replay log ล่าสุดที่ recordings/golden ข้างเคียงได้) "
        "เพื่อแก้สาเหตุที่พัง ห้ามเปลี่ยนพฤติกรรมอื่นของสคริปต์ ห้ามสร้าง/ลบข้อมูลรายการอื่นในระบบ "
        "หลังแก้ให้รันไฟล์สคริปต์ซ้ำหนึ่งครั้งเพื่อยืนยัน และรายงานว่าพังตรงไหนและแก้อะไร\n"
        f"--- replay log ท้ายไฟล์ (ค่าตัวเลขถูกตัดแล้ว) ---\n{tail}"
    )


def _bundle_clicks_summary(bundle_dir, limit: int = 120) -> str:
    """Compact, value-free summary of a recorded bundle's clicks for the
    AI script writer: sequences + selectors only. Typed input values are
    never included (they can contain passwords); long digit runs and URL
    query strings are stripped."""
    path = Path(bundle_dir) / "clicks.jsonl"
    if not path.is_file():
        return ""

    def _clean(text) -> str:
        return re.sub(r"\d{4,}", "<digits>", str(text))[:110]

    def _sel_text(sel) -> str:
        if isinstance(sel, dict):
            return sel.get("css") or sel.get("text") or sel.get("id") or sel.get("tag") or ""
        return sel or ""

    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    lines: list[str] = []
    total = 0
    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            ev = json.loads(raw)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        total += 1
        if len(lines) >= limit:
            continue
        etype = str(ev.get("type") or "event")
        sel = ev.get("selector")
        if etype == "nav":
            url = str(ev.get("url") or "").split("?", 1)[0].split("#", 1)[0]
            lines.append(f"nav {_clean(url)}")
        elif etype == "input":
            val = ev.get("input")
            vlen = len(str(val)) if isinstance(val, str) else 0
            lines.append(f"input sel={_clean(_sel_text(sel))} (value {vlen} chars, redacted)")
        elif sel:
            lines.append(f"{etype} sel={_clean(_sel_text(sel))}")
        else:
            lines.append(etype)
    if total == 0:
        return ""
    out = [f"bundle clicks: {total} events (showing {len(lines)})", *lines]
    if total > len(lines):
        out.append(f"... ({total - len(lines)} more events omitted)")
    return "\n".join(out)


def _is_codegen_script(path) -> bool:
    try:
        head = Path(path).read_text(encoding="utf-8", errors="replace")[:500]
    except Exception:
        return False
    return "RecordWeb codegen-lite" in head


def _codegen_verified(recordings: Path, run_id: str) -> bool:
    try:
        data = json.loads((recordings / "agent-runs"
                           / f"{run_id}-codegen-verified.json").read_text(
                               encoding="utf-8"))
    except Exception:
        return False
    return isinstance(data, dict) and data.get("exit_code") == 0


def _codegen_repair_task(run_id: str, script_path: str, log_tail: str) -> str:
    tail = re.sub(r"\d{4,}", "<digits>", log_tail or "")[-1500:]
    return (
        f"สคริปต์ {script_path} (รันยืนยันรอบ {run_id}) รันไม่ผ่าน ให้แก้ไฟล์นั้นโดยตรงจนรันจบ exit 0 "
        "โดยรันไฟล์ซ้ำเพื่อตรวจซ้ำ ห้ามแตะไฟล์อื่นและห้ามสร้าง/ลบข้อมูลรายการเดิมในระบบ "
        "ถ้าต้องใส่รหัสผ่านให้อ่านจาก os.environ.get(\"RW_MAKER_PASSWORD\") เท่านั้น "
        "ห้ามเขียนรหัสผ่านจริงลงไฟล์\n"
        f"--- replay log ท้ายไฟล์ (mask ตัวเลขแล้ว) ---\n{tail}"
    )


def _write_recorded_export(recordings: Path, run_id: str):
    """Deterministic script from the recorded bundle, kept as
    <run_id>-recorded.py next to the AI-authored script. Codegen-lite
    (locator-scored, from recorded clicks) is primary; the network-based
    playwright export is the fallback when clicks are too sparse."""
    bundle_dir = recordings / f"{run_id}.record"
    if not bundle_dir.is_dir():
        return None
    try:
        code = generate_codegen_script(bundle_dir)
        if code:
            out = recordings / "agent-runs" / f"{run_id}-recorded.py"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(code, encoding="utf-8")
            return out.name
    except Exception:
        pass
    try:
        data, _media, _fname = render_export(
            read_bundle(bundle_dir), "playwright", redacted=True)
        out = recordings / "agent-runs" / f"{run_id}-recorded.py"
        out.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            out.write_bytes(data)
        else:
            out.write_text(str(data), encoding="utf-8")
        return out.name
    except Exception:
        return None


def _ai_script_task(run_id: str, profile: str, bundle_summary: str = "") -> str:
    task = (
        "งานนี้ห้ามทำ flow ธุรกิจซ้ำ ห้ามสร้าง/ส่งข้อมูลใด ๆ ในระบบเด็ดขาด\n"
        f"จากบทสนทนาและขั้นตอนที่ทำสำเร็จในรอบของ {run_id} ให้เขียนสคริปต์ Python แบบ standalone "
        "ที่ทำ flow เดียวกันซ้ำได้ โดยใช้ Playwright sync API เท่านั้น\n"
        f"- เปิด Chromium แบบ persistent context ด้วย user_data_dir อ่านจาก env RW_AGENT_PROFILE "
        f"ถ้าไม่มีให้ใช้ {profile}\n"
        "- headless อ่านจาก env RW_TEST_HEADLESS ('1' = ซ่อนหน้าต่าง)\n"
        "- ข้อมูลทดสอบทุกค่าที่กรอกในฟอร์มต้องอ่านจาก environment variable: "
        "RW_TEST_THAI_ID, RW_TEST_PHONE, RW_TEST_EMAIL, RW_TEST_NAME "
        "(และ RW_TEST_<FIELD> สำหรับค่าอื่นที่จำเป็น) ห้าม hardcode ค่าจากรอบก่อน\n"
        "- ถ้า env ไม่มีค่า ให้สคริปต์สุ่มสร้างค่าใหม่เองทุกครั้งที่รัน โดยใช้ "
        "random.Random(int(os.environ.get('RW_TEST_SEED', '0'))) เป็น seed "
        "(เลขบัตรประชาชน 13 หลักต้องมี checksum ถูกต้อง)\n"
        "- ค่าที่ระบบสร้างให้ระหว่าง flow (เช่น รหัสลูกค้า/เลขอ้างอิง) ห้าม hardcode "
        "ให้อ่านจากหน้าจอระหว่างรันแล้วนำไปใช้ต่อในสคริปต์\n"
        "- ใช้ locator ที่ทนทาน (get_by_label/get_by_role/get_by_text) รอด้วย "
        "expect/wait_for_selector แทน sleep ยาว ๆ และ assert ผลสำเร็จที่มองเห็นบนหน้า\n"
        "- ตัวช่วยค้นหา element (find_control) ต้องวนรอสูงสุด ~10 วินาทีจน element โผล่ "
        "(ฟิลด์ dependent อาจโผล่หลังเลือกค่าก่อนหน้า) และยอมรับ control ที่เป็น button/div ที่มี role=combobox ด้วย ไม่ใช่แค่ input/select "
        "input แบบ combobox อาจมี visible=false แต่กด/พิมพ์ได้เมื่อ focus ให้ยอมรับ element role=combobox ที่ attached และ enabled แม้ไม่ visible\n"
        "- widget combobox: คลิกที่กรอบ container (toggle-button) ไม่ใช่ input แคบข้างใน "
        "และถ้า locator หา option ไม่เจอ ให้ fallback ใช้ JS ค้นหา li/[role=option] ที่ข้อความมี option text อยู่แล้ว element.click() "
        "แล้วพิมพ์ค้นหาด้วยคีย์บอร์ดจริง (press_sequentially) ไม่ใช่ fill() อย่างเดียว รายการตัวเลือกอาจมีรหัสย่อยนำหน้า (เช่น 'MBL - ...') ให้จับคู่แบบ contains หลังลอง exact ก่อน\n"
        "- combobox แบบค้นหาได้: พิมพ์ข้อความค้นหา (option text) ลงในช่องก่อนเสมอ "
        "แล้วรอรายการตัวเลือกโผล่มาค่อยคลิก (exact=False) ห้าม assume ว่ารายการเปิดพร้อมใช้ทันทีหลังคลิก control\n"
        "- ฟิลด์ที่เป็น combobox (role=combobox) เช่น รหัสไปรษณีย์ จังหวัด อำเภอ/เขต ตำบล/แขวง "
        "ห้ามใช้ fill_field กับ combobox เด็ดขาด: fill() ใส่ข้อความแต่ไม่ได้เลือก option "
        "ทำให้ widget ยัง invalid ให้ใช้ choose_option (คลิก container -> พิมพ์ค้นหา -> คลิก option) "
        "กับทุก combobox เสมอ แม้ค่าจะเป็นตัวเลข/รหัสก็ตาม\n"
        "- ตัวช่วยค้นหา control (find_control) ต้องลอง exact match ทุก label ก่อน substring เสมอ "
        "และเมื่อ label เดียวกันมีหลาย control (เช่น ประเภทลูกค้า ที่มีทั้งตัว disabled และตัวที่ต้องเลือก) "
        "ให้เลือกตัวที่ enabled ไม่ใช่ตัวแรกใน DOM label ที่เป็นส่วนหนึ่งของ label อื่น "
        "(เช่น 'ชื่อ [ไทย]' อยู่ใน 'คำนำหน้าชื่อ [ไทย]') จะจับคู่ผิดตัวถ้า match แบบ substring ก่อน exact\n"
        "- เช็คชนิด element จาก tagName ต้องทำ .toLowerCase() ก่อนเสมอ "
        "(tagName เป็นตัวพิมพ์ใหญ่ เช่น 'INPUT'/'SELECT' การเทียบตัวพิมพ์เล็กตรง ๆ จะไม่มีวันเจอ)\n"
        "- switch (เช่น ที่อยู่เริ่มต้น) ให้คลิก element ที่มี role=switch ซึ่งเป็นปุ่มด้านใน "
        "ไม่ใช่ container .widget-switch ด้านนอก (คลิก container แล้วสถานะไม่เปลี่ยน) "
        "และหลังคลิกต้องอ่าน aria-checked ยืนยันว่าตรงกับค่าที่ต้องการ ถ้ายังไม่เปลี่ยนให้ลอง JS click ซ้ำ\n"
        "- วันที่ที่สร้างแบบสุ่มต้องอยู่ในช่วงที่ถูกต้องเทียบกับวันปัจจุบันเสมอ "
        "(เช่น วันหมดอายุบัตรต้องไม่ต่ำกว่าวันปัจจุบัน ให้บวกปีจนพ้นวันนี้ด้วย date.today())\n"
        "- ตัวเลือกใน combobox/listbox ให้ลองจับคู่แบบตรงเป๊ะก่อน แล้วค่อยแบบข้อความมีอยู่ภายใน (contains) "
        "เพราะ option จริงอาจมีข้อความย่อย/คำอธิบายปนอยู่ ทำให้เทียบเท่ากันเป๊ะไม่ผ่าน\n"
        "- ห้ามใช้ get_by_text(..., exact=True) กับปุ่ม/ตัวเลือกที่ต้องกด "
        "(ให้ใช้ exact=False หรือ get_by_role(name=...)) เพราะข้อความบนหน้าจออาจมีข้อความย่อยเพิ่ม "
        "และให้รอ element visible ก่อนคลิกทุกครั้ง\n"
        "- ตั้ง stdout/stderr เป็น utf-8 ด้วย reconfigure กันปัญหา encoding บน Windows\n"
        "- ห้ามอ่านไฟล์ใด ๆ ใน workspace (ห้ามอ่าน context/cell files หรือประวัติไฟล์ดิบ) "
        "ให้เขียนสคริปต์จากบทสนทนาที่มีอยู่โดยตรง ไม่ต้องสำรวจไฟล์หรือหน้าเว็บเพิ่ม ถ้าจำ selector บางจุดไม่ได้ให้ใช้ locator แบบ get_by_label/get_by_text ที่กว้างและทนทานแทน\n"
        "- ตอบกลับด้วยโค้ดในบล็อก ```python เท่านั้น ไม่ต้องอธิบายยาว และไม่ต้องทำ flow จริงในรอบนี้"
    )
    if bundle_summary:
        task += (
            "\n- หลักฐานจาก bundle ที่บันทึกขณะรันนี้ (ลำดับขั้นและ selector จริง "
            "ใช้ยืนยันขั้นตอน ห้ามคัดลอกค่าข้อมูลดิบในนั้น):\n"
            + bundle_summary + "\n"
            "- ถ้า bundle summary ขัดกับบทสนทนา ให้ยึดบทสนทนาและใช้ locator "
            "แบบทนทาน (label/role/text) แทน selector ดิบ\n"
        )
    return task


def _spawn_ai_script_writer(recordings: Path, run_id: str, bundle_summary: str = ""):
    """Spawn the low-effort script-writing turn for <run_id>; the runner
    extracts the code block from its reply into <run_id>-ai.py."""
    runs_dir = recordings / "agent-runs"
    run_data = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
    profile = str(recordings / "agent-profile")
    task = _ai_script_task(run_id, profile, bundle_summary)
    script_run_id = ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                     + "-" + uuid.uuid4().hex[:6] + "-script")
    script_out = runs_dir / f"{run_id}-ai.py"
    provider = _current_provider()
    saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
    model = saved if (provider in ("opencode-go", "opencode") and saved) else None
    # Script-writing is a writing task over existing context: force low
    # effort + few steps so it answers in seconds instead of minutes
    # (the saved max effort made single requests take minutes).
    effort = "low" if provider in ("opencode-go", "opencode", "openai") else None
    url = str(run_data.get("url") or "") if isinstance(run_data, dict) else ""
    proc = _spawn_agent(recordings, script_run_id, url, task, 6, False,
                        model, resume=True, reasoning_effort=effort,
                        keep_browser_open=False, script_out=script_out)
    return proc, script_run_id, script_out, url


def _auto_pipeline_begin(recordings: Path, state: dict, run_id: str, attempt: int = 1) -> bool:
    """Fast path first: the deterministic codegen script is written
    synchronously and the pipeline is immediately ready (unverified).
    Verification, repairs and the AI writer polish then run in the
    watcher background (see _pipeline_start_verify) without blocking the
    user. Disable everything with RW_AUTO_PIPELINE=0, or only the verify
    cycle with RW_CODEGEN_VERIFY=0."""
    if (os.environ.get("RW_AUTO_PIPELINE") or "1").strip().lower() in ("0", "false", "no"):
        return False
    bundle_dir = recordings / f"{run_id}.record"
    if not bundle_dir.is_dir():
        return False
    runs_dir = recordings / "agent-runs"
    if not (runs_dir / f"{run_id}.json").is_file():
        return False
    recorded = (_write_recorded_export(recordings, run_id) if attempt == 1
                else (state.get("pipeline") or {}).get("recorded"))
    ai_existing = runs_dir / f"{run_id}-ai.py"
    if recorded:
        state["pipeline"] = {"status": "ready", "run_id": run_id,
                             "attempts": attempt, "recorded": recorded,
                             "ai_script": ai_existing.name if ai_existing.is_file() else None,
                             "verified": _codegen_verified(recordings, run_id),
                             "repair_attempts": 0, "background": "queued",
                             "started_at": datetime.now(timezone.utc).isoformat(),
                             "error": ""}
        state["pipeline_proc"] = None
        return True
    # No recorded script could be built: legacy writer-first path.
    summary = _bundle_clicks_summary(bundle_dir)
    try:
        proc, script_run_id, script_out, url = _spawn_ai_script_writer(
            recordings, run_id, summary)
    except Exception:
        state["pipeline"] = {"status": "failed", "run_id": run_id,
                             "attempts": attempt, "recorded": recorded,
                             "ai_script": None, "verified": False,
                             "repair_attempts": 0, "background": "done",
                             "error": "เริ่มตัวเขียนสคริปต์ไม่สำเร็จ"}
        return False
    state["pipeline"] = {"status": "generating", "run_id": run_id,
                         "attempts": attempt, "recorded": recorded,
                         "ai_script": None, "verified": False,
                         "repair_attempts": 0, "background": "writer",
                         "started_at": datetime.now(timezone.utc).isoformat(),
                         "error": ""}
    state["pipeline_proc"] = proc
    state["agent_proc"] = proc
    state["agent_id"] = script_run_id
    state["agent_url"] = url
    state["agent_task"] = "สร้างสคริปต์อัตโนมัติจากรอบ " + run_id
    state["agent_out"] = str(recordings / "agent-runs" / f"{script_run_id}.json")
    state["agent_log"] = str(recordings / "agent-runs" / f"{script_run_id}.log")
    return True


def _read_runner_registry(recordings: Path) -> list[dict]:
    """All runner registry entries (<run_id>.pid JSON) under agent-runs.
    Each entry gains '_path' with its file location; corrupt files are
    skipped (and removed best-effort by callers that clean up)."""
    runs_dir = recordings / "agent-runs"
    out = []
    if not runs_dir.is_dir():
        return out
    for f in sorted(runs_dir.glob("*.pid")):
        try:
            entry = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue
        entry["_path"] = str(f)
        out.append(entry)
    return out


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
                 resume: bool = False, reasoning_effort: str | None = None,
                 keep_browser_open: bool = False, script_out=None):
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
    if reasoning_effort:
        cmd += ["--reasoning-effort", reasoning_effort]
    if keep_browser_open:
        cmd.append("--keep-browser-open")
    if script_out:
        cmd += ["--script-out", str(script_out)]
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
             "go_models_cache": None, "settings_lock": threading.Lock(),
             "pipeline": {"status": "idle", "run_id": None, "attempts": 0,
                          "recorded": None, "ai_script": None, "error": ""}}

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
        _findings = scan_secrets(data.decode("utf-8", "replace")
                                  if isinstance(data, bytes) else str(data))
        _blocking = [f for f in _findings if f["severity"] == "blocking"]
        if _blocking:
            raise HTTPException(422, {"error": "secret_scan_blocked",
                                      "findings": _blocking})
        _headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
        if _findings:
            _headers["X-Secret-Findings"] = str(len(_findings))
        return Response(content=data, media_type=media, headers=_headers)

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

    def _replay_proc():
        proc = state.get("replay_proc")
        if proc is not None and proc.poll() is not None:
            state["replay_proc"] = None  # finished on its own
            return None
        return proc

    def _replay_active() -> bool:
        return bool(state.get("replay_active")) or _replay_proc() is not None

    def _busy_for_background() -> bool:
        rec = state.get("recorder")
        return bool(
            (rec is not None and rec.poll() is None)
            or _scan_proc() is not None
            or _agent_proc() is not None
            or _replay_active()
            or (state.get("api_test") or {}).get("running")
            or (state.get("loadtest") or {}).get("running"))

    def _replay_log_tail(max_lines: int = 25) -> str:
        lp = state.get("replay_log")
        if not lp:
            return ""
        try:
            lines = Path(lp).read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max_lines:])
        except Exception:
            return ""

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
        if op:
            try:
                return json.loads(Path(op).read_text(encoding="utf-8"))
            except Exception:
                pass
        # Fallback for page refresh / server restart / a run stopped
        # mid-flight (no result file was ever written for it): the newest
        # run result on disk is the card the UI last showed.
        runs_dir = recordings / "agent-runs"
        if runs_dir.is_dir():
            for f in sorted(runs_dir.glob("run-*.json"),
                            key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(data, dict):
                    return data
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

    def _agent_done_waiting() -> bool:
        """Previous run finished and its runner is only holding the Chrome
        window open (keep-browser-open): proc alive, session saved
        (not in_progress), and the result file already written."""
        if _agent_proc() is None:
            return False
        if _agent_session_info().get("in_progress"):
            return False
        out = state.get("agent_out")
        return bool(out and Path(out).exists())

    def _end_waiting_agent(detach: bool = False) -> None:
        """Gracefully end a keep-open waiting runner via its STOP file (the
        runner then exits and browser-use's watchdog closes Chrome) — or,
        with detach=True (the Stop button), via KEEP_OPEN_DETACH so the
        runner detaches Chrome and the window survives the runner exiting.
        Falls back to terminate/kill if it does not exit promptly."""
        proc = _agent_proc()
        if proc is None:
            return
        stop_file = recordings / "agent-session" / (
            "KEEP_OPEN_DETACH" if detach else "KEEP_OPEN_STOP")
        try:
            stop_file.parent.mkdir(parents=True, exist_ok=True)
            stop_file.write_text("stop", encoding="utf-8")
        except Exception:
            pass
        deadline = time.time() + 10
        while proc.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            stop_file.unlink()
        except FileNotFoundError:
            pass
        state["agent_proc"] = None

    def _reap_detached_chrome() -> None:
        """Close a Chrome window detached by a previous Stop (its pid was
        recorded by the runner) so the shared agent profile is free for the
        next run. Best-effort: missing/stale pid files are just cleaned up."""
        pid_file = recordings / "agent-session" / "DETACHED_CHROME_PID"
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            return
        try:
            pid_file.unlink()
        except FileNotFoundError:
            pass
        if pid <= 0:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, timeout=15)
            else:
                os.kill(pid, 15)
        except Exception:
            pass

    def _orphan_runners() -> list[dict]:
        """Alive runner processes from the on-disk registry that this server
        instance is not tracking (e.g. spawned before a restart). Dead
        registry entries are cleaned up as a side effect."""
        tracked_pid = getattr(state.get("agent_proc"), "pid", None)
        out = []
        for entry in _read_runner_registry(recordings):
            pid = entry.get("runner_pid")
            if not _pid_alive(pid):
                try:
                    Path(entry["_path"]).unlink()
                except Exception:
                    pass
                continue
            if tracked_pid is not None and pid == tracked_pid:
                continue
            out.append(entry)
        return out

    def _end_orphan_runner(entry: dict, *, detach: bool = False) -> bool:
        """End one orphan runner: ask via STOP/DETACH file in its session
        dir, wait briefly, then force-kill the pid if it lingers."""
        pid = entry.get("runner_pid")
        sess_dir = Path(entry.get("session_dir")
                        or (recordings / "agent-session"))
        fname = "KEEP_OPEN_DETACH" if detach else "KEEP_OPEN_STOP"
        try:
            sess_dir.mkdir(parents=True, exist_ok=True)
            (sess_dir / fname).write_text("stop", encoding="utf-8")
        except Exception:
            pass
        deadline = time.time() + 3.0
        while _pid_alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        if _pid_alive(pid):
            _kill_pid(pid)
        # A recording Chrome launched by the orphan runner may outlive it
        # (runner killed before its own cleanup could run): reap it too.
        chrome_pid = entry.get("chrome_pid")
        if chrome_pid and _pid_alive(chrome_pid):
            _kill_pid(chrome_pid)
        try:
            Path(entry["_path"]).unlink()
        except Exception:
            pass
        return not _pid_alive(pid)

    def _clear_orphans_before_start() -> None:
        """Before starting anything new: end waiting orphans (finished,
        only holding their window), but refuse while an orphan is still
        actively working (session in_progress) instead of killing it."""
        orphans = _orphan_runners()
        if not orphans:
            return
        if _agent_session_info().get("in_progress"):
            pid = orphans[0].get("runner_pid")
            raise HTTPException(
                409, f"runner ค้าง pid {pid} ยังทำงานอยู่ — "
                     "กดหยุดในแท็บ AI เพื่อล้างตัวค้างก่อน")
        for entry in orphans:
            _end_orphan_runner(entry)

    def _clear_waiting_agent() -> None:
        if _agent_done_waiting():
            _end_waiting_agent()
        _reap_detached_chrome()
        _reap_stale_profile_chromes(recordings)
        _clear_orphans_before_start()

    def _pipeline_spawn_for(target: str) -> bool:
        pipe = state.get("pipeline") or {}
        attempt = int(pipe.get("attempts") or 0) + 1 if pipe.get("run_id") == target else 1
        return _auto_pipeline_begin(recordings, state, target, attempt=attempt)

    def _pipeline_checks_failed(target: str, cur: dict, detail: str) -> None:
        runs_dir = recordings / "agent-runs"
        ai_script = runs_dir / f"{target}-ai.py"
        used = int(cur.get("repair_attempts") or 0)
        if used < 2:
            _pipeline_start_repair(target, used + 1)
        elif not ai_script.is_file():
            state["pipeline"] = {**cur, "status": "ready", "verified": False,
                                 "error": detail or "codegen verify failed"}
            _pipeline_spawn_writer(target)
        else:
            state["pipeline"] = {**cur, "status": "ready", "background": "done",
                                 "verified": False, "ai_script": ai_script.name,
                                 "error": detail or "codegen verify failed"}

    def _pipeline_start_l2(target: str, cur: dict) -> None:
        runs_dir = recordings / "agent-runs"
        recorded = runs_dir / f"{target}-recorded.py"
        ai_script = runs_dir / f"{target}-ai.py"
        state["pipeline"] = {**cur, "status": "ready", "background": "verifying",
                             "error": ""}
        state["pipeline_proc"] = None

        def _done(rc, _dur):
            cur2 = state.get("pipeline") or {}
            if rc == 0:
                try:
                    (runs_dir / f"{target}-codegen-verified.json").write_text(
                        json.dumps({"run_id": target, "exit_code": 0, "level": "L2",
                                    "verified_at": datetime.now(timezone.utc).isoformat(),
                                    "repair_attempts": int(cur2.get("repair_attempts") or 0)},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
                state["pipeline"] = {**cur2, "status": "ready", "background": "done",
                                     "verified": True, "level": "L2",
                                     "verified_at": datetime.now(timezone.utc).isoformat(),
                                     "ai_script": ai_script.name if ai_script.is_file() else cur2.get("ai_script"),
                                     "error": ""}
                return
            # A launch failure from a lingering profile lock is retryable
            # infrastructure noise, not a script defect: sweep + re-verify
            # instead of burning a repair attempt on it.
            try:
                _log = (runs_dir / f"{target}-recorded-verify.log").read_text(
                    encoding="utf-8", errors="replace")
            except Exception:
                _log = ""
            _locky = ("exitCode=21" in _log or "in use by another" in _log
                      or "another Chrome using" in _log)
            if _locky and int(cur2.get("launch_retries") or 0) < 2:
                _reap_stale_profile_chromes(recordings)
                _retry_cur = {**cur2,
                              "launch_retries": int(cur2.get("launch_retries") or 0) + 1}
                state["pipeline"] = _retry_cur
                _pipeline_start_l2(target, _retry_cur)
                return
            _pipeline_checks_failed(target, cur2, f"L2 verify failed exit {rc}")

        _start_script_replay(recorded, runs_dir / f"{target}-recorded-verify.log",
                             f"codegen-verify:{target}", 1, runs_dir, on_done=_done)

    def _pipeline_run_checks(target: str) -> None:
        """Layered verification (standard practice): L0 offline locator
        grounding against recorded DOM snapshots, then L1 safe API replay
        (GET/HEAD only). Full-browser confirmation (L2) is opt-in via
        RW_CODEGEN_L2=1; otherwise it happens when the user runs the
        script (step 3) or promotes it to the golden library."""
        runs_dir = recordings / "agent-runs"
        recorded = runs_dir / f"{target}-recorded.py"
        ai_script = runs_dir / f"{target}-ai.py"
        bundle_dir = recordings / f"{target}.record"
        # ── L0: offline grounding ──
        try:
            from recordweb.exporter.codegen import offline_locator_report
            l0 = offline_locator_report(bundle_dir)
        except Exception:
            l0 = {"available": False, "verified": False}
        l0_ok = (not l0.get("available")) or bool(l0.get("verified"))
        # ── L1: safe API replay ──
        l1_ok = True
        l1_note = ""
        try:
            from recordweb.loadtest.api_runner import build_templates
            templates = build_templates(bundle_dir)
        except Exception:
            templates = []
        get_templates = [t for t in templates if t["method"] in ("GET", "HEAD")]
        if get_templates:
            from urllib.parse import urlsplit as _urlsplit
            _host = (_urlsplit(get_templates[0]["url"]).hostname or "").lower()
            _loopback = _host in ("127.0.0.1", "localhost", "::1")
            _l1_on = (os.environ.get("RW_CODEGEN_L1") or "").strip().lower()                 in ("1", "true", "yes")
            if _loopback or _l1_on:
                try:
                    report = run_api_checks(bundle_dir, mode="regression",
                                            safe_only=True, timeout_s=10)
                    s = report.get("summary") or {}
                    checks = report.get("checks") or []
                    conn = sum(1 for c in checks if c.get("error"))
                    if checks and s.get("ok", 0) == 0 \
                            and conn >= max(1, int(len(checks) * 0.9)):
                        l1_ok = False
                        l1_note = "L1 inconclusive (target unreachable)"
                    elif s.get("total", 0) > 0 and s.get("ok", 0) == s.get("total", 0):
                        l1_note = "L1 pass"
                    else:
                        l1_ok = False
                        l1_note = f"L1 failed ok={s.get('ok')}/{s.get('total')}"
                except Exception as exc:
                    l1_ok = False
                    l1_note = f"L1 error {type(exc).__name__}"
            else:
                l1_note = "L1 skipped (non-loopback origin)"
        cur = state.get("pipeline") or {}
        if l0_ok and l1_ok:
            if (os.environ.get("RW_CODEGEN_L2") or "").strip().lower() in ("1", "true", "yes"):
                _pipeline_start_l2(target, cur)
                return
            level = "L0+L1" if l0.get("available") else "L1"
            try:
                (runs_dir / f"{target}-codegen-verified.json").write_text(
                    json.dumps({"run_id": target, "exit_code": 0, "level": level,
                                "verified_at": datetime.now(timezone.utc).isoformat(),
                                "repair_attempts": int(cur.get("repair_attempts") or 0)},
                               ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            state["pipeline"] = {**cur, "status": "ready", "background": "done",
                                 "verified": True, "level": level,
                                 "verified_at": datetime.now(timezone.utc).isoformat(),
                                 "ai_script": ai_script.name if ai_script.is_file() else cur.get("ai_script"),
                                 "error": ""}
            return
        _pipeline_checks_failed(
            target, cur,
            " ".join(x for x in (l1_note if not l1_ok else "",
                                  "" if l0_ok else "L0 locator grounding failed") if x))

    def _pipeline_start_verify(target: str, pipe: dict) -> None:
        runs_dir = recordings / "agent-runs"
        recorded = runs_dir / f"{target}-recorded.py"
        ai_script = runs_dir / f"{target}-ai.py"
        verify_off = (os.environ.get("RW_CODEGEN_VERIFY") or "1").strip().lower() \
            in ("0", "false", "no")
        if verify_off or not recorded.is_file():
            state["pipeline"] = {**pipe, "status": "ready", "background": "done",
                                 "ai_script": ai_script.name if ai_script.is_file() else None,
                                 "error": ""}
            state["pipeline_proc"] = None
            return
        # The writer/repair Chromium may still be shutting down and hold
        # the profile lock; sweep parent-dead profile Chromes first.
        _reap_stale_profile_chromes(recordings)
        state["pipeline"] = {**pipe, "status": "ready", "background": "verifying",
                             "error": ""}
        state["pipeline_proc"] = None
        threading.Thread(target=_pipeline_run_checks, args=(target,),
                         daemon=True).start()

    def _pipeline_start_repair(target: str, attempt: int) -> None:
        _reap_stale_profile_chromes(recordings)
        runs_dir = recordings / "agent-runs"
        recorded = runs_dir / f"{target}-recorded.py"
        log_path = runs_dir / f"{target}-recorded-verify.log"
        tail = ""
        try:
            tail = "\n".join(log_path.read_text(
                encoding="utf-8", errors="replace").splitlines()[-30:])
        except Exception:
            pass
        task = _codegen_repair_task(target, str(recorded), tail)
        run_id = ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                  + "-" + uuid.uuid4().hex[:6] + "-repair")
        provider = _current_provider()
        saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
        model = saved if (provider in ("opencode-go", "opencode") and saved) else None
        effort = "low" if provider in ("opencode-go", "opencode", "openai") else None
        proc = _spawn_agent(recordings, run_id, "", task, 60, False, model,
                            resume=True, reasoning_effort=effort,
                            keep_browser_open=False)
        cur = state.get("pipeline") or {}
        state["pipeline"] = {**cur, "status": "ready", "background": "repairing",
                             "repair_attempts": attempt, "run_id": target,
                             "error": ""}
        state["pipeline_proc"] = proc
        state["agent_proc"] = proc
        state["agent_id"] = run_id
        state["agent_url"] = ""
        state["agent_task"] = "ซ่อมสคริปต์อัตโนมัติ " + target
        state["agent_out"] = str(runs_dir / f"{run_id}.json")
        state["agent_log"] = str(runs_dir / f"{run_id}.log")

    def _pipeline_spawn_writer(target: str) -> None:
        runs_dir = recordings / "agent-runs"
        try:
            proc, script_run_id, script_out, url = _spawn_ai_script_writer(
                recordings, target,
                _bundle_clicks_summary(recordings / f"{target}.record"))
        except Exception:
            cur = state.get("pipeline") or {}
            state["pipeline"] = {**cur, "status": "ready", "background": "done",
                                 "verified": False,
                                 "error": "codegen verify failed; AI writer spawn failed"}
            state["pipeline_proc"] = None
            return
        cur = state.get("pipeline") or {}
        state["pipeline"] = {**cur, "status": "ready", "background": "writer",
                             "error": ""}
        state["pipeline_proc"] = proc
        state["agent_proc"] = proc
        state["agent_id"] = script_run_id
        state["agent_url"] = url
        state["agent_task"] = "สร้างสคริปต์อัตโนมัติจากรอบ " + target
        state["agent_out"] = str(runs_dir / f"{script_run_id}.json")
        state["agent_log"] = str(runs_dir / f"{script_run_id}.log")

    def _pipeline_tick() -> None:
        """Auto-pipeline watcher step: when a normal agent run finishes
        successfully and its recording bundle exists, generate the rerun
        script automatically (recorded export + AI writer). The user still
        presses run (step 3) manually; a writer that produces no file is
        retried once, then marked failed (manual step-2 button can retry)."""
        pipe = state.get("pipeline") or {}
        if pipe.get("status") == "ready":
            # Fast path: codegen script is already usable; verification,
            # repairs and writer polish continue in the background.
            bg = pipe.get("background")
            if bg == "queued":
                if _busy_for_background():
                    return
                if pipe.get("run_id"):
                    _pipeline_start_verify(pipe.get("run_id"), pipe)
            elif bg == "repairing":
                proc = state.get("pipeline_proc")
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            return
                    except Exception:
                        pass
                if pipe.get("run_id"):
                    _pipeline_start_verify(pipe.get("run_id"), pipe)
            elif bg == "writer":
                proc = state.get("pipeline_proc")
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            return
                    except Exception:
                        pass
                _ai = recordings / "agent-runs" / f"{pipe.get('run_id')}-ai.py"
                state["pipeline"] = {**pipe, "background": "done",
                                     "ai_script": _ai.name if _ai.is_file() else pipe.get("ai_script")}
                state["pipeline_proc"] = None
            return
        if pipe.get("status") == "generating":
            proc = state.get("pipeline_proc")
            if proc is not None:
                try:
                    if proc.poll() is None:
                        return
                except Exception:
                    pass
            target = pipe.get("run_id")
            script = recordings / "agent-runs" / f"{target}-ai.py"
            if target and (script.is_file()
                           or int(pipe.get("attempts") or 0) >= 2):
                _pipeline_start_verify(target, pipe)
                return
            if target and int(pipe.get("attempts") or 0) < 2:
                _pipeline_spawn_for(target)
                return
            state["pipeline"] = {**pipe, "status": "failed",
                                 "error": "AI ไม่ได้สร้างไฟล์สคริปต์ — กดปุ่มขั้น 2 เพื่อลองใหม่"}
            state["pipeline_proc"] = None
            return
        if pipe.get("status") == "verifying":
            return  # completion handled by the replay on_done callback
        if pipe.get("status") == "repairing":
            proc = state.get("pipeline_proc")
            if proc is not None:
                try:
                    if proc.poll() is None:
                        return
                except Exception:
                    pass
            target = pipe.get("run_id")
            if target:
                _pipeline_start_verify(target, pipe)
            return
        try:
            waiting_done = bool(_agent_done_waiting())
        except Exception:
            waiting_done = False
        if _agent_proc() is not None and not waiting_done:
            state["_pipeline_was_running"] = True
            return
        if not state.get("_pipeline_was_running") and not waiting_done:
            return
        state["_pipeline_was_running"] = False
        if waiting_done:
            # Run finished but is only holding its Chrome window open:
            # release it (STOP path closes Chrome) so the writer turn can
            # use the profile right away instead of waiting for the user.
            try:
                _end_waiting_agent()
            except Exception:
                pass
            _reap_detached_chrome()
            _reap_stale_profile_chromes(recordings)
        run_id = state.get("agent_id")
        if not run_id or str(run_id).endswith("-script"):
            return
        handled = state.setdefault("_pipeline_handled", set())
        if run_id in handled:
            return
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _replay_active():
            state["_pipeline_was_running"] = True  # busy: retry next tick
            return
        op = state.get("agent_out")
        try:
            result = json.loads(Path(op).read_text(encoding="utf-8")) if op else None
        except Exception:
            result = None
        if not (isinstance(result, dict) and result.get("successful")):
            return
        if not (recordings / f"{run_id}.record").is_dir():
            return
        handled.add(run_id)
        _pipeline_spawn_for(run_id)

    def _pipeline_watch_loop() -> None:
        while True:
            time.sleep(2)
            try:
                _pipeline_tick()
            except Exception:
                pass

    def _session_usage() -> dict:
        """Token usage of the saved AI session (summed from its history
        messages; cached by file mtime/size, preferring the live snapshot
        while a run is in progress)."""
        zeros = {"input": 0, "output": 0, "cache_read": 0,
                 "cache_write": 0, "total": 0, "requests": 0}
        sess_dir = recordings / "agent-session"
        hist = sess_dir / "history.json"
        live = sess_dir / "transcript_live.json"

        def _stamp(p):
            try:
                st = p.stat()
                return (st.st_mtime_ns, st.st_size)
            except Exception:
                return None

        key = (_stamp(hist), _stamp(live))
        cache = state.setdefault("usage_cache", {})
        if cache.get("key") == key and isinstance(cache.get("value"), dict):
            return cache["value"]
        from recordweb.agent.runner import _load_session, transcript_usage
        loaded = _load_session(sess_dir)
        usage = transcript_usage(loaded.get("messages") or []) if loaded else dict(zeros)
        meta = (loaded or {}).get("meta") or {}
        if meta.get("in_progress"):
            try:
                live_data = json.loads(live.read_text(encoding="utf-8"))
                lu = live_data.get("usage") if isinstance(live_data, dict) else None
                if isinstance(lu, dict) and int(lu.get("total") or 0) >= usage.get("total", 0):
                    usage = {**zeros, **{k: int(lu.get(k) or 0)
                                         for k in zeros}}
            except Exception:
                pass
        cache["key"] = key
        cache["value"] = usage
        return usage

    def _runs_usage_total() -> int:
        """Sum of per-run token totals stored in agent-runs/*.json usage."""
        total = 0
        runs_dir = recordings / "agent-runs"
        if runs_dir.is_dir():
            for f in runs_dir.glob("run-*.json"):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                u = data.get("usage") if isinstance(data, dict) else None
                if isinstance(u, dict):
                    try:
                        total += int(u.get("total") or 0)
                    except Exception:
                        pass
        return total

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
        _clear_waiting_agent()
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
        _clear_waiting_agent()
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
        saved_effort = str(_load_settings(recordings).get("reasoning_effort") or "").strip().lower()
        if saved_effort not in _REASONING_EFFORTS:
            saved_effort = ""
        effective_effort, effort_source = _effective_reasoning_effort(recordings)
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
            "reasoning_effort": saved_effort,
            "effective_reasoning_effort": effective_effort,
            "effective_effort_source": effort_source,
            "presets": presets,
            "models_source": models_source,
        }

    @app.get("/api/settings")
    def settings_get():
        return _settings_payload()

    @app.post("/api/settings")
    def settings_post(body: SettingsUpdate):
        model = (body.model or "").strip() if body.model is not None else None
        if model and not _MODEL_ID_RE.match(model):
            raise HTTPException(400, "invalid model id")
        effort = None
        if body.reasoning_effort is not None:
            effort = (body.reasoning_effort or "").strip().lower()
            if effort and effort not in _REASONING_EFFORTS:
                raise HTTPException(400, "invalid reasoning effort "
                                    "(choices: low, medium, high, max)")
        with state["settings_lock"]:
            data = _load_settings(recordings)
            if model is not None:
                if model:
                    data["opencode_go_model"] = model
                else:
                    data.pop("opencode_go_model", None)
            if effort is not None:
                if effort:
                    data["reasoning_effort"] = effort
                else:
                    data.pop("reasoning_effort", None)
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
        # A finished run only holding its Chrome window open (keep-open
        # wait) must not block starting the next run: end it gracefully.
        _clear_waiting_agent()
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None:
            raise HTTPException(409, "a recording, scan or agent run is already running")
        run_id = ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                  + "-" + uuid.uuid4().hex[:6])
        max_steps = min(max(int(body.max_steps or 300), 1), 300)
        provider = _current_provider()
        saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
        model = saved if (provider in ("opencode-go", "opencode") and saved) else None
        saved_effort = str(_load_settings(recordings).get("reasoning_effort") or "").strip().lower()
        effort = saved_effort if (provider in ("opencode-go", "opencode")
                                  and saved_effort in _REASONING_EFFORTS) else None
        resume = session_mode == "continue"
        proc = _spawn_agent(recordings, run_id, url, task, max_steps, body.headed,
                            model, resume=resume, reasoning_effort=effort,
                            keep_browser_open=bool(body.keep_browser_open))
        runs_dir = recordings / "agent-runs"
        state["agent_proc"] = proc
        state["agent_id"] = run_id
        state["agent_url"] = url
        state["agent_task"] = task
        state["agent_out"] = str(runs_dir / f"{run_id}.json")
        state["agent_log"] = str(runs_dir / f"{run_id}.log")
        return {"id": run_id, "pid": getattr(proc, "pid", None), "url": url,
                "model": _effective_agent_model(recordings)[0],
                "reasoning_effort": _effective_reasoning_effort(recordings)[0],
                "session": session_mode}

    @app.post("/api/agent/stop")
    def agent_stop():
        proc = _agent_proc()
        if proc is None:
            orphans = _orphan_runners()
            if orphans:
                for entry in orphans:
                    _end_orphan_runner(entry, detach=True)
                return {"stopped": True, "orphans_cleared": len(orphans)}
            return {"stopped": False}
        if _agent_done_waiting():
            # Job already finished; only its window is held open. Untrack
            # the runner WITHOUT ending it: any runner exit closes Chrome
            # via browser-use's watchdog, so the process must stay alive
            # holding the window. It becomes a registry orphan that the
            # next run (STOP) or a second Stop press (DETACH) clears.
            state["agent_proc"] = None
            return {"stopped": True, "id": state.get("agent_id")}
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

    @app.delete("/api/agent-session")
    def agent_session_delete():
        """Delete the saved AI session (conversation + browser-state snapshot
        under recordings/agent-session). The agent browser profile (login
        cookies in recordings/agent-profile) is intentionally kept."""
        _clear_waiting_agent()
        if _agent_proc() is not None:
            raise HTTPException(409, "an AI agent run is already running")
        import shutil
        d = recordings / "agent-session"
        if d.exists():
            shutil.rmtree(d)
        return {"deleted": True}

    @app.get("/api/agent-session/transcript")
    def agent_session_transcript():
        """Chat-style history of the saved AI session: per-turn user prompt,
        model reasoning (thinking parts), and reply (run final_result when
        available). This is what the agent remembers on the next run."""
        from recordweb.agent.runner import _load_session, summarize_transcript
        loaded = _load_session(recordings / "agent-session")
        if not loaded:
            return {"exists": False, "turns": []}
        run_results = []
        runs_dir = recordings / "agent-runs"
        if runs_dir.is_dir():
            for p in sorted(runs_dir.glob("run-*.json"),
                            key=lambda x: x.stat().st_mtime):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(data, dict):
                    run_results.append(data)
        turns = summarize_transcript(loaded.get("messages") or [],
                                     run_results=run_results)
        meta = loaded.get("meta") or {}
        if meta.get("in_progress"):
            # Live snapshot written by the runner every few seconds during
            # the run: prefer its current reasoning, keep completed replies.
            try:
                live = json.loads((recordings / "agent-session"
                                   / "transcript_live.json").read_text(
                                       encoding="utf-8"))
            except Exception:
                live = {}
            live_turns = live.get("turns") if isinstance(live, dict) else None
            if isinstance(live_turns, list) and live_turns:
                merged = []
                for i, lt in enumerate(live_turns):
                    turn = dict(lt) if isinstance(lt, dict) else {}
                    if i < len(turns):
                        if not turn.get("reply") and turns[i].get("reply"):
                            turn["reply"] = turns[i]["reply"]
                        for key in ("successful", "steps"):
                            if key in turns[i]:
                                turn[key] = turns[i][key]
                    merged.append(turn)
                turns = merged
        return {"exists": True, "turns": turns,
                "usage": _session_usage(),
                "turns_count": meta.get("turns"),
                "updated_at": meta.get("updated_at")}

    @app.get("/api/agent-runs/{run_id}")
    def agent_run_detail(run_id: str):
        """One past agent run's result + log tail, so clicking that run in
        the sidebar actually opens ITS result (not the latest run's)."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        runs_dir = recordings / "agent-runs"
        target = runs_dir / f"{run_id}.json"
        if not target.is_file():
            raise HTTPException(404, "agent run not found")
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            raise HTTPException(404, "agent run not found")
        if not isinstance(data, dict):
            raise HTTPException(404, "agent run not found")
        log_tail = ""
        log = runs_dir / f"{run_id}.log"
        if log.exists():
            try:
                log_tail = "\n".join(
                    log.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
            except Exception:
                log_tail = ""
        return {"id": run_id, **data, "log_tail": log_tail}

    def _build_run_export(run_id: str):
        """(dest_path, cell_count) for a run's exported replay script."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        runs_dir = recordings / "agent-runs"
        run_files = sorted(runs_dir.glob("run-*.json"),
                           key=lambda p: p.stat().st_mtime) if runs_dir.is_dir() else []
        run_ids = [p.stem for p in run_files]
        if run_id not in run_ids:
            raise HTTPException(404, "agent run not found")
        try:
            run_data = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        except Exception:
            raise HTTPException(404, "agent run not found")
        from recordweb.agent.runner import (_load_session, extract_turn_cells,
                                            extract_turn_details,
                                            build_replay_script,
                                            summarize_transcript)
        loaded = _load_session(recordings / "agent-session")
        if not loaded:
            raise HTTPException(409, "saved AI session history not found")
        _msgs = loaded.get("messages") or []
        turns_count = len(summarize_transcript(_msgs))
        # browser-use injects an extra empty user prompt after each task, so
        # align runs to turns that actually contain python cells, from the end
        populated = [i for i in range(turns_count)
                     if extract_turn_cells(_msgs, i)]
        offset = max(len(run_files) - len(populated), 0)
        pos = run_ids.index(run_id) - offset
        if pos < 0 or pos >= len(populated):
            raise HTTPException(409, "this run is outside the saved conversation history")
        cells, outputs = extract_turn_details(_msgs, populated[pos])
        if not cells:
            raise HTTPException(409, "this run has no replayable python cells")
        script = build_replay_script(
            cells, run_id=run_id, outputs=outputs,
            start_url=str(run_data.get("url") or "") if isinstance(run_data, dict) else "")
        dest = runs_dir / f"{run_id}.py"
        dest.write_text(script, encoding="utf-8")
        return dest, len(cells)

    @app.post("/api/agent-runs/{run_id}/export-script")
    def agent_run_export_script(run_id: str):
        """Export one successful run's REPL cells as a deterministic,
        rerunnable Python script (fresh patterned test data per run)."""
        dest, n_cells = _build_run_export(run_id)
        return {"id": run_id, "script": dest.name, "cells": n_cells,
                "path": str(dest)}

    @app.post("/api/agent-runs/{run_id}/evidence/collect")
    def agent_run_collect_evidence(run_id: str):
        """Step 1 of the post-success workflow: copy the newest browser-use
        temp workspace evidence/screenshots into
        recordings/agent-runs/<run_id>-evidence/ so they persist."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        runs_dir = recordings / "agent-runs"
        if not (runs_dir / f"{run_id}.json").is_file():
            raise HTTPException(404, "agent run not found")
        import tempfile as _tempfile
        root = Path(_tempfile.gettempdir())
        latest_by_ws: dict[Path, float] = {}
        for pattern in ("browser-use-*/evidence", "browser-use-*/screenshots"):
            for sub_dir in root.glob(pattern):
                files = [f for f in sub_dir.rglob("*") if f.is_file()]
                if not files:
                    continue
                ws = sub_dir.parent
                mtime = max(f.stat().st_mtime for f in files)
                if mtime > latest_by_ws.get(ws, 0):
                    latest_by_ws[ws] = mtime
        if not latest_by_ws:
            raise HTTPException(404, "no agent workspace evidence found in temp")
        ws = max(latest_by_ws, key=lambda p: latest_by_ws[p])
        dest = runs_dir / f"{run_id}-evidence"
        copied = 0
        for sub in ("evidence", "screenshots"):
            src_dir = ws / sub
            if not src_dir.is_dir():
                continue
            for f in sorted(src_dir.rglob("*")):
                if not f.is_file():
                    continue
                target = dest / sub / f.relative_to(src_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f.read_bytes())
                copied += 1
        return {"id": run_id, "copied": copied, "path": str(dest)}

    @app.get("/api/agent-runs/{run_id}/evidence")
    def agent_run_evidence_list(run_id: str):
        """Files collected for this run (step 1), for the gallery UI."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        if not (recordings / "agent-runs" / f"{run_id}.json").is_file():
            raise HTTPException(404, "agent run not found")
        dest = recordings / "agent-runs" / f"{run_id}-evidence"
        files = []
        if dest.is_dir():
            for f in sorted(dest.rglob("*")):
                if f.is_file():
                    files.append({
                        "path": f.relative_to(dest).as_posix(),
                        "name": f.name,
                        "size": f.stat().st_size,
                        "kind": "image" if f.suffix.lower() in (
                            ".jpg", ".jpeg", ".png", ".webp", ".gif") else "file",
                    })
        return {"id": run_id, "files": files}

    @app.get("/api/agent-runs/{run_id}/evidence/{file_path:path}")
    def agent_run_evidence_file(run_id: str, file_path: str):
        """Serve one collected evidence file for viewing/downloading."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        base = (recordings / "agent-runs" / f"{run_id}-evidence").resolve()
        target = (base / file_path).resolve()
        if target != base and base not in target.parents:
            raise HTTPException(404, "evidence file not found")
        if not target.is_file():
            raise HTTPException(404, "evidence file not found")
        import mimetypes as _mimetypes
        media = _mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(target, media_type=media)

    @app.get("/api/agent-runs/{run_id}/script/download")
    def agent_run_script_download(run_id: str):
        """Download the exported replay script (building it if needed)."""
        runs_dir = recordings / "agent-runs"
        script = runs_dir / f"{run_id}.py"
        if not script.is_file():
            script, _n = _build_run_export(run_id)
        _findings = scan_secrets(script.read_text(encoding="utf-8", errors="replace"))
        _blocking = [f for f in _findings if f["severity"] == "blocking"]
        if _blocking:
            raise HTTPException(422, {"error": "secret_scan_blocked",
                                      "findings": _blocking})
        _headers = {"X-Secret-Findings": str(len(_findings))} if _findings else {}
        return FileResponse(script, media_type="text/x-python",
                            filename=script.name, headers=_headers)

    @app.post("/api/agent-runs/{run_id}/ai-script")
    def agent_run_ai_script(run_id: str):
        """Step 2 (AI-authored): spawn a script-writing turn in the same
        session that turns the successful flow of this run into a clean
        standalone Playwright script with env-parameterized fresh data.
        The runner writes the code block from the reply to
        <run_id>-ai.py via --script-out."""
        _clear_waiting_agent()
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None or _replay_active():
            raise HTTPException(409, "a recording, scan, agent run or replay is already running")
        runs_dir = recordings / "agent-runs"
        run_path = runs_dir / f"{run_id}.json"
        if not run_path.is_file():
            raise HTTPException(404, "agent run not found")
        try:
            run_data = json.loads(run_path.read_text(encoding="utf-8"))
        except Exception:
            raise HTTPException(404, "agent run not found")
        proc, script_run_id, script_out, url = _spawn_ai_script_writer(recordings, run_id)
        state["agent_proc"] = proc
        state["agent_id"] = script_run_id
        state["agent_url"] = url
        state["agent_task"] = "เขียนสคริปต์จากรอบ " + run_id
        state["agent_out"] = str(runs_dir / f"{script_run_id}.json")
        state["agent_log"] = str(runs_dir / f"{script_run_id}.log")
        return {"started": True, "id": script_run_id, "target_id": run_id,
                "script": script_out.name,
                "pid": getattr(proc, "pid", None)}

    @app.get("/api/agent-runs/{run_id}/ai-script/download")
    def agent_run_ai_script_download(run_id: str):
        """Download the AI-authored rerun script for a run."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        script = recordings / "agent-runs" / f"{run_id}-ai.py"
        if not script.is_file():
            raise HTTPException(404, "AI script not found for this run")
        _findings = scan_secrets(script.read_text(encoding="utf-8", errors="replace"))
        _blocking = [f for f in _findings if f["severity"] == "blocking"]
        if _blocking:
            raise HTTPException(422, {"error": "secret_scan_blocked",
                                      "findings": _blocking})
        _headers = {"X-Secret-Findings": str(len(_findings))} if _findings else {}
        return FileResponse(script, media_type="text/x-python",
                            filename=script.name, headers=_headers)

    def _start_script_replay(script, log_path, replay_id, count, cwd, on_done=None):
        """Run a replay script `count` times in a background thread with
        fresh env data per iteration (shared by run-script and golden)."""
        def _loop():
            started = time.monotonic()
            last_rc = 1
            try:
                for i in range(count):
                    with open(log_path, "ab") as lf:
                        lf.write(f"\n=== replay {i + 1}/{count} {script.name} ===\n".encode("utf-8"))
                        env = {**os.environ, "RW_TEST_RUN_INDEX": str(i),
                               "RW_TEST_SEED": str(uuid.uuid4().int),
                               "PYTHONUTF8": "1",
                               "PYTHONIOENCODING": "utf-8"}
                        proc_i = subprocess.Popen(
                            [sys.executable, str(script)], cwd=str(cwd),
                            stdout=lf, stderr=subprocess.STDOUT, env=env)
                        state["replay_proc"] = proc_i
                        last_rc = proc_i.wait()
                        lf.write(f"=== replay {i + 1} exit {last_rc} ===\n".encode("utf-8"))
            finally:
                state["replay_proc"] = None
                state["replay_active"] = False
                if on_done is not None:
                    try:
                        on_done(last_rc, time.monotonic() - started)
                    except Exception:
                        pass

        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_bytes(b"")
        state["replay_active"] = True
        state["replay_id"] = replay_id
        state["replay_log"] = str(log_path)
        threading.Thread(target=_loop, daemon=True).start()

    @app.post("/api/agent-runs/{run_id}/run-script")
    def agent_run_replay(run_id: str, count: int = Query(default=1, ge=1, le=20)):
        """Step 3 of the post-success workflow: (re)export if needed, then
        rerun the deterministic script `count` times in the background.
        Each iteration is a fresh process, so patterned test data (Thai ID
        with checksum, phone, email) is regenerated and never repeats the
        exported run's original values."""
        _clear_waiting_agent()
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None or _replay_active():
            raise HTTPException(409, "a recording, scan, agent run or replay is already running")
        runs_dir = recordings / "agent-runs"
        if not (runs_dir / f"{run_id}.json").is_file():
            raise HTTPException(404, "agent run not found")
        # Preference: verified codegen script first, then the AI script,
        # then an unverified codegen recording, then the cell export.
        recorded = runs_dir / f"{run_id}-recorded.py"
        ai_script = runs_dir / f"{run_id}-ai.py"
        if recorded.is_file() and _is_codegen_script(recorded) \
                and _codegen_verified(recordings, run_id):
            script = recorded
        elif ai_script.is_file():
            script = ai_script
        elif recorded.is_file():
            script = recorded
        else:
            script = runs_dir / f"{run_id}.py"
        if not script.is_file():
            script, _n = _build_run_export(run_id)
        log_path = runs_dir / f"{run_id}-replay.log"

        _start_script_replay(script, log_path, run_id, count, runs_dir)
        return {"started": True, "id": run_id, "script": script.name,
                "count": count}

    # ── Golden script library: verified rerun scripts kept permanently ──
    def _golden_dir() -> Path:
        d = recordings / "golden"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _golden_name_ok(name) -> bool:
        return bool(name) and ".." not in name and bool(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name))

    def _golden_meta_path(name: str) -> Path:
        return _golden_dir() / f"{name}.json"

    def _read_golden_meta(name: str):
        try:
            data = json.loads(_golden_meta_path(name).read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _write_golden_meta(meta: dict) -> None:
        _golden_meta_path(meta["name"]).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    @app.post("/api/agent-runs/{run_id}/golden")
    def golden_create(run_id: str, body: GoldenCreate):
        runs_dir = recordings / "agent-runs"
        if not (runs_dir / f"{run_id}.json").is_file():
            raise HTTPException(404, "agent run not found")
        name = (body.name or "").strip() or run_id
        if not _golden_name_ok(name):
            raise HTTPException(400, "invalid golden name")
        recorded = runs_dir / f"{run_id}-recorded.py"
        if recorded.is_file() and _is_codegen_script(recorded) \
                and _codegen_verified(recordings, run_id):
            script = recorded
        else:
            script = runs_dir / f"{run_id}-ai.py"
        if not script.is_file():
            script = recorded
        if not script.is_file():
            script = runs_dir / f"{run_id}.py"
        if not script.is_file():
            script, _n = _build_run_export(run_id)
        blocking = [f for f in scan_secrets(
            script.read_text(encoding="utf-8", errors="replace"))
            if f["severity"] == "blocking"]
        if blocking:
            raise HTTPException(422, {"error": "secret_scan_blocked",
                                      "findings": blocking})
        dest = _golden_dir() / f"{name}.py"
        dest.write_bytes(script.read_bytes())
        prev = _read_golden_meta(name) or {}
        try:
            run_data = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        except Exception:
            run_data = {}
        meta = {
            "name": name,
            "source_run_id": run_id,
            "url": str(run_data.get("url") or "") if isinstance(run_data, dict) else "",
            "note": (body.note or "").strip() or prev.get("note") or "",
            "created_at": prev.get("created_at") or datetime.now(timezone.utc).isoformat(),
            "last_exit_code": prev.get("last_exit_code"),
            "last_run_at": prev.get("last_run_at"),
            "last_duration_s": prev.get("last_duration_s"),
            "runs": int(prev.get("runs") or 0),
        }
        _write_golden_meta(meta)
        return {"name": name, "source_run_id": run_id, "script": dest.name}

    @app.get("/api/golden")
    def golden_list():
        d = recordings / "golden"
        if not d.is_dir():
            return []
        out = []
        for f in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                meta = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(meta, dict) and meta.get("name"):
                out.append(meta)
        return out

    @app.post("/api/golden/{name}/run")
    def golden_run(name: str, count: int = Query(default=1, ge=1, le=20)):
        if not _golden_name_ok(name):
            raise HTTPException(404, "golden script not found")
        _clear_waiting_agent()
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None or _replay_active():
            raise HTTPException(409, "a recording, scan, agent run or replay is already running")
        script = _golden_dir() / f"{name}.py"
        if not script.is_file():
            raise HTTPException(404, "golden script not found")
        log_path = _golden_dir() / f"{name}.replay.log"

        def _done(rc, dur):
            meta = _read_golden_meta(name)
            if meta:
                meta["last_exit_code"] = rc
                meta["last_duration_s"] = round(dur, 1)
                meta["last_run_at"] = datetime.now(timezone.utc).isoformat()
                meta["runs"] = int(meta.get("runs") or 0) + count
                _write_golden_meta(meta)

        _start_script_replay(script, log_path, f"golden:{name}", count,
                             _golden_dir(), on_done=_done)
        return {"started": True, "id": name, "script": script.name, "count": count}

    @app.delete("/api/golden/{name}")
    def golden_delete(name: str):
        if not _golden_name_ok(name):
            raise HTTPException(404, "golden script not found")
        if _replay_active() and state.get("replay_id") == f"golden:{name}":
            raise HTTPException(409, "this golden script is currently running")
        d = recordings / "golden"
        removed = False
        for suffix in (".py", ".json", ".replay.log"):
            f = d / f"{name}{suffix}"
            if f.exists():
                f.unlink()
                removed = True
        if not removed:
            raise HTTPException(404, "golden script not found")
        return {"deleted": True, "id": name}

    # ── API tests / browser loadtest / test cases / visual diff ──
    @app.post("/api/bundles/{bundle_id}/api-test")
    def api_test_start(bundle_id: str, body: ApiTestRequest):
        get_bundle(bundle_id)
        mode = (body.mode or "regression").strip().lower()
        if mode not in ("regression", "load", "cases"):
            raise HTTPException(400, "mode must be regression|load|cases")
        if _busy_for_background():
            raise HTTPException(409, "another background job is already running")
        test_id = "api-" + uuid.uuid4().hex[:8]
        state["api_test"] = {"id": test_id, "bundle_id": bundle_id, "mode": mode,
                             "running": True, "report": None, "error": ""}

        def _run():
            try:
                report = run_api_checks(
                    recordings / bundle_id, mode=mode,
                    users=int(body.users or 3),
                    duration_s=float(body.duration_s or 10),
                    base_url=(body.base_url or "").strip() or None)
                doc = {"id": test_id, "bundle_id": bundle_id, "mode": mode,
                       "running": False, "error": "", "report": report}
                out_dir = recordings / "api-tests"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / f"{test_id}.json").write_text(
                    json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
                state["api_test"] = {"id": test_id, "bundle_id": bundle_id,
                                     "mode": mode, "running": False,
                                     "report": report, "error": ""}
            except Exception as exc:
                state["api_test"] = {"id": test_id, "bundle_id": bundle_id,
                                     "mode": mode, "running": False,
                                     "report": None, "error": str(exc)[:300]}

        threading.Thread(target=_run, daemon=True).start()
        return {"started": True, "id": test_id, "mode": mode}

    def _api_test_doc(test_id: str):
        cur = state.get("api_test") or {}
        if cur.get("id") == test_id:
            return {"id": test_id, "bundle_id": cur.get("bundle_id"),
                    "mode": cur.get("mode"), "running": bool(cur.get("running")),
                    "report": cur.get("report"), "error": cur.get("error") or ""}
        f = recordings / "api-tests" / f"{test_id}.json"
        if f.is_file():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                pass
        return None

    @app.get("/api/api-tests/{test_id}")
    def api_test_get(test_id: str):
        doc = _api_test_doc(test_id)
        if doc is None:
            raise HTTPException(404, "api test not found")
        return doc

    @app.get("/api/api-tests/{test_id}/junit")
    def api_test_junit(test_id: str):
        doc = _api_test_doc(test_id)
        if doc is None:
            raise HTTPException(404, "api test not found")
        if doc.get("running") or not doc.get("report"):
            raise HTTPException(409, "api test still running or failed")
        return Response(
            content=to_junit(doc["report"], suite_name=f"api-{doc.get('bundle_id')}"),
            media_type="application/xml")

    @app.post("/api/bundles/{bundle_id}/test-cases")
    def test_cases_generate(bundle_id: str, body: TestCasesRequest):
        get_bundle(bundle_id)
        doc = generate_cases(recordings / bundle_id, negatives=bool(body.negatives))
        out_dir = recordings / "test-cases" / bundle_id
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {"bundle_id": bundle_id, **doc}
        (out_dir / "cases.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        neg = sum(1 for c in doc["cases"] if c["kind"] == "negative")
        return {"bundle_id": bundle_id, "cases": len(doc["cases"]),
                "negative_cases": neg, "datasets": len(doc["datasets"])}

    @app.get("/api/bundles/{bundle_id}/test-cases")
    def test_cases_get(bundle_id: str):
        get_bundle(bundle_id)
        f = recordings / "test-cases" / bundle_id / "cases.json"
        if not f.is_file():
            raise HTTPException(404, "no test cases generated for this bundle")
        return json.loads(f.read_text(encoding="utf-8"))

    @app.post("/api/bundles/{bundle_id}/loadtest")
    def loadtest_start(bundle_id: str, body: LoadtestRequest):
        get_bundle(bundle_id)
        if _busy_for_background():
            raise HTTPException(409, "another background job is already running")
        state["loadtest"] = {"bundle_id": bundle_id, "running": True,
                             "report": None, "error": ""}

        def _run():
            try:
                report = run_loadtest(
                    recordings / bundle_id, users=int(body.users or 3),
                    iterations=int(body.iterations or 2),
                    mode=(body.mode or "replay").strip().lower(),
                    speed=float(body.speed or 1),
                    url=(body.url or "").strip() or None)
                doc = {"bundle_id": bundle_id, "running": False,
                       "error": "", "report": report}
                out_dir = recordings / "loadtests"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / f"{bundle_id}.json").write_text(
                    json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
                state["loadtest"] = {"bundle_id": bundle_id, "running": False,
                                     "report": report, "error": ""}
            except Exception as exc:
                state["loadtest"] = {"bundle_id": bundle_id, "running": False,
                                     "report": None, "error": str(exc)[:300]}

        threading.Thread(target=_run, daemon=True).start()
        return {"started": True, "bundle_id": bundle_id}

    @app.get("/api/bundles/{bundle_id}/loadtest")
    def loadtest_get(bundle_id: str):
        cur = state.get("loadtest") or {}
        if cur.get("bundle_id") == bundle_id:
            return {"bundle_id": bundle_id, "running": bool(cur.get("running")),
                    "report": cur.get("report"), "error": cur.get("error") or ""}
        f = recordings / "loadtests" / f"{bundle_id}.json"
        if f.is_file():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                pass
        raise HTTPException(404, "no loadtest report for this bundle")

    @app.post("/api/visual-diff")
    def visual_diff(body: VisualDiffRequest):
        root = recordings.resolve()

        def _resolve(rel):
            rel = (rel or "").strip()
            if not rel:
                raise HTTPException(400, "image path required")
            p = (recordings / rel).resolve()
            if root not in p.parents and p != root:
                raise HTTPException(400, "path outside recordings")
            if not p.is_file():
                raise HTTPException(404, "image not found")
            return p

        a = _resolve(body.a)
        b = _resolve(body.b)
        diff_id = "diff-" + uuid.uuid4().hex[:8]
        out_dir = recordings / "visual-diff"
        out_dir.mkdir(parents=True, exist_ok=True)
        result = compare_images(a, b, out_diff=out_dir / f"{diff_id}.png")
        return {**result, "diff": f"visual-diff/{diff_id}.png"}

    @app.get("/api/bundles/{bundle_id}/screenshots")
    def bundle_screenshots(bundle_id: str):
        get_bundle(bundle_id)
        shots = recordings / bundle_id / "screenshots"
        items = []
        if shots.is_dir():
            for f in sorted(shots.glob("*.png")):
                items.append(f"{bundle_id}/screenshots/{f.name}")
        return {"screenshots": items}

    @app.get("/api/visual-diff/{diff_id}")
    def visual_diff_file(diff_id: str):
        if (not diff_id.startswith("diff-") or "/" in diff_id or "\\" in diff_id
                or ".." in diff_id):
            raise HTTPException(404, "diff image not found")
        f = recordings / "visual-diff" / f"{diff_id}.png"
        if not f.is_file():
            raise HTTPException(404, "diff image not found")
        return FileResponse(f, media_type="image/png", filename=f.name)

    # ── Schedules (bots): golden reruns / agent tasks on an interval ──
    def _schedules_path() -> Path:
        return recordings / "schedules.json"

    def _load_schedules():
        try:
            data = json.loads(_schedules_path().read_text(encoding="utf-8"))
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def _save_schedules(items) -> None:
        _schedules_path().write_text(
            json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def _schedule_by_id(sid: str):
        for s in _load_schedules():
            if s.get("id") == sid:
                return s
        return None

    def _touch_schedule(sid: str, **fields) -> None:
        items = _load_schedules()
        for s in items:
            if s.get("id") == sid:
                s.update(fields)
                break
        _save_schedules(items)

    def _notify_schedule(sched: dict, status: str, detail: str = "",
                         exit_code=None) -> None:
        url = (sched.get("webhook_url") or "").strip()
        if not url:
            return
        try:
            httpx.post(url, json=_schedule_notify_payload(
                sched, status, detail, exit_code), timeout=10)
        except Exception:
            pass

    def _finish_schedule(sid: str, status: str, detail: str = "",
                         exit_code=None) -> None:
        sched = _schedule_by_id(sid) or {"id": sid}
        _touch_schedule(sid, last_status=status, last_detail=str(detail)[:300],
                        last_exit_code=exit_code,
                        last_finished_at=datetime.now(timezone.utc).isoformat())
        _notify_schedule(sched, status, detail, exit_code)

    def _schedule_golden_done(sid: str, name: str, attempts_used: int = 0):
        def _done(rc, dur):
            meta = _read_golden_meta(name)
            if meta:
                meta["last_exit_code"] = rc
                meta["last_duration_s"] = round(dur, 1)
                meta["last_run_at"] = datetime.now(timezone.utc).isoformat()
                meta["runs"] = int(meta.get("runs") or 0) + 1
                _write_golden_meta(meta)
            if rc == 0:
                _finish_schedule(sid, "success", f"exit 0 in {round(dur, 1)}s",
                                 exit_code=0)
            else:
                sched = _schedule_by_id(sid) or {}
                if attempts_used < int(sched.get("max_repair_attempts") or 0):
                    _schedule_start_repair(sid, name, attempts_used + 1)
                else:
                    _finish_schedule(sid, "failed", f"exit {rc}", exit_code=rc)
        return _done

    def _schedule_start_repair(sid: str, name: str, attempt: int) -> None:
        sched = _schedule_by_id(sid) or {}
        script = recordings / "golden" / f"{name}.py"
        log_path = recordings / "golden" / f"{name}.replay.log"
        tail = ""
        try:
            tail = "\n".join(log_path.read_text(
                encoding="utf-8", errors="replace").splitlines()[-30:])
        except Exception:
            pass
        task = _repair_task(name, str(script), tail)
        run_id = ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                  + "-" + uuid.uuid4().hex[:6] + "-repair")
        provider = _current_provider()
        saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
        model = saved if (provider in ("opencode-go", "opencode") and saved) else None
        effort = "low" if provider in ("opencode-go", "opencode", "openai") else None
        url = str(sched.get("url") or "")
        proc = _spawn_agent(recordings, run_id, url, task, 30, False, model,
                            resume=True, reasoning_effort=effort,
                            keep_browser_open=False)
        pending = state.setdefault("_sched_pending", {})
        pending[sid] = {"kind": "repair", "golden": name,
                        "attempts": attempt, "proc": proc}
        state["agent_proc"] = proc
        state["agent_id"] = run_id
        state["agent_url"] = url
        state["agent_task"] = "ซ่อมสคริปต์ทอง " + name
        state["agent_out"] = str(recordings / "agent-runs" / f"{run_id}.json")
        state["agent_log"] = str(recordings / "agent-runs" / f"{run_id}.log")
        _touch_schedule(sid, last_status=f"repairing:{attempt}")

    def _schedule_execute(sched: dict) -> bool:
        sid = sched.get("id")
        if _busy_for_background():
            return False
        kind = sched.get("kind")
        now = time.time()
        if kind == "golden":
            name = sched.get("target") or ""
            script = recordings / "golden" / f"{name}.py"
            if not _golden_name_ok(name) or not script.is_file():
                _touch_schedule(sid, last_run_at=now)
                _finish_schedule(sid, "failed", "golden script not found")
                return True
            _touch_schedule(sid, last_run_at=now, last_status="running",
                            last_detail="", last_exit_code=None)
            _start_script_replay(
                script, recordings / "golden" / f"{name}.replay.log",
                f"golden:{name}", 1, _golden_dir(),
                on_done=_schedule_golden_done(sid, name, 0))
            return True
        if kind == "agent":
            task = (sched.get("task") or "").strip()
            if not task:
                _touch_schedule(sid, last_run_at=now)
                _finish_schedule(sid, "failed", "agent task is empty")
                return True
            run_id = ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                      + "-" + uuid.uuid4().hex[:6])
            provider = _current_provider()
            saved = str(_load_settings(recordings).get("opencode_go_model") or "").strip()
            model = saved if (provider in ("opencode-go", "opencode") and saved) else None
            saved_effort = str(_load_settings(recordings).get("reasoning_effort") or "").strip().lower()
            effort = saved_effort if saved_effort in _REASONING_EFFORTS else None
            url = str(sched.get("url") or "")
            proc = _spawn_agent(recordings, run_id, url, task,
                                int(sched.get("max_steps") or 100), False, model,
                                resume=False, reasoning_effort=effort,
                                keep_browser_open=False)
            pending = state.setdefault("_sched_pending", {})
            pending[sid] = {"kind": "agent", "run_id": run_id, "proc": proc}
            state["agent_proc"] = proc
            state["agent_id"] = run_id
            state["agent_url"] = url
            state["agent_task"] = task[:120]
            state["agent_out"] = str(recordings / "agent-runs" / f"{run_id}.json")
            state["agent_log"] = str(recordings / "agent-runs" / f"{run_id}.log")
            _touch_schedule(sid, last_run_at=now, last_status="running",
                            last_detail="", last_exit_code=None)
            return True
        return False

    def _schedule_tick() -> None:
        pending = state.get("_sched_pending") or {}
        for sid, info in list(pending.items()):
            proc = info.get("proc")
            if proc is not None:
                try:
                    if proc.poll() is None:
                        continue
                except Exception:
                    pass
            del pending[sid]
            if info.get("kind") == "repair":
                name = info.get("golden")
                attempts = int(info.get("attempts") or 1)
                script = recordings / "golden" / f"{name}.py"
                if script.is_file() and not _busy_for_background():
                    _touch_schedule(sid, last_status="running")
                    _start_script_replay(
                        script, recordings / "golden" / f"{name}.replay.log",
                        f"golden:{name}", 1, _golden_dir(),
                        on_done=_schedule_golden_done(sid, name, attempts))
                else:
                    _finish_schedule(sid, "failed", "repair rerun unavailable")
            elif info.get("kind") == "agent":
                result = None
                try:
                    result = json.loads((recordings / "agent-runs"
                                         / f"{info.get('run_id')}.json").read_text(
                                             encoding="utf-8"))
                except Exception:
                    pass
                ok = isinstance(result, dict) and bool(result.get("successful"))
                _finish_schedule(sid, "success" if ok else "failed",
                                 "agent run finished" if ok else "agent run not successful",
                                 exit_code=0 if ok else 1)
        if _busy_for_background():
            return
        now = time.time()
        for sched in _load_schedules():
            if _schedule_due(sched, now):
                _schedule_execute(sched)
                break

    def _schedule_watch_loop() -> None:
        while True:
            time.sleep(5)
            try:
                _schedule_tick()
            except Exception:
                pass

    @app.get("/api/schedules")
    def schedules_list():
        return _load_schedules()

    @app.post("/api/schedules")
    def schedule_create(body: ScheduleCreate):
        kind = (body.kind or "").strip().lower()
        if kind not in ("golden", "agent"):
            raise HTTPException(400, "kind must be golden|agent")
        target = (body.target or "").strip()
        task = (body.task or "").strip()
        if kind == "golden" and not _golden_name_ok(target):
            raise HTTPException(400, "invalid golden target")
        if kind == "agent" and not task:
            raise HTTPException(400, "agent task is required")
        item = {
            "id": "sched-" + uuid.uuid4().hex[:8],
            "name": (body.name or target or "schedule").strip()[:80],
            "kind": kind, "target": target,
            "url": (body.url or "").strip(), "task": task,
            "interval_minutes": min(max(int(body.interval_minutes or 60), 1), 10080),
            "enabled": bool(body.enabled),
            "webhook_url": (body.webhook_url or "").strip(),
            "max_repair_attempts": min(max(int(body.max_repair_attempts or 0), 0), 5),
            "max_steps": min(max(int(body.max_steps or 100), 1), 300),
            "last_run_at": None, "last_status": "", "last_detail": "",
            "last_exit_code": None, "last_finished_at": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        items = _load_schedules()
        items.append(item)
        _save_schedules(items)
        return item

    @app.post("/api/schedules/{sid}/run")
    def schedule_run(sid: str):
        sched = _schedule_by_id(sid)
        if sched is None:
            raise HTTPException(404, "schedule not found")
        _clear_waiting_agent()
        if not _schedule_execute(sched):
            raise HTTPException(409, "another background job is already running")
        return {"started": True, "id": sid}

    @app.delete("/api/schedules/{sid}")
    def schedule_delete(sid: str):
        items = _load_schedules()
        kept = [s for s in items if s.get("id") != sid]
        if len(kept) == len(items):
            raise HTTPException(404, "schedule not found")
        _save_schedules(kept)
        return {"deleted": True, "id": sid}

    @app.get("/api/recordings/storage")
    def recordings_storage():
        bundles = []
        total = 0
        for d in sorted(recordings.glob("*.record")):
            if not d.is_dir():
                continue
            size, mtime = _path_size_and_mtime(d)
            total += size
            bundles.append({"id": d.name, "bytes": size, "modified_at": mtime})
        runs_bytes = 0
        runs_dir = recordings / "agent-runs"
        if runs_dir.is_dir():
            for f in runs_dir.iterdir():
                if f.is_file():
                    try:
                        runs_bytes += f.stat().st_size
                    except Exception:
                        pass
        golden_path = recordings / "golden"
        golden_bytes = _path_size_and_mtime(golden_path)[0] if golden_path.is_dir() else 0
        return {"total_bytes": total + runs_bytes, "bundles": bundles,
                "agent_runs_bytes": runs_bytes, "golden_bytes": golden_bytes}

    @app.post("/api/recordings/cleanup")
    def recordings_cleanup(body: CleanupRequest):
        rec = state.get("recorder")
        if (rec is not None and rec.poll() is None) or _scan_proc() is not None \
                or _agent_proc() is not None or _replay_active():
            raise HTTPException(409, "a recording, scan, agent run or replay is already running")
        days = min(max(int(body.older_than_days or 30), 1), 3650)
        cutoff = time.time() - days * 86400
        deleted_bundles = 0
        deleted_files = 0
        freed = 0
        for d in list(recordings.glob("*.record")):
            if not d.is_dir():
                continue
            size, mtime = _path_size_and_mtime(d)
            if mtime and mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                if not d.exists():
                    deleted_bundles += 1
                    freed += size
        runs_dir = recordings / "agent-runs"
        if runs_dir.is_dir():
            for f in list(runs_dir.iterdir()):
                if not f.is_file() or not f.name.startswith("run-"):
                    continue
                try:
                    st = f.stat()
                except Exception:
                    continue
                if st.st_mtime < cutoff:
                    size = st.st_size
                    try:
                        f.unlink()
                        deleted_files += 1
                        freed += size
                    except Exception:
                        pass
        return {"deleted_bundles": deleted_bundles, "deleted_files": deleted_files,
                "freed_bytes": freed, "older_than_days": days}

    @app.delete("/api/agent-runs/{run_id}")
    def agent_run_delete(run_id: str):
        """Delete one past AI agent run record (result JSON + log)."""
        if (not run_id.startswith("run-") or "/" in run_id or "\\" in run_id
                or ".." in run_id or any(ord(c) < 32 for c in run_id)):
            raise HTTPException(404, "agent run not found")
        if _agent_proc() is not None and state.get("agent_id") == run_id:
            raise HTTPException(409, "this AI agent run is still running")
        runs_dir = recordings / "agent-runs"
        target = runs_dir / f"{run_id}.json"
        if not target.is_file():
            raise HTTPException(404, "agent run not found")
        target.unlink()
        log = runs_dir / f"{run_id}.log"
        if log.exists():
            log.unlink()
        return {"deleted": True, "id": run_id}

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
        _clear_waiting_agent()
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
        _orphans = _orphan_runners()
        _agent_res = _agent_result()
        _sess_usage = _session_usage()
        return {"running": running, "id": state.get("recorder_id"),
                "pid": getattr(proc, "pid", None), "replay_running": replay_running,
                "scan_running": scan_proc_live, "scan_url": state.get("scan_url"),
                "scan_prefix": state.get("scan_prefix"),
                "scan_pages": _scan_pages_done(),
                "agent_running": _agent_proc() is not None,
                "agent_waiting_close": _agent_done_waiting(),
                "orphan_count": len(_orphans),
                "orphan_runners": [{"run_id": e.get("run_id"),
                                     "pid": e.get("runner_pid")}
                                    for e in _orphans],
                "agent_id": state.get("agent_id"), "agent_url": state.get("agent_url"),
                "agent_task": (state.get("agent_task") or "")[:120],
                "agent_model": _effective_agent_model(recordings)[0],
                "agent_reasoning_effort": _effective_reasoning_effort(recordings)[0],
                "agent_log_tail": _agent_log_tail(),
                "agent_result": _agent_res,
                "pipeline": dict(state.get("pipeline") or
                                 {"status": "idle", "run_id": None, "attempts": 0,
                                  "recorded": None, "ai_script": None, "error": ""}),
                "agent_question": str((_agent_res or {}).get("question") or ""),
                "agent_tokens_used": _sess_usage.get("total", 0),
                "agent_usage": _sess_usage,
                "agent_tokens_total": max(_sess_usage.get("total", 0),
                                          _runs_usage_total()),
                "replay_script_running": _replay_active(),
                "replay_id": state.get("replay_id"),
                "replay_log_tail": _replay_log_tail(),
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

    # Startup reap: waiting orphans (runner alive, session already saved)
    # get a detach request so they exit leaving their Chrome window open
    # instead of lingering untracked. Dead registry entries are cleaned
    # by _orphan_runners(). Working orphans are left alone (see status).
    try:
        if not _agent_session_info().get("in_progress"):
            for _entry in _orphan_runners():
                _sess_dir = Path(_entry.get("session_dir")
                                 or (recordings / "agent-session"))
                try:
                    _sess_dir.mkdir(parents=True, exist_ok=True)
                    (_sess_dir / "KEEP_OPEN_DETACH").write_text(
                        "detach", encoding="utf-8")
                except Exception:
                    pass
    except Exception:
        pass
    _watcher = globals().get("_PIPELINE_WATCHER_THREAD")
    if _watcher is None or not _watcher.is_alive():
        _watcher = threading.Thread(target=_pipeline_watch_loop,
                                    daemon=True, name="auto-pipeline-watcher")
        _watcher.start()
        globals()["_PIPELINE_WATCHER_THREAD"] = _watcher
    _sched_watcher = globals().get("_SCHEDULE_WATCHER_THREAD")
    if _sched_watcher is None or not _sched_watcher.is_alive():
        _sched_watcher = threading.Thread(target=_schedule_watch_loop,
                                          daemon=True, name="schedule-watcher")
        _sched_watcher.start()
        globals()["_SCHEDULE_WATCHER_THREAD"] = _sched_watcher
    return app


def serve(recordings_dir="recordings", host="127.0.0.1", port=8765):
    uvicorn.run(create_app(recordings_dir), host=host, port=port)
