# RecordWeb — Design Spec

วันที่: 2026-12-28 · สถานะ: ร่างรอ approve (assumptions อยู่ท้ายเอกสาร)

## 1. Intent / Why

เว็บจองบัตร/ตั๋วคอนเสิร์ตขายในหน้าต่างเวลาไม่กี่นาที และบาง flow ทำได้ครั้งเดียว
(token หมดอายุ, คิวหลุด, ที่นั่งถูกจอง) จึงพลาดแล้วเก็บหลักฐานย้อนหลังไม่ได้

แอพนี้คือ **recorder แบบเก็บครบในครั้งเดียว + ตัวแกะ API + ตัวเล่นซ้ำ offline**
สำหรับการใช้งานบนเครื่องตัวเอง (localhost) เท่านั้น:

1. เปิดเบราว์เซอร์ที่ควบคุมได้ ให้ผู้ใช้ login/ทำ flow จริงด้วยมือ
2. เก็บทุกอย่างระหว่างนั้นแบบ redundant หลายชั้น (HAR + CDP + trace + video +
   screenshot + storage + websocket + console + DOM snapshot)
3. ปิด session แล้วได้ **Recording Bundle เดียวที่ self-contained** เปิด offline ได้
   โดยไม่ต้องพึ่งเซิร์ฟเวอร์ต้นทาง
4. จาก bundle แกะเป็น API ที่รันได้ครั้งต่อไป: curl / Python / JS / Postman /
   OpenAPI skeleton / WireMock mapping
5. เล่นซ้ำแบบ offline เป็น mock server ตอบ response ที่บันทึกไว้
   เพื่อทดสอบโค้ดฝั่ง client โดยไม่ยิงเว็บจริงซ้ำ

## 2. Goals / Non-goals / Anti-goals

Goals:
- Bundle เดียวพอเพียงต่อการวิเคราะห์ แม้ event เกิดครั้งเดียวและไม่ย้อนกลับมา
- เก็บ request/response ทุกตัวรวม binary (ภาพ, font, protobuf, gzip) ไม่เสียหาย
- เขียนข้อมูลลงดิสก์ทันทีที่ request จบ (incremental) — โปรแกรมล่มกลางคัน
  bundle ยังกู้คืนมาใช้ได้ ไม่ใช่เขียนก้อนเดียวตอนกด Stop
- สืบค้นได้: endpoint ไหนถูกเรียกกี่ครั้ง ลำดับไหน token คือตัวไหน
  response ตัวไหนส่งค่าต่อให้ request ถัดไป (variable candidates)

Non-goals:
- ไม่ใช่บอทซื้อบัตรอัตโนมัติ, ไม่ bypass captcha / bot-detection / คิว
- ไม่ทำ stealth fingerprint spoofing
- ไม่ upload ไป cloud ใด ๆ (local-only)

Anti-goal (ถือว่าพังแม้ทำงานได้):
- Bundle เปิด offline ไม่ได้ / ต้องพึ่งไฟล์นอก bundle
- Export แชร์ให้คนอื่นแล้วมี password/token จริงหลุดไปโดยไม่เตือน
- Replay ยิงออกเน็ตจริงโดยไม่ได้ตั้งใจ

## 3. Constraints

- เครื่องเป้าหมายแรก: Windows (สภาพแวดล้อมปัจจุบัน), bind `127.0.0.1` เท่านั้น
- Python 3.11+ (ตรวจพบ Python 3.10 ในเครื่อง — แผนมีขั้น pin/เช็คเวอร์ชัน)
- ทุก body เก็บเป็น blob แยกไฟล์ อ้างด้วย sha256 (dedupe, binary-safe)
- Bundle ต้องมี `manifest.json` ที่มี schema version เพื่อ import ข้ามเวอร์ชันได้
- ใช้เฉพาะ dependency ที่ license สะอาด (Apache-2.0 / MIT) และ audit ก่อนใช้

## 4. Architecture (ภาพรวม)

```
┌─ Recorder ───────────────────────────────┐
│ Playwright (headed Chromium, persistent  │
│  profile ให้ผู้ใช้ login เอง)             │
│  ├─ native recordHar (embed bodies)      │
│  ├─ CDP Network domain (fallback body/WS)│
│  ├─ trace.zip + video + screenshot       │
│  ├─ console / websocket frames           │
│  └─ injected collector.js: user actions  │
│     (click/input/nav) + storage snapshot │
└──────────────┬───────────────────────────┘
               │ incremental write
┌─ Bundle (.record folder / .zip) ─────────┐
│ manifest.json · index.sqlite · har.json  │
│ blobs/<sha256> · ws.jsonl · console.jsonl│
│ events.jsonl · storage-state.json        │
│ screenshots/ · dom/ · trace.zip · video  │
└──────────────┬───────────────────────────┘
        ┌──────┴───────────────┐
┌─ Analyzer ──────┐   ┌─ Replay ───────────┐
│ endpoint catalog│   │ mock server จาก    │
│ variable detect │   │ bundle (matching)  │
│ exporters: curl/│   │ static mirror      │
│ py/js/postman/  │   └────────────────────┘
│ openapi/wiremock│
└─────────────────┘
   (local web UI: FastAPI + static frontend)
```

หลักการสำคัญ: **เก็บ raw ไว้ครบก่อน แล้วค่อย derive ทีหลัง**
Analyzer/exporter เป็นของที่สร้างใหม่จาก bundle ได้เสมอ ไม่แก้ raw ต้นฉบับ

## 5. Recording Bundle Format (หัวใจของระบบ)

```
<session-id>.record/
  manifest.json      schema, เวลาเริ่ม/จบ, app version, target URL,
                     browser/UA/viewport, สถิติ summary, flags การตัด body
  index.sqlite       entry ทุกตัว: seq, เวลา, method, url แบบ normalize,
                     status, resourceType, blob refs, page/frame id
  har.json           HAR 1.2 เต็ม (มาตรฐาน เปิดด้วย tool อื่นได้)
  blobs/sha256/<ab>/<hash>   body ทุกก้อน (req+resp) ไม่แปลง text
  ws.jsonl           websocket frames ทิศทางเข้า/ออก + เวลา
  console.jsonl      console + pageerror
  events.jsonl       timeline: navigate/click/input/submit (จาก collector)
                     ผูกกับ network entry ด้วยเวลาใกล้สุด + frame
  storage-state.json cookies + localStorage/sessionStorage (Playwright format)
  screenshots/       ต่อ navigation + ตอนกด Stop
  dom/<seq>.html     page.content() ทุก navigation (base64 ของ blob ใหญ่แยก)
  trace.zip          Playwright trace (ดูด้วย `playwright show-trace`)
  video.webm
```

Entry มาตรฐานภายใน (แปลงจาก HAR + CDP เสริม): id, seq, `startedDateTime`,
เวลาสัมพัทธ์ monotonic, duration/timings, request(method/url/query/headers/
cookies/postData{mime, text|blobRef}), response(status/headers/cookies/
content{mime,size,blobRef,encoding}, redirectURL), serverIPAddress,
resourceType, initiator, fromServiceWorker, pageId, hashes ของ req/resp body

## 6. GitHub Research (ค้นจริง 2026-12-28)

> หมายเหตุ: GitHub Search API แบบไม่ login โดน rate-limit ระหว่างค้น
> (403) จึงยืนยัน repo หลักด้วยการเปิดหน้า repo ตรง ๆ แทน

| Repo | Stars/License | ใช้ทำอะไรในโปรเจกต์นี้ | หมายเหตุ |
|---|---|---|---|
| [microsoft/playwright](https://github.com/microsoft/playwright) | 103.7k · Apache-2.0 | **แกนหลัก v1**: `recordHar`, `routeFromHAR`, tracing, video, `storageState`, headed Chromium + persistent profile | ใช้เป็น dependency ไม่ต้อง fork |
| [mitmproxy/mitmproxy](https://github.com/mitmproxy/mitmproxy) | 48.2k · MIT | โหมดทางเลือก v2: ดัก traffic จาก Chrome จริงนอก Playwright ผ่าน addon (Python) เขียนลง bundle format เดียวกัน | ต้องติดตั้ง CA cert; บางเว็บ pinning อาจพัง — จึงไม่ใช้เป็น v1 |
| [rrweb-io/rrweb](https://github.com/rrweb-io/rrweb) | 20.6k · MIT | ตัวเลือก v2: session replay ฝั่ง.in-page (DOM mutations + player UI) | v1 ใช้ Playwright trace+video แทน ลด complexity; มี XHR/fetch plugin ให้ต่อยอด |
| [wiremock/wiremock](https://github.com/wiremock/wiremock) | 7.5k · Apache-2.0 | Replay target: export bundle เป็น WireMock mapping JSON ให้รัน mock server ของเขาได้ | v1 เขียน mock server เองใน Python ก่อน (เบากว่า), WireMock เป็น exporter อีกช่อง |
| [mock-server/mockserver](https://github.com/mock-server/mockserver) | 5.0k · Apache-2.0 | ตัวเทียบทางเลือกของ WireMock (รองรับ WS/gRPC, expectation JSON) | หนักกว่า (Java) — ไม่แนะนำเป็นฐาน v1 |
| [outmost9271/bcap](https://github.com/outmost9271/bcap) | 0 · MIT (จาก GitHub API) | แนวคิดตรงที่สุด: CDP recorder ทำ rrweb DOM + Playwright trace + HAR + action-context | โปรเจกต์ใหม่มาก/เล็กมาก → อ่านเป็น reference pattern เท่านั้น ห้ามใช้เป็นฐาน |

**สรุปการดึงโค้ดมาใช้:** ไม่ fork โปรเจกต์ใดเลยทั้งสิ้น — ใช้ Playwright
(และระยะต่อไป mitmproxy) เป็น library/subprocess แล้วเขียนส่วนที่เหลือเอง
เหตุผล: license สะอาด, หลีกเลี่ยง upstream ที่เล็ก/อายุน้อย, bundle format
เป็นของเราเองจึงคุม schema ได้

## 7. วิธี Capture ที่เลือก (เทียบ 3 ทาง)

| วิธี | ข้อดี | ข้อเสีย | ตัดสิน |
|---|---|---|---|
| Playwright headed Chromium (profile จริง) | HAR+trace+video+storage ครบในตัว, ไม่ต้องติดตั้ง cert, สั่งเปิด bundle replay ด้วย `routeFromHAR` ได้เลย | ผู้ใช้ต้องทำ flow ในหน้าต่างที่แอพเปิดให้; บางเว็บตรวจจับ automation | **v1** |
| MITM proxy (mitmproxy) | บันทึกจาก Chrome จริง/แอพอื่นได้ | ต้องลง CA, TLS pinning พัง, ขั้นตอนยุ่งบน Windows | v2 (addon เขียน bundle เดียวกัน) |
| Browser extension (webRequest/debugger) | อยู่ใน Chrome ของผู้ใช้ | อ่าน response body ได้จำกัด/ไม่ครบ, maintenance สูง | ไม่ทำ |

เสริมด้วย CDP Network domain เป็นชั้นสำรอง เพราะ HAR บางกรณีไม่ครบ
(เช่น body บางชนิด, service-worker-served response, websocket frames)

## 8. Offline Replay

3 โหมด จาก bundle เดียว:
1. **Mock API server** (หลัก): match ด้วย method + path แบบ normalize +
   query/body ตาม config; ไม่สนใจ volatile headers (ดูหัวข้อ 9)
   ตอบ status/headers/body เดิมเป๊ะจาก blob
2. **Static mirror**: เสิร์ฟ HTML/CSS/JS/ภาพจาก blob ตาม URL เดิม
   เพื่อเปิดหน้าเว็บเก่าดู offline (best-effort ถ้า JS เรียก API ข้าม-origin)
3. **Trace viewer**: ใช้ของ Playwright เอง (`show-trace`) ดู timeline/DOM

ต้องมีโหมด strict-sequence: ตอบตามลำดับที่บันทึกเป๊ะ ๆ สำหรับ flow ที่มี token
ซึ่ง request เดียวกัน URL เดียวกันแต่ตอบต่างกันตามลำดับเวลา

## 9. แกะเป็น API (Analyzer + Exporters)

- **Catalog**: จัดกลุ่ม endpoint โดย normalize path
  (`/order/12345` → `/order/{id}`, UUID/hex ยาว → `{id}`)
  แยกประเภท: api / document / script / style / image / font / analytics
  (เก็บครบทุกตัวใน bundle แต่ catalog ซ่อน noise เป็น default)
- **Variable candidates**: ค่าวัตถุจาก response (token, orderId, seatId…)
  ที่ไปโผล่ใน request ถัดไป → แสดงเป็นสายเชื่อมใน sequence view
- **Auth flow**: ตรวจ header `Authorization`/Cookie/`x-api-key`
  และ endpoint จำพวก login/refresh/token ให้เด่น
- **Exporters**: `curl` (bash), Python (httpx), JS (fetch), Postman
  Collection v2.1, OpenAPI 3.1 skeleton (schema อนุมานจากตัวอย่าง JSON —
  ระบุชัดว่าเป็นการอนุมาน), WireMock/HAR import-export
- **Redaction**: ค่า secret มองเห็นแบบ mask ใน UI เป็น default;
  export มี 2 แบบชัดเจน: raw (ใช้ส่วนตัว) vs redacted (แชร์ได้)
  โหมดเข้ารหัส bundle ด้วย passphrase เป็นงานระยะที่ 2

## 10. Failure Modes ที่ต้องกัน (Review Focus)

1. **Binary body หาย/เพี้ยน** ถ้าจัดการ text อย่างเดียว →
   ทุก body เป็น blob + sha256, มีเทสต์ octet-stream/รูปภาพ
2. **ค่า volatile** (token, timestamp, nonce, signature ต่อ request)
   ทำให้ replay match ไม่ติดและ API ใช้ซ้ำไม่ได้ →
   normalization + ignore-list + variable extraction มีเทสต์เฉพาะ
3. **HAR ตัด body / ไม่ครบ postData** → spike ตรวจก่อน, CDP fallback,
   flag `truncated` ชัดเจน ห้ามเงียบ
4. **Long-polling / SSE / WS ไม่จบ** และโปรแกรมล่มกลาง recording →
   เขียน incremental ทุก entry, เทสต์ kill กลาง session แล้วกู้ bundle
5. **Secret รั่วตอน export** → แยก raw/redacted, เทสต์ redaction,
   เตือนใน UI ทุกครั้งที่ดาวน์โหลด raw

แถม: redirect/cookie ข้าม domain, response จาก service worker ที่ HAR มองไม่เห็น

## 11. Assumptions (เป็นค่า default ของผม ปรับได้ก่อนเริ่มทำ)

1. แอพเป็น **local web app**: FastAPI backend + static frontend เสิร์ฟที่
   `127.0.0.1:8765` — ไม่ทำ Electron/Tauri ใน v1 (เบาสุด เปิดไฟล์เดียว)
2. v1 บันทึกผ่าน **หน้าต่าง Playwright Chromium headed + persistent profile**
   ให้ผู้ใช้ login ด้วยมือ (MITM/rrweb เป็น v2 คนละ phase ละ plan)
3. ลำดับความสำคัญผลลัพธ์: **แกะ API > replay mock > session replay สวย ๆ**
4. Frontend v1 เป็น static HTML/JS ธรรมดาในตัว FastAPI ไม่ใช้ React build chain
5. เป้าหมายแรกคือ Windows; โค้ดฝั่ง recorder ใช้ Playwright Python

## 12. Acceptance Criteria (MVP)

- [ ] Record fixture flow (เว็บจำลอง local: login→เลือกที่นั่ง→สร้าง order)
      ได้ bundle ครบ: har, trace, video, storage, ws, screenshots, index
- [ ] ฆ่าโปรเซส recorder กลาง session → bundle ยังเปิดและมี entries ถึงจุดนั้น
- [ ] เปิด bundle บนเครื่องที่ไม่มีเน็ต → mock replay ผ่านเทสต์ client fixture
- [ ] curl ที่ export มายิง mock replay สำเร็จ (ห้ามยิงเว็บจริงในเทสต์)
- [ ] OpenAPI ที่สร้าง parse ได้ด้วย parser มาตรฐาน; secret ใน redacted export
      ถูก mask หมดตามเทสต์
