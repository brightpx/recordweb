const $ = (s) => document.querySelector(s);
let current = null, allEntries = [];

async function loadBundles() {
  const r = await fetch("/api/bundles"); const list = await r.json();
  const ul = $("#bundles"); ul.innerHTML = "";
  for (const b of list) {
    const li = document.createElement("li");
    const btn = document.createElement("button"); btn.textContent = b.id;
    btn.onclick = () => openBundle(b.id);
    li.append(btn, ` — ${b.stats.entries ?? "?"} entries — ${b.start_url || ""}`);
    ul.append(li);
  }
  if (!list.length) ul.innerHTML = "<li>ยังไม่มี bundle — กดเริ่มบันทึกเพื่อสร้างอันแรก</li>";
}

async function openBundle(id) {
  current = id;
  $("#detail").hidden = false;
  $("#detail-title").textContent = id;
  const cat = await (await fetch(`/api/bundles/${id}/catalog`)).json();
  const vars = (cat.variables || []).map(v => v.name).join(", ");
  $("#vars-hint").textContent = vars ? `variables ที่พบ: ${vars}` : "";
  const dl = (fmt, label, seq) => {
    const a = document.createElement("a");
    a.href = `/api/bundles/${id}/export/${fmt}` + (seq ? `?seq=${seq}` : "");
    a.textContent = label; a.download = ""; return a;
  };
  const act = $("#actions"); act.innerHTML = "";
  for (const [fmt, label] of [["curl","curl สคริปต์ทั้งหมด (redacted)"],["openapi","OpenAPI"],
    ["postman","Postman"],["wiremock","WireMock"],["har","HAR"],["zip","ดาวน์โหลด bundle (.zip)"],["catalog","Catalog JSON"]]) {
    act.append(dl(fmt, label), " ");
  }
  const replayBtn = document.createElement("button"); replayBtn.textContent = "▶ เปิด mock replay offline";
  replayBtn.onclick = async () => {
    const r = await (await fetch(`/api/bundles/${id}/replay`, {method: "POST"})).json();
    alert("mock เปิดที่ " + r.url);
  };
  act.append(replayBtn);
  await loadEntries();
}

async function loadEntries() {
  if (!current) return;
  allEntries = await (await fetch(`/api/bundles/${current}/entries`)).json();
  renderEntries($("#filter").value || "");
}

function renderEntries(qText) {
  const tb = $("#entries"); tb.innerHTML = "";
  for (const e of allEntries) {
    const req = e.request || {}, resp = e.response || {};
    if (qText && !(req.url || "").toLowerCase().includes(qText.toLowerCase())) continue;
    const tr = document.createElement("tr"); tr.dataset.seq = e.seq;
    tr.innerHTML = `<td>${e.seq}</td><td>${req.method || ""}</td><td></td><td>${resp.status || ""}</td><td>${e.resourceType || ""}</td>`;
    tr.children[2].textContent = req.url || "";
    tr.onclick = () => { $("#entry-view").textContent = JSON.stringify(e, null, 2); };
    tb.append(tr);
  }
}

$("#filter").addEventListener("input", (e) => renderEntries(e.target.value));
$("#refresh").onclick = loadBundles;
$("#start").onclick = async () => {
  const url = $("#url").value.trim();
  const cdp = $("#cdp").checked;
  if (!url && !cdp) { alert("ใส่ URL ก่อน หรือติ๊กใช้ Chrome ปกติ (CDP)"); return; }
  const r = await fetch("/api/record/start", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({url, cdp})});
  const d = await r.json();
  $("#rec-status").textContent = r.ok ? `กำลังบันทึก ${d.id} — ทำ flow ในหน้าต่างเบราว์เซอร์ที่เปิดขึ้น` : JSON.stringify(d);
  $("#start").disabled = true; $("#stop").disabled = false;
};
$("#stop").onclick = async () => {
  await fetch("/api/record/stop", {method: "POST"});
  $("#rec-status").textContent = "หยุดแล้ว";
  $("#start").disabled = false; $("#stop").disabled = true;
  loadBundles();
};
$("#import-file").addEventListener("change", async (e) => {
  const f = e.target.files[0]; if (!f) return;
  const fd = new FormData(); fd.append("file", f);
  const r = await fetch("/api/bundles/import", {method: "POST", body: fd});
  alert(r.ok ? "นำเข้าสำเร็จ" : await r.text());
  loadBundles();
});

async function pollStatus() {
  try {
    const s = await (await fetch("/api/record/status")).json();
    if (s.running) {
      $("#rec-status").textContent = `กำลังบันทึก ${s.id} (pid ${s.pid})`;
      $("#start").disabled = true; $("#stop").disabled = false;
    } else if ($("#start").disabled) {
      $("#start").disabled = false; $("#stop").disabled = true;
      if ($("#rec-status").textContent.startsWith("กำลังบันทึก")) {
        $("#rec-status").textContent = "โปรเซสบันทึกหยุดทำงานแล้ว";
        loadBundles();
      }
    }
  } catch (e) { /* server down: keep UI as-is */ }
}
setInterval(pollStatus, 3000);
loadBundles();
