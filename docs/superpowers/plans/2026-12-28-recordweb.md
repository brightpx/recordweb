# RecordWeb MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** แอพ local ที่ record flow เว็บ (เช่นจองบัตร) ผ่าน Playwright เก็บครบทุกอย่างลง Recording Bundle เดียว แล้วแกะเป็น API (curl/Python/JS/Postman/OpenAPI) และเล่นซ้ำ offline เป็น mock server ได้

**Architecture:** Playwright (headed Chromium, persistent profile) บันทึกแบบ incremental ลง bundle folder (HAR + blobs sha256 + sqlite index + trace/video/screenshots/storage/WS/console/events) โดยเขียนทุก entry ทันทีที่จบ ไม่ใช่ตอนกด Stop · Analyzer สร้าง catalog/variables จาก bundle โดยไม่แก้ raw · Exporter และ mock replayserver อ่าน bundle อย่างเดียว

**Tech Stack:** Python 3.11+, Playwright Python, FastAPI + uvicorn, SQLite (stdlib), pytest, httpx (เฉพาะเทสต์/export ตัวอย่าง) · mitmproxy และ rrweb เป็น phase 2 แยก plan

**Spec:** `docs/superpowers/specs/2026-12-28-recordweb-design.md`

## Global Constraints

- Bind `127.0.0.1` เท่านั้น ห้าม upload ข้อมูลออกนอกเครื่อง
- ทุก body เป็น blob แยกไฟล์อ้างด้วย sha256 — ห้ามแปลง binary เป็น text
- Bundle ต้องเปิด offline ได้ด้วยตัวเอง (manifest มี `schema_version`)
- เขียน incremental: entry ลงดิสก์ทันทีที่ request/response จบ
- ห้ามมีฟีเจอร์ bypass captcha/bot-detection/คิว หรือสั่งซื้ออัตโนมัติ
- Dependency ใหม่ต้อง license MIT/Apache-2.0 และบันทึกใน spec ก่อนเพิ่ม
- เครื่องเป้าหมายแรก Windows: ใช้ `.venv\Scripts\python -m pytest ...`

## Review Focus

1. Binary/ภาพ/protobuf body ต้องผ่าน blob แบบ byte-identical (Task 2, 6)
2. ค่า volatile (token/nonce/timestamp) ต้อง replay match ติดด้วย normalization + ignore-list และถูกเสนอเป็น variables (Task 5, 7)
3. HAR ขาด postData/body บางชนิดและ response จาก service worker → ต้องมี CDP fallback หรือ flag `truncated` ที่มองเห็น ไม่เงียบ (Task 0, 3)
4. Kill โปรเซสกลาง recording (รวม WS/SSE/long-polling ที่ยังไม่จบ) → bundle กู้ได้ถึง entry ล่าสุด (Task 2, 4)
5. Export แบบแชร์ต้อง mask secret ครบ ส่วน raw ต้องมีคำเตือนชัดเจน (Task 5, 8)

## File Structure

```
pyproject.toml
recordings/                      # output จริง (gitignore)
exports/
src/recordweb/
  __main__.py                    # entry: python -m recordweb
  cli.py                         # คำสั่ง record/replay/export/list
  server/app.py                  # FastAPI: UI + REST API จัดการ bundle
  server/static/                 # index.html, app.js, style.css (vanilla)
  recorder/playwright_recorder.py# เปิด Chromium, ผูก event, คุม lifecycle
  recorder/collector.js          # injected: user actions + storage snapshot
  recorder/cdp_capture.py        # เสริม body ที่ HAR ขาด + WS frames
  bundle/blobstore.py            # BlobStore.put(bytes)->sha256, path_for()
  bundle/writer.py               # BundleWriter.append_entry/finalize
  bundle/reader.py               # อ่าน bundle -> entries, manifest
  bundle/har_import.py           # แปลง HAR ภายนอกให้เป็น entry มาตรฐาน
  analyzer/catalog.py            # normalize_path, build_catalog
  analyzer/variables.py          # หา response->request variable candidates
  analyzer/redact.py             # mask secrets ตาม header/keyword list
  exporter/curl.py  python_code.py  js_code.py  postman.py  openapi.py  wiremock.py
  replay/mock_server.py          # FastAPI app ตอบจาก bundle (match/sequence)
tests/
  fixtures/target_app.py         # เว็บจำลอง local: /login -> token, /seats, /orders
  fixtures/testsite/             # หน้า HTML ที่เรียก API เหนือ
  test_blobstore.py  test_bundle_writer.py  test_har_import.py
  test_recorder.py  test_catalog.py  test_variables.py  test_redact.py
  test_exporters.py  test_mock_replay.py  test_server_api.py
```

---

### Task 0: Spike ตรวจ Playwright HAR/CDP (ตัดสินใจเชิงเทคนิคก่อนเขียนจริง)

**Files:** Create: `tests/fixtures/target_app.py`, `spike/record_probe.py` (ทิ้งได้)

**Interfaces:** Produces: คำตอบยืนยัน 4 ข้อสำหรับ Task 3 — (1) `recordHar` เก็บ postData JSON หรือไม่ (2) เก็บ body binary (PNG) ครบไหม (3) `routeFromHAR` replay หน้า fixture ได้ไหม (4) websocket frames อ่านจาก `page.on("websocket")` หรือต้องใช้ CDP

- [ ] **Step 1:** เขียนเว็บจำลอง `target_app.py` (FastAPI): `POST /api/login` คืน `{token}`, `GET /api/seats` (ต้องมี Bearer), `POST /api/orders` คืน `{orderId}`, `GET /img/logo.png` (binary), WebSocket `/ws` ส่งข้อความ 2 ข้อความ
- [ ] **Step 2:** รัน probe เปิด fixture ด้วย headed Chromium + `record_har` และพิมพ์ entry ทุกตัว
- [ ] **Step 3:** บันทึกผลลง `docs/superpowers/plans/spike-notes.md` พร้อมตัดสิน config: `mode="embed"`/`omit` ต่อชนิด, ต้องใช้ CDP หรือไม่, HAR พลาดอะไรบ้าง
- [ ] **Step 4:** Commit เฉพาะ fixture + notes (probe ทิ้ง)

### Task 1: Scaffold + Bundle primitives (BlobStore, manifest, writer, reader)

**Files:** Create: `pyproject.toml`, `src/recordweb/bundle/blobstore.py`, `writer.py`, `reader.py`, `tests/test_blobstore.py`, `tests/test_bundle_writer.py`

**Interfaces:**
- Produces: `BlobStore(root).put(data: bytes) -> str` (sha256 hex), `.path_for(hash) -> Path`, `.get(hash) -> bytes`
- Produces: `BundleWriter(root: Path, meta: dict)`, `.append_entry(entry: dict, req_body: bytes|None, resp_body: bytes|None) -> str`, `.finalize()`
- Produces: `read_bundle(root) -> Bundle` มี `.manifest`, `.entries(order="seq")`, `.blob(hash)`
- Entry dict schema ตาม spec หัวข้อ 5; writer เขียน `index.sqlite` + `entries.jsonl` ทันทีต่อ entry (ห้ามรอ finalize)

- [ ] **Step 1:** Write failing tests: put bytes รูป PNG แล้ว get คืน byte-identical + dedupe (put ซ้ำได้ไฟล์เดียว), append 2 entries แล้ว reader อ่านกลับครบโดยไม่เรียก finalize (จำลอง crash)
- [ ] **Step 2:** Run: `.venv\Scripts\python -m pytest tests/test_blobstore.py tests/test_bundle_writer.py -v` Expected: FAIL (ไม่มีโมดูล)
- [ ] **Step 3:** Implement `BlobStore` (เขียน temp แล้ว rename กันไฟล์ขาดครึ่ง), `BundleWriter` (sqlite insert + jsonl append ต่อ entry, fsync), `read_bundle`
- [ ] **Step 4:** Run tests → PASS
- [ ] **Step 5:** Commit `feat: bundle blob store + incremental writer`

### Task 2: HAR import + entry normalization

**Files:** Create: `src/recordweb/bundle/har_import.py`, `tests/test_har_import.py` (fixture HAR สร้างจาก Task 0)

**Interfaces:**
- Consumes: HAR 1.2 dict
- Produces: `har_to_entries(har: dict) -> list[dict]` และ `import_har(path, writer) -> Bundle` (body ใน HAR ถ้าเป็น text ให้ encode ตาม encoding ที่ระบุ; ถ้า `content` ไม่มีตัวตน ให้ body=None + `truncated=True`)

- [ ] **Step 1:** Write failing tests: HAR มี JSON postData, มี PNG base64, มี entry ที่ไม่มี response body → ครบ 3 กรณีตาม interfaces
- [ ] **Step 2:** Run → FAIL
- [ ] **Step 3:** Implement แปลงตาม HAR spec (headers เป็น list ของ `{name,value}` คงลำดับและซ้ำได้ — ห้ามแปลงเป็น dict ตรง ๆ เพราะ header ซ้ำเช่น Cookie/Set-Cookie)
- [ ] **Step 4:** Run tests → PASS (รวมเคส header ชื่อซ้ำ)
- [ ] **Step 5:** Commit `feat: HAR import to normalized entries`

### Task 3: Recorder MVP (Playwright + CDP fallback + collector)

**Files:** Create: `src/recordweb/recorder/playwright_recorder.py`, `cdp_capture.py`, `collector.js`, `tests/test_recorder.py`

**Interfaces:**
- Produces: `RecorderSession.start(bundle_dir, start_url, headed=True)` / `.stop()`; เปิด persistent context ที่ `recordings/profile/`
- Recorder ผูก: native `record_har` (config จาก spike), `trace`, `video`, screenshots ต่อ navigation, `storage_state` ตอน stop, `page.on("console")`, websocket frames → `ws.jsonl`
- Consumes: `BundleWriter` จาก Task 1 — event ทุกตัว append ทันที
- Produces: `events.jsonl` จาก collector.js: `{t, type: click|input|nav|submit, target(sel/text), frame_url}`

- [ ] **Step 1:** Write failing test: เปิด fixture (headless ได้ในเทสต์) ทำ login→จอง→order ผ่าน page objects แล้ว stop; assert bundle มี entry `/api/orders`, blob ของ `logo.png` ขนาดตรง, `storage-state.json` มี token, `trace.zip` เปิดได้
- [ ] **Step 2:** Run → FAIL
- [ ] **Step 3:** Implement ตามผล spike: ใช้ HAR หลัก + CDP `Network.getResponseBody` เฉพาะ entry ที่ HAR ไม่มี body; injected collector บันทึกเฉพาะ user action (ไม่ทำหน้าที่ network ซ้ำ)
- [ ] **Step 4:** Run test → PASS; แล้วทดสอบ kill: terminate โปรเซส python recorder กลาง session แล้ว `read_bundle` ต้องอ่าน entries ก่อน kill ได้
- [ ] **Step 5:** Commit `feat: Playwright recorder with incremental bundle`

### Task 4: Analyzer — catalog, variables, redaction

**Files:** Create: `src/recordweb/analyzer/catalog.py`, `variables.py`, `redact.py`; Test: `tests/test_catalog.py`, `test_variables.py`, `test_redact.py`

**Interfaces:**
- Produces: `normalize_path(url) -> str` (`/api/orders/918273` → `/api/orders/{id}`, UUID/hex≥16 → `{id}`; ไม่ยุ่ง segment ที่เป็นคำล้วน)
- Produces: `build_catalog(bundle) -> dict` กลุ่มตาม `(method, template)` มี `{count, statuses, first_seq, last_seq, req/resp ตัวอย่าง refs, kind: api|asset|analytics|document}`
- Produces: `find_variables(bundle) -> list[Variable]` โดย `Variable{name, value_hint, from_entry, used_in_entries[]}` — ค่า JSON scalar/สตริงยาวจาก response ที่ไปโผล่ใน request ถัดไป (header/query/body)
- Produces: `redact_value(header_name, value) -> str`, `redacted_entry(entry) -> dict` mask `Authorization`, `Cookie`, `x-api-key`, และ key ที่มี `token|secret|password` ใน JSON body

- [ ] **Step 1:** Write failing tests ตาม Review Focus ข้อ 2 และ 5 (normalize ตัวเลข/UUID, หา token→request ถัดไป, mask ไม่หลุดค่าเดิมแม้ nested JSON)
- [ ] **Step 2:** Run → FAIL
- [ ] **Step 3:** Implement ทั้ง 3 โมดูล (pure functions อ่านจาก `read_bundle`)
- [ ] **Step 4:** Run tests → PASS
- [ ] **Step 5:** Commit `feat: analyzer catalog/variables/redaction`

### Task 5: Exporters (curl / Python / JS / Postman / OpenAPI / WireMock)

**Files:** Create: `src/recordweb/exporter/*.py`; Test: `tests/test_exporters.py`

**Interfaces:**
- Produces: `to_curl(entry, redacted=False) -> str`, `to_python(entry, redacted=False) -> str` (httpx), `to_js(entry, redacted=False) -> str` (fetch)
- Produces: `to_postman(bundle, redacted=True) -> dict`, `to_openapi(bundle, redacted=True) -> dict` (OpenAPI 3.1, ใช้ template จาก catalog), `to_wiremock(bundle) -> list[dict]`
- ทุก exporter ต้อง quote ค่าให้รอดจาก shell/JS string (มีเทสต์ค่ามี `' " \n` และ unicode ไทย)

- [ ] **Step 1:** Write failing tests: golden — export entry จาก fixture แล้ว parse ตรวจ: curl รันกับ mock (Task 6) ได้ 201, Python code compile, OpenAPI ผ่าน `jsonschema`/parser, redacted=True ไม่มี token จริง
- [ ] **Step 2:** Run → FAIL
- [ ] **Step 3:** Implement ทีละ exporter; body ที่ไม่ใช่ text ให้ emit เป็นไฟล์แยก + คำสั่งอ่านไฟล์แนบไปแทนการฝัง base64 เงียบ ๆ
- [ ] **Step 4:** Run tests → PASS
- [ ] **Step 5:** Commit `feat: exporters curl/python/js/postman/openapi/wiremock`

### Task 6: Offline replay mock server

**Files:** Create: `src/recordweb/replay/mock_server.py`; Test: `tests/test_mock_replay.py`

**Interfaces:**
- Produces: `create_app(bundle_root, config: ReplayConfig) -> FastAPI`
- `ReplayConfig{match_headers: list[str] = [], ignore_headers: [...volatile defaults], strict_sequence: bool = False, normalize: bool = True}`
- Matching: method + normalized path + query แบบ set + body (JSON เทียบเชิงโครงสร้างถ้า config เปิด) → ตอบ status/headers/body จาก blob เดิม; ไม่ match → 404 พร้อม body บอก entry ที่ใกล้สุด (debug)
- เสิร์ฟเฉพาะบน 127.0.0.1 และไม่มี route ใดยิงออกเน็ต

- [ ] **Step 1:** Write failing tests: client fixture เรียก login/seats/orders ใส่ token คนละค่ากับที่บันทึก (volatile) ต้อง match ติด; strict_sequence ตอบตามลำดับ; URL ไม่เคยบันทึก → 404
- [ ] **Step 2:** Run → FAIL
- [ ] **Step 3:** Implement matching + sequence cursor ต่อ (method,template)
- [ ] **Step 4:** Run tests → PASS; ยืนยันเพิ่ม: ปิดเน็ตจำลอง (ไม่ bind ออก) ด้วยการ assert host เป็น 127.0.0.1 ใน config
- [ ] **Step 5:** Commit `feat: offline mock replay from bundle`

### Task 7: Local web UI + CLI

**Files:** Create: `src/recordweb/server/app.py`, `server/static/*`, `src/recordweb/cli.py`, `__main__.py`; Test: `tests/test_server_api.py`

**Interfaces:**
- REST: `GET /api/bundles`, `GET /api/bundles/{id}`, `GET /api/bundles/{id}/entries?kind=api`, `GET .../entries/{seq}`, `POST /api/record/start {url}`, `POST /api/record/stop`, `GET /api/bundles/{id}/export/{fmt}` (fmt=curl|python|js|postman|openapi|har|zip), `POST /api/bundles/{id}/replay` คืนพอร์ต mock
- UI (vanilla JS): รายการ bundle, ปุ่ม Start/Stop recording (เปิดหน้าต่าง Chromium ให้แก้ flow ด้วยมือ), timeline+inspector, ปุ่ม download ทุก exporter พร้อม dialog เตือนเมื่อเลือก raw
- CLI: `recordweb record <url>`, `recordweb list`, `recordweb export <id> --format curl --seq N`, `recordweb replay <id> --port 8766`

- [ ] **Step 1:** Write failing tests (FastAPI TestClient): list 空 bundle, import fixture bundle แล้ว list เห็น, ดึง entry, export curl แบบ redacted ไม่มี token
- [ ] **Step 2:** Run → FAIL
- [ ] **Step 3:** Implement server + static UI + CLI (เริ่ม recorder เป็น subprocess แยก เพื่อ Stop ได้แม้ UI ถูกปิด)
- [ ] **Step 4:** Run tests → PASS; ทดสอบมือ: เปิด `http://127.0.0.1:8765` กด record ไป fixture ทำ flow ครบ แล้ว export curl ไปยิง mock replay
- [ ] **Step 5:** Commit `feat: local web UI and CLI`

### Task 8: Packaging, docs และ hardening

**Files:** Create: `README.md`, `run.bat`/`run.ps1`, `.gitignore`; Modify: เติม `docs/superpowers/plans/spike-notes.md` ผล spike จริง

**Interfaces:** Produces: วิธีรันบน Windows `python -m recordweb serve` เปิด `127.0.0.1:8765`; bundle zip export/import ผ่าน UI/CLI

- [ ] **Step 1:** เขียน README: วิธีใช้, คำอธิบาย bundle format, คำเตือน legal/ToS (ใช้กับ session ของตัวเอง ห้ามใช้ bypass ระบบใด ๆ), วิธีลบ secret ทิ้ง
- [ ] **Step 2:** เพิ่ม `.gitignore` (`recordings/`, `exports/`, `.venv/`), scripts เปิดแอพ, ปุ่ม import/export zip ใน UI
- [ ] **Step 3:** รันชุดเทสต์ทั้งหมด + smoke test มือตั้งแต่ record fixture → ปิดเน็ต → replay → export curl ยิง mock ผ่าน ตาม Acceptance Criteria ใน spec
- [ ] **Step 4:** Commit `docs: packaging and usage`

## Phase 2 (แยก plan หลัง MVP ผ่าน)

1. MITM mode ด้วย mitmproxy addon → เขียน bundle format เดียวกัน (บันทึก Chrome จริง)
2. rrweb injection + player สำหรับ session replay แบบเห็นภาพเคลื่อนไหว
3. เข้ารหัส bundle ด้วย passphrase (เช่น age) + ลบ secret แบบถาวร
4. Static mirror replay เต็มรูปแบบ และ diff bundle สอง session

## Self-Review

- Spec coverage: bundle format→Task 1-2, capture→Task 0/3, catalog/variables/redaction→Task 4, exporters→Task 5, replay 3 โหมด→Task 6 (mock) + ใช้ของ Playwright ตรง ๆ (trace), UI/CLI→Task 7, acceptance→Task 8 Step 3. rrweb/MITM/encryption ถูกเลื่อนไป Phase 2 อย่างชัดใน spec ข้อ 6-7 และ 9
- Review Focus ทั้ง 5 ข้อมีเทสต์รองรับใน Task ที่ระบุ
- ชื่อ interface ตรงกันทั้งแผน: `BlobStore`/`BundleWriter`/`read_bundle`, `normalize_path`/`build_catalog`/`find_variables`, `ReplayConfig`
- ไม่มี dependency ใหม่นอกที่ระบุใน Global Constraints; Playwright/mitmproxy ใช้ตามที่วิจัยใน spec
