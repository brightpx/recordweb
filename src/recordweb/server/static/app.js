const $ = (s) => document.querySelector(s);
let current = null, allEntries = [], catalogData = null;
let selectedSeq = null, templateSeqs = null, templateLabel = "";
let replayInfo = null; // {bundle, url, port} synced from server status
let browserReplayInfo = null; // {bundle, url} HTML web replay, synced from server status
let recordingRunning = false; // synced from server status; drives resume/stop button
let scanWasRunning = false; // for scan-finished transition (reload bundle list)
let agentWasRunning = false, lastAgentLog = "", lastAgentResultSig = "";
let agentSessionInfo = { exists: false }; // saved AI session metadata from status
let settingsData = null, settingsModels = null, settingsModelsLoaded = false, settingsSaving = false;

// ── global progress + busy helpers ───────────────────────────────────
let pendingOps = 0;
function progressBump(delta) {
  pendingOps = Math.max(0, pendingOps + delta);
  $("#progress-bar").classList.toggle("active", pendingOps > 0);
}
async function apiFetch(url, opts) {
  progressBump(1);
  try { return await fetch(url, opts); } finally { progressBump(-1); }
}
function setBusy(btn, busy, busyText) {
  if (!btn) return;
  if (busy) {
    btn.dataset.origText = btn.textContent;
    btn.disabled = true;
    btn.classList.add("busy");
    if (busyText) btn.textContent = busyText;
  } else {
    btn.disabled = false;
    btn.classList.remove("busy");
    if (btn.dataset.origText) btn.textContent = btn.dataset.origText;
  }
}

const esc = (t) => { const d = document.createElement("div"); d.textContent = t ?? ""; return d.innerHTML; };
const redacted = () => !$("#raw-toggle").checked;

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(t._h); t._h = setTimeout(() => { t.hidden = true; }, 3200);
}

// ── header tabs: บันทึก session / สแกนเว็บ / AI Agent ──────────────────
function activateTab(name) {
  document.querySelectorAll(".tab-btn").forEach(b =>
    b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll("[data-tab-panel]").forEach(p => {
    p.hidden = !(p.dataset.tabPanel || "").split(/\s+/).includes(name);
  });
  // Center empty-state belongs to the record tab only (detail stays visible
  // in record+scan via #record-center); never show it on agent/settings.
  const emptyEl = $("#empty-state");
  if (emptyEl) emptyEl.hidden = !(name === "record" && !current);
  try { localStorage.setItem("rw-active-tab", name); } catch (_) {}
  if (name === "settings") {
    loadSettings();
    loadSettingsModels();
  }
}
document.querySelectorAll(".tab-btn").forEach(b =>
  b.addEventListener("click", () => activateTab(b.dataset.tab)));
let savedTab = "record";
try { savedTab = localStorage.getItem("rw-active-tab") || "record"; } catch (_) {}
activateTab(["record", "scan", "agent", "settings"].includes(savedTab) ? savedTab : "record");

function classifyEntry(e) {
  const rt = (e.resourceType || "").toLowerCase();
  const mime = (((e.response || {}).content || {}).mimeType || "").toLowerCase();
  if (["image", "script", "stylesheet", "font", "media"].includes(rt) || mime.startsWith("image/") || mime.startsWith("font")) return "asset";
  if (rt === "document") return "document";
  if (rt === "fetch" || rt === "xhr" || mime.includes("json")) return "api";
  return "other";
}
function kindTag(e) {
  const url = ((e.request || {}).url || "").toLowerCase();
  if (["analytics", "collect", "track", "telemetry", "beacon", "pixel"].some(h => url.includes(h))) return "analytics";
  return classifyEntry(e);
}
const methodClass = (m) => "method method-" + (["get", "post", "put", "patch", "delete"].includes((m || "").toLowerCase()) ? m.toLowerCase() : "other");
function statusClass(s) {
  if (!s) return "";
  if (s >= 200 && s < 300) return "status status-ok";
  if (s >= 300 && s < 400) return "status status-redirect";
  if (s >= 400 && s < 500) return "status status-client";
  return "status status-server";
}
const prettyBody = (text) => {
  if (text == null) return null;
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch (_) { return text; }
};

// ── skeleton loading states ──────────────────────────────────────────
function renderSkeletons() {
  $("#stats-cards").innerHTML = Array.from({ length: 4 }, () =>
    '<div class="stat"><div class="skeleton skeleton-card"></div></div>').join("");
  $("#catalog-panel").innerHTML = Array.from({ length: 4 }, () =>
    '<div class="skeleton skeleton-line"></div>').join("");
  $("#variables-panel").innerHTML = Array.from({ length: 2 }, () =>
    '<div class="skeleton skeleton-line"></div>').join("");
  $("#export-bar").innerHTML = '<div class="skeleton skeleton-line" style="width:60%"></div>';
  $("#replay-area").innerHTML = '<div class="skeleton skeleton-line" style="width:45%"></div>';
  $("#entries").innerHTML = Array.from({ length: 6 }, () =>
    '<tr><td colspan="5"><div class="skeleton skeleton-row"></div></td></tr>').join("");
  $("#inspector").innerHTML =
    '<div class="skeleton skeleton-card"></div><p class="muted" style="margin-top:.6rem">กำลังโหลดข้อมูล…</p>';
}

// ── bundles ──────────────────────────────────────────────────────────
function sessionOrigin(b) {
  return (b && b.origin) || (String(b.id || "").startsWith("scan-") ? "scan" : "record");
}
function originTab(b) {
  const o = sessionOrigin(b);
  return o === "agent" ? "agent" : o === "scan" ? "scan" : "record";
}
const ORIGIN_LABELS = { record: "บันทึก", scan: "สแกน", agent: "AI Agent" };

async function loadBundles() {
  const btn = $("#refresh");
  const ul = $("#bundle-list");
  if (!ul.children.length) {
    ul.innerHTML = Array.from({ length: 3 }, () => '<li class="skeleton skeleton-bundle"></li>').join("");
  }
  setBusy(btn, true);
  try {
    const list = await (await apiFetch("/api/bundles")).json();
    const filterMode = ($("#bundle-filter") || {}).value || "all";
    const shown = list.filter(b => filterMode === "all" || sessionOrigin(b) === filterMode);
    ul.innerHTML = "";
    if (!shown.length) {
      ul.innerHTML = list.length
        ? '<li class="muted">ไม่มีรายการในกลุ่มนี้</li>'
        : '<li class="muted">ยังไม่มี recording — กด “เริ่มบันทึก” เพื่อสร้างอันแรก</li>';
      return;
    }
    shown.forEach((b, idx) => {
      const li = document.createElement("li");
      const origin = sessionOrigin(b);
      const isBundle = !b.kind || b.kind === "bundle";
      li.className = "bundle-item"
        + (isBundle && b.id === current ? " active" : "");
      li.dataset.sessionId = b.id;
      li.dataset.origin = origin;
      li.style.animationDelay = `${idx * 45}ms`;
      const when = b.created_at ? new Date(b.created_at).toLocaleString("th-TH") : "";
      li.innerHTML = `<div class="bid"></div><div class="burl"></div><div class="bmeta"></div>`;
      const bidEl = li.querySelector(".bid");
      bidEl.textContent = b.kind === "agent-session" ? "🤖 AI Agent session" : b.id;
      const badge = document.createElement("span");
      badge.className = "bundle-origin origin-" + origin;
      badge.textContent = ORIGIN_LABELS[origin] || origin;
      bidEl.append(badge);
      const burlEl = li.querySelector(".burl");
      if (b.start_url) {
        burlEl.textContent = b.start_url;
        burlEl.title = b.start_url;
      } else {
        burlEl.hidden = true;
      }
      let metaText;
      if (b.kind === "agent-session") {
        const turns = (b.stats && (b.stats.turns ?? b.stats.entries)) ?? 0;
        metaText = [when, `${turns} งานที่จบ`,
          b.in_progress ? "⏸ ค้าง/กำลังทำ" : "เซสชัน AI ที่บันทึกไว้",
          b.has_browser_state ? "คุกกี้/localStorage บันทึกไว้" : ""].filter(Boolean).join(" · ");
      } else if (b.kind === "agent-run") {
        const steps = (b.stats && (b.stats.steps ?? b.stats.entries)) ?? 0;
        metaText = [when, `${steps} ขั้น`,
          b.successful ? "สำเร็จ" : "ไม่สำเร็จ/หยุด",
          b.model || ""].filter(Boolean).join(" · ");
      } else {
        metaText = `${when} · ${b.stats.entries ?? "?"} entries`;
      }
      li.querySelector(".bmeta").textContent = metaText;
      li.onclick = () => {
        activateTab(originTab(b));
        document.querySelectorAll(".bundle-item").forEach(el =>
          el.classList.toggle("active", el === li));
        if (isBundle) openBundle(b.id);
      };
      if (isBundle) {
      // Per-card delete (two-step inline confirm on the button itself).
      const delBtn = document.createElement("button");
      delBtn.className = "btn ghost delete-btn"; delBtn.textContent = "🗑";
      delBtn.title = "ลบบันเดิลนี้";
      delBtn.onclick = async (ev) => {
        ev.stopPropagation();
        if (delBtn.dataset.confirm !== "1") {
          delBtn.dataset.confirm = "1"; delBtn.textContent = "ยืนยันลบ?";
          delBtn.classList.add("danger");
          setTimeout(() => {
            if (delBtn.isConnected) {
              delBtn.dataset.confirm = ""; delBtn.textContent = "🗑";
              delBtn.classList.remove("danger");
            }
          }, 3000);
          return;
        }
        setBusy(delBtn, true);
        try {
          const r = await apiFetch(`/api/bundles/${b.id}`, { method: "DELETE" });
          if (!r.ok) { toast("ลบไม่สำเร็จ: " + (await r.text())); return; }
          toast(`ลบ ${b.id} แล้ว`);
          if (current === b.id) {
            current = null; selectedSeq = null; templateSeqs = null;
            $("#detail").hidden = true;
            $("#empty-state").hidden = !document.querySelector('.tab-btn.active[data-tab="record"]');
            if (replayInfo && replayInfo.bundle === b.id) replayInfo = null;
            if (browserReplayInfo && browserReplayInfo.bundle === b.id) browserReplayInfo = null;
          }
          loadBundles();
        } finally {
          delBtn.dataset.confirm = "";
          setBusy(delBtn, false);
          delBtn.textContent = "🗑"; delBtn.classList.remove("danger");
        }
      };
      // Per-card rename (inline edit of the bundle id in place).
      const renBtn = document.createElement("button");
      renBtn.className = "btn ghost rename-btn"; renBtn.textContent = "✎";
      renBtn.title = "เปลี่ยนชื่อบันเดิลนี้";
      renBtn.onclick = (ev) => { ev.stopPropagation(); startInlineRename(li, b, renBtn, delBtn); };
      li.append(renBtn);
      li.append(delBtn);
      }
      ul.append(li);
    });
  } finally { setBusy(btn, false); }
}

function startInlineRename(li, b, renBtn, delBtn) {
  const bidEl = li.querySelector(".bid");
  if (!bidEl || bidEl.querySelector("input")) return;
  const original = b.id;
  const input = document.createElement("input");
  input.className = "input rename-input";
  input.value = original.replace(/\.record$/, "");
  const okBtn = document.createElement("button");
  okBtn.className = "btn ghost rename-ok"; okBtn.textContent = "✓"; okBtn.title = "บันทึกชื่อใหม่";
  const cancelBtn = document.createElement("button");
  cancelBtn.className = "btn ghost rename-cancel"; cancelBtn.textContent = "✕"; cancelBtn.title = "ยกเลิก";
  const badgeEl = bidEl.querySelector(".bundle-origin");
  bidEl.textContent = "";
  bidEl.append(input, okBtn, cancelBtn);
  renBtn.disabled = true; delBtn.disabled = true;
  const restore = () => {
    bidEl.textContent = original;
    if (badgeEl) bidEl.append(badgeEl);
    renBtn.disabled = false; delBtn.disabled = false;
  };
  cancelBtn.onclick = (ev) => { ev.stopPropagation(); restore(); };
  const confirm = async () => {
    const name = input.value.trim();
    if (!name) { toast("ใส่ชื่อใหม่ก่อน"); input.focus(); return; }
    if (name === original.replace(/\.record$/, "")) { restore(); return; }
    setBusy(okBtn, true);
    try {
      const r = await apiFetch(`/api/bundles/${encodeURIComponent(b.id)}/rename`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      if (!r.ok) { toast("เปลี่ยนชื่อไม่สำเร็จ: " + (await r.text())); return; }
      const d = await r.json().catch(() => ({}));
      if (current === b.id) {
        current = d.new_id || b.id;
        $("#detail-title").textContent = current;
      }
      toast(`เปลี่ยนชื่อเป็น ${d.new_id || name} แล้ว`);
      loadBundles();
    } finally { setBusy(okBtn, false); }
  };
  okBtn.onclick = (ev) => { ev.stopPropagation(); confirm(); };
  input.onclick = (ev) => ev.stopPropagation();
  input.onkeydown = (ev) => {
    ev.stopPropagation();
    if (ev.key === "Enter") confirm();
    else if (ev.key === "Escape") restore();
  };
  input.focus(); input.select();
}

async function openBundle(id) {
  current = id; selectedSeq = null; templateSeqs = null;
  $("#empty-state").hidden = true;
  $("#detail").hidden = false;
  $("#detail-title").textContent = id;
  document.querySelectorAll(".bundle-item").forEach(el =>
    el.classList.toggle("active", el.dataset.sessionId === id));
  renderSkeletons();
  // Fetch detail/catalog/entries in parallel instead of waiting in sequence
  const [detail, catalog, entries] = await Promise.all([
    apiFetch(`/api/bundles/${id}`).then(r => r.json()).catch(() => ({})),
    apiFetch(`/api/bundles/${id}/catalog`).then(r => r.json()),
    apiFetch(`/api/bundles/${id}/entries?redacted=${redacted()}`).then(r => r.json()),
  ]);
  const m = detail.manifest || {};
  $("#detail-meta").textContent = [detail.start_url || m.start_url, m.created_at && new Date(m.created_at).toLocaleString("th-TH")].filter(Boolean).join(" · ");
  catalogData = catalog;
  allEntries = entries;
  renderEntries();
  renderStats(); renderCatalog(); renderVariables(); renderExports(); renderReplay();
  $("#inspector").innerHTML = '<p class="muted">คลิกแถวในตารางด้านล่างเพื่อดู request/response ของแต่ละรายการ</p>';
  $("#copy-curl").disabled = true; $("#download-curl").hidden = true;
}

async function loadEntries() {
  allEntries = await (await apiFetch(`/api/bundles/${current}/entries?redacted=${redacted()}`)).json();
  renderEntries();
}

function renderStats() {
  const api = allEntries.filter(e => classifyEntry(e) === "api").length;
  const cards = [
    [allEntries.length, "entries ทั้งหมด"],
    [api, "API calls"],
    [catalogData?.endpoints?.length ?? 0, "endpoints (catalog)"],
    [catalogData?.variables?.length ?? 0, "ตัวแปรที่พบ"],
  ];
  $("#stats-cards").innerHTML = cards.map(([n, l], i) =>
    `<div class="stat" style="animation-delay:${i * 60}ms"><div class="num">${n}</div><div class="lbl">${l}</div></div>`).join("");
}

function renderCatalog() {
  const panel = $("#catalog-panel"); panel.innerHTML = "";
  for (const g of (catalogData?.endpoints || [])) {
    const b = document.createElement("button"); b.className = "chip";
    b.innerHTML = `<span><span class="${methodClass(g.method)}">${esc(g.method)}</span> <span class="mono">${esc(g.template)}</span> <span class="tag tag-${g.kind}">${esc(g.kind)}</span></span><span class="count">${g.count}</span>`;
    b.title = g.example_url || "";
    b.onclick = () => {
      templateSeqs = new Set(g.seqs); templateLabel = `${g.method} ${g.template}`;
      const chip = $("#active-template-chip");
      chip.hidden = false; chip.textContent = `${templateLabel} ✕`;
      renderEntries();
    };
    panel.append(b);
  }
  if (!panel.children.length) panel.innerHTML = '<span class="muted">ไม่มี endpoint</span>';
}

function renderVariables() {
  const panel = $("#variables-panel"); panel.innerHTML = "";
  for (const v of (catalogData?.variables || [])) {
    const b = document.createElement("button"); b.className = "chip";
    b.innerHTML = `<span class="mono">${esc(v.name)}</span><span class="muted">${esc(v.value_hint)} → seq ${esc((v.used_in_seqs || []).join(", "))}</span>`;
    b.onclick = () => { if (v.used_in_seqs?.length) openEntry(v.used_in_seqs[0]); };
    panel.append(b);
  }
  if (!panel.children.length) panel.innerHTML = '<span class="muted">ไม่พบตัวแปรที่ไหลข้าม request</span>';
}

// ── exports & replay ─────────────────────────────────────────────────
function exportHref(fmt, seq) {
  const q = `?redacted=${redacted()}` + (seq ? `&seq=${seq}` : "");
  return `/api/bundles/${current}/export/${fmt}${q}`;
}
function renderExports() {
  const bar = $("#export-bar"); bar.innerHTML = "";
  const formats = [["curl", "cURL (ทุกตัว)"], ["python", "Python"], ["js", "JavaScript"],
    ["postman", "Postman"], ["openapi", "OpenAPI"], ["wiremock", "WireMock"],
    ["har", "HAR"], ["zip", "Bundle .zip"], ["catalog", "Catalog JSON"],
    ["playwright", "Playwright test"], ["playwright-ts", "Playwright TS"]];
  for (const [fmt, label] of formats) {
    const a = document.createElement("a");
    a.className = "btn ghost"; a.href = exportHref(fmt); a.textContent = label; a.download = "";
    bar.append(a);
  }
  const note = document.createElement("span"); note.className = "note";
  note.textContent = redacted()
    ? "Export ทั้งหมดถูก mask secret ให้แล้ว — แชร์ไฟล์เหล่านี้ได้อย่างปลอดภัย"
    : "กำลัง export แบบ raw (มี secret จริง) — ห้ามแชร์ไฟล์เหล่านี้";
  bar.append(note);
}

function renderReplay() {
  const area = $("#replay-area"); area.innerHTML = "";
  const isApiThis = replayInfo && replayInfo.bundle === current;
  const isWebThis = browserReplayInfo && browserReplayInfo.bundle === current;

  // Primary: real HTML web replay in a browser window (clickable, offline)
  const webBtn = document.createElement("button");
  webBtn.className = "btn " + (isWebThis ? "danger" : "primary");
  webBtn.textContent = isWebThis ? "■ ปิดเว็บ replay (HTML)" : "🌐 เปิดเว็บ replay (HTML)";
  webBtn.onclick = async () => {
    setBusy(webBtn, true, isWebThis ? "กำลังปิด…" : "กำลังเปิดเว็บ…");
    try {
      if (isWebThis) {
        await apiFetch(`/api/bundles/${current}/replay-browser/stop`, { method: "POST" });
        browserReplayInfo = null; renderReplay(); toast("ปิดเว็บ replay แล้ว");
      } else {
        const r = await (await apiFetch(`/api/bundles/${current}/replay-browser`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })).json();
        if (!r.url) { toast("เปิดเว็บ replay ไม่สำเร็จ: " + JSON.stringify(r)); return; }
        browserReplayInfo = { bundle: current, url: r.url };
        renderReplay(); toast("เปิดเว็บ replay ที่ " + r.url + " — คลิกหน้าเว็บได้เลย");
      }
    } finally { setBusy(webBtn, false); }
  };
  area.append(webBtn);

  // Play back the recorded clicks with a visible cursor in the replay window
  const playBtn = document.createElement("button");
  playBtn.className = "btn ghost";
  playBtn.textContent = "▶ เล่นคลิกตาม recording";
  playBtn.disabled = isWebThis;
  playBtn.title = isWebThis ? "ปิดเว็บ replay ก่อน แล้วค่อยเล่นคลิก" : "เปิดเว็บ replay แล้วเล่นคลิกที่บันทึกไว้ให้ดู (เคอร์เซอร์วิ่งตาม)";
  playBtn.onclick = async () => {
    setBusy(playBtn, true, "กำลังเล่นคลิก…");
    try {
      const r = await (await apiFetch(`/api/bundles/${current}/replay-browser`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ play_clicks: true, live_images: true, live_assets: true }) })).json();
      if (!r.url) { toast("เล่นคลิกไม่สำเร็จ: " + JSON.stringify(r)); return; }
      browserReplayInfo = { bundle: current, url: r.url };
      renderReplay(); toast("กำลังเล่นคลิกตาม recording ที่ " + r.url);
    } finally { setBusy(playBtn, false); }
  };
  area.append(playBtn);

  // Secondary: API-only mock server (JSON responses, no page rendering)
  const apiBtn = document.createElement("button");
  apiBtn.className = "btn ghost" + (isApiThis ? " danger" : "");
  apiBtn.textContent = isApiThis ? "■ หยุด API mock" : "API mock (JSON)";
  apiBtn.onclick = async () => {
    setBusy(apiBtn, true, isApiThis ? "กำลังหยุด…" : "กำลังเปิด…");
    try {
      if (isApiThis) {
        await apiFetch(`/api/bundles/${current}/replay/stop`, { method: "POST" });
        replayInfo = null; renderReplay(); toast("หยุด API mock แล้ว");
      } else {
        const r = await (await apiFetch(`/api/bundles/${current}/replay`, { method: "POST" })).json();
        if (!r.url) { toast("เปิด API mock ไม่สำเร็จ: " + JSON.stringify(r)); return; }
        replayInfo = { bundle: current, url: r.url, port: r.port };
        renderReplay(); toast("API mock เปิดที่ " + r.url);
      }
    } finally { setBusy(apiBtn, false); }
  };
  area.append(apiBtn);

  if (isWebThis) {
    const s = document.createElement("span"); s.className = "replay-url"; s.textContent = browserReplayInfo.url;
    area.append(s);
  }
  if (isApiThis) {
    const s = document.createElement("span"); s.className = "replay-url"; s.textContent = replayInfo.url;
    const copy = document.createElement("button"); copy.className = "btn ghost"; copy.textContent = "คัดลอก URL";
    copy.onclick = () => navigator.clipboard?.writeText(replayInfo.url).then(() => toast("คัดลอก URL แล้ว"));
    area.append(s, copy);
  }
  if (!isWebThis && !isApiThis) {
    const s = document.createElement("span"); s.className = "muted";
    s.textContent = "เว็บ replay = หน้าเว็บ HTML จริงจาก recording คลิกได้ · API mock = ตอบ JSON อย่างเดียว";
    area.append(s);
  }
}

// ── entries table + inspector ────────────────────────────────────────
function renderEntries() {
  const q = ($("#filter-input").value || "").toLowerCase();
  const kind = $("#kind-filter").value;
  const tb = $("#entries"); tb.innerHTML = "";
  let shown = 0;
  for (const e of allEntries) {
    if (templateSeqs && !templateSeqs.has(e.seq)) continue;
    if (kind && classifyEntry(e) !== kind) continue;
    const req = e.request || {}, resp = e.response || {};
    if (q && !(req.url || "").toLowerCase().includes(q)) continue;
    shown++;
    const tr = document.createElement("tr");
    tr.dataset.seq = e.seq;
    if (e.seq === selectedSeq) tr.className = "selected";
    tr.innerHTML = `<td>${e.seq}</td><td><span class="${methodClass(req.method)}">${esc(req.method || "")}</span></td><td class="url-cell"></td><td class="${statusClass(resp.status)}">${esc(resp.status ?? "")}</td><td><span class="tag tag-${kindTag(e)}">${kindTag(e)}</span></td>`;
    tr.querySelector(".url-cell").textContent = req.url || "";
    tr.title = req.url || "";
    tr.onclick = () => openEntry(e.seq);
    tb.append(tr);
  }
  if (!shown) tb.innerHTML = '<tr><td colspan="5" class="muted">ไม่มีรายการตรงเงื่อนไข</td></tr>';
}

function headersTable(headers) {
  const wrap = document.createElement("div"); wrap.className = "table-wrap";
  const t = document.createElement("table"); t.className = "headers-table";
  t.innerHTML = "<thead><tr><th>Header</th><th>Value</th></tr></thead>";
  const body = document.createElement("tbody");
  for (const h of (headers || [])) {
    const tr = document.createElement("tr");
    const td1 = document.createElement("td"); td1.textContent = h.name;
    const td2 = document.createElement("td"); td2.className = "mono"; td2.textContent = h.value;
    tr.append(td1, td2); body.append(tr);
  }
  t.append(body); wrap.append(t);
  return wrap;
}

function bodyBlock(text, exists) {
  const pre = document.createElement("pre");
  const pretty = prettyBody(text);
  if (pretty != null) pre.textContent = pretty;
  else pre.textContent = exists ? "(binary หรือไม่มี body ให้แสดง — ดู blob ในตัว bundle)" : "(ไม่มี body)";
  return pre;
}

async function openEntry(seq) {
  selectedSeq = seq;
  document.querySelectorAll("#entries tr[data-seq]").forEach(tr =>
    tr.classList.toggle("selected", Number(tr.dataset.seq) === seq));
  const e = await (await apiFetch(`/api/bundles/${current}/entries/${seq}?redacted=${redacted()}`)).json();
  renderInspector(e);
  const dl = $("#download-curl");
  dl.href = exportHref("curl", seq); dl.hidden = false;
  $("#copy-curl").disabled = false;
}

function renderInspector(e) {
  const box = $("#inspector"); box.innerHTML = "";
  const req = e.request || {}, resp = e.response || {}, content = resp.content || {};
  const pd = req.postData || {};
  const head = document.createElement("div");
  head.innerHTML = `<span class="${methodClass(req.method)}">${esc(req.method || "")}</span> <span class="mono">${esc(req.url || "")}</span>`;
  box.append(head);
  const tabs = document.createElement("div"); tabs.className = "tabs";
  const pane = document.createElement("div");
  const render = (which) => {
    pane.innerHTML = "";
    if (which === "request") {
      const qs = req.queryString || [];
      if (qs.length) {
        const p = document.createElement("p"); p.className = "kv";
        p.innerHTML = `<b>query:</b> ` + qs.map(q => `<span class="mono">${esc(q.name)}=${esc(q.value)}</span>`).join(" · ");
        pane.append(p);
      }
      pane.append(headersTable(req.headers));
      const h = document.createElement("div"); h.className = "kv"; h.innerHTML = `<b>body</b> <span class="muted">${esc(pd.mimeType || "")}</span>`;
      pane.append(h, bodyBlock(e.request_body, !!(pd.mimeType || pd.text)));
    } else if (which === "response") {
      const p = document.createElement("p"); p.className = "kv";
      p.innerHTML = `<b>status:</b> <span class="${statusClass(resp.status)}">${esc(resp.status ?? "")}</span> <b>type:</b> ${esc(content.mimeType || "")} <b>size:</b> ${esc(content.size ?? "")}${e.truncated ? ' <b style="color:var(--warn)">(truncated)</b>' : ""}`;
      pane.append(p, headersTable(resp.headers));
      pane.append(bodyBlock(e.response_body, !!(content.mimeType || content.size)));
    } else {
      const pre = document.createElement("pre");
      pre.textContent = JSON.stringify(e, null, 2);
      pane.append(pre);
    }
  };
  for (const label of ["request", "response", "raw"]) {
    const b = document.createElement("button");
    b.className = "tab" + (label === "request" ? " active" : ""); b.textContent = label;
    b.onclick = () => {
      tabs.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
      b.classList.add("active"); render(label);
    };
    tabs.append(b);
  }
  box.append(tabs, pane);
  render("request");
}

// ── record panel ─────────────────────────────────────────────────────
// Render an agent's final_result (markdown-ish, often with tables and
// percent-encoded Thai URLs) into a readable card. Input is escaped
// first — agent output is untrusted page/model text.
function escHtml(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function decPart(s) { try { return decodeURIComponent(s); } catch (_) { return s; } }
function inlineMd(s) {
  const linkHtml = (txt, url) => {
    const href = url.replace(/&amp;/g, "&");
    let label = decPart(txt.replace(/&amp;/g, "&"));
    if (/^https?:\/\//.test(label)) {
      try { const u = new URL(label); label = u.hostname + decPart(u.pathname); } catch (_) {}
    }
    if (label.length > 70) label = label.slice(0, 70) + "…";
    return `<a href="${href}" target="_blank" rel="noopener noreferrer">${escHtml(label)}</a>`;
  };
  let t = escHtml(s);
  // Stash markdown links first so the bare-URL pass cannot re-match
  // the hrefs we just generated (which would nest anchors).
  const stash = [];
  t = t.replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, (m, txt, url) => {
    stash.push(linkHtml(txt, url));
    return `\u0001${stash.length - 1}\u0002`;
  });
  t = t.replace(/(https?:\/\/[^\s<]+)/g, (m, u) => linkHtml(u, u));
  t = t.replace(/\u0001(\d+)\u0002/g, (m, i) => stash[Number(i)]);
  t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
  return t;
}
function renderAgentResult(res) {
  const el = $("#agent-result");
  if (!el || !res) return;
  const md = String(res.final_result || res.error || "").replace(/<br\s*\/?>/gi, "\n");
  const lines = md.split(/\r?\n/);
  let html = "", inTable = false, inList = false;
  const closeTable = () => { if (inTable) { html += "</tbody></table>"; inTable = false; } };
  const closeList = () => { if (inList) { html += "</ul>"; inList = false; } };
  for (const raw of lines) {
    const line = raw.trim();
    if (line.includes("-") && /^(\|?[\s:|-]+\|?)$/.test(line)) continue;
    if (line.startsWith("|") && line.endsWith("|") && line.length > 2) {
      closeList();
      const cells = line.slice(1, -1).split("|").map(c => c.trim());
      if (!inTable) { html += '<table class="agent-table"><tbody>'; inTable = true; }
      html += "<tr>" + cells.map(c => `<td>${inlineMd(c)}</td>`).join("") + "</tr>";
      continue;
    }
    closeTable();
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      closeList();
      const lvl = Math.min(h[1].length + 2, 6);
      html += `<h${lvl}>${inlineMd(h[2])}</h${lvl}>`;
      continue;
    }
    const li = line.match(/^[-*•]\s+(.*)$/) || line.match(/^\d+[.)]\s+(.*)$/);
    if (li) {
      if (!inList) { html += "<ul>"; inList = true; }
      html += `<li>${inlineMd(li[1])}</li>`;
      continue;
    }
    closeList();
    if (line) html += `<p>${inlineMd(line)}</p>`;
  }
  closeTable(); closeList();
  const head = res.error
    ? `✗ ไม่สำเร็จ: ${escHtml(String(res.error).slice(0, 160))}`
    : (res.successful ? "✓ สำเร็จ" : "เสร็จสิ้น (agent ตัดสินว่าไม่สำเร็จ)");
  const sessNote = res.resumed ? " · ต่อจากเซสชันเดิม" : "";
  el.innerHTML = `<div class="agent-result-head">${head}${res.steps ? ` · ${res.steps} ขั้น` : ""}${sessNote}</div>` + html;
  el.hidden = false;
}

// ── settings tab: OpenCode Go model presets ──────────────────────────
function fmtPrice(v) {
  if (v === null || v === undefined || isNaN(Number(v))) return "—";
  const n = Number(v);
  if (n === 0) return "ฟรี";
  return "$" + n.toFixed(2);
}
function fmtContext(v) {
  const n = Number(v || 0);
  if (!n) return "—";
  if (n >= 1e6) return (Math.round(n / 1e5) / 10).toString().replace(/\.0$/, "") + "M";
  return Math.round(n / 1000) + "K";
}
function sourceLabel(src) {
  return src === "settings" ? "ตั้งค่าในแท็บนี้" : src === "env" ? "จาก env" : "ค่าเริ่มต้น";
}
function settingsModelList() {
  if (settingsModels && Array.isArray(settingsModels.models) && settingsModels.models.length) {
    return settingsModels.models;
  }
  return (settingsData && Array.isArray(settingsData.presets)) ? settingsData.presets : [];
}
function renderModelCards() {
  const grid = $("#model-presets");
  if (!grid) return;
  const list = settingsModelList();
  if (!list.length) {
    grid.innerHTML = '<p class="muted">ยังไม่มีรายการโมเดล</p>';
    return;
  }
  const d = settingsData || {};
  grid.innerHTML = "";
  list.forEach(m => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.dataset.model = m.id;
    const inuse = (d.provider === "opencode-go" || d.provider === "opencode") && m.id === d.effective_model;
    const saved = d.selected_model === m.id;
    btn.className = "model-card" + (inuse ? " inuse" : "") + (settingsSaving ? " saving" : "");
    btn.title = "คลิกเพื่อใช้โมเดลนี้กับ AI Agent";
    const badges = [];
    if (m.recommended) badges.push('<span class="badge rec">แนะนำ</span>');
    if (inuse) badges.push(`<span class="badge good">ใช้อยู่${d.effective_source === "default" ? " (ค่าเริ่มต้น)" : ""}</span>`);
    if (saved && !inuse) badges.push('<span class="badge">บันทึกไว้</span>');
    const pin = Number(m.price_in || 0);
    const priceCls = pin >= 1 ? "price expensive" : "price";
    btn.innerHTML =
      `<div class="model-head"><span class="model-radio"></span>` +
      `<span class="model-name">${esc(m.name || m.id)}</span>` +
      `<span class="model-id">${esc(m.id)}</span>${badges.join("")}</div>` +
      `<div class="model-desc">${esc(m.description || "")}</div>` +
      `<div class="model-meta"><span class="${priceCls}">เข้า ${fmtPrice(m.price_in)} · ออก ${fmtPrice(m.price_out)} / 1M</span>` +
      `<span>context ${fmtContext(m.context)}</span><span>ดูภาพได้</span></div>`;
    grid.appendChild(btn);
  });
}
function renderSettings() {
  const d = settingsData;
  if (!d) return;
  const provEl = $("#settings-provider"), effEl = $("#settings-effective"),
        srcEl = $("#settings-source"), noteEl = $("#settings-note"),
        resetEl = $("#settings-reset");
  if (provEl) provEl.textContent = d.provider || "—";
  if (effEl) effEl.textContent = d.effective_model || "—";
  if (srcEl) {
    srcEl.textContent = sourceLabel(d.effective_source);
    srcEl.className = "badge " + (d.effective_source === "settings" ? "good" : d.effective_source === "env" ? "rec" : "");
  }
  const notes = [];
  if (!(d.provider === "opencode-go" || d.provider === "opencode")) {
    notes.push(`เซิร์ฟเวอร์ตอนนี้ใช้ provider "${d.provider}" — preset นี้จะมีผลเมื่อรันด้วย RW_AGENT_PROVIDER=opencode-go หรือ opencode`);
  } else if (d.effective_source === "env") {
    notes.push("ตอนนี้กำลังใช้โมเดลจาก RW_LLM_MODEL ของเซิร์ฟเวอร์ — เลือก preset ด้านล่างเพื่อ override");
  } else if (d.provider === "opencode") {
    notes.push("โหมด OpenCode Zen (ฟรี): ใช้บัญชี OpenCode ที่ login ไว้ในเครื่องนี้ และมีโควตาฟรีจำกัด");
  }
  if (noteEl) noteEl.textContent = notes.join(" · ");
  if (resetEl) resetEl.disabled = !d.selected_model || settingsSaving;
  const hintEl = $("#settings-hint");
  if (hintEl) hintEl.textContent = "ราคาเป็น USD ต่อ 1M token · เลือก preset แล้วใช้กับ AI Agent งานถัดไปทันที ไม่ต้อง restart";
  const mh = $("#agent-model-hint");
  if (mh && d.effective_model) mh.textContent = `โมเดล: ${d.effective_model} · เปลี่ยนได้ในแท็บ “ตั้งค่า”`;
  renderModelCards();
}
async function loadSettings() {
  try {
    const r = await apiFetch("/api/settings");
    if (!r.ok) return;
    settingsData = await r.json();
    renderSettings();
  } catch (_) {}
}
async function loadSettingsModels(force = false) {
  if (settingsModelsLoaded && !force) return;
  const grid = $("#model-presets");
  if (grid && !grid.querySelector(".model-card")) {
    grid.innerHTML = Array.from({ length: 6 }, () =>
      '<div class="skeleton" style="height:112px;border-radius:10px"></div>').join("");
  }
  const btn = $("#settings-refresh");
  if (force && btn) setBusy(btn, true, "กำลังดึง…");
  try {
    const r = await apiFetch("/api/settings/models" + (force ? "?refresh=1" : ""));
    if (!r.ok) throw new Error("HTTP " + r.status);
    settingsModels = await r.json();
    settingsModelsLoaded = true;
    const srcEl = $("#settings-models-source");
    if (srcEl) {
      srcEl.textContent = settingsModels.source === "live"
        ? "รายการสดจาก OpenCode Go"
        : "รายการ preset ในตัว (ดึงจากเน็ตไม่ได้)";
      srcEl.title = settingsModels.error || "";
    }
    renderModelCards();
  } catch (_) {
    const srcEl = $("#settings-models-source");
    if (srcEl) srcEl.textContent = "โหลดรายการโมเดลไม่สำเร็จ";
    if (!settingsData) await loadSettings();
    renderModelCards();
    if (force) toast("ดึงรายการโมเดลไม่สำเร็จ");
  } finally {
    if (force && btn) setBusy(btn, false);
  }
}
async function saveModel(model) {
  if (settingsSaving) return;
  settingsSaving = true;
  renderModelCards();
  if ($("#settings-reset")) $("#settings-reset").disabled = true;
  try {
    const r = await apiFetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: model || "" }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("บันทึกไม่สำเร็จ: " + (d.detail || r.status)); return; }
    settingsData = d;
    if (settingsModels && Array.isArray(settingsModels.models)) {
      settingsData.presets = settingsModels.models;
    }
    toast(model ? `ใช้โมเดล ${model} กับงานถัดไปแล้ว` : "รีเซ็ตเป็นค่าเริ่มต้นของเซิร์ฟเวอร์แล้ว");
  } catch (err) {
    toast("บันทึกไม่สำเร็จ: " + err);
  } finally {
    settingsSaving = false;
    renderSettings();
  }
}

async function pollStatus() {
  try {
    const s = await (await fetch("/api/record/status")).json();
    const pill = $("#status-pill"), txt = $("#status-text");
    const startBtn = $("#start"), stopBtn = $("#stop");
    const startBusy = startBtn.classList.contains("busy");
    const stopBusy = stopBtn.classList.contains("busy");
    recordingRunning = !!s.running;
    // While a recording is running, the resume button must act as stop.
    const resumeBtn = $("#resume-btn");
    if (resumeBtn && !resumeBtn.classList.contains("busy")) {
      if (s.running) {
        resumeBtn.textContent = "■ หยุดบันทึก";
        resumeBtn.classList.add("danger"); resumeBtn.classList.remove("primary");
        resumeBtn.title = "หยุดการบันทึกที่กำลังรันอยู่";
      } else {
        resumeBtn.textContent = "▶ บันทึกต่อ";
        resumeBtn.classList.add("primary"); resumeBtn.classList.remove("danger");
        resumeBtn.title = "";
      }
    }
    // Sync scan panel with the server's scan state.
    const scanStartBtn = $("#scan-start"), scanStopBtn = $("#scan-stop"), scanStatus = $("#scan-status");
    if (scanStartBtn && scanStopBtn) {
      const scanBusy = scanStartBtn.classList.contains("busy") || scanStopBtn.classList.contains("busy");
      if (!scanBusy) {
        scanStartBtn.disabled = !!s.scan_running;
        scanStopBtn.disabled = !s.scan_running;
      }
      if (scanStatus) {
        scanStatus.textContent = s.scan_running
          ? `กำลังสแกน ${s.scan_url || ""} — เสร็จแล้ว ${s.scan_pages || 0} หน้า`
          : (s.scan_pages
            ? `สแกนล่าสุด: ${s.scan_pages} หน้า (ไฟล์แยกอยู่ใน Recordings)`
            : "สแกนทีละหน้าเป็นไฟล์แยกใน Recordings — กดเล่นซ้ำทีละหน้าได้เลย");
      }
      if (!s.scan_running && scanWasRunning) loadBundles();
      scanWasRunning = !!s.scan_running;
    }
    // Sync AI agent panel (browser-use run state + live log tail).
    const agentStartBtn = $("#agent-start"), agentStopBtn = $("#agent-stop"),
          agentNewBtn = $("#agent-new"), agentSessionEl = $("#agent-session-info"),
          agentStatus = $("#agent-status"), agentLogEl = $("#agent-log");
    if (agentStartBtn && agentStopBtn) {
      const asess = s.agent_session || { exists: false };
      agentSessionInfo = asess;
      if (agentSessionEl) {
        if (asess.exists) {
          const when = asess.updated_at
            ? new Date(asess.updated_at).toLocaleString("th-TH", { dateStyle: "short", timeStyle: "short" })
            : "";
          const sessRunning = !!(asess.in_progress && s.agent_running);
          const sessInterrupted = !!(asess.in_progress && !s.agent_running);
          const head = sessRunning
            ? `⏳ กำลังทำงาน — บันทึกเซสชันระหว่างดำเนินการ (${asess.turns || 0} งานที่จบ)`
            : sessInterrupted
              ? `⏸ หยุด/ค้างกลางคัน — บันทึกเซสชันไว้แล้ว (${asess.turns || 0} งานที่จบ)`
              : `💾 บันทึกเซสชันไว้แล้ว: ${asess.turns || 1} งาน`;
          agentSessionEl.textContent =
            head +
            (when ? ` · ${(sessRunning || sessInterrupted) ? "เริ่ม" : "อัปเดต"} ${when}` : "") +
            (asess.has_browser_state ? " · คุกกี้/localStorage บันทึกไว้" : "") +
            (asess.last_task ? ` · ${sessRunning ? "กำลังทำ" : sessInterrupted ? "ค้างที่" : "ล่าสุด"}: ${String(asess.last_task).slice(0, 80)}` : "");
          agentSessionEl.classList.add("saved");
          agentSessionEl.classList.toggle("pending", sessRunning || sessInterrupted);
        } else {
          agentSessionEl.textContent = "💾 ยังไม่มีเซสชันที่บันทึกไว้ — งานแรกจะเริ่มเซสชันใหม่";
          agentSessionEl.classList.remove("saved", "pending");
        }
      }
      const agentBusy = agentStartBtn.classList.contains("busy") || agentStopBtn.classList.contains("busy");
      if (!agentBusy) {
        agentStartBtn.disabled = !!s.agent_running;
        agentStopBtn.disabled = !s.agent_running;
        agentStartBtn.textContent = asess.exists ? "▶ ทำต่อในเซสชันล่าสุด" : "▶ เริ่มงาน";
        agentStartBtn.title = asess.exists
          ? "ทำงานต่อจากบทสนทนาและ session เว็บที่บันทึกไว้"
          : "เริ่มงานในเซสชันใหม่";
      }
      if (agentNewBtn && !agentNewBtn.classList.contains("busy")) {
        agentNewBtn.disabled = !asess.exists || !!s.agent_running;
      }
      if (agentStatus) {
        if (s.agent_running) {
          agentStatus.textContent = `กำลังทำงาน: ${(s.agent_task || "").slice(0, 60)}`;
        } else if (s.agent_result) {
          agentStatus.textContent = s.agent_result.error
            ? `งานล่าสุดไม่สำเร็จ: ${String(s.agent_result.error).slice(0, 120)}`
            : `งานล่าสุดเสร็จ: ${String(s.agent_result.final_result || "ไม่มีข้อความสรุป").slice(0, 120)}`;
        }
      }
      const modelHint = $("#agent-model-hint");
      if (modelHint && s.agent_model) {
        modelHint.textContent = `โมเดล: ${s.agent_model} · เปลี่ยนได้ในแท็บ “ตั้งค่า”`;
      }
      const tail = s.agent_log_tail || "";
      if (agentLogEl && tail && tail !== lastAgentLog) {
        agentLogEl.hidden = false;
        agentLogEl.textContent = tail;
        agentLogEl.scrollTop = agentLogEl.scrollHeight;
        lastAgentLog = tail;
      }
      const ares = s.agent_result;
      const sig = ares ? `${s.agent_id || ""}|${ares.steps || 0}|${(ares.final_result || "").length}|${ares.error || ""}` : "";
      if (ares && sig !== lastAgentResultSig) {
        renderAgentResult(ares);
        lastAgentResultSig = sig;
      }
      if (!ares && lastAgentResultSig) {
        const rel = $("#agent-result");
        if (rel) rel.hidden = true;
        lastAgentResultSig = "";
      }
      if (agentWasRunning && !s.agent_running) loadBundles(); // refresh agent entries in sidebar
      agentWasRunning = !!s.agent_running;
    }
    if (s.running) {
      pill.classList.add("running"); pill.classList.remove("idle");
      txt.textContent = `กำลังบันทึก ${s.id || ""}`;
      if (!startBusy) startBtn.disabled = true;
      if (!stopBusy) stopBtn.disabled = false;
    } else {
      const was = pill.classList.contains("running");
      pill.classList.remove("running"); pill.classList.add("idle");
      txt.textContent = "พร้อมบันทึก";
      if (!startBusy) startBtn.disabled = false;
      if (!stopBusy) stopBtn.disabled = true;
      if (was) { toast("โปรเซสบันทึกหยุดแล้ว — โหลดรายการใหม่"); loadBundles(); }
    }
    // Sync the mock-replay button with the server's actual replay state
    // (it survives page reloads; a stale local state would show wrong).
    if (s.replay_running && s.replay_port) {
      const url = `http://127.0.0.1:${s.replay_port}`;
      if (!replayInfo || replayInfo.url !== url) {
        replayInfo = { bundle: s.replay_bundle || current, url, port: s.replay_port };
        renderReplay();
      }
    } else if (replayInfo) {
      replayInfo = null;
      renderReplay();
    }
    if (s.browser_replay_running && s.browser_replay_bundle) {
      if (!browserReplayInfo || browserReplayInfo.bundle !== s.browser_replay_bundle
          || browserReplayInfo.url !== s.browser_replay_url) {
        browserReplayInfo = { bundle: s.browser_replay_bundle, url: s.browser_replay_url };
        renderReplay();
      }
    } else if (browserReplayInfo) {
      browserReplayInfo = null;
      renderReplay();
    }
  } catch (_) { /* server down: keep UI as-is */ }
}

function syncRecordModeHints() {
  const m = $("#record-mode").value;
  $("#cdp-hint").hidden = m !== "cdp";
  $("#mitm-hint").hidden = m !== "mitm";
}
$("#record-mode").addEventListener("change", syncRecordModeHints);
syncRecordModeHints();
$("#start").onclick = async () => {
  const url = $("#url").value.trim();
  const mode = $("#record-mode").value;
  if (!url && mode !== "cdp") { toast("ใส่ URL ก่อน หรือเลือกโหมด CDP"); return; }
  const btn = $("#start");
  setBusy(btn, true, "กำลังเริ่ม…");
  try {
    const r = await apiFetch("/api/record/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url, mode, click_mode: $("#click-mode").checked }) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("เริ่มบันทึกไม่สำเร็จ: " + JSON.stringify(d)); return; }
    toast(`กำลังบันทึก ${d.id} — ทำ flow ในหน้าต่างเบราว์เซอร์`);
  } finally { setBusy(btn, false); pollStatus(); }
};
async function stopRecording(btn) {
  const b = btn || $("#stop");
  setBusy(b, true, "กำลังหยุด…");
  try {
    await apiFetch("/api/record/stop", { method: "POST" });
    toast("หยุดบันทึกแล้ว");
  } finally { setBusy(b, false); pollStatus(); loadBundles(); }
}
$("#stop").onclick = () => stopRecording($("#stop"));

async function resumeRecording(id, mode, clickMode) {
  const btn = $("#resume-btn");
  setBusy(btn, true, "กำลังบันทึกต่อ…");
  try {
    const r = await apiFetch("/api/record/resume", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id, mode: mode || "mitm", click_mode: !!clickMode }) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("บันทึกต่อไม่สำเร็จ: " + JSON.stringify(d)); return; }
    toast(`กำลังบันทึกต่อ ${d.id} (${d.mode}) — ทำ flow ในหน้าต่าง Chrome ที่เปิดให้`);
  } finally { setBusy(btn, false); pollStatus(); }
}
$("#resume-btn").onclick = () => {
  if (recordingRunning) { stopRecording($("#resume-btn")); return; }
  if (current) resumeRecording(current, $("#resume-mode").value, $("#resume-click-mode").checked);
};
$("#scan-start").onclick = async () => {
  const url = $("#scan-url").value.trim();
  if (!url) { toast("ใส่ URL ที่ต้องการสแกนก่อน"); return; }
  const btn = $("#scan-start");
  setBusy(btn, true, "กำลังเริ่ม…");
  try {
    const r = await apiFetch("/api/record/scan", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        max_pages: parseInt($("#scan-max-pages").value || "20", 10),
        max_depth: parseInt($("#scan-max-depth").value || "2", 10),
        headed: $("#scan-headed").checked,
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("เริ่มสแกนไม่สำเร็จ: " + JSON.stringify(d)); return; }
    toast(`กำลังสแกน ${url} — แต่ละหน้าจะโผล่ใน Recordings`);
  } finally { setBusy(btn, false); pollStatus(); }
};
$("#scan-stop").onclick = async () => {
  const btn = $("#scan-stop");
  setBusy(btn, true, "กำลังหยุด…");
  try {
    await apiFetch("/api/record/scan/stop", { method: "POST" });
    toast("หยุดสแกนแล้ว");
  } finally { setBusy(btn, false); pollStatus(); loadBundles(); }
};
async function startAgent(btn, sessionMode) {
  const task = $("#agent-task").value.trim();
  if (!task) { toast("พิมพ์งานที่ให้ agent ทำก่อน"); return; }
  setBusy(btn, true, "กำลังเริ่ม…");
  try {
    const r = await apiFetch("/api/agent/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url: $("#agent-url").value.trim(), task,
        max_steps: parseInt($("#agent-max-steps").value || "50", 10),
        headed: $("#agent-headed").checked,
        session: sessionMode,
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("เริ่ม agent ไม่สำเร็จ: " + JSON.stringify(d)); return; }
    toast(sessionMode === "continue"
      ? "Agent กำลังทำงานต่อในเซสชันล่าสุด — ดูความคืบหน้าด้านล่าง"
      : "Agent กำลังเริ่มเซสชันใหม่ — ดูความคืบหน้าด้านล่าง");
  } finally { setBusy(btn, false); pollStatus(); }
}
$("#agent-start").onclick = () => startAgent(
  $("#agent-start"),
  (agentSessionInfo && agentSessionInfo.exists) ? "continue" : "new");
$("#agent-new").onclick = () => startAgent($("#agent-new"), "new");
$("#agent-stop").onclick = async () => {
  const btn = $("#agent-stop");
  setBusy(btn, true, "กำลังหยุด…");
  try {
    await apiFetch("/api/agent/stop", { method: "POST" });
    toast("หยุด agent แล้ว");
  } finally { setBusy(btn, false); pollStatus(); }
};
const bundleFilterSel = $("#bundle-filter");
if (bundleFilterSel) {
  try {
    const savedFilter = localStorage.getItem("rw-bundle-filter");
    if (savedFilter) bundleFilterSel.value = savedFilter;
  } catch (_) {}
  bundleFilterSel.addEventListener("change", () => {
    try { localStorage.setItem("rw-bundle-filter", bundleFilterSel.value); } catch (_) {}
    loadBundles();
  });
}
$("#refresh").onclick = loadBundles;
const modelPresetsEl = $("#model-presets");
if (modelPresetsEl) modelPresetsEl.addEventListener("click", (e) => {
  const card = e.target.closest(".model-card");
  if (!card || settingsSaving) return;
  const id = card.dataset.model;
  if (settingsData && settingsData.selected_model === id) return;
  saveModel(id);
});
const settingsRefreshBtn = $("#settings-refresh");
if (settingsRefreshBtn) settingsRefreshBtn.onclick = () => loadSettingsModels(true);
const settingsResetBtn = $("#settings-reset");
if (settingsResetBtn) settingsResetBtn.onclick = () => saveModel("");
$("#import-file").addEventListener("change", async (e) => {
  const f = e.target.files[0]; if (!f) return;
  const fd = new FormData(); fd.append("file", f);
  setBusy($("#refresh"), true);
  try {
    const r = await apiFetch("/api/bundles/import", { method: "POST", body: fd });
    toast(r.ok ? "นำเข้า bundle สำเร็จ" : "นำเข้าไม่สำเร็จ: " + (await r.text()));
  } finally { setBusy($("#refresh"), false); }
  loadBundles();
});

// ── detail wiring ────────────────────────────────────────────────────
$("#filter-input").addEventListener("input", renderEntries);
$("#kind-filter").addEventListener("change", renderEntries);
$("#active-template-chip").addEventListener("click", () => {
  templateSeqs = null; $("#active-template-chip").hidden = true; renderEntries();
});
$("#raw-toggle").addEventListener("change", async (e) => {
  $("#raw-warning").hidden = !e.target.checked;
  if (current) { await loadEntries(); renderExports(); if (selectedSeq) openEntry(selectedSeq); }
});
$("#copy-curl").onclick = async () => {
  if (!selectedSeq) return;
  const btn = $("#copy-curl");
  setBusy(btn, true, "กำลังคัดลอก…");
  try {
    const text = await (await apiFetch(exportHref("curl", selectedSeq))).text();
    if (navigator.clipboard) { await navigator.clipboard.writeText(text); toast("คัดลอก cURL แล้ว"); }
    else toast("เบราว์เซอร์นี้ไม่รองรับ clipboard — ใช้ปุ่มดาวน์โหลด .sh แทน");
  } finally { setBusy(btn, false); }
};
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)) {
    e.preventDefault(); $("#filter-input").focus();
  }
});

setInterval(pollStatus, 3000);
pollStatus();
loadBundles();
