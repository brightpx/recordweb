# Standard Pipeline Migration Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** ย้ายไปป์ไลน์หลัง agent รันไปตามแนวมาตรฐานอุตสาหกรรม: สร้างสคริปต์แบบ deterministic จากการบันทึกเป็นตัวหลัก (สำเร็จในไม่กี่วินาที), ตรวจยืนยันเป็นชั้น ๆ แบบออฟไลน์/API ก่อน และให้ AI เป็นเพียงตัวขัดเกลาหรือตัวซ่อม ไม่ใช่ผู้แต่งสคริปต์หลัก

**Architecture:** ยังคงวงจรเดิม (agent รัน → บันทึก bundle → ไปป์ไลน์) แต่เปลี่ยนแกน: (1) codegen จาก clicks เป็นสคริปต์หลักที่พร้อมใช้ทันที, (2) การยืนยันแบ่งชั้น L0 ตรวจ locator กับ DOM snapshot ที่บันทึกไว้แบบออฟไลน์, L1 เล่น API แบบปลอดภัย (GET/HEAD) ซ้ำจาก entries, L2 รันเบราว์เซอร์เต็มเฉพาะเมื่อโปรโมตเข้าคลังทองหรือผู้ใช้กดรันเอง, (3) AI writer ถูกเลื่อนไปเป็นตัวแก้เมื่อชั้นตรวจไม่ผ่านหรือเป็นตัวขัดเกลาตามคำสั่งผู้ใช้เท่านั้น

**Tech Stack:** Python 3.11, Playwright (recorder/trace), httpx (API runner), DOM parser มาตรฐานของ Python (html.parser) สำหรับตัวตรวจออฟไลน์

**Spec:** คำขอผู้ใช้ 2026-12-30 (“วางแผนย้ายไปตามแนวมาตรฐาน”) และข้อค้นพบจากการวิจัย GitHub (Playwright selectorGenerator, Stagehand caching, Healenium, SeleniumBase Recorder) ในบทสนทนาเดียวกัน

## Global Constraints

- ห้ามสร้าง/ส่งข้อมูลจริงโดยไม่ได้รับอนุญาต: L1 ในไปป์ไลน์อัตโนมัติยิงได้เฉพาะเมธอด GET/HEAD และเฉพาะเมื่อต้นทางเป็น loopback หรือเปิด `RW_CODEGEN_L1=1` ชัดเจน; L2 (เบราว์เซอร์เต็ม) เกิดเฉพาะตอนผู้ใช้กดรันเอง โปรโมตเข้าคลังทอง หรือตั้ง `RW_CODEGEN_L2=1`
- ปิดไปป์ไลน์ทั้งหมดได้ด้วย `RW_AUTO_PIPELINE=0` เหมือนเดิม; ปิดเฉพาะชั้นยืนยันได้ด้วย `RW_CODEGEN_VERIFY=0` (พฤติกรรมถอยกลับ: พร้อมใช้ทันทีหลัง codegen, ไม่มี writer อัตโนมัติ)
- bundle เก่าที่ไม่มี DOM snapshot หรือไม่มีข้อมูล best locator ต้องยังทำงานได้ (ตกไป scoring แบบเดิม + L1 อย่างเดียว) ห้ามทำให้ของเก่าพัง
- เครื่องหมายยืนยัน (`<run>-codegen-verified.json`) ต้องระบุชั้นที่pass จริง (`level: "L0+L1"` หรือ `"L2"`) และลำดับการเลือกสคริปต์คือ: codegen ยืนยันแล้ว > AI script > codegen ยังไม่ยืนยัน > legacy recorded > cell export
- งานที่กำลังรันอยู่ของผู้ใช้ต้องไม่ถูกขัดจังหวะ: การรีสตาร์ตเซิร์ฟเวอร์เพื่อเปิดโค้ดใหม่ทำได้เฉพาะเมื่อไม่มี agent/ไปป์ไลน์ทำงานอยู่เท่านั้น
- รายงานและ log ต้องไม่พิมพ์ค่าลับ (รหัสผ่าน, เลขบัตร, เลขลูกค้า, เบอร์, อีเมล) — mask ตัวเลข ≥ 4 หลักและตัดค่าจาก env เสมอ

## Review Focus

- ตัวตรวจออฟไลน์ (L0) จับคู่ locator ผิดเพราะตัวจับคู่ CSS แบบย่อไม่ครอบคลุม selector ทุกแบบ → ต้องผ่านแบบจำกัดขอบเขตที่บันทึกไว้เท่านั้นและตกเป็น fallback ไม่ใช่ผ่านปลอม
- L1 ยิง API จริงอาจมีผลข้างเคียงแม้เป็น GET (เช่นบันทึกการเข้าถึง, เปลี่ยนสถานะเซสชัน) → ด่านต้นทาง loopback/แฟล็กต้องมาก่อนเสมอ
- bundle เก่าไม่มี DOM snapshot → L0 ต้องลง “ข้าม” อย่างชัดเจน ห้ามนับเป็นผ่าน
- วงจรซ่อมวนไม่จบ/เผาโควตาเมื่อสคริปต์พังหลายชั้น → เพดานซ่อม 2 รอบและคงสถานะ ready แบบไม่ยืนยันไว้เสมอ ห้ามค้าง generating
- การเปลี่ยนลำดับความสำคัญของสคริปต์ทำให้รอบเดิมที่เคยใช้ `-ai.py` เปลี่ยนพฤติกรรมกะทันหัน → เครื่องหมายยืนยันต้องมีอยู่จริงก่อนสลับลำดับเสมอ

---

### Task 1: ตัวตรวจ locator ออฟไลน์ (L0)

**Files:**
- Modify: `src/recordweb/exporter/codegen.py` (เพิ่ม `offline_locator_report(bundle_dir)`)
- Test: `tests/test_codegen_exporter.py` (ร่างเทสต์ grounded/missing ไว้แล้วใน working tree ให้รันยืนยัน RED ก่อนแก้)

**Interfaces:**
- Produces: `offline_locator_report(bundle_dir) -> {available: bool, verified: bool, actions: [{desc, grounded, unique, counts}], snapshot_count: int}`
- Consumes: `clicks.jsonl` lint ผ่านตัวสร้างแอ็กชันร่วมกับตัวแปลง (`_build_actions` แยกออกมาจาก `generate_codegen_script` ให้ใช้ร่วมกัน), ไฟล์ `dom/*.html` เรียงตามชื่อ

- [ ] **Step 1:** รันเทสต์ร่างเดิมให้เป็น RED (`pytest tests/test_codegen_exporter.py -k offline`) — คาดหวัง: ฟังก์ชันยังไม่มี
- [ ] **Step 2:** แยกตัวสร้างรายการแอ็กชันออกจาก `generate_codegen_script` เป็น `_build_actions(events)` ให้ทั้งสองจุดใช้ร่วมกัน (พฤติกรรมเดิมของตัวแปลงต้องไม่เปลี่ยน — เทสต์เดิมเขียวครบ)
- [ ] **Step 3:** เขียนตัวจับคู่ DOM แบบย่อบน `html.parser`: รองรับ selector ที่ตัวแปลงสร้างจริงเท่านั้น (testid, role+name โดยประมาณจาก aria/label/ข้อความ, label, text ตรงเป๊ะแบบองค์ประกอบเล็กสุด, `#id`, `tag[name="..."]`, `input[type='...']`, `input[name*='user' i]` และ css path จาก `cssFor` แบบ `tag:nth-of-type(n) > ...`) พร้อมตัวนับจำนวนที่ตรง
- [ ] **Step 4:** `offline_locator_report`: ไล่แอ็กชันตามลำดับและชี้ snapshot ปัจจุบันตามจำนวน goto ที่ผ่านไป (หนีบที่ไฟล์ล่าสุดที่มี) แต่ละแอ็กชันถือว่า grounded เมื่อสเปกใดสเปกหนึ่งนับได้ ≥ 1 ใน snapshot นั้น, unique เมื่อนับได้เท่ากับ 1; `verified` คือทุกแอ็กชัน grounded และมีอย่างน้อย 1 แอ็กชัน; ถ้าไม่มี snapshot เลยให้ `available=False, verified=False`
- [ ] **Step 5:** รันเทสต์ไฟล์ codegen ทั้งไฟล์ — คาดหวัง: เขียวครบรวมเทสต์ grounded/missing ใหม่
- [ ] **Step 6:** Commit `feat(codegen): offline locator verification against recorded DOM snapshots (L0)`

### Task 2: API replay ปลอดภัยสำหรับ L1

**Files:**
- Modify: `src/recordweb/loadtest/api_runner.py` (เพิ่มพารามิเตอร์ `safe_only=False` ให้ `run_api_checks`)
- Test: `tests/test_api_runner.py` (ร่างเทสต์ safe-only ไว้แล้ว)

**Interfaces:**
- Produces: `run_api_checks(..., safe_only=True)` กรอง templates เหลือเฉพาะ GET/HEAD ในโหมด regression และ cases (โหมด load ไม่ใช้พารามิเตอร์นี้)

- [ ] **Step 1:** รันเทสต์ร่างให้เป็น RED (`pytest tests/test_api_runner.py -k safe_only`)
- [ ] **Step 2:** เพิ่ม `safe_only` ใน `run_api_checks`: ถ้าตั้งให้กรอง `templates` เหลือเมธอด GET/HEAD ก่อนเข้าโหมด regression/cases (cases ที่ mutation เป็น POST ให้ถือว่าไม่มีและคืนรายการตามจริง)
- [ ] **Step 3:** รันเทสต์ไฟล์ api_runner ทั้งไฟล์ — คาดหวัง: เขียวครบรวมเทสต์ safe-only
- [ ] **Step 4:** Commit `feat(api): safe-only (GET/HEAD) regression mode for pipeline L1 checks`

### Task 3: ปรับวงจรไปป์ไลน์เป็นชั้น L0 → L1 → (ซ่อม) → ยืนยัน

**Files:**
- Modify: `src/recordweb/server/app.py` (`_pipeline_start_verify`, `_pipeline_tick`, `_pipeline_start_repair`)
- Test: `tests/test_agent_session.py` (เทสต์เครื่องหมายยืนยันและลำดับการเลือกสคริปต์ที่มีอยู่ต้องยังเขียว)

**Interfaces:**
- Consumes: `offline_locator_report` (Task 1), `run_api_checks(safe_only=True)` (Task 2), `_codegen_verified` เดิม
- Produces: เครื่องหมายยืนยัน `<run>-codegen-verified.json` ที่มีฟิลด์ `level` เพิ่ม (`"L0+L1"` เป็นค่าเริ่มต้น, `"L2"` เมื่อผ่านเบราว์เซอร์เต็ม), สถานะไปป์ไลน์คงเดิมฝั่ง UI (`ready` + `background`)

- [ ] **Step 1:** เขียน `_pipeline_run_checks(target)` แบบเธรดแยก: L0 ก่อน (ถ้า `available` เป็นเท็จให้ข้ามไป L1 และบันทึกเหตุผลในฟิลด์ `l0` ของผล) จากนั้น L1 เฉพาะเมื่อต้นทางเป็น loopback หรือมี `RW_CODEGEN_L1=1` ไม่งั้นข้าม L1 แบบชัดเจน; ผ่านทั้งคู่ (หรืออันที่ทำงานได้) → เขียนเครื่องหมาย `level` ตามชั้นที่ผ่านจริงแล้วตั้ง `verified=True, background=done`
- [ ] **Step 2:** ถ้า L0/L1 ไม่ผ่าน: ใช้ทางซ่อมเดิม (agent แก้ไฟล์ recorded สูงสุด 2 รอบแล้วตรวจชั้นเดิมซ้ำ) หมดรอบแล้วให้คง `ready` แบบไม่ยืนยันพร้อมข้อความเหตุผล และ spawn writer เป็นทางสำรองเฉพาะเมื่อไม่มี `-ai.py` เท่านั้น (พฤติกรรมเดิมของ `_pipeline_spawn_writer`)
- [ ] **Step 3:** ถ้าตั้ง `RW_CODEGEN_L2=1`: หลัง L0/L1 ผ่านให้รันเบราว์เซอร์ยืนยัน 1 รอบเสมอ เครื่องหมายจะได้ `level="L2"`; ถ้า L2 ตกให้วนซ่อมเหมือนเดิม ห้ามเขียนเครื่องหมาย L0+L1 ทับ L2 ที่เคยได้
- [ ] **Step 4:** อัปเดตข้อความสถานะ UI ฝั่งเซิร์ฟเวอร์ไม่ต้องแก้ (JS แสดงจาก `background`/`verified` ที่มีอยู่) และตรวจว่า `RW_CODEGEN_VERIFY=0` ยังข้ามวงจรทั้งหมดกลับไปพฤติกรรมพร้อมใช้ทันที
- [ ] **Step 5:** รันเทสต์เฉพาะกลุ่ม pipeline/codegen/preference — คาดหวัง: เขียวครบ
- [ ] **Step 6:** Commit `feat(pipeline): layered verification L0 offline + L1 safe API, L2 opt-in`

### Task 4: พิสูจน์สดและปิดงาน

**Files:**
- Modify: `e2e/run_all_e2e.py` (เฟส 4: เช็คไปป์ไลน์ให้รอเครื่องหมายยืนยันแบบ L0+L1 แทนการเดาสถานะ)
- Test: `python e2e/run_all_e2e.py --phase 4` และ `pytest -q` ทั้งชุด

- [ ] **Step 1:** ปรับเช็ค 4.3 ในฮาร์เนส: รอ `verified=True` ในสถานะไปป์ไลน์ (หรือหมดเวลา 900 วิแบบเดิม) แทนการรอแค่ `ready` และแสดง `level` จากเครื่องหมายยืนยันในรายละเอียดผล
- [ ] **Step 2:** รีสตาร์ตเซิร์ฟเวอร์เฉพาะเมื่อไม่มีงานค้าง แล้วรัน `--phase 4` แบบสด: agent อ่านอย่างเดียวจบ → codegen พร้อมใช้ทันที → L0/L1 ผ่าน → เครื่องหมาย `level=L0+L1` เกิด และ `run-script` เลือกไฟล์ recorded เป็นตัวหลัก
- [ ] **Step 3:** รัน `pytest -q` ทั้งชุด — คาดหวัง: ผ่านทั้งหมด
- [ ] **Step 4:** Commit `test(e2e): verify layered pipeline verification on live run` และสรุปผลให้ผู้ใช้พร้อมรายการที่ยังเป็นทางเลือก (L2 อัตโนมัติ, การโยก writer ออกทั้งหมด)

## Self-Review

- **Coverage:** แผนวิจัยต้นฉบับถูกแปลงครบ — codegen ตอนเกิดเหตุ (มีอยู่แล้วจากรอบก่อน), ให้คะแนน+ตรวจไม่ซ้ำตอนบันทึก (มีอยู่แล้ว), แคชแอ็กชันสไตล์ Stagehand (เทียบเท่าเครื่องหมายยืนยัน + การเลือกใช้ซ้ำในไปป์ไลน์นี้), self-healing (สาย locator สำรองตอนรัน + วงจรซ่อม), และการตรวจหลายชั้นแบบ L0/L1/L2 (งานหลักของแผนนี้) ส่วนที่ยังไม่ย้ายโดยตั้งใจ: การแคชระดับแอ็กชันรายขั้นของ agent สด (เป็นงานแยกต่างหาก ไม่จำเป็นต่อการย้ายไปป์ไลน์ครั้งนี้)
- **Step scan:** ทุกขั้นมีไฟล์และเกณฑ์ผ่านที่วัดได้ ขั้นที่เคยเป็นบันทึกช่วยจำถูกลบออกหลังการปรับรอบรีวิวแล้ว
- **Type consistency:** ชื่อฟิลด์เครื่องหมาย (`exit_code`, `level`, `verified_at`, `repair_attempts`) และพารามิเตอร์ (`safe_only`, `RW_CODEGEN_L1`, `RW_CODEGEN_L2`, `RW_CODEGEN_VERIFY`) ใช้ตรงกันทุกงาน
- **Review Focus:** ทั้ง 5 ประเด็นมีเจ้าของเช็ค — L0 จับคู่ผิด (Task 1 มีเทสต์ grounded/missing), L1 ผลข้างเคียง (Global Constraints + Task 3 ด่านต้นทาง), bundle เก่าไม่มี snapshot (Task 1 `available=False` + Task 3 ข้ามไป L1), วงจรซ่อมเผาโควตา (เพดาน 2 รอบเดิม), และการสลับลำดับสคริปต์ (เครื่องหมายต้องมีจริงก่อนสลับ)
- **Proportion:** เป็นแผนย้ายแกน 4 งาน ไม่ใช่เขียนโค้ดใหม่ทั้งหมด — ส่วนใหญ่คือการจัดลำดับชั้นตรวจใหม่บนชิ้นส่วนที่มีอยู่แล้ว
