# E2E All-Functions Test Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** ยืนยันทุกฟังก์ชันหลักของ RecordWeb แบบ end-to-end บนเครื่องจริง (เว็บจำลองโลคัล + เว็บเป้าหมาย dev เฉพาะเฟสที่เปิดแฟล็ก) ด้วยฮาร์เนสตัวเดียวที่รายงานผลแบบสรุป ไม่พิมพ์ค่าลับใด ๆ ออกมา

**Architecture:** สร้าง `e2e/run_all_e2e.py` เป็น orchestrator ที่คุยกับเซิร์ฟเวอร์ผ่าน HTTP API (และขับเบราว์เซอร์เองเฉพาะเฟส 1 ด้วย RecorderSession ในโปรเซสเดียวกัน) แบ่งเป็นเฟสเรียงจากปลอดภัยไปเสี่ยง เฟสที่แตะข้อมูลจริงถูกกั้นด้วยแฟล็กตาม “แอ็กชัน” ไม่ใช่ตามเฟส ผลและสถานะข้ามเฟสเก็บใน `recordings/e2e-reports/state.json` และรายงานสรุปใน `recordings/e2e-reports/<ts>.json`

**Tech Stack:** Python 3.11, httpx, Playwright/RecorderSession ของโปรเจกต์, เซิร์ฟเวอร์ FastAPI ที่ `http://127.0.0.1:8765` (หรือพอร์ตที่ฮาร์เนสสปอว์นเองในโหมด `--spawn-server`)

**Spec:** คำขอผู้ใช้ 2026-12-30 (“วางแผนรันทดสอบ e2e ทุกฟังก์ชัน”) + ผลรีวิวอิสระต่อแผนฉบับแรก (P0/P1/P2) ที่รวมไว้ในฉบับปรับปรุงนี้, โค้ดปัจจุบันที่ HEAD `801cefc`

## Global Constraints

- Bind/เรียกเฉพาะ `127.0.0.1` เท่านั้น (ยกเว้นเฟส 5–6 ที่ยิงเว็บเป้าหมาย dev ตามที่ผู้ใช้กำหนดและเปิดแฟล็กแล้ว)
- ห้ามพิมพ์/บันทึกรหัสผ่าน, เลขบัตร, เลขลูกค้า, เบอร์, อีเมลจริงลงรายงานหรือจอ — รายงานเก็บเฉพาะชื่อเช็ค, สถานะ, ตัวเลขสรุป และข้อความที่ผ่านการ mask ตัวเลข ≥ 4 หลัก + ตัดสตริงลับจาก env แล้ว
- ด่านข้อมูลจริงตัดสินตามแอ็กชัน: การยิง POST ที่มี body ไปเว็บเป้าหมายจริง, การรันสคริปต์ทองที่สร้าง/ส่งข้อมูล, การโหลดเทสต์ยิงเว็บจริง ต้องมี `RW_E2E_ALLOW_CREATE_DATA=1` หรือ `RW_E2E_ALLOW_TARGET_LOAD=1` ตามชนิดแอ็กชันเท่านั้น ไม่เปิดไว้ในเฟสอื่น
- Snapshot `settings.json`, `schedules.json` และ `agent-session/` (ไม่ snapshot `agent-profile` โดยตั้งใจ — สถานะล็อกอินในโปรไฟล์อาจเหลือหลังคืนค่าเซสชัน ให้ถือเป็นพฤติกรรมที่รับทราบและ logout ทิ้งท้ายเฟส 5) ทำตอนเข้าเฟส settings/AI เฟสใดเฟสหนึ่งครั้งแรกของรอบรัน และคืนค่าอัตโนมัติใน `finally` ของเฟสนั้น ๆ เสมอแม้เฟสจะล้มเหลว; ตัวเลือกสำเนาที่ใช้คืนคือสำเนาล่าสุดที่บันทึกไว้ใน state file
- โหมดเซิร์ฟเวอร์เลือกชัดต่อรอบรัน: ค่าเริ่มต้นใช้เซิร์ฟเวอร์ภายนอกที่พอร์ต 8765 พร้อม recordings จริง; `--spawn-server` ให้ฮาร์เนสเป็นเจ้าของเซิร์ฟเวอร์เองทั้งรอบที่พอร์ต 8766 ด้วย recordings เดียวกัน ตั้งแต่ Task 0 จนถึงฆ่าตอนจบรอบรัน (ห้ามเปิดสองเซิร์ฟเวอร์บน recordings เดียวกันพร้อมกัน และเงื่อนไข “เซิร์ฟเวอร์ภายนอกต้องหยุดอยู่” มีผลกับโหมด spawn-server ทั้งรอบ ไม่ใช่เฉพาะ Task 7) และฆ่าเฉพาะ pid ของเซิร์ฟเวอร์ในขั้นตอน orphan (ห้ามฆ่าแบบยกต้นไม้)
- Timeout ต่อเช็ค: HTTP ทั่วไป 120 วิ, scan 300 วิ, api-test regression/cases 600 วิ, browser loadtest 600 วิ, agent run 1500 วิ, pipeline 900 วิ, replay 600 วิ, webhook sink 180 วิ (รอบซ่อมใช้เพดาน repair agent 900 วิแทน), repair agent 900 วิ — เกินคือ FAIL ของเช็คนั้นและไปต่อเฟสถัดไป สำหรับงานที่ไม่มี endpoint หยุด (api-test/loadtest/script replay) ให้รอจนเธรดงานนั้นจบตามเพดานของตัวงานเองเสมอแม้เกินงบเฟส ห้ามข้ามไปยิงงานซ้อนทับ และถ้าเกินเพดานแข็ง 1800 วิให้ลง FAIL แล้วข้ามเฟสที่พึ่งงานนั้น
- ทุกเฟสต้องจบแบบไม่มีงานค้าง: ไม่มีการรัน agent/recorder/scan/replay/api-test/loadtest และ `orphan_count=0`

## Review Focus

- เซิร์ฟเวอร์ตาย/รีสตาร์ทกลาง agent run → ต้องเห็น orphan ใน status, กดหยุดล้างได้, รันถัดไปไม่ตายด้วย profile lock และไม่มี Chrome ค้างถือ agent-profile
- Agent ค้างไม่จบในงบเวลา → ฮาร์เนสกดหยุดผ่าน API (สองครั้งตาม semantics ของระบบ) ให้เองและไปต่อ ไม่แขวนทั้งชุดและไม่เผาโควตาโมเดลต่อ
- เว็บเป้าหมายล่ม/ช้า → เช็คฝั่ง API/load ต้องลง SKIP (เครือข่าย) ไม่ใช่ FAIL ปนกับบั๊กของเรา โดยตัดสินจากสัดส่วน error ประเภทเชื่อมต่อ
- โควตาโมเดลหมดกลางเฟส AI → เฟส AI ที่เหลือข้ามแบบมีเหตุผล คืนค่า snapshot และสรุปว่าไม่ได้ทดสอบเพราะโควตา ไม่ใช่เพราะโค้ดพัง
- ข้อมูลซ้ำเมื่อรัน replay ซ้ำ → เลขบัตรที่สุ่มใหม่ต้องไม่ซ้ำกันในแต่ละรอบ (นับ distinct แบบไม่พิมพ์ค่า) และถ้าเซิร์ฟเวอร์มี `RW_TEST_THAI_ID` ใน env ให้ลง SKIP พร้อมเหตุผลแทนการ FAIL ปลอม

---

### Task 0: ฮาร์เนส, state ข้ามเฟส และ snapshot

**Files:**
- Create: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --list`

**Interfaces:**
- Produces: `check(phase, name, fn)` เก็บ `{phase,name,status,detail_masked}`; `get_status()`; `wait_agent_done(run_id, timeout)` อ่านจาก `GET /api/agent-runs/{id}` (ไม่ใช่ `status.agent_result` ซึ่งตัวเขียนสคริปต์ของ pipeline จะสลับไป); `wait_pipeline(run_id, timeout)` จับคู่ `pipeline.run_id` เท่านั้น; `wait_replay_done(timeout)`; `snapshot_if_needed()` / `restore_snapshot()`; state file `recordings/e2e-reports/state.json` เก็บ `{snapshot_path, bundles:{fixture, readonly, full}, runs:{readonly, full}, server_mode}`; CLI `--list`, `--phase N`, `--spawn-server`, `--restore`
- Consumes: `GET /api/record/status` เท่านั้นในเฟสนี้

- [ ] **Step 1:** เขียนโครงฮาร์เนสตาม Interfaces ข้างบน รวมตัวกรองข้อความสำหรับรายงาน (mask ตัวเลข ≥ 4 หลักและตัดค่าจาก env `RW_MAKER_PASSWORD` ทุกตัว) และตัวเลือกเซิร์ฟเวอร์: ถ้า `--spawn-server` ให้เปิด `python -m recordweb serve --port 8766` เป็น subprocess ที่ฮาร์เนสเป็นเจ้าของและฆ่าใน `finally` ของทั้งรอบรัน
- [ ] **Step 2:** รัน `python e2e/run_all_e2e.py --list` — คาดหวัง: แสดง 8 เฟส exit 0 ไม่มีการยิงเว็บเป้าหมาย
- [ ] **Step 3:** Commit `test(e2e): all-functions harness skeleton with snapshot/restore`

### Task 1: บันทึกและเล่นซ้ำบนเว็บจำลองโลคัล

**Files:**
- Modify: `e2e/run_all_e2e.py` (fixture server ในตัว: `/` มีปุ่ม #login/#seats/#order และตั้ง `Set-Cookie: e2e_sentinel=<uuid>` ที่ response แรก, `/page2` ลิงก์จากหน้าแรก, `/api/items` คืน JSON)
- Test: `python e2e/run_all_e2e.py --phase 1`

**Interfaces:** ขับเบราว์เซอร์ในโปรเซสฮาร์เนสเองด้วย `RecorderSession` ของโปรเจกต์ (แพทเทิร์นเดียวกับ `tests/test_click_mode.py`) ไม่ใช้ `POST /api/record/start` สำหรับการคลิก เพราะเซิร์ฟเวอร์สปอว์น recorder เป็น subprocess ที่ฮาร์เนสแตะหน้าเว็บไม่ได้

- [ ] **Step 1 (1.1):** ใช้ `RecorderSession(recordings_dir / "e2e-fixture.record", fixture_url, headed=False, click_mode=True)` ในฮาร์เนส โดย `recordings_dir` คือโฟลเดอร์ recordings ของเซิร์ฟเวอร์ที่กำลังทดสอบ (ค่าเริ่มต้น `./recordings` เมื่อรันจาก root ของ repo) และบันทึกชื่อ bundle ลง state file ทันที — ห้ามใช้ tmp_path แบบ unit test เพราะขั้น API ถัดไปจะหา bundle ไม่เจอ; คลิก #login/#seats/#order แล้วหยุด → assert `entries.jsonl`, `cookies.json` (ไม่ว่างเพราะ fixture ตั้ง cookie), `clicks.jsonl` มี click selector id ครบ และไม่มี sentinel cookie value ใน clicks ที่พิมพ์ลงรายงาน
- [ ] **Step 2 (1.2 replay):** แยก 3 ส่วนให้ชัด: (ก) mock replay ผ่าน API `POST /api/bundles/{id}/replay` คืนพอร์ตจริงที่ OS จัดให้ → GET `http://127.0.0.1:<port>/` ได้ 200 พร้อมเนื้อหาที่บันทึกไว้ แล้วหยุด replay (ข) click playback ในโปรเซสฮาร์เนสด้วย `BrowserReplaySession(read_bundle(root))` แบบเดียวกับ unit test: start, `play_clicks(speed=4)` ต้อง ok ทุกขั้นและข้อความผลลัพธ์บนเว็บจำลองตรงที่คาด แล้ว stop (ค) smoke เปิด/ปิด browser replay ผ่าน API (`POST .../replay-browser` แล้ว stop) โดยเช็คเฉพาะ `browser_replay_running` ใน status เปลี่ยนตาม — ห้าม GET เนื้อหาผ่านพอร์ตของ browser replay เพราะมันไม่มี HTTP listener (พอร์ตในคำตอบเป็นเพียงป้ายอ้างอิง)
- [ ] **Step 3 (1.3 resume):** เปิด `RecorderSession` รอบสองบน root เดิมในโปรเซสฮาร์เนสเท่านั้น (resume ฝั่งเซิร์ฟเวอร์ผ่าน API เป็น subprocess ที่ฮาร์เนสขับหน้าเว็บต่อไม่ได้ จึงไม่ใช้เป็นหลักฐานของเช็คข้อนี้) คลิกซ้ำ 1 ครั้ง หยุด → assert จำนวน entries เพิ่มและ seq สูงสุดไม่ลดลง
- [ ] **Step 4 (1.4 CDP):** ฮาร์เนสเปิด Chrome เองด้วย `launch_chrome(profile_dir=recordings/e2e-tmp-profile, port=<free port>)` เก็บ `Popen` ไว้, สร้าง `RecorderSession(cdp_url=...)` ในฮาร์เนส, นำทางไปเว็บจำลองและคลิก 1 ครั้ง, หยุด recorder แล้ว `taskkill /PID <pid> /T /F` จาก `Popen` ที่ฮาร์เนสถือเองเท่านั้น (stop ของ recorder ไม่ปิด Chrome ภายนอกโดยตั้งใจ) → assert entries ≥ 1
- [ ] **Step 5 (1.5 scan):** สแกนเว็บจำลองผ่าน API (`POST /api/record/scan` ไปหน้าแรกของ fixture) → assert ได้ bundle ย่อย ≥ 2 หน้าและ manifest อ่านได้ หยุดสแกนให้จบ
- [ ] **Step 6 (1.6 MITM, ทางเลือก):** ตรวจไบนารี `mitmdump` แบบเดียวกับ CLI (`shutil.which` หรือใน venv) ถ้าไม่มีให้ลง SKIP พร้อมเหตุผล; ถ้ามีให้เริ่มบันทึก `mode:"mitm"` ผ่าน API ไปเว็บจำลอง http แล้ว poll ไฟล์ entries ของ bundle จนโตขึ้นภายใน 120 วิจึงหยุด → assert entries ≥ 1 (scan ไม่ใช้ MITM จึงห้ามอ้างว่าเช็คสแกนครอบ MITM)
- [ ] **Step 7:** รัน `--phase 1` — คาดหวัง PASS (MITM อาจ SKIP) และไม่มี Chrome ค้างจากโปรไฟล์ชั่วคราว

### Task 2: จัดการ bundle, export, secret gate และ visual diff

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --phase 2`

**Interfaces:**
- Consumes: bundle เฟส 1 จาก state file; `GET /api/bundles/{id}/export/{fmt}` ทุกค่าจาก `EXPORT_FORMATS`

- [ ] **Step 1 (2.1):** `GET /api/bundles` ต้องมีฟิลด์ `origin` ค่า record/scan/agent ตามชนิดที่สร้างในเฟส 1 (ตัวกรองเป็นงานฝั่ง JS ห้ามส่ง query filter); rename bundle ทดสอบแล้ว rename กลับด้วย body `{"name": ...}` ตามที่ UI ใช้; ลบเฉพาะ bundle สแกนย่อยที่เฟส 1 สร้างไว้
- [ ] **Step 2 (2.2):** export ทุกฟอร์แมตได้ 200 และไฟล์ไม่ว่าง ยกเว้นกรณีที่ secret gate ตอบ 422 อย่างถูกต้อง (นับเป็น PASS เฉพาะเมื่อเป็นฟอร์แมตข้อความและมี findings ชนิด blocking); export แบบ redacted ห้ามมี sentinel cookie value จาก fixture ปรากฏ (ค้นสตริงดิบโดยไม่พิมพ์ค่าออกจอ)
- [ ] **Step 3 (2.3):** ปลูกไฟล์ชั่วคราว `run-e2esecret-ai.py` (มี password literal) ใต้ `finally` {ปลูก → ดาวน์โหลด → ลบไฟล์} → `GET .../ai-script/download` ต้องได้ 422 เนื้อความตอบไม่มีค่าลับ; ไฟล์สะอาดที่อ่านรหัสผ่านจาก env ต้องได้ 200 (ไฟล์ JSON ของรอบไม่จำเป็นสำหรับ endpoint นี้และห้ามทิ้งไว้)
- [ ] **Step 4 (2.4):** จาก screenshots ของ bundle เฟส 1: สร้างสำเนาดัดแปลงใต้ `recordings/` (เช่นก็อปไฟล์แล้ววาดทับด้วย Pillow ถ้ามี; ถ้าไม่มี Pillow ให้ SKIP) → POST visual-diff เทียบภาพเดียวกันต้องได้ ratio 0.0, เทียบภาพที่แก้ต้อง > 0; path traversal ผ่าน POST ต้องได้ 400 และดาวน์โหลดภาพ diff ผ่าน GET ต้องได้ PNG (traversal ผ่าน GET ต้องได้ 404)
- [ ] **Step 5 (2.5 zip import):** export bundle เฟส 1 แบบ zip แล้วนำกลับเข้า `POST /api/bundles/import` → assert ได้ bundle ใหม่ในรายการ (ลบ bundle นำเข้าทิ้งหลังจบเช็ค) เป็นการทดสอบเส้น import ที่เหลืออยู่
- [ ] **Step 6:** รัน `--phase 2` — คาดหวัง PASS ครบ (ยกเว้น SKIP ที่มีเหตุผลชัดเจน)

### Task 3: Settings, โมเดล และโทเค็น

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --phase 3` (เข้า snapshot/finally-restore ตาม Global Constraints)

- [ ] **Step 1:** `GET /api/settings` อ่านค่าปัจจุบัน; เปลี่ยน effort ด้วย `POST /api/settings` body `{"reasoning_effort":"high"}` (ไม่มี PUT) → assert ฟิลด์ที่บันทึก `reasoning_effort == "high"` (ค่า effective ขึ้นกับ provider ให้ตรวจเฉพาะเมื่อ provider เป็น opencode/opencode-go เท่านั้น มิฉะนั้นลงบันทึกกำกับไว้) แล้วคืนค่าด้วยการเขียนไฟล์จาก snapshot ใน finally (การส่ง `""` ผ่าน API คือการล้างค่า ไม่ใช่การคืนค่าเดิม)
- [ ] **Step 2:** เลือกโมเดลเป็นการทดสอบแบบปลอดภัย: อ่าน `GET /api/settings/models` ต้องได้ `source` เป็น preset/live หรือสถานะว่างพร้อมเหตุผล (endpoint อาจดึงแคตตาล็อกเมื่อ cache หมดอายุ ถือว่ายอมรับได้ ไม่นับเป็นข้อผิดพลาด); ห้ามเปลี่ยนโมเดลจริงใน e2e นี้ (ยืนยันการเลือกโมเดลด้วย unit test ที่มีอยู่)
- [ ] **Step 3:** status ต้องมี `agent_tokens_total` ≥ 0; assert `agent_model` ไม่ว่างเฉพาะเมื่อ provider เป็นที่รู้จัก มิฉะนั้นลงบันทึกว่า provider ไม่รู้จักแทนการ FAIL
- [ ] **Step 4:** รัน `--phase 3` — คาดหวัง PASS และ settings ในไฟล์ตรงกับ snapshot หลังคืนค่า

### Task 4: AI Agent อ่านอย่างเดียว, บันทึกขณะรัน และไปป์ไลน์อัตโนมัติ

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --phase 4` (ต้องมี `RW_MAKER_PASSWORD` ใน env ของฮาร์เนส)

**Interfaces:**
- Consumes: `POST /api/agent/run` ด้วย `{session:"continue", headed:true, keep_browser_open:true, max_steps:40}` — headed และ keep-open เป็นเงื่อนไขบังคับ ไม่งั้นไม่มีการบันทึกและไปป์ไลน์ไม่ทำงาน; รหัสผ่านถูกส่งเข้า agent ผ่านข้อความงาน (แพทเทิร์นเดียวกับ `e2e/e2e_new_session.py`) และอยู่ภายใต้กฎ mask ของรายงาน

- [ ] **Step 1 (4.1):** สั่งงานอ่านอย่างเดียว (login maker → Customer Overview → รายงานจำนวนรายการ ห้ามสร้าง/แก้ข้อมูล) → `wait_agent_done` อ่านผลจาก `GET /api/agent-runs/{run_id}` ต้องได้ `successful=true`, steps > 0; ระหว่างรอให้ watcher ของเซิร์ฟเวอร์ได้ปล่อยหน้าต่าง keep-open เองเมื่อ pipeline เริ่ม (ไม่ถือว่าผิดปกติ)
- [ ] **Step 2 (4.2):** bundle `<run_id>.record` เกิดเอง entries > 0 และ clicks มี nav ≥ 1 กับ (click หรือ input) ≥ 1 (ไม่บังคับ input เพราะเซสชันที่กู้คืนมาอาจล็อกอินอยู่แล้วและการพิมพ์ถูก debounce)
- [ ] **Step 3 (4.3):** pipeline ของ run_id นี้เปลี่ยน `generating → ready` ภายใน 900 วิ (จับคู่ `pipeline.run_id` เท่านั้น กันค่าค้างเก่า), `attempts ≥ 1`, ไฟล์ `-ai.py`/`-recorded.py` มีอยู่และ `-ai.py` compile ผ่าน
- [ ] **Step 4 (4.4):** transcript ของเซสชันอ่านได้ มีจำนวน turn ของรอบ agent นี้ตรงกับที่ state คาดไว้ และมี reasoning อย่างน้อยในบาง turn ของเซสชัน (ไม่บังคับ turn ล่าสุดเพราะอาจเป็น turn ของตัวเขียนสคริปต์และโมเดลบางตัวไม่ส่ง thinking)
- [ ] **Step 5 (4.5 ลบผลรอบ):** ลบผลของ writer run (run_id ที่ pipeline ใช้ล่าสุด อ่านจาก status ก่อนลบ) ผ่าน `DELETE /api/agent-runs/{id}` → assert 200 และลบซ้ำได้ 404 (ไฟล์สคริปต์ `-ai.py` ต้องยังอยู่เพราะ endpoint ลบเฉพาะผล JSON/log)
- [ ] **Step 6:** ปิดท้ายด้วยกดหยุดสองครั้งผ่าน API ตาม semantics ของระบบ (ครั้งแรกตอน waiting แค่ untrack ครั้งที่สองล้าง orphan) แล้ว assert ไม่มีงานค้าง
- [ ] **Step 7:** รัน `--phase 4` — คาดหวัง PASS; ถ้าไม่จบในเวลาให้กดหยุดเองในฮาร์เนสและลง FAIL เฉพาะเฟสนี้

### Task 5: โฟลว์ธุรกิจเต็มรูปแบบและ workflow (เฉพาะเมื่อเปิดแฟล็กสร้างข้อมูล)

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `$env:RW_E2E_ALLOW_CREATE_DATA=1; python e2e/run_all_e2e.py --phase 5` (PowerShell syntax)

- [ ] **Step 0:** ถ้าไม่มีแฟล็กให้ SKIP ทุกเช็คในเฟสนี้ทันที
- [ ] **Step 1 (5.1):** รัน session ใหม่ตามแกนของ `e2e/e2e_new_session.py` แต่ฮาร์เนสต้อง mask ผลลัพธ์ก่อนพิมพ์ทุกครั้ง (ตัดตัวเลข ≥ 4 หลักและค่าลับจาก env — ห้ามพิมพ์ final_result ดิบตามไฟล์เดิม) และใช้ `max_steps=200`; สำเร็จคือข้อความ submit และ approve ปรากฏในผลแบบ mask แล้ว และมีหมายเลขลูกค้าใหม่ (บันทึกเฉพาะว่ามีอยู่ ไม่พิมพ์ค่า)
- [ ] **Step 2 (5.2 ขั้น 1 หลักฐาน):** อ่านรายการหลักฐานของรอบนี้ก่อน (runner คัดลอกหลักฐานไว้ตอนจบงานแล้ว) → รายการไฟล์ > 0 และดาวน์โหลดไฟล์แรกได้ 200; ส่วน collect จาก workspace ชั่วคราวให้ใช้เฉพาะเมื่อ pipeline เสร็จแล้วและยอมรับว่า workspace ล่าสุดอาจเป็นของตัวเขียนสคริปต์ (newest-wins) โดยเช็คนั้นลงเป็นบันทึก ไม่ใช่ตัวตัดสินหลัก; path traversal ต้องได้ **404**
- [ ] **Step 3 (5.3 ขั้น 2 สคริปต์):** ตรวจว่าไปป์ไลน์อัตโนมัติสร้าง `-ai.py` ให้แล้ว (ไม่กดปุ่มเองซ้ำ); การกด `POST /api/agent-runs/{id}/ai-script` แบบแมนวลให้ทดสอบเฉพาะเมื่อลบไฟล์ `-ai.py` ของสำเนาทดสอบทิ้งก่อน และรอจบด้วย script run id ที่ API คืนมา ห้ามอ้างว่า manual path มีการกันสร้างซ้ำ
- [ ] **Step 4 (5.4 ขั้น 3 รันซ้ำ):** `run-script?count=2` → exit 0 ทั้งสองรอบ; หาเลขบัตร 13 หลักใน log แบบ mask: ถ้าพบและ distinct ครบ 2 ค่าถือว่าข้อมูลใหม่จริง, ถ้าพบแต่ซ้ำกันให้ลง SKIP พร้อมเหตุผล “env ของเซิร์ฟเวอร์อาจตรึง `RW_TEST_THAI_ID` ไว้” (ฮาร์เนสภายนอกตรวจ env ของเซิร์ฟเวอร์โดยตรงไม่ได้), ถ้า log ไม่พิมพ์เลขบัตรเลยให้ผ่านด้วย exit 0 และลงบันทึกว่าเช็ค distinct ใช้ไม่ได้กับสคริปต์นี้
- [ ] **Step 5 (5.5 ขั้น 4 ช่วยแก้):** ตรวจเฉพาะเส้นทาง API ของการช่วยแก้: ส่งงาน continue ในเซสชันเดิมให้แก้ไฟล์สคริปต์สำเนาที่พังโดยตั้งใจ (เขียนทับไฟล์ใน workspace ของ agent เท่านั้น ไม่แตะต้นฉบับใน agent-runs) → agent จบงานโดยไม่ error ระดับโปรเซส; ความสำเร็จเชิงพฤติกรรมของการแก้ให้วัดที่ตารางเวลาซ่อมอัตโนมัติใน Task 6.6 ไม่ใช่เช็คกดปุ่ม UI ในเฟสนี้
- [ ] **Step 6:** logout ทิ้งท้ายเฟสด้วยงาน continue สั้น ๆ ในเซสชันเดิม (“logout ออกจากระบบ”) รอจบภายใน 300 วิ เพื่อไม่ให้โปรไฟล์ค้างบัญชี checker (ไม่มี logout endpoint ในระบบ ถ้างานนี้ไม่สำเร็จให้ลงบันทึกว่ารอยล็อกอินเหลืออยู่ตามที่รับทราบใน Global Constraints ไม่ถือเป็น FAIL ของเฟส) แล้วรัน `--phase 5`

### Task 6: API test, โหลดเทสต์, คลังทอง และตารางเวลา

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --phase 6`

**Interfaces:**
- ใช้ bundle อ่านอย่างเดียวจากเฟส 4 เป็นหลัก; สคริปต์ทองสำหรับเช็คตารางเวลาให้ปลูกไฟล์ตรงใน `recordings/golden/` (ไฟล์สคริปต์ + metadata JSON) แทนการรันสคริปต์สร้างลูกค้าซ้ำ

- [ ] **Step 1 (6.1 test cases):** สร้างเคสจาก bundle เฟส 4 ด้วย `POST .../test-cases {negatives:true}` → ตอบกลับมี `cases` เป็นจำนวนมีเคส regression อย่างน้อย 1; เคส negative จะมีได้เฉพาะเมื่อ 30 templates แรกมี POST body แบบ JSON object ให้ assert แบบมีเงื่อนไข (ถ้าไม่มีให้ลงบันทึกว่าไม่มีเคสลบในตัวอย่างนี้แทนการ FAIL) จากนั้น GET รายการเคสต้องอ่านได้
- [ ] **Step 2 (6.2 API regression/cases):** ก่อนยิงจริงให้ตรวจ templates: ถ้ามี POST/PUT/PATCH/DELETE ที่มี body ไปเว็บเป้าหมายจริง ต้องมี `RW_E2E_ALLOW_CREATE_DATA=1` ไม่งั้นเช็คนี้ SKIP (ห้ามยิงเงียบ ๆ); เมื่อยิงได้ให้ regression ผ่านตาม status ที่บันทึกและ cases negative ได้ 4xx; ผลลัพธ์ทั้งหมดต้องไม่มีค่าลับ; โหลด JUnit เฉพาะโหมด regression/cases และ parse XML ได้โดย failures ตรงกับ report (โหมด load ไม่มี checks รายข้อ ห้ามเทียบ JUnit แบบเดียวกัน)
- [ ] **Step 3 (6.3 โหลด API):** ใช้พารามิเตอร์ `duration_s` ตรงชื่อ; ต้องมี `RW_E2E_ALLOW_TARGET_LOAD=1` ไม่งั้น SKIP; เกณฑ์ผ่านคือ total > 0 **และ** `error_rate < 0.5` และ p95 ≥ p50 (โหลดล้วนพังต้องไม่ผ่าน) — ถ้า `ok=0` และ `error_rate > 0.9` ให้ลง SKIP เครือข่ายแทน FAIL (report โหลดไม่มีประเภท error รายตัว จึงใช้เกณฑ์สัดส่วนนี้ตัดสิน)
- [ ] **Step 4 (6.4 โหลด browser):** ใช้ bundle เว็บจำลองจากเฟส 1 (deterministic) โหมด replay users=2 iterations=1 ผ่าน `POST /api/bundles/{id}/loadtest` → report summary ok ครบ; โหมด live ให้ข้ามถ้าไม่มีแฟล็กโหลด
- [ ] **Step 5 (6.5 golden):** ปลูกสคริปต์ทองทดสอบ (print marker, exit 0) ใต้ `recordings/golden/` ตรง ๆ แล้วรันผ่าน API → metadata `last_exit_code=0`, runs เพิ่ม 1; สร้างทองจากสคริปต์ที่มี password literal (ปลูกไฟล์รอบชั่วคราวใน agent-runs พร้อมไฟล์ JSON ของรอบนั้น ไม่งั้น endpoint ตอบ 404 ก่อนถึงขั้นสแกน) ต้องได้ 422; ลบรายการทดสอบทิ้งหลังจบเช็ค แล้วปลูกไฟล์ทองทดสอบใหม่ขึ้นมาเตรียมไว้ให้ Step 6 (6.6) ใช้ต่อเสมอ
- [ ] **Step 6 (6.6 schedule + webhook + ซ่อมอัตโนมัติ):** เปิด HTTP sink โลคัลในฮาร์เนส (127.0.0.1 พอร์ตสุ่ม) เก็บ payload; สร้างตารางเวลาแบบ `enabled=false` แล้วกด run เอง (วิธี deterministic ไม่แข่งกับ watcher) ให้ sink รับ `status=success`; จากนั้นปลูกสคริปต์ทองพัง (exit 3) สร้างตารางอีกอันแบบ `max_repair_attempts=1` กด run → รอจน webhook สุดท้ายมาถึงโดยต้องผ่านสถานะ repairing อย่างน้อยหนึ่งครั้งและจบ success หลัง agent แก้ไฟล์และรันซ้ำ (ถ้า agent แก้ไม่สำเร็จให้ลง FAIL ของเช็คซ่อมโดยตรง; เพดานเวลาของรอบซ่อมนี้ใช้ 900 วิ ไม่ใช่ 180 วิของ sink ปกติ); ระหว่างซ่อมกดลบตารางเวลาไม่ได้ถือเป็นข้อผิดพลาดของฮาร์เนส — ให้รอจนจบรอบก่อนลบทุกครั้ง
- [ ] **Step 7 (6.7 storage):** GET storage ได้ `bundles` เป็นรายการและ `total_bytes > 0`; cleanup `older_than_days=3650` ต้องได้ `deleted_bundles=0` และ `deleted_files=0` (ตรวจเฉพาะไฟล์ที่ปลูกอายุเกินเกณฑ์ไว้ก่อนหน้าต้องไม่มีอยู่จริง)
- [ ] **Step 8:** รัน `--phase 6` — คาดหวัง PASS หรือ SKIP ที่มีเหตุผลตามแฟล็กเท่านั้น

### Task 7: ความทนทาน — busy guard, orphan หลังรีสตาร์ท, host guard

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --phase 7` (เฉพาะ 7.1 และ 7.3) และ `$env:RW_E2E_SPAWN_SERVER=1; python e2e/run_all_e2e.py --phase 7` สำหรับ 7.2

- [ ] **Step 1 (7.1 busy guard):** ระหว่าง script replay ของทองกำลังรัน (สคริปต์ทองแบบหน่วงเวลา) ยิง `POST /api/bundles/{id}/api-test` ต้องได้ 409 (ทิศทางเดียวกับที่โค้ดรองรับจริง); รอ replay จบก่อนไปต่อ — ห้ามคาดหวัง golden run ถูกบล็อกด้วย api-test เพราะโค้ดไม่ได้เช็คแบบนั้น
- [ ] **Step 2 (7.2 orphan, ต้องเป็นเจ้าของเซิร์ฟเวอร์):** ฮาร์เนสเปิดเซิร์ฟเวอร์เองที่พอร์ต 8766 ด้วย recordings เดียวกันและเซิร์ฟเวอร์ภายนอกต้องหยุดอยู่ก่อนเข้าเช็คย่อยนี้; เริ่ม agent run งานยาวแบบ continue แล้วฆ่าเฉพาะ pid ของเซิร์ฟเวอร์ (ไม่ฆ่ายกต้นไม้) → รีสตาร์ทเซิร์ฟเวอร์ภายใต้การจัดการของฮาร์เนสที่พอร์ตเดิม (ในโหมด `--spawn-server` คือการรีสตาร์ทตัวที่ฮาร์เนสถืออยู่ ไม่ใช่เปิดตัวที่สอง) → ภายใน 30 วินาทีต้องเห็น `orphan_count ≥ 1` → กดหยุดล้างจนเป็น 0 → ตรวจด้วย CIM query ว่าไม่มี Chrome โปรไฟล์ agent ค้าง (วิธีเดียวกับตัวกวาดในเซิร์ฟเวอร์) → ใน `finally` ฆ่า runner pid จากไฟล์ registry โดยตรงถ้ายังมีชีวิต เพื่อไม่ให้เผาโควตาต่อ
- [ ] **Step 3 (7.3 host guard):** GET status ด้วย header `Host: evil.example` ต้องได้ 403
- [ ] **Step 4:** รัน `--phase 7` — คาดหวัง PASS หรือ SKIP ตามแฟล็กเจ้าของเซิร์ฟเวอร์

### Task 8: รายงานสรุปและคืนสภาพแวดล้อม

**Files:**
- Modify: `e2e/run_all_e2e.py`
- Test: `python e2e/run_all_e2e.py --phase 8`

- [ ] **Step 1:** เขียนรายงาน `recordings/e2e-reports/<ts>.json` ด้วยกฎเดียวกับ Global Constraints (เฉพาะชื่อเช็ค, สถานะ, ตัวเลขสรุป และ detail ที่ mask แล้ว) และพิมพ์ตาราง PASS/FAIL/SKIP รายเฟส
- [ ] **Step 2:** ตรวจสภาพสุดท้ายแบบครบทุกงาน: agent/recorder/scan/replay/api-test/loadtest ไม่ทำงาน (api-test และ loadtest อ่านจาก endpoint รายตัวตาม id ที่เริ่มไว้ในรอบนี้ ไม่ใช่ status อย่างเดียว) และ `orphan_count=0`; ใน `finally` คืนค่า snapshot (settings/schedules/agent-session) จากสำเนาที่ state file ชี้ไว้เสมอแม้เฟสก่อนหน้าจะ FAIL
- [ ] **Step 3:** รัน `pytest -q` ซ้ำหลัง e2e ยืนยันว่าไฟล์ที่ e2e สร้าง (bundle ชั่วคราว, golden ทดสอบ, schedules ทดสอบ) ไม่ทำให้ชุดเทสต์หน่วยพัง และต้องถูกลบ/แยกโฟลเดอร์ไว้ตั้งแต่ตอนสร้าง
- [ ] **Step 4:** Commit เฉพาะ `e2e/run_all_e2e.py` และเอกสารแผนนี้ถ้ามีการแก้ พร้อมข้อความ `test(e2e): all-functions harness` (ไม่ commit ข้อมูลใน recordings)

## Self-Review

- **Coverage:** แม็ปครบทุกฟังก์ชันแล้ว — record 3 โหมดและ resume (Task 1, MITM เป็นทางเลือกพร้อมเหตุผล), bundle list/filter จาก origin/rename/delete/import zip แบบไป-กลับ (Task 2 ร่วมกับ 1), entries/catalog/viewer เป็น smoke ผ่าน export และ replay (Task 1–2), replay-browser (Task 1.2), export ครบทุกฟอร์แมตและ secret gate ทุกทางออก (Task 2), visual diff (Task 2.4), settings/model/token (Task 3), agent continue/new/stop/deadline/keep-open/pipeline/transcript/ลบรอบ (Task 4–5), workflow ขั้น 1–4 (Task 5), API test/test cases/load ทั้งสองแบบ/JUnit (Task 6), golden/schedule/webhook/auto-repair/storage (Task 6), busy/orphan/host guard (Task 7) ส่วนที่อยู่นอกขอบเขตนี้โดยตั้งใจ: CLI HAR import/encrypt และการลบข้อมูลจริงแบบทำลายล้าง — ระบุไว้ตรงนี้แทนการอ้างว่าครอบคลุม
- **Step scan:** ทุกขั้นมี endpoint/คำสั่งและค่าคาดหวังที่วัดได้ ไม่เหลือขั้นแบบ “ทดสอบอย่างละเอียด” ลอย ๆ; ฉบับปรับปรุงนี้แก้ทุกประเด็น P0/P1/P2 จากรอบรีวิว (PUT→POST, กลไกขับเบราว์เซอร์เฟส 1, เจ้าของ Chrome ใน CDP, state ข้ามเฟส, snapshot ใน finally, ด่านข้อมูลจริงตามแอ็กชัน, ทิศทาง busy guard, รหัสสถานะ traversal, วิธีปลูกสคริปต์พังใน golden, เพดานเวลาและงานที่หยุดไม่ได้, ขั้นตอน orphan ที่แม่นยำ, MITM วัดจากไบนารีจริง)
- **Type consistency:** ชื่อพารามิเตอร์ (`duration_s`, `older_than_days`, `users`) และฟิลด์ (`pipeline.run_id`, `last_exit_code`, `origin`) ตรงกับโค้ดทุกจุดหลังการปรับปรุง
- **Review Focus:** ทั้ง 5 ประเด็นมีเช็คเจ้าของ — agent ค้างและโควตา (Task 4/5), เป้าหมายล่ม = SKIP (Task 6.2–6.3), orphan หลังรีสตาร์ท (Task 7.2), ข้อมูลซ้ำ (Task 5.4), และสภาพสุดท้ายไม่มีงานค้าง (Task 8.2)
- **Proportion:** แผนยาวตามจำนวนฟังก์ชัน (8 เฟส) แต่ละเฟสเป็นคำสั่งรันและเกณฑ์ผ่านเท่านั้น ไม่เขียนโค้ดแทนผู้ลงมือ
