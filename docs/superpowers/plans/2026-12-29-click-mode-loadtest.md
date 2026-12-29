# Click Mode + Cursor Replay + Loadtest — Brainstorm & Implementation Plan

วันที่: 2026-12-29 · สถานะ: รอ approve ก่อนลงมือ (ดูคำถามท้ายเอกสาร)

## 1. ไอเดียหลัก (เหมือนโปรแกรม load test)

ตั้งใจให้ flow เป็นแบบเครื่องมือ load test ทั่วไป:

1. **Record**: เปิดโหมดคลิกเมาส์แยกต่างหาก ผู้ใช้คลิก/พิมพ์ในเว็บตามปกติ
   ระบบจดจำทุกการกระทำ (คลิกตรงไหน พิมพ์อะไร รอเท่าไร)
2. **Replay**: เปิดเว็บที่บันทึกไว้ (หรือเว็บจริง) แล้วให้เมาส์ขยับไปคลิกตาม
   ที่จดไว้ทีละขั้น เห็นเคอร์เซอร์เคลื่อนเหมือนคนคลิกจริง
3. **Loadtest ต่อยอด**: เอาชุดคลิกนั้นไปรันซ้ำหลาย virtual users พร้อมกัน
   วัดเวลาต่อขั้น/ต่อรอบ และสรุปผล p50/p95/error rate

## 2. สภาพปัจจุบัน (ช่องว่างที่ต้องเติม)

| ความสามารถ | ตอนนี้ | ช่องว่าง |
|---|---|---|
| จับคลิกขณะ record | collector.js จับ click/input/submit/nav ได้เฉพาะโหมด Playwright เปิดเบราว์เซอร์เอง (tag/id/name/ข้อความ 80 ตัว đầu) | ไม่มีพิกัด, ไม่มี CSS selector, ไม่เก็บค่าที่พิมพ์, โหมด MITM/CDP ไม่จับเลย |
| ไฟล์ที่เก็บ | `events.jsonl` (timeline สำหรับดูประกอบ) | ไม่มี `clicks.jsonl` แยกสำหรับเอาไปเล่นซ้ำ |
| Replay | เปิดหน้าเว็บจาก bundle ให้คลิกเอง (route interception) | ไม่มีการเล่นคลิกกลับอัตโนมัติ, ไม่มีเคอร์เซอร์ |
| Loadtest | ไม่มี | ไม่มี runner หลายผู้ใช้/ไม่มี report |

## 3. การออกแบบ Click Mode (โหมดคลิกเมาส์แยกต่างหาก)

เป็น toggle แยก ไม่ใช่ค่าเริ่มต้นของทุกการบันทึก (เพราะมีการ inject สคริปต์ลงหน้า
ซึ่งเว็บ anti-bot ตรวจจับได้ และเก็บข้อมูลการใช้งานเพิ่ม):

- CLI: `recordweb record --click-mode`, `recordweb mitm-chrome --click-mode`
- UI: checkbox “โหมดคลิกเมาส์” ในแผงบันทึก
- โหมด CDP (Chrome ปกติ): เปิด click mode = ยอม inject collector (แลกกับความ stealth เดิม)

### 3.1 ข้อมูลที่จด (`clicks.jsonl` ใน bundle)

```json
{"seq": 12, "t_offset_ms": 4210, "type": "click",
 "url": "https://www.popmart.com/en-TH/user/login?redirect=/account",
 "selector": {"css": "#login-btn", "id": "login-btn", "tag": "button", "text": "LOGIN"},
 "point": {"x": 640, "y": 318}, "viewport": {"w": 1280, "h": 900}}
{"seq": 13, "t_offset_ms": 5800, "type": "input",
 "selector": {"css": "input[name='email']", "tag": "input"},
 "input": {"value": "***", "value_length": 17}}   // mask เป็นค่าเริ่มต้น
```

- `selector.css`: สร้างจาก id ถ้ามี (สั้นสุด) ไม่งั้นเป็น path แบบ nth-of-type จำกัดความลึก
- `point`: ตำแหน่งคลิกเทียบ viewport (ใช้ fallback ตอน selector หาไม่เจอ + scale ตามขนาดจอ)
- ค่าที่พิมพ์: **mask เป็นค่าเริ่มต้น** (เก็บแค่ความยาว) ยกเว้น field ที่ไม่ใช่ password
  และผู้ใช้เปิด `--click-values` เอง — ใช้เฉพาะ field ที่ไม่ sensitive (ไม่ใช่ password/OTP/บัตร)
- เหตุการณ์ที่จับ: click, input (change), submit, nav (เปลี่ยนหน้า), scroll (เฉพาะตอนหยุดนิ่ง >300ms)

### 3.2 ช่องทางจับคลิกตามโหมดบันทึก

| โหมดบันทึก | ช่องทาง | หมายเหตุ |
|---|---|---|
| Playwright เปิดเอง | collector v2 ผ่าน console channel เดิม (เพิ่ม payload) | เก็บ `clicks.jsonl` แทน/เสริม `events.jsonl` |
| CDP เกาะ Chrome ปกติ | collector v2 เหมือนกัน (opt-in ตอนเปิด click mode) | ปิดเป็นค่าเริ่มต้นเพื่อคงความ stealth เดิม |
| MITM proxy | addon inject `<script>` collector v2 ลงท้าย body ของทุก HTML response; collector ส่งข้อมูลกลับผ่าน `navigator.sendBeacon` ไปที่ `http://recordweb.invalid/clicks` ซึ่ง addon ดักไว้ เขียนลง `clicks.jsonl` และตอบ 204 โดยไม่ forward ออกเน็ต | โฮสต์ `.invalid` ไม่มีจริงบนเน็ต ปลอดภัยถ้า addon ไม่ได้ทำงาน |

## 4. การออกแบบ Replay แบบเคอร์เซอร์คลิกตาม

- เพิ่มตัวเล่นคลิก `replay/click_player.py`: รับ clicks.jsonl + page
- ลำดับต่อขั้น: (1) เลื่อนเมาส์ไปตำแหน่งเป้าหมายแบบเห็นได้ (headed: เคอร์เซอร์จริง
  ของ Playwright เคลื่อนในหน้าต่าง + วงแหวนสีแสดงจุดคลิก 300ms จากสคริปต์ที่ inject
  ไว้ใน replay session โดยเฉพาะ เพื่อให้เห็นชัดในวิดีโอ/screenshot)
  (2) คลิก/พิมพ์ตามชนิดเหตุการณ์ (3) รอผล: รอ load/network แบบมี timeout สั้น ๆ ไม่บล็อกยาว
- ความเร็ว: ใช้เวลาหน่วงตามที่บันทึก (`t_offset_ms`) คูณ `--speed` (default 1.0,
  จำกัด gap ต่อขั้นไม่เกิน 2 วิ) — `--speed 0` = รัวไม่รอ
- การหาตำแหน่ง: selector ก่อน (id → css → ข้อความ) ไม่เจอจึงใช้พิกัดเทียบสเกล viewport
- โหมดเล่น:
  - **Bundle replay** (default): เว็บจาก recording เหมือน `replay-browser` ปัจจุบัน
  - **Live** (`--live`): เปิด URL จริงแล้วเล่นคลิกบนเว็บจริง (ใช้ทดสอบเว็บของตัวเอง/staging)
- CLI: `recordweb replay-browser --bundle X --play-clicks [--speed 2] [--live]`
- UI: ปุ่ม “▶ เล่นคลิกตาม recording” ในแถบ replay (เปิดหน้าต่าง headed + เคอร์เซอร์วิ่งเอง)

## 5. การออกแบบ Loadtest (ต่อยอด)

- CLI: `recordweb loadtest --bundle X --users 5 --iterations 3 --mode replay|live --report report.json`
- แต่ละ VU = 1 BrowserContext แยกกัน ใช้ BundleMatcher คนละตัว (state ไม่ชนกัน)
  โหมด replay ทุก VU ตอบจาก bundle ในเครื่อง ไม่ยิงเน็ตจริง
- วัดต่อขั้น (เวลาแต่ละคลิก) และต่อรอบ (สำเร็จเมื่อทุกขั้นผ่าน) สรุป p50/p95/max + error rate
- เริ่มแบบเหลื่อมเวลา (stagger) ไม่รุมพร้อมกันทั้งหมด
- Safety: โหมด live ต้องใส่ `--live` แบบชัด ๆ พร้อมคำเตือนให้ใช้กับเว็บของตัวเองเท่านั้น,
  จำกัด users สูงสุด 50, ค่าเริ่มต้น users=3 iterations=2 (โหมด replay)

## 6. แผนงานแบ่ง Phase (ทำทีละ phase ทดสอบได้อิสระ)

### Phase 1 — Click capture v2 + click playback ใน bundle replay
- `recorder/collector.js`: payload v2 (selector.css, point, viewport, scroll, input แบบ mask)
- `recorder/playwright_recorder.py`: เขียน `clicks.jsonl` เมื่อเปิด click mode (+ บันทึกใน manifest ว่าเปิดอยู่)
- `replay/click_player.py`: เล่นคลิกบน page ที่ให้มา (selector-first, coords fallback,
  cursor ring injection, speed, stats ต่อขั้น)
- `replay/browser_replay.py`: method `play_clicks()` เรียกใช้ player หลัง goto หน้าเริ่มต้น
- CLI `--click-mode` (record), `--play-clicks/--speed/--live` (replay-browser)
- UI: checkbox โหมดคลิกเมาส์ + ปุ่ม “เล่นคลิกตาม recording”
- Tests: record fixture ด้วย click mode → clicks.jsonl มี selector/point ครบ;
  playback บน fixture bundle กด login/seats/order จนข้อความขึ้น ORD-918273 (เหมือนเทสต์ replay ปัจจุบันแต่กดเองอัตโนมัติ)

### Phase 2 — MITM click capture
- `recorder/mitm_addon.py`: inject collector v2 ลง HTML response (เฉพาะ text/html,
  ไม่แตะไฟล์อื่น), request hook ดัก `recordweb.invalid/clicks` → เขียน clicks.jsonl (seq ต่อจากเดิม)
- CLI/UI: `--click-mode` ใน mitm-chrome + ปุ่มใน UI (resume/record โหมด mitm เปิด click mode ได้)
- Tests: เปิด fixture ผ่าน proxy ด้วย Chromium (proxy ตั้งในเทสต์) คลิกปุ่ม → clicks.jsonl มีรายการ;
  เทสต์ unit เรื่องการ inject (เฉพาะ HTML, ไม่ inject ซ้ำถ้ามี collector อยู่แล้ว)

### Phase 3 — Loadtest runner
- `loadtest/runner.py`: VU contexts ขนานกัน, stagger start, เก็บเวลา/ผลต่อขั้น, สรุป p50/p95/error
- CLI `recordweb loadtest` + `--report` JSON; โหมด live ต้องยืนยันชัด (`--live` + cap 50 users)
- Tests: fixture bundle users=3 iterations=2 โหมด replay → report โครงสร้างครบ ทุก iteration สำเร็จ;
  โหมด live กับ fixture server ในเครื่อง (เว็บทดลองของตัวเอง)

## 7. ความเสี่ยงและข้อจำกัดที่ต้องรู้

- Selector พังง่ายเมื่อเว็บเปลี่ยน/หน้าเป็น SPA: fallback ด้วยพิกัด+ข้อความช่วยได้บางส่วน
  แต่ไม่การันตี 100% — รายงานขั้นที่พลาดให้ชัดทุกครั้ง
- Next.js/SPA client navigation (RSC) อาจไม่เปลี่ยนหน้าตามที่คาดเหมือนข้อจำกัด replay เดิม
- เว็บ anti-bot อาจบล็อกทั้งตอนบันทึกและตอนเล่นคลิก (Playwright) — โหมด MITM/CDP
  ยังเป็นทางเลือกที่เบาสุดสำหรับเว็บจริง และ playback แบบ live ใช้เคอร์เซอร์จริงใน headed mode
- ข้อมูลส่วนตัว: ค่าที่พิมพ์ถูก mask เป็นค่าเริ่มต้น และ redaction เดิมยังใช้กับ bundle ทุกตัว
- Loadtest เป็นการยิง request จำนวนมาก: โหมด offline (replay) เป็นค่าเริ่มต้นเสมอ
  โหมด live มี cap และคำเตือน ใช้กับระบบของตัวเองเท่านั้น

## 8. คำถามก่อนลงมือ

1. เปิด click mode เป็น opt-in (ติ๊กเอง) แบบที่ออกแบบไว้ หรือเปิด-derived เป็นค่าเริ่มต้นทุกการบันทึก?
2. ค่าที่พิมพ์ใน input: mask ทั้งหมดเป็นค่าเริ่มต้น (แนะนำ) หรือเก็บค่าจริงสำหรับ field ที่ไม่ใช่รหัสผ่าน?
3. Loadtest โหมดยิงเว็บจริง: อนุญาตให้มีตั้งแต่ Phase 3 แบบ opt-in ชัดเจน หรือจำกัดเฉพาะ offline replay ก่อน?

## 9. Acceptance Criteria

- [ ] Phase 1: บันทึก fixture ด้วย click mode ได้ clicks.jsonl ที่มี selector+พิกัด;
      เล่นกลับใน replay แล้วเห็นเคอร์เซอร์คลิกและ flow login→order สำเร็จโดยไม่ต้องแตะเมาส์
- [ ] Phase 2: บันทึกผ่าน MITM (Chrome ปกติ) ได้ clicks.jsonl ชุดเดียวกัน
      โดยเว็บต้นทางไม่ถูกแก้ไขพฤติกรรมอื่น (เช็คจาก fixture ผ่าน proxy)
- [ ] Phase 3: `loadtest` โหมด replay รัน 3 users × 2 iterations ได้ report ที่มี p50/p95/error rate ถูกต้อง
      และโหมด live ใช้กับเว็บทดลองในเครื่องได้โดยมีการยืนยันชัดก่อนยิงจริง
