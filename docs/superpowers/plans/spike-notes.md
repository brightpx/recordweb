# Spike notes (Task 0, 2026-12-28)

Probe: `spike/record_probe.py` กับ fixture `tests/fixtures/target_app.py`
(headless Chromium, `record_har_content="embed"`, `record_har_mode="minimal"`)

## Findings

1. **postData**: เก็บครบทั้ง `/api/login` และ `/api/orders` (JSON body) — ไม่ต้องพึ่ง CDP
   สำหรับกรณีปกติ
2. **Binary**: รูป PNG เก็บเป็น `encoding=base64` ใน HAR ครบ (92 chars สำหรับ 1x1px)
   แต่ `content.size = -1` ในทุก entry ของ Playwright — ห้ามใช้ size จาก HAR
   คำนวณขนาดจาก body จริงตอนเขียน blob แทน
3. **WebSocket**: HAR มีเฉพาะ handshake; frames อ่านได้จาก
   `page.on("websocket")` → `framesent`/`framereceived` ได้ข้อความจริง
   (`hello-ws` / `echo:hello-ws`) — ไม่ต้องใช้ CDP สำหรับ WS ใน Chromium
4. **routeFromHAR**: ไม่ได้ใช้เป็น replay หลัก (mock server ของเราเองใน Task 6
   คุม matching/sequence ได้มากกว่า) — ใช้เป็นทางเลือกเสริมเท่านั้น

## Decisions

- Recorder ใช้ 2 ชั้นคู่กัน: (1) events จาก Playwright (`response.body()`,
  `request.post_data_buffer`) เขียน bundle ทันทีแบบ incremental
  (2) native HAR ไฟล์ดิบเก็บเป็น `har.json` ใน bundle เป็นหลักฐานสำรอง
- ถ้า `response.body()` พัง (streaming/204/redirect) ให้ mark `truncated=true`
  และลอง CDP `Network.getResponseBody` เป็น fallback แบบ non-fatal
- ขนาด body ทุกกรณีคำนวณจาก bytes จริงที่เขียน blob ไม่เชื่อ HAR `size`
