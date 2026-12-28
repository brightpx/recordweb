# RecordWeb

แอพ local สำหรับ **บันทึกเว็บแบบครั้งเดียวจบ** — เช่นหน้าเว็บจองบัตรคอนเสิร์ตที่ขายแป๊บเดียว
แล้ว flow/token หมดอายุย้อนกลับไปเก็บไม่ได้ ระบบบันทึกทุกอย่างระหว่างทำ flow จริง
ลงเป็น **Recording Bundle เดียว** แล้วแกะเป็น API, export เป็น curl/Python/JS/Postman/OpenAPI,
และเล่นซ้ำแบบ offline เป็น mock server ได้ โดยไม่ต้องยิงเว็บจริงซ้ำ

สเปกและแผน: [`docs/superpowers/specs/2026-12-28-recordweb-design.md`](docs/superpowers/specs/2026-12-28-recordweb-design.md)
· [`docs/superpowers/plans/2026-12-28-recordweb.md`](docs/superpowers/plans/2026-12-28-recordweb.md)

## เริ่มต้นใช้งาน (Windows)

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
python -m playwright install chromium
python -m recordweb serve          # เปิด http://127.0.0.1:8765
```

หรือดับเบิลคลิก `run.bat` (เปิดเบราว์เซอร์ให้เองที่พอร์ต 8765)

## วิธีใช้หลัก

1. **เริ่มบันทึก** — ใส่ URL แล้วกด *เริ่มบันทึก* แอพเปิดหน้าต่าง Chromium ให้
   login และทำ flow ด้วยมือเหมือนเบราว์เซอร์ปกติ (profile ถูกจำไว้ ไม่ต้อง login ซ้ำ)
2. กด *หยุดบันทึก* — ทุก request/response/header/body (รวมรูปและไฟล์ binary ในรูป blob),
   cookies/storage, websocket frames, console, คลิก/พิมพ์ของผู้ใช้, screenshot,
   DOM แต่ละหน้า, Playwright trace และวิดีโอ ถูกเก็บลง `recordings/<session>.record/`
   แบบเขียนทันทีทีละ entry (โปรเซสตายกลางทาง bundle ยังกู้ใช้ได้)
3. **แกะ API** — เปิด bundle ในเว็บ: catalog จัดกลุ่ม endpoint ให้อัตโนมัติ
   (วุ่นวายอย่างรูป/analytics ถูกแยกออก) พร้อมชี้ตัวแปรที่ไหลข้าม request
   เช่น `token` จาก login ไปโผล่ใน header ของ request ถัดไป
4. **Export** — curl / Python (httpx) / JavaScript (fetch) / Postman / OpenAPI /
   WireMock / HAR / zip ทั้ง bundle ค่า secret ถูก mask เป็นค่าเริ่มต้น
   (กดแบบ raw จะเห็นของจริง — ใช้เฉพาะเครื่องตัวเอง)
5. **เล่นซ้ำ offline** — ปุ่ม *เปิด mock replay* (หรือ CLI ด้านล่าง) เปิดเซิร์ฟเวอร์
   ที่ตอบ response ที่บันทึกไว้เท่านั้น ไม่ยิงออกเน็ต

## CLI

```powershell
python -m recordweb record --url https://example.com --bundle recordings/my.record
python -m recordweb list
python -m recordweb export recordings/my.record --format curl --seq 12 --out get-order.sh
python -m recordweb export recordings/my.record --format openapi --out api.json
python -m recordweb replay recordings/my.record --port 8766            # mock offline
python -m recordweb replay recordings/my.record --port 8766 --strict-sequence

# เล่นซ้ำแบบเห็นหน้าเว็บจริงและคลิกได้ (เบราว์เซอร์ตอบทุกอย่างจาก bundle, offline)
python -m recordweb replay-browser --bundle recordings/my.record --url "https://www.popmart.com/en-TH/user/login?redirect=/account"
```

## รูปแบบ Bundle (`.record/`)

```
manifest.json       schema + ข้อมูล session     index.sqlite  ดัชนีค้นหา
entries.jsonl       entry ทุกตัว (เขียนทันที)   blobs/<sha256>  body ทุกก้อน binary-safe
har.json            HAR ดิบจาก Playwright       trace.zip / video.webm
screenshots/ dom/   ภาพและ HTML ต่อ navigation  ws.jsonl / console.jsonl / events.jsonl
storage-state.json  cookies + storage ของเบราว์เซอร์
```

เปิด bundle เดียวนี้ได้ทุกอย่าง ไม่ต้องพึ่งไฟล์นอก และนำเข้า HAR จากที่อื่นได้
(web UI ปุ่ม *นำเข้า .zip* หรือ import ผ่านโค้ด `Exporter`/bundle importer)

## เตือนเรื่องความปลอดภัยและข้อกำหนด

- **Bundle มี token/password จริงอยู่ในนั้น** เพราะต้องเก็บให้ครบพอใช้ซ้ำ —
  อย่าแชร์ไฟล์ raw, ส่งต่อเฉพาะ export แบบ redacted, และลบทิ้งเมื่อหมดงาน
- แอพฟังแค่ `127.0.0.1` และไม่ส่งข้อมูลออกนอกเครื่อง
- ใช้บันทึกเฉพาะ session ของตัวเองเท่านั้น และเคารพข้อกำหนดการใช้งาน (ToS)
  ของเว็บไซต์ต้นทาง — โปรแกรมนี้ไม่ bypass captcha/bot-detection/คิวใด ๆ ทั้งสิ้น

## เว็บไซต์บล็อกเบราว์เซอร์อัตโนมัติ? ใช้ Chrome ปกติของคุณแทน

เว็บจำนวนมากตรวจจับ Chromium ที่ Playwright เปิดเองได้ ให้เปลี่ยนมาใช้
หน้าต่าง Chrome ปกติที่เปิดด้วยคำสั่งด้านล่าง (profile แยกต่างหาก จำ login ได้)
แล้ว recorder จะเกาะเข้าไปบันทึกผ่าน CDP โดยไม่สั่งปิดหน้าต่างนั้น:

```powershell
python -m recordweb chrome --url https://เว็บที่ต้องการ   # เปิด Chrome ปกติ + login ในนั้น
python -m recordweb record --cdp --url "" --bundle recordings/normal.record
```

หรือติ๊ก **“ใช้ Chrome ปกติของผม (CDP)”** ในเว็บ UI ตอนกดเริ่มบันทึก
(ต้องเปิด Chrome ด้วย `recordweb chrome` ค้างไว้ก่อน — พอร์ตเริ่มต้น 9222)

ข้อจำกัดตามจริง: การเกาะ CDP ยังตรวจจับได้โดยระบบ anti-bot ที่เข้มงวดมาก
ถ้าเจอแบบนั้นให้ใช้โหมด MITM ด้านล่างแทน — เบราว์เซอร์ของคุณจะไม่ถูกแตะต้องเลย
(โปรแกรมนี้ไม่ทำเทคนิคหลบเลี่ยงการตรวจจับใด ๆ ทั้งสิ้น)

## Login แล้วขึ้น “Unable to process your request” (เช่น POP MART)

หน้าเว็บโหลดได้แต่ submit login แล้วถูกเซิร์ฟเวอร์ปฏิเสธ มักแปลว่า request
ตอน login ถูกระบบ anti-bot/risk-check ของเว็บมองว่าไม่ใช่เบราว์เซอร์ปกติ
วิธีแยกสาเหตุและทางแก้ตามลำดับ:

1. **ทดสอบแยกตัวแปรก่อน**: หยุดบันทึก แล้วลอง login ซ้ำในหน้าต่างเดิม
   - login ได้เมื่อไม่ record → การบันทึกถูกตรวจจับ ให้เปลี่ยนโหมด (ข้อ 3)
   - ยัง login ไม่ได้แม้ไม่ record → ไม่เกี่ยวกับโปรแกรมนี้ (บัญชีอาจถูกล็อก
     ชั่วคราวจากการพยายามหลายครั้ง, รหัสไม่ตรง, หรือระบบเว็บเอง) ให้ลองใน
     หน้าต่างปกติส่วนตัวและเว้นช่วงก่อนลองใหม่ อย่ากด login รัว ๆ
2. **ดูหลักฐานใน bundle**: เปิด recording ล่าสุด ดู entry ของ login request
   (status code และ response body ที่เซิร์ฟเวอร์ตอบจริง) จะบอกได้ว่าเป็น
   การบล็อกจาก anti-bot หรือ error ฝั่งบัญชี/เซิร์ฟเวอร์
3. **ใช้โหมดที่แตะเบราว์เซอร์น้อยที่สุด** เรียงจากเบาสุด:
   - `recordweb mitm` — เบราว์เซอร์ปกติทุกอย่าง แค่ชี้ proxy มาที่เครื่องนี้
     (ต้องลง CA cert ของ mitmproxy) ไม่มีการ inject สคริปต์หรือ CDP ในหน้าเลย
   - `recordweb record --cdp` — เกาะ Chrome ปกติผ่าน CDP (เวอร์ชันนี้ไม่ inject
     collector/tracing ลงหน้าแล้ว แต่ตัว CDP เองยังตรวจจับได้โดยระบบที่เข้มมาก)
   - เบราว์เซอร์ที่ Playwright เปิดเอง — ถูกบล็อกง่ายสุด ใช้เฉพาะเว็บทั่วไป
   ถ้าโหมด MITM ทำให้บางโฮสต์พังตอนถอด TLS ใช้
   `recordweb mitm --ignore-hosts ".*popmart.*"` เพื่อทะลุผ่านโดยไม่ถอดรหัส
   (แลกกับว่า traffic ของโฮสต์นั้นจะไม่ถูกบันทึก)

## โหมดเสริม (Phase 2)

```powershell
# บันทึกผ่าน MITM proxy (เบราว์เซอร์/แอพอื่นชี้ proxy มาที่เครื่องนี้ ต้องลง CA cert)
pip install -e ".[mitm]"
python -m recordweb mitm --bundle recordings/via-proxy.record --listen-port 8080

# บันทึก rrweb DOM events เพิ่ม (ดูย้อนหลังที่ /api/bundles/<id>/rrweb-player)
python -m recordweb record --url https://example.com --bundle recordings/rr.record --rrweb

# เข้ารหัส bundle ด้วย passphrase ก่อนแชร์/เก็บ (ตั้งรหัสผ่านใน env RW_PASSPHRASE)
python -m recordweb encrypt recordings/rr.record --out rr.zip.enc
python -m recordweb decrypt rr.zip.enc --out recordings/restored
```

## ข้อจำกัดปัจจุบัน

- หน้า rrweb player ใช้ `Replayer` เมื่อ bundle มีให้ (ไฟล์ vendor เป็น rrweb v1
  สำหรับบันทึก) — ขาดตัวนั้นจะแสดงจำนวน events แทนภาพ replay
- Browser replay ของ SPA (เช่น Next.js) อาจไม่เปลี่ยนหน้าตาม client-side
  navigation ทุกครั้ง เพราะ RSC payload ผูกกับ router state ตอนบันทึก —
  หน้าเว็บที่บันทึกเป็นเอกสารเต็มจะแสดงเหมือนจริง และ login flow ถูก prime
  ให้ข้าม state ของ step แรกให้แล้ว แต่บางการเปลี่ยนหน้าต้อง hard-navigate
  (พิมพ์ path ในแถบ address ของหน้าต่าง replay) แทนการคลิก
- OpenAPI ที่สร้างเป็น *ร่างจากการอนุมานตัวอย่างจริง* ต้องตรวจทานก่อนใช้จริง

## พัฒนา / ทดสอบ

```powershell
.venv\Scripts\python -m pytest -q
```

เทสต์ทั้งหมดใช้เว็บจำลองในเครื่อง (`tests/fixtures/target_app.py`) ไม่ยิงเว็บจริง
