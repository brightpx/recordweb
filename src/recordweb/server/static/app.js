const $ = (s) => document.querySelector(s);
let current = null, allEntries = [], catalogData = null;
let selectedSeq = null, templateSeqs = null, templateLabel = "";
let replayInfo = null; // {bundle, url, port} synced from server status
let browserReplayInfo = null; // {bundle, url} HTML web replay, synced from server status
let recordingRunning = false; // synced from server status; drives resume/stop button
let scanWasRunning = false; // for scan-finished transition (reload bundle list)
let agentWasRunning = false, lastAgentLog = "", lastAgentResultSig = "", lastReplayLog = "";
let agentSessionInfo = { exists: false }; // saved AI session metadata from status
let viewingRunId = null; // agent run opened in the panel (null = live/latest)
let lastPipeline = null;
let selectedPipeStage = null;
function renderPipeDetail() {
  const el = $("#pipeline-detail");
  if (!el) return;
  const p = lastPipeline;
  if (!p || !selectedPipeStage) { el.hidden = true; el.textContent = ""; return; }
  const bg = p.background || "";
  const lines = {
    record: ["บันทึกขณะรัน", `ไฟล์บันทึก: ${p.recorded || "—"}`, `รอบ: ${p.run_id || "—"}`, `เริ่มไปป์ไลน์: ${p.started_at || "—"}`],
    generate: ["สร้างสคริปต์", `codegen (พร้อมใช้ทันที): ${p.recorded || "—"}`, `AI เขียนสคริปต์: ${p.ai_script || "ยังไม่ได้สร้าง"}`, `รอบสร้าง: ${p.attempts || 0}`],
    verify: ["ยืนยันสคริปต์", p.verified ? `ยืนยันแล้ว ✓ ${p.verified_at || ""}${p.level ? ` (${p.level})` : ""}` : bg === "verifying" ? "กำลังตรวจ locator และเล่น API ซ้ำเบื้องหลัง…" : bg === "repairing" ? "ยืนยันไม่ผ่าน กำลังซ่อม…" : bg === "queued" ? "รอยืนยันเบื้องหลัง…" : (p.error || "ยังไม่ยืนยัน")],
    repair: ["ซ่อมอัตโนมัติ", `ซ่อมไปแล้ว: ${p.repair_attempts || 0} รอบ`, bg === "repairing" ? "กำลังให้ AI แก้สคริปต์…" : p.verified ? ((p.repair_attempts || 0) > 0 ? "ซ่อมจนผ่าน ✓" : "ไม่ต้องซ่อม (ผ่านรอบแรก)") : (p.repair_attempts || 0) > 0 ? "ซ่อมครบแล้วยังไม่ผ่าน" : "ยังไม่ต้องซ่อม"],
    ready: ["พร้อมรัน", `ตัวหลักที่จะใช้: ${p.verified && p.recorded ? p.recorded : (p.ai_script || p.recorded || "—")}`, p.verified ? "ยืนยันแล้ว ✓ กดปุ่มขั้น 3 ได้เลย" : "กดปุ่มขั้น 3 เพื่อลองรัน หรือรอรอบยืนยันเบื้องหลังจนเสร็จ"],
  };
  el.textContent = (lines[selectedPipeStage] || []).join("\n");
  el.hidden = false;
}
document.addEventListener("click", (e) => {
  const node = e.target.closest ? e.target.closest(".pipe-node") : null;
  if (!node) return;
  const stage = node.dataset.stage;
  selectedPipeStage = selectedPipeStage === stage ? null : stage;
  document.querySelectorAll("#pipeline-steps .pipe-node").forEach((n) => {
    n.classList.toggle("selected", n.dataset.stage === selectedPipeStage);
  });
  renderPipeDetail();
});
let latestAgentRunId = null; // most recently started run (from status poll)
let agentRunningLive = false; // agent run in progress right now (from poll)
let recordingLiveId = null; // bundle being recorded right now (from poll)
let agentFormAuto = { url: "", task: "" }; // last auto-filled form values
let agentSessionFormSig = ""; // session signature last restored into the form
let agentTranscriptLoading = false;
let chatCollapsed = new Set(); // turn indexes whose reasoning the user folded
let agentTreeCollapsed = false; // sidebar: agent runs folded under the session
let chatExpanded = new Set(); // turn indexes the user unfolded explicitly
let chatTurnOpen = new Set(); // round indexes the user opened via the header
let chatTurnClosed = new Set(); // round indexes the user folded via the header
let chatRenderSig = ""; // signature of the last rendered transcript
let chatStickBottom = true; // user is at the bottom of the history box
let chatLastTurnCount = 0;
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
  if (name === "agent") { loadAgentTranscript(); loadEvidence(); }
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

// Restore the agent form (starting URL + task) from the saved session (or
// from a viewed run). Never overwrites text the user typed themselves:
// a field is only auto-filled when empty or still holding the last
// auto-filled value, unless force is set (explicit session/run click).
function sessionFormSig(asess) {
  return asess && asess.exists
    ? `${asess.updated_at || ""}|${asess.last_url || ""}|${asess.last_task || ""}`
    : "";
}
function autoFillAgentForm(url, task, force) {
  const urlEl = $("#agent-url"), taskEl = $("#agent-task");
  if (urlEl && url && (force || !urlEl.value.trim() || urlEl.value === agentFormAuto.url)) {
    urlEl.value = url;
    agentFormAuto.url = url;
  }
  if (taskEl && task && (force || !taskEl.value.trim() || taskEl.value === agentFormAuto.task)) {
    taskEl.value = task;
    agentFormAuto.task = task;
  }
}

// Highlight which sidebar entry is the live session / currently running /
// currently being viewed. There is ONE persistent AI session (continued
// across runs); agent runs are its history entries.
function syncSidebarHighlights() {
  // Fallback for "latest run": after a server restart the in-memory
  // agent_id is gone, so use the newest run item (backend lists runs
  // newest-first) instead of highlighting nothing.
  const firstRun = document.querySelector(
    '.bundle-item[data-origin="agent"][data-session-id^="run-"]');
  const liveRunId = latestAgentRunId
    || (firstRun ? firstRun.dataset.sessionId : null);
  document.querySelectorAll(".bundle-item").forEach(el => {
    const id = el.dataset.sessionId || "";
    if (el.dataset.origin === "agent") {
      if (id === "agent-session") {
        el.classList.add("current-session");
        el.classList.toggle("running", !!agentRunningLive);
      } else {
        el.classList.toggle("running", !!agentRunningLive && id === liveRunId);
        el.classList.toggle("active", id === (viewingRunId || liveRunId));
      }
    } else if (recordingLiveId) {
      el.classList.toggle("running", id === recordingLiveId);
    }
  });
}

async function viewAgentRun(id) {
  viewingRunId = id;
  const banner = $("#agent-viewing-run"), txt = $("#agent-viewing-text");
  if (txt) txt.textContent = `👁 กำลังดูประวัติงาน ${id} — ไม่ใช่งานล่าสุดที่กำลังทำอยู่`;
  if (banner) banner.hidden = false;
  syncSidebarHighlights();
  try {
    const r = await apiFetch(`/api/agent-runs/${encodeURIComponent(id)}`);
    if (!r.ok) { toast("เปิดงานนี้ไม่สำเร็จ: " + (await r.text())); return; }
    const d = await r.json();
    if (viewingRunId !== id) return; // user switched away meanwhile
    renderAgentResult(d);
    loadEvidence();
    autoFillAgentForm(d.url, d.task, true);
    lastAgentResultSig = `view:${id}`;
    const logEl = $("#agent-log");
    if (logEl) {
      if (d.log_tail) {
        logEl.hidden = false;
        logEl.textContent = d.log_tail;
        logEl.scrollTop = logEl.scrollHeight;
        lastAgentLog = d.log_tail;
      } else if (!agentRunningLive) {
        logEl.hidden = true;
      }
    }
    const st = $("#agent-status");
    if (st) st.textContent = d.error
      ? `งาน ${id} ไม่สำเร็จ: ${String(d.error).slice(0, 120)}`
      : `กำลังดูประวัติงาน ${id}`;
  } catch (_) { toast("เปิดงานนี้ไม่สำเร็จ"); }
}

function showLiveAgentView() {
  viewingRunId = null;
  const banner = $("#agent-viewing-run");
  if (banner) banner.hidden = true;
  const rel = $("#agent-result");
  if (rel) rel.hidden = true;
  lastAgentResultSig = "";
  lastAgentLog = "";
  if (agentSessionInfo && agentSessionInfo.exists) {
    // Chat-style composer: restore the continue-point URL, start the task
    // box empty (history above shows what was ordered before).
    autoFillAgentForm(agentSessionInfo.last_url, null, true);
    const taskEl = $("#agent-task");
    if (taskEl) { taskEl.value = ""; agentFormAuto.task = ""; }
    agentSessionFormSig = sessionFormSig(agentSessionInfo);
  }
  loadAgentTranscript();
  syncSidebarHighlights();
  pollStatus();
}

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
    ul.classList.toggle("tree-collapsed", agentTreeCollapsed);
    shown.forEach((b, idx) => {
      const li = document.createElement("li");
      const origin = sessionOrigin(b);
      const isBundle = !b.kind || b.kind === "bundle";
      const isAgentRun = b.kind === "agent-run";
      const nextItem = shown[idx + 1];
      li.className = "bundle-item"
        + (isBundle && b.id === current ? " active" : "")
        + (b.kind === "agent-session" ? " current-session" : "")
        + (isAgentRun ? " tree-child" : "")
        + (isAgentRun && (!nextItem || nextItem.kind !== "agent-run") ? " tree-last" : "");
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
      if (b.kind === "agent-session") {
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "btn ghost tree-toggle";
        toggle.textContent = agentTreeCollapsed ? "▸" : "▾";
        toggle.title = "ยุบ/ขยายรอบการทำงานในเซสชันนี้";
        toggle.onclick = (ev) => {
          ev.stopPropagation();
          agentTreeCollapsed = !agentTreeCollapsed;
          ul.classList.toggle("tree-collapsed", agentTreeCollapsed);
          toggle.textContent = agentTreeCollapsed ? "▸" : "▾";
        };
        bidEl.prepend(toggle);
      }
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
          b.in_progress ? "⏸ ค้าง/กำลังทำ" : "เซสชันปัจจุบันที่บันทึกไว้",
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
        if (isBundle) {
          document.querySelectorAll(".bundle-item").forEach(el =>
            el.classList.toggle("active", el === li));
          openBundle(b.id);
        } else if (b.kind === "agent-session") {
          showLiveAgentView();
        } else if (b.kind === "agent-run") {
          viewAgentRun(b.id);
        }
      };
      // Per-card delete (two-step inline confirm on the button itself).
      // Bundles, the saved AI session, and past agent runs all get a delete
      // button; rename stays bundle-only (it edits the bundle id).
      const delBtn = document.createElement("button");
      delBtn.className = "btn ghost delete-btn"; delBtn.textContent = "🗑";
      delBtn.title = b.kind === "agent-session" ? "ลบเซสชัน AI ที่บันทึกไว้"
        : b.kind === "agent-run" ? "ลบประวัติงาน AI นี้" : "ลบบันเดิลนี้";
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
          const delUrl = b.kind === "agent-session" ? "/api/agent-session"
            : b.kind === "agent-run" ? `/api/agent-runs/${encodeURIComponent(b.id)}`
            : `/api/bundles/${b.id}`;
          const r = await apiFetch(delUrl, { method: "DELETE" });
          if (!r.ok) { toast("ลบไม่สำเร็จ: " + (await r.text())); return; }
          toast(b.kind === "agent-session" ? "ลบเซสชัน AI แล้ว" : `ลบ ${b.id} แล้ว`);
          if (current === b.id) {
            current = null; selectedSeq = null; templateSeqs = null;
            $("#detail").hidden = true;
            $("#empty-state").hidden = !document.querySelector('.tab-btn.active[data-tab="record"]');
            if (replayInfo && replayInfo.bundle === b.id) replayInfo = null;
            if (browserReplayInfo && browserReplayInfo.bundle === b.id) browserReplayInfo = null;
          }
          if (b.kind === "agent-run" && viewingRunId === b.id) {
            viewingRunId = null;
            lastAgentResultSig = ""; lastAgentLog = "";
            const vb3 = $("#agent-viewing-run");
            if (vb3) vb3.hidden = true;
          }
          loadBundles();
          loadAgentTranscript();
        } finally {
          delBtn.dataset.confirm = "";
          setBusy(delBtn, false);
          delBtn.textContent = "🗑"; delBtn.classList.remove("danger");
        }
      };
      li.append(delBtn);
      if (b.kind === "agent-run") {
        const expBtn = document.createElement("button");
        expBtn.className = "btn ghost export-btn"; expBtn.textContent = "📜";
        expBtn.title = "ส่งออกสคริปต์รันซ้ำจากรอบนี้ (.py ในโฟลเดอร์ agent-runs)";
        expBtn.onclick = async (ev) => {
          ev.stopPropagation();
          setBusy(expBtn, true);
          try {
            const r = await apiFetch(`/api/agent-runs/${encodeURIComponent(b.id)}/export-script`, { method: "POST" });
            const d = await r.json().catch(() => ({}));
            if (!r.ok) { toast("ส่งออกสคริปต์ไม่สำเร็จ: " + (d.detail || r.status)); return; }
            toast(`ส่งออกสคริปต์ ${d.script} (${d.cells} ขั้น) แล้ว — กำลังดาวน์โหลด`);
            downloadRunScript(b.id);
          } catch (err) {
            toast("ส่งออกสคริปต์ไม่สำเร็จ: " + err);
          } finally { setBusy(expBtn, false); }
        };
        li.append(expBtn);
      }
      if (isBundle) {
        // Per-card rename (inline edit of the bundle id in place).
        const renBtn = document.createElement("button");
        renBtn.className = "btn ghost rename-btn"; renBtn.textContent = "✎";
        renBtn.title = "เปลี่ยนชื่อบันเดิลนี้";
        renBtn.onclick = (ev) => { ev.stopPropagation(); startInlineRename(li, b, renBtn, delBtn); };
        li.append(renBtn);
      }
      ul.append(li);
    });
    syncSidebarHighlights();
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
  const exportGroup = document.createElement("span"); exportGroup.className = "export-group";
  const g1 = document.createElement("strong"); g1.textContent = "ส่งออกไฟล์:"; exportGroup.append(g1);
  for (const [fmt, label] of formats) {
    const a = document.createElement("a");
    a.className = "btn ghost"; a.href = exportHref(fmt); a.textContent = label; a.download = "";
    exportGroup.append(a);
  }
  bar.append(exportGroup);
  const apiGroup = document.createElement("span"); apiGroup.className = "export-group";
  const g2 = document.createElement("strong"); g2.textContent = "ทดสอบ API:"; apiGroup.append(g2);
  const apiResult = document.createElement("span"); apiResult.className = "note";
  const startApiTest = async (mode, extra, btn) => {
    setBusy(btn, true, "กำลังเริ่ม…");
    try {
      const r = await apiFetch(`/api/bundles/${current}/api-test`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, ...(extra || {}) }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.id) { toast("เริ่ม API test ไม่สำเร็จ: " + JSON.stringify(d)); return; }
      apiResult.textContent = "กำลังทดสอบ API…";
      for (let i = 0; i < 60; i++) {
        await new Promise((res) => setTimeout(res, 3000));
        const g = await apiFetch(`/api/api-tests/${d.id}`);
        if (!g.ok) continue;
        const doc = await g.json();
        if (!doc.running) {
          const s = doc.report ? doc.report.summary : null;
          apiResult.textContent = doc.error ? `API test พัง: ${doc.error}`
            : `ผลล่าสุด: ผ่าน ${s.ok}/${s.total} · p95 ${s.p95_ms}ms · error ${s.error_rate}`;
          toast(`API test (${mode}) เสร็จ: ผ่าน ${s ? s.ok : 0}/${s ? s.total : 0}`);
          if (doc.report) {
            const a = document.createElement("a");
            a.className = "btn ghost"; a.href = `/api/api-tests/${d.id}/junit`;
            a.textContent = "JUnit XML"; a.download = "";
            apiGroup.append(a);
          }
          return;
        }
      }
      apiResult.textContent = "API test ยังรันอยู่ — รอสักครู่แล้วลองใหม่";
    } finally { setBusy(btn, false); }
  };
  const apiBtns = [
    ["Regression", (btn) => startApiTest("regression", {}, btn)],
    ["รัน test cases", (btn) => startApiTest("cases", {}, btn)],
    ["โหลด API", (btn) => startApiTest("load", { users: 5, duration_s: 15 }, btn)],
    ["โหลดแบบเล่นหน้าเว็บ", async (btn) => {
      setBusy(btn, true, "กำลังเริ่ม…");
      try {
        const r = await apiFetch(`/api/bundles/${current}/loadtest`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ users: 3, iterations: 2, mode: "replay" }),
        });
        toast(r.ok ? "เริ่มโหลดแบบเล่นหน้าเว็บแล้ว" : "เริ่มไม่สำเร็จ: " + (await r.text()));
      } finally { setBusy(btn, false); }
    }],
    ["สร้าง/ดูเคส", async (btn) => {
      setBusy(btn, true, "กำลังสร้าง…");
      try {
        const r = await apiFetch(`/api/bundles/${current}/test-cases`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ negatives: true }),
        });
        const d = await r.json().catch(() => ({}));
        toast(r.ok ? `สร้างเคสแล้ว ${d.cases} เคส (ลบ ${d.negative_cases})` : "สร้างเคสไม่สำเร็จ: " + JSON.stringify(d));
      } finally { setBusy(btn, false); }
    }],
    ["เทียบภาพล่าสุด", async (btn) => {
      setBusy(btn, true, "กำลังเทียบ…");
      try {
        const r = await apiFetch(`/api/bundles/${current}/screenshots`);
        const items = r.ok ? (await r.json()).screenshots : [];
        if (items.length < 2) { toast("bundle นี้มีภาพหน้าจอน้อยกว่า 2 ภาพ"); return; }
        const d = await apiFetch("/api/visual-diff", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ a: items[items.length - 2], b: items[items.length - 1] }),
        });
        const data = await d.json().catch(() => ({}));
        if (!d.ok) { toast("เทียบภาพไม่สำเร็จ: " + JSON.stringify(data)); return; }
        apiResult.textContent = `ภาพล่าสุดต่างกัน ${Math.round((data.ratio || 0) * 1000) / 10}%`;
        const diffName = (data.diff || "").split("/").pop().replace(/\.png$/, "");
        const a = document.createElement("a");
        a.className = "btn ghost"; a.href = `/api/visual-diff/${diffName}`;
        a.textContent = "ดูภาพ diff"; a.target = "_blank";
        apiGroup.append(a);
      } finally { setBusy(btn, false); }
    }],
  ];
  for (const [label, handler] of apiBtns) {
    const b = document.createElement("button");
    b.className = "btn ghost"; b.type = "button"; b.textContent = label;
    b.onclick = () => handler(b);
    apiGroup.append(b);
  }
  apiGroup.append(apiResult);
  bar.append(apiGroup);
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
function chatTranscriptSig(turns) {
  const s = turns.map(t => `${(t.user || "").length}:${(t.reasoning || "").length}:${(t.reply || "").length}:${(t.reasoning || "").slice(-80)}`).join("|");
  let h = 0;
  for (let i = 0; i < s.length; i++) h = ((h * 31) + s.charCodeAt(i)) >>> 0;
  return `${turns.length}:${h}`;
}
function downloadRunScript(runId) {
  const a = document.createElement("a");
  a.href = `/api/agent-runs/${encodeURIComponent(runId)}/script/download`;
  a.download = `${runId}.py`;
  document.body.append(a);
  a.click();
  a.remove();
}
async function loadEvidence() {
  const panel = $("#evidence-panel"), grid = $("#evidence-grid"),
        cnt = $("#evidence-count");
  if (!panel || !grid) return;
  const runId = workflowRunId();
  if (!runId) { panel.hidden = true; return; }
  try {
    const r = await apiFetch(`/api/agent-runs/${encodeURIComponent(runId)}/evidence`);
    if (!r.ok) { panel.hidden = true; return; }
    const d = await r.json();
    const files = d.files || [];
    if (!files.length) { panel.hidden = true; grid.innerHTML = ""; return; }
    panel.hidden = false;
    if (cnt) cnt.textContent = `(${files.length} ไฟล์)`;
    grid.innerHTML = "";
    files.forEach(f => {
      const item = document.createElement("div");
      item.className = "evidence-item";
      const url = `/api/agent-runs/${encodeURIComponent(runId)}/evidence/${f.path.split("/").map(encodeURIComponent).join("/")}`;
      if (f.kind === "image") {
        const img = document.createElement("img");
        img.src = url; img.alt = f.name; img.loading = "lazy";
        item.append(img);
      } else {
        const ph = document.createElement("div");
        ph.className = "evidence-file";
        ph.textContent = "📄";
        item.append(ph);
      }
      const name = document.createElement("div");
      name.className = "muted small evidence-name";
      name.textContent = f.name;
      name.title = f.name;
      const open = document.createElement("a");
      open.href = url; open.target = "_blank"; open.rel = "noopener";
      open.textContent = "เปิดดู";
      const dl = document.createElement("a");
      dl.href = url; dl.download = f.name;
      dl.textContent = "ดาวน์โหลด";
      const row = document.createElement("div");
      row.className = "evidence-actions";
      row.append(open, dl);
      item.append(name, row);
      grid.append(item);
    });
  } catch (_) {}
}
async function loadAgentTranscript() {
  const panel = $("#agent-chat"), box = $("#agent-chat-turns");
  if (!panel || !box || agentTranscriptLoading) return;
  agentTranscriptLoading = true;
  try {
    const r = await apiFetch("/api/agent-session/transcript");
    if (!r.ok) return;
    const d = await r.json();
    const turns = d.turns || [];
    if (!turns.length) {
      panel.hidden = true; box.innerHTML = "";
      chatCollapsed.clear(); chatExpanded.clear();
      chatTurnOpen.clear(); chatTurnClosed.clear();
      chatRenderSig = ""; chatLastTurnCount = 0;
      return;
    }
    const sig = chatTranscriptSig(turns);
    if (sig === chatRenderSig) return; // unchanged: keep DOM/fold state as-is
    const isNewTurn = turns.length > chatLastTurnCount;
    chatRenderSig = sig;
    chatLastTurnCount = turns.length;
    if (isNewTurn && turns.length >= 2) {
      // The former latest round folds itself when a new round arrives,
      // even if it was default-open (or explicitly opened) before.
      const prevLatest = turns.length - 2;
      chatTurnOpen.delete(prevLatest);
      chatExpanded.delete(prevLatest);
    }
    panel.hidden = false;
    box.innerHTML = "";
    turns.forEach((t, i) => {
      const div = document.createElement("div");
      div.className = "chat-turn";
      const turnOpen = chatTurnOpen.has(i)
        || (!chatTurnClosed.has(i) && i === turns.length - 1);
      const head = document.createElement("div");
      head.className = "chat-head muted small";
      head.title = "กดเพื่อพับ/กางรอบนี้";
      const headText = document.createElement("span");
      headText.textContent = `รอบที่ ${i + 1}`
        + (t.successful === true ? " · ✓ สำเร็จ" : t.successful === false ? " · ไม่สำเร็จ" : "")
        + (t.steps ? ` · ${t.steps} ขั้น` : "");
      const chev = document.createElement("span");
      chev.className = "chat-chevron";
      chev.textContent = turnOpen ? "▾" : "▸";
      head.append(headText, chev);
      const bodyWrap = document.createElement("div");
      bodyWrap.className = "chat-body";
      bodyWrap.hidden = !turnOpen;
      head.addEventListener("click", () => {
        const willOpen = bodyWrap.hidden;
        bodyWrap.hidden = !willOpen;
        chev.textContent = willOpen ? "▾" : "▸";
        if (willOpen) { chatTurnClosed.delete(i); chatTurnOpen.add(i); }
        else { chatTurnClosed.add(i); chatTurnOpen.delete(i); }
      });
      const u = document.createElement("div");
      u.className = "chat-user";
      u.textContent = "👤 " + (t.user || "");
      bodyWrap.append(u);
      div.append(head, bodyWrap);
      if (t.reasoning) {
        const det = document.createElement("details");
        // Default when entering the history: earlier rounds collapsed,
        // only the latest round expanded — unless the user toggled it.
        det.open = chatExpanded.has(i)
          || (!chatCollapsed.has(i) && i === turns.length - 1);
        // Record only real user clicks: the toggle event also fires for
        // the programmatic default-open above, which froze that round in
        // the expanded set forever. Click runs before the native toggle.
        det.addEventListener("click", () => {
          if (!det.open) { chatCollapsed.delete(i); chatExpanded.add(i); }
          else { chatCollapsed.add(i); chatExpanded.delete(i); }
        });
        const sum = document.createElement("summary");
        sum.textContent = "🧠 reasoning";
        const body = document.createElement("div");
        body.className = "chat-reasoning";
        body.textContent = t.reasoning;
        det.append(sum, body);
        bodyWrap.append(det);
      }
      if (t.reply) {
        const rp = document.createElement("div");
        rp.className = "chat-reply";
        rp.innerHTML = "🤖 " + resultBodyHtml(t.reply);
        bodyWrap.append(rp);
      }
      box.append(div);
    });
    if (isNewTurn || chatStickBottom) box.scrollTop = box.scrollHeight;
  } catch (_) {
  } finally {
    agentTranscriptLoading = false;
  }
}

function jsonResultValueHtml(v) {
  if (Array.isArray(v)) {
    if (!v.length) return "";
    return "<ul>" + v.map(item => {
      if (item && typeof item === "object") {
        return `<li>${escHtml(JSON.stringify(item).slice(0, 500))}</li>`;
      }
      return `<li>${inlineMd(String(item))}</li>`;
    }).join("") + "</ul>";
  }
  if (v && typeof v === "object") {
    return `<pre>${escHtml(JSON.stringify(v, null, 2).slice(0, 2000))}</pre>`;
  }
  return inlineMd(String(v));
}

function jsonResultHtml(obj) {
  // Agents often return one-line JSON blobs (outcome/verified/not_completed/
  // missing_evidence/notes). Render them as headed sections, not raw JSON.
  const titles = {
    success: "✓ ผ่าน/สำเร็จ", verified: "✓ ตรวจยืนยันแล้ว", completed: "✓ เสร็จแล้ว",
    done: "✓ เสร็จแล้ว", not_completed: "ยังไม่เสร็จ", not_done: "ยังไม่เสร็จ",
    pending: "รอดำเนินการ", remaining: "เหลืออยู่",
    missing_evidence: "⚠️ หลักฐานที่ยังขาด", missing: "⚠️ ยังขาด",
    blockers: "⛔ ตัวบล็อก", blocker: "⛔ ตัวบล็อก",
    notes: "หมายเหตุ", note: "หมายเหตุ",
    errors: "ข้อผิดพลาด", error: "ข้อผิดพลาด", warnings: "คำเตือน",
  };
  let html = "";
  const used = new Set();
  const lead = ["outcome", "status", "summary", "result"]
    .find(k => typeof obj[k] === "string" && obj[k].trim());
  if (typeof obj.success === "boolean") used.add("success");
  if (lead) {
    html += `<p class="result-lead">${inlineMd(obj[lead])}</p>`;
    used.add(lead);
  } else if (typeof obj.success === "boolean") {
    html += `<p class="result-lead">${obj.success ? "✓ สำเร็จ" : "✗ ไม่สำเร็จ"}</p>`;
  }
  const section = (title, value) => {
    if (value === undefined || value === null || value === "") return;
    html += `<div class="result-section"><h4>${escHtml(title)}</h4>${jsonResultValueHtml(value)}</div>`;
  };
  if (Array.isArray(obj)) {
    return jsonResultValueHtml(obj);
  }
  for (const key of Object.keys(obj)) {
    if (used.has(key)) continue;
    const title = titles[key.toLowerCase()];
    if (title) section(title, obj[key]);
  }
  for (const key of Object.keys(obj)) {
    if (used.has(key) || titles[key.toLowerCase()]) continue;
    section(key, obj[key]);
  }
  return html;
}

function resultBodyHtml(text) {
  const raw = String(text || "").trim();
  if (raw.startsWith("{") || raw.startsWith("[")) {
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object") return jsonResultHtml(parsed);
    } catch (_) { /* fall through to the markdown-lite renderer */ }
  }
  const lines = raw.split(/\r?\n/);
  let html = "", inTable = false, inList = false;
  const closeTable = () => { if (inTable) { html += "</tbody></table>"; inTable = false; } };
  const closeList = () => { if (inList) { html += "</ul>"; inList = false; } };
  for (const rawLine of lines) {
    const line = rawLine.trim();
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
  return html;
}

function renderAgentResult(res) {
  const el = $("#agent-result");
  if (!el || !res) return;
  const md = String(res.final_result || res.error || "").replace(/<br\s*\/?>/gi, "\n");
  const html = resultBodyHtml(md);
  const head = res.error
    ? `✗ ไม่สำเร็จ: ${escHtml(String(res.error).slice(0, 160))}`
    : (res.successful ? "✓ สำเร็จ" : "เสร็จสิ้น (agent ตัดสินว่าไม่สำเร็จ)");
  const sessNote = res.resumed ? " · ต่อจากเซสชันเดิม" : "";
  el.innerHTML = `<div class="agent-result-head">${head}${res.steps ? ` · ${res.steps} ขั้น` : ""}${sessNote}</div>` + html;
  el.hidden = false;
}

// ── settings tab: OpenCode Go model presets ──────────────────────────
function fmtTokens(n) {
  n = Number(n || 0);
  if (!n) return "0";
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "k";
  return String(n);
}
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
  if (resetEl) resetEl.disabled = !(d.selected_model || d.reasoning_effort) || settingsSaving;
  document.querySelectorAll(".effort-btn").forEach(b => {
    const v = b.dataset.effort || "";
    b.classList.toggle("active", v === (d.reasoning_effort || ""));
    b.classList.toggle("effective", !!d.effective_reasoning_effort
      && v === d.effective_reasoning_effort && v !== (d.reasoning_effort || ""));
    b.disabled = settingsSaving
      || !(d.provider === "opencode-go" || d.provider === "opencode");
  });
  const hintEl = $("#settings-hint");
  if (hintEl) hintEl.textContent = "ราคาเป็น USD ต่อ 1M token · เลือก preset แล้วใช้กับ AI Agent งานถัดไปทันที ไม่ต้อง restart";
  const mh = $("#agent-model-hint");
  if (mh && d.effective_model) mh.textContent = `โมเดล: ${d.effective_model}`
    + (d.effective_reasoning_effort ? ` · effort: ${d.effective_reasoning_effort}` : "")
    + ` · เปลี่ยนได้ในแท็บ “ตั้งค่า”`;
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
async function saveReasoningEffort(effort) {
  if (settingsSaving) return;
  settingsSaving = true;
  renderSettings();
  try {
    const r = await apiFetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reasoning_effort: effort || "" }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("บันทึกไม่สำเร็จ: " + (d.detail || r.status)); return; }
    settingsData = d;
    if (settingsModels && Array.isArray(settingsModels.models)) {
      settingsData.presets = settingsModels.models;
    }
    toast(effort ? `ตั้ง reasoning effort เป็น ${effort} สำหรับงานถัดไปแล้ว`
      : "ใช้ reasoning effort ค่าเริ่มต้นของเซิร์ฟเวอร์แล้ว");
  } catch (err) {
    toast("บันทึกไม่สำเร็จ: " + err);
  } finally {
    settingsSaving = false;
    renderSettings();
  }
}
async function resetSettingsDefaults() {
  if (settingsSaving) return;
  settingsSaving = true;
  renderSettings();
  try {
    const r = await apiFetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: "", reasoning_effort: "" }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("บันทึกไม่สำเร็จ: " + (d.detail || r.status)); return; }
    settingsData = d;
    if (settingsModels && Array.isArray(settingsModels.models)) {
      settingsData.presets = settingsModels.models;
    }
    toast("รีเซ็ตโมเดลและ reasoning effort เป็นค่าเริ่มต้นของเซิร์ฟเวอร์แล้ว");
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
    const tokEl = $("#token-total");
    if (tokEl) tokEl.textContent = "🧮 " + fmtTokens(s.agent_tokens_total) + " tokens";
    recordingRunning = !!s.running;
    recordingLiveId = s.running ? (s.id || null) : null;
    agentRunningLive = !!s.agent_running && !s.agent_waiting_close;
    latestAgentRunId = s.agent_id || null;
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
      // Pull the saved session's URL + task back into the form (once per
      // session change; never while viewing an older run, never over text
      // the user is typing).
      if (!viewingRunId) {
        const fsig = sessionFormSig(asess);
        if (fsig !== agentSessionFormSig) {
          agentSessionFormSig = fsig;
          // URL = continue point (restored); task box stays empty like a
          // chat composer — the transcript above carries the context.
          autoFillAgentForm(asess.last_url, null, false);
        }
      }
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
            (s.agent_tokens_used ? ` · ใช้ไป ~${fmtTokens(s.agent_tokens_used)} tokens ในเซสชันนี้` : "") +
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
      // Keep-open wait (job done, window still open) must not block starting
      // the next run: the server ends the waiting runner gracefully first.
      const waitingClose = !!s.agent_waiting_close;
      if (!agentBusy) {
        agentStartBtn.disabled = !!s.agent_running && !waitingClose;
        agentStopBtn.disabled = !s.agent_running && !s.orphan_count;
        agentStartBtn.textContent = asess.exists ? "▶ ทำต่อในเซสชันล่าสุด" : "▶ เริ่มงาน";
        agentStartBtn.title = asess.exists
          ? "ทำงานต่อจากบทสนทนาและ session เว็บที่บันทึกไว้"
          : "เริ่มงานในเซสชันใหม่";
      }
      if (agentNewBtn && !agentNewBtn.classList.contains("busy")) {
        agentNewBtn.disabled = !asess.exists || (!!s.agent_running && !waitingClose);
      }
      if (agentStatus) {
        if (waitingClose) {
          agentStatus.textContent = "งานเสร็จแล้ว — เบราว์เซอร์ยังเปิดอยู่: ปิดหน้าต่างเองเมื่อพร้อม, กดหยุด = จบโปรเซสงานโดยหน้าต่างยังอยู่ต่อ, กดทำต่อ/เริ่มงานใหม่ = ปิดหน้าต่างเก่าแล้วเริ่มรอบใหม่";
        } else if (s.orphan_count && !s.agent_running) {
          agentStatus.textContent = `มี runner ค้างอยู่เบื้องหลัง ${s.orphan_count} ตัว — กดหยุดเพื่อล้างตัวค้าง / กดทำต่อเพื่อเริ่มรอบใหม่ (ระบบจะเคลียร์ตัวเก่าให้ก่อน)`;
        } else if (s.agent_running) {
          agentStatus.textContent = `กำลังทำงาน: ${(s.agent_task || "").slice(0, 60)}`;
        } else if (s.agent_result && !(viewingRunId && viewingRunId !== s.agent_id)) {
          agentStatus.textContent = s.agent_result.error
            ? `งานล่าสุดไม่สำเร็จ: ${String(s.agent_result.error).slice(0, 120)}`
            : `งานล่าสุดเสร็จ: ${String(s.agent_result.final_result || "ไม่มีข้อความสรุป").slice(0, 120)}`;
        }
      }
      const pipeEl = $("#pipeline-status");
      const pipe = s.pipeline;
      const pipeActive = !!(pipe && pipe.status && pipe.status !== "idle");
      if (pipeActive) lastPipeline = pipe;
      if (pipeEl) {
        if (pipe && pipe.status && pipe.status !== "idle") {
          pipeEl.hidden = false;
          pipeEl.textContent = pipe.status === "generating"
            ? `🤖 กำลังสร้างสคริปต์อัตโนมัติจากรอบ ${pipe.run_id || ""} (ครั้งที่ ${pipe.attempts || 1})…`
            : pipe.status === "verifying"
              ? `🤖 กำลังยืนยันสคริปต์อัตโนมัติจากรอบ ${pipe.run_id || ""}…`
            : pipe.status === "repairing"
              ? `🤖 กำลังซ่อมสคริปต์อัตโนมัติ (รอบที่ ${pipe.repair_attempts || 1})…`
            : pipe.status === "ready"
              ? `🤖 สคริปต์พร้อมรันแล้ว (ขั้น 3)${pipe.ai_script ? ": " + pipe.ai_script : ""}${pipe.recorded ? " + ไฟล์บันทึก " + pipe.recorded : ""}${pipe.verified ? " (ยืนยันแล้ว ✓)" : ""}${pipe.background === "verifying" ? " · กำลังยืนยันเบื้องหลัง…" : pipe.background === "repairing" ? " · กำลังซ่อมเบื้องหลัง…" : pipe.background === "writer" ? " · กำลังขัดเกลาด้วย AI เบื้องหลัง…" : pipe.background === "queued" ? " · รอยืนยันเบื้องหลัง…" : ""}`
              : `🤖 สร้างสคริปต์อัตโนมัติไม่สำเร็จ${pipe.error ? ": " + String(pipe.error).slice(0, 100) : ""} — กดปุ่มขั้น 2 เพื่อลองใหม่`;
        } else {
          pipeEl.hidden = true;
          pipeEl.textContent = "";
        }
      }
      const stepsEl = $("#pipeline-steps");
      if (stepsEl) {
        stepsEl.hidden = !pipeActive;
        if (pipeActive) {
          const bgState = pipe.background || "";
          const stageState = (stage) => {
            const st = pipe.status;
            if (stage === "record") return "done";
            if (stage === "generate") {
              if (pipe.recorded) return "done";
              if (st === "generating") return "active";
              return st === "failed" ? "failed" : "done";
            }
            if (stage === "verify") {
              if (bgState === "verifying") return "active";
              if (bgState === "repairing") return "failed";
              if (pipe.verified) return "done";
              if (bgState === "queued") return "";
              if (bgState === "writer") return (pipe.repair_attempts || 0) > 0 ? "failed" : "skip";
              if (bgState === "done" && (pipe.repair_attempts || 0) > 0) return "failed";
              return "skip";
            }
            if (stage === "repair") {
              if (bgState === "repairing") return "active";
              if (pipe.verified) return (pipe.repair_attempts || 0) > 0 ? "done" : "skip";
              if (bgState === "done" && (pipe.repair_attempts || 0) > 0) return "failed";
              if (bgState === "writer" && (pipe.repair_attempts || 0) > 0) return "failed";
              return "";
            }
            if (stage === "ready") return st === "ready" ? "done" : (st === "failed" ? "failed" : "");
            return "";
          };
          const nodeStates = {};
          stepsEl.querySelectorAll(".pipe-node").forEach((node) => {
            const cls = stageState(node.dataset.stage);
            nodeStates[node.dataset.stage] = cls;
            node.classList.remove("done", "active", "failed", "skip");
            if (cls) node.classList.add(cls);
          });
          stepsEl.querySelectorAll(".pipe-link").forEach((linkEl, i) => {
            const stages = ["record", "generate", "verify", "repair", "ready"];
            linkEl.classList.toggle("done",
              ["done", "active", "failed"].includes(nodeStates[stages[i + 1]] || ""));
          });
        }
      }
      if (pipeActive) renderPipeDetail();
      const pipeBusy = !!(pipe && (pipe.status === "generating"
        || ["writer", "verifying", "repairing"].includes(pipe.background || "")));
      for (const [id, tip, extra] of [
        ["wf-export", "ไปป์ไลน์/เอเจนต์กำลังทำงาน — สคริปต์กำลังถูกสร้างหรือยืนยันอยู่",
         !!(s.agent_running && !s.agent_waiting_close)],
        ["wf-collect", "เอเจนต์/ไปป์ไลน์กำลังทำงาน — เก็บหลักฐานหลังจบงานเพื่อไม่ให้หลักฐานสลับรอบ",
         !!s.agent_running],
      ]) {
        const b = document.getElementById(id);
        if (!b) continue;
        const shouldDisable = pipeBusy || extra;
        b.disabled = shouldDisable;
        if (shouldDisable) {
          if (!b.dataset.origTitle) b.dataset.origTitle = b.title;
          b.title = tip;
        } else if (b.dataset.origTitle) {
          b.title = b.dataset.origTitle;
          delete b.dataset.origTitle;
        }
      }
      if (s.agent_running && !waitingClose) loadAgentTranscript();
      const qCard = $("#agent-question"), qText = $("#agent-question-text");
      if (qCard && qText) {
        const showQuestion = !!s.agent_question && (!s.agent_running || waitingClose);
        qCard.hidden = !showQuestion;
        if (showQuestion) qText.textContent = "❓ AI ถามกลับ: " + s.agent_question;
      }
      const wfReplayBtn = $("#wf-replay");
      if (wfReplayBtn) wfReplayBtn.disabled = !!(s.replay_script_running || (s.agent_running && !waitingClose));
      const replayLogEl = $("#replay-log");
      if (replayLogEl) {
        const rtail = s.replay_log_tail || "";
        if (rtail && rtail !== lastReplayLog) {
          replayLogEl.hidden = false;
          replayLogEl.textContent = rtail;
          replayLogEl.scrollTop = replayLogEl.scrollHeight;
          lastReplayLog = rtail;
        }
      }
      const modelHint = $("#agent-model-hint");
      if (modelHint && s.agent_model) {
        modelHint.textContent = `โมเดล: ${s.agent_model}`
          + (s.agent_reasoning_effort ? ` · effort: ${s.agent_reasoning_effort}` : "")
          + ` · เปลี่ยนได้ในแท็บ “ตั้งค่า”`;
      }
      // Viewing an older run from the sidebar: don't let the live poll
      // overwrite its result/log. A newly running run takes over the view.
      if (viewingRunId && s.agent_running && viewingRunId !== s.agent_id) {
        viewingRunId = null;
        lastAgentResultSig = "";
        lastAgentLog = "";
        const vb = $("#agent-viewing-run");
        if (vb) vb.hidden = true;
      }
      const viewingOld = !!viewingRunId && viewingRunId !== s.agent_id;
      const tail = s.agent_log_tail || "";
      if (!viewingOld && agentLogEl && tail && tail !== lastAgentLog) {
        agentLogEl.hidden = false;
        agentLogEl.textContent = tail;
        agentLogEl.scrollTop = agentLogEl.scrollHeight;
        lastAgentLog = tail;
      }
      const ares = s.agent_result;
      const sig = ares ? `${s.agent_id || ""}|${ares.steps || 0}|${(ares.final_result || "").length}|${ares.error || ""}` : "";
      if (!viewingOld && ares && sig !== lastAgentResultSig) {
        renderAgentResult(ares);
        lastAgentResultSig = sig;
      }
      if (!viewingOld && !ares && lastAgentResultSig) {
        const rel = $("#agent-result");
        if (rel) rel.hidden = true;
        lastAgentResultSig = "";
      }
      if (agentWasRunning && !s.agent_running) { // refresh agent entries + chat history
        loadBundles(); loadAgentTranscript(); loadGolden(); loadSchedules();
        const sf = s.agent_result && s.agent_result.script_file;
        if (sf && String(sf).endsWith("-ai.py")) {
          const targetId = String(sf).replace(/-ai\.py$/, "");
          toast(`AI เขียนสคริปต์ ${sf} เสร็จแล้ว — กำลังดาวน์โหลด`);
          const a = document.createElement("a");
          a.href = `/api/agent-runs/${encodeURIComponent(targetId)}/ai-script/download`;
          a.download = String(sf);
          document.body.append(a); a.click(); a.remove();
        }
      }
      syncSidebarHighlights();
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
        max_steps: parseInt($("#agent-max-steps").value || "300", 10),
        headed: $("#agent-headed").checked,
        keep_browser_open: $("#agent-keep-open") ? $("#agent-keep-open").checked : true,
        session: sessionMode,
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("เริ่ม agent ไม่สำเร็จ: " + JSON.stringify(d)); return; }
    viewingRunId = null;
    lastAgentResultSig = "";
    lastAgentLog = "";
    const vb2 = $("#agent-viewing-run");
    if (vb2) vb2.hidden = true;
    syncSidebarHighlights();
    toast(sessionMode === "continue"
      ? "Agent กำลังทำงานต่อในเซสชันล่าสุด — ดูความคืบหน้าด้านล่าง"
      : "Agent กำลังเริ่มเซสชันใหม่ — ดูความคืบหน้าด้านล่าง");
  } finally { setBusy(btn, false); pollStatus(); }
}
$("#agent-start").onclick = () => startAgent(
  $("#agent-start"),
  (agentSessionInfo && agentSessionInfo.exists) ? "continue" : "new");
$("#agent-new").onclick = () => startAgent($("#agent-new"), "new");
const viewLiveBtn = $("#agent-view-live");
if (viewLiveBtn) viewLiveBtn.onclick = () => showLiveAgentView();
const chatBoxEl = $("#agent-chat-turns");
if (chatBoxEl) chatBoxEl.addEventListener("scroll", () => {
  chatStickBottom = (chatBoxEl.scrollHeight - chatBoxEl.scrollTop - chatBoxEl.clientHeight < 48);
}, { passive: true });
const questionAnswerBtn = $("#agent-question-answer");
if (questionAnswerBtn) questionAnswerBtn.onclick = () => {
  const taskEl = $("#agent-task");
  if (taskEl) {
    if (!taskEl.value.trim()) taskEl.value = "ตอบคำถาม: ";
    taskEl.focus();
    taskEl.setSelectionRange(taskEl.value.length, taskEl.value.length);
    taskEl.scrollIntoView({ behavior: "smooth", block: "center" });
  }
};
function workflowRunId() {
  if (viewingRunId) return viewingRunId;
  if (latestAgentRunId) return latestAgentRunId;
  const el = document.querySelector('.bundle-item[data-origin="agent"][data-session-id^="run-"]');
  return el ? el.dataset.sessionId : "";
}
async function workflowPost(btn, suffix, okMsg) {
  const runId = workflowRunId();
  if (!runId) { toast("ยังไม่มีรอบงาน AI ให้ดำเนินการ — รันงานแรกก่อน"); return null; }
  setBusy(btn, true);
  try {
    const r = await apiFetch(`/api/agent-runs/${encodeURIComponent(runId)}${suffix}`, { method: "POST" });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast("ไม่สำเร็จ: " + (d.detail || r.status)); return null; }
    if (okMsg) toast(okMsg(d));
    return d;
  } catch (err) {
    toast("ไม่สำเร็จ: " + err);
    return null;
  } finally { setBusy(btn, false); }
}
const wfCollectBtn = $("#wf-collect");
if (wfCollectBtn) wfCollectBtn.onclick = async () => {
  const d = await workflowPost(wfCollectBtn, "/evidence/collect", dd => `เก็บหลักฐานรอบนี้แล้ว ${dd.copied} ไฟล์`);
  if (d) loadEvidence();
};
const wfExportBtn = $("#wf-export");
if (wfExportBtn) wfExportBtn.onclick = async () => {
  // AI writes a clean standalone script from the successful round (in the
  // same session); on completion pollStatus downloads it automatically.
  await workflowPost(wfExportBtn, "/ai-script", () => "AI กำลังเขียนสคริปต์จากรอบนั้น — ดูความคืบหน้าใน log ด้านล่าง");
};
const wfReplayBtn2 = $("#wf-replay");
if (wfReplayBtn2) wfReplayBtn2.onclick = async () => {
  const countInput = $("#wf-replay-count");
  const n = Math.min(20, Math.max(1, parseInt((countInput && countInput.value) || "1", 10) || 1));
  const d = await workflowPost(wfReplayBtn2, `/run-script?count=${n}`, dd => `เริ่มรันซ้ำ ${dd.script} จำนวน ${dd.count || n} รอบ (ข้อมูลทดสอบถูกสุ่มใหม่ทุกรอบ)`);
  if (d) { const rl = $("#replay-log"); if (rl) rl.hidden = false; }
};
const wfHelpBtn = $("#wf-help");
if (wfHelpBtn) wfHelpBtn.onclick = () => {
  const taskEl = $("#agent-task");
  if (taskEl) {
    if (!taskEl.value.trim()) {
      taskEl.value = "สคริปต์รันซ้ำไม่ผ่าน ช่วยทำ flow เดิมใหม่ในเซสชันนี้ให้หน่อย แล้วสรุปว่าต้องแก้อะไร";
    }
    taskEl.focus();
    taskEl.setSelectionRange(taskEl.value.length, taskEl.value.length);
    taskEl.scrollIntoView({ behavior: "smooth", block: "center" });
  }
};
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

function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0; let v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(i ? 1 : 0)} ${u[i]}`;
}
async function loadStorage() {
  const el = $("#storage-line"); if (!el) return;
  try {
    const r = await apiFetch("/api/recordings/storage");
    if (!r.ok) return;
    const s = await r.json();
    el.textContent = `พื้นที่บันทึก: ${fmtBytes(s.total_bytes)} (${(s.bundles || []).length} bundle)`;
  } catch (_) {}
}
async function loadGolden() {
  const list = $("#golden-list"); if (!list) return;
  try {
    const r = await apiFetch("/api/golden");
    if (!r.ok) return;
    const items = await r.json();
    list.textContent = "";
    const schedSel = $("#sched-golden");
    if (schedSel) {
      const prevSel = schedSel.value;
      schedSel.textContent = "";
      for (const g of items) {
        const o = document.createElement("option");
        o.value = g.name; o.textContent = g.name;
        schedSel.appendChild(o);
      }
      if (prevSel) schedSel.value = prevSel;
    }
    if (!items.length) {
      list.textContent = "ยังไม่มีสคริปต์ในคลัง — กด “＋ เก็บรอบปัจจุบัน” หลังรันสำเร็จ";
      return;
    }
    for (const g of items) {
      const row = document.createElement("div");
      row.className = "golden-row";
      const exitTxt = g.last_exit_code === null || g.last_exit_code === undefined
        ? "ยังไม่เคยรัน" : (g.last_exit_code === 0 ? "✓ ผ่าน" : `✗ exit ${g.last_exit_code}`);
      row.textContent = `${g.name} — ${exitTxt} · รันแล้ว ${g.runs || 0} ครั้ง${g.note ? " · " + g.note : ""}`;
      const runBtn = document.createElement("button");
      runBtn.className = "btn ghost"; runBtn.type = "button"; runBtn.textContent = "▶ รัน";
      runBtn.onclick = async () => {
        setBusy(runBtn, true, "กำลังเริ่ม…");
        try {
          const rr = await apiFetch(`/api/golden/${encodeURIComponent(g.name)}/run`, { method: "POST" });
          toast(rr.ok ? "เริ่มรันสคริปต์ทองแล้ว (ดู replay log ด้านบน)" : "รันไม่สำเร็จ: " + (await rr.text()));
        } finally { setBusy(runBtn, false); }
      };
      const delBtn = document.createElement("button");
      delBtn.className = "btn ghost"; delBtn.type = "button"; delBtn.textContent = "ลบ";
      delBtn.onclick = async () => {
        if (!confirm(`ลบสคริปต์ทอง ${g.name}?`)) return;
        const rr = await apiFetch(`/api/golden/${encodeURIComponent(g.name)}`, { method: "DELETE" });
        toast(rr.ok ? "ลบแล้ว" : "ลบไม่สำเร็จ: " + (await rr.text()));
        loadGolden();
      };
      const schedBtn = document.createElement("button");
      schedBtn.className = "btn ghost"; schedBtn.type = "button"; schedBtn.textContent = "⏰";
      schedBtn.title = "ตั้งตารางเวลารายวัน (ซ่อมอัตโนมัติเมื่อพัง)";
      schedBtn.onclick = async () => {
        const rr = await apiFetch("/api/schedules", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: g.name + " (รายวัน)", kind: "golden", target: g.name,
                                 interval_minutes: 1440, enabled: true, max_repair_attempts: 1 }),
        });
        toast(rr.ok ? "ตั้งตารางเวลาแล้ว" : "ตั้งเวลาไม่สำเร็จ: " + (await rr.text()));
        loadSchedules();
      };
      row.append(" ", runBtn, " ", delBtn, " ", schedBtn);
      list.appendChild(row);
    }
  } catch (_) {}
}
async function loadSchedules() {
  const list = $("#schedules-list"); if (!list) return;
  try {
    const r = await apiFetch("/api/schedules");
    if (!r.ok) return;
    const items = await r.json();
    list.textContent = "";
    if (!items.length) { list.textContent = "ยังไม่มีตารางเวลา"; return; }
    const head = document.createElement("div");
    head.textContent = "⏰ ตารางเวลา:";
    list.appendChild(head);
    for (const s of items) {
      const row = document.createElement("div");
      row.className = "golden-row";
      const targetTxt = s.kind === "golden" ? s.target : (s.task || "").slice(0, 40);
      row.textContent = `${s.name} [${s.kind}:${targetTxt}] ทุก ${s.interval_minutes} นาที · ${s.enabled ? "" : "ปิดใช้งาน · "}สถานะ: ${s.last_status || "—"}`;
      const runBtn = document.createElement("button");
      runBtn.className = "btn ghost"; runBtn.type = "button"; runBtn.textContent = "▶ รันเลย";
      runBtn.onclick = async () => {
        const rr = await apiFetch(`/api/schedules/${encodeURIComponent(s.id)}/run`, { method: "POST" });
        toast(rr.ok ? "เริ่มรันตามตารางแล้ว" : "รันไม่สำเร็จ: " + (await rr.text()));
        setTimeout(loadSchedules, 2000);
      };
      const delBtn = document.createElement("button");
      delBtn.className = "btn ghost"; delBtn.type = "button"; delBtn.textContent = "ลบ";
      delBtn.onclick = async () => {
        const rr = await apiFetch(`/api/schedules/${encodeURIComponent(s.id)}`, { method: "DELETE" });
        toast(rr.ok ? "ลบตารางเวลาแล้ว" : "ลบไม่สำเร็จ: " + (await rr.text()));
        loadSchedules();
      };
      row.append(" ", runBtn, " ", delBtn);
      list.appendChild(row);
    }
  } catch (_) {}
}
const storageRefreshBtn = $("#storage-refresh");
if (storageRefreshBtn) storageRefreshBtn.onclick = loadStorage;
const storageCleanupBtn = $("#storage-cleanup");
if (storageCleanupBtn) storageCleanupBtn.onclick = async () => {
  if (!confirm("ลบ bundle และไฟล์รอบเก่ากว่า 30 วัน? (ไม่แตะเซสชัน AI, โปรไฟล์ และคลังทอง)")) return;
  setBusy(storageCleanupBtn, true, "กำลังล้าง…");
  try {
    const r = await apiFetch("/api/recordings/cleanup", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ older_than_days: 30 }),
    });
    const d = await r.json().catch(() => ({}));
    toast(r.ok ? `ล้างแล้ว ${d.deleted_bundles || 0} bundle, ${d.deleted_files || 0} ไฟล์ (คืน ${fmtBytes(d.freed_bytes || 0)})`
               : "ล้างไม่สำเร็จ: " + JSON.stringify(d));
  } finally { setBusy(storageCleanupBtn, false); }
  loadStorage(); loadBundles();
};
const goldenAddBtn = $("#golden-add");
if (goldenAddBtn) goldenAddBtn.onclick = async () => {
  const target = viewingRunId || latestAgentRunId;
  if (!target || String(target).endsWith("-script")) {
    toast("ยังไม่มีรอบล่าสุดให้เก็บ — รันงานให้สำเร็จก่อน");
    return;
  }
  setBusy(goldenAddBtn, true, "กำลังเก็บ…");
  try {
    const r = await apiFetch(`/api/agent-runs/${encodeURIComponent(target)}/golden`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    toast(r.ok ? "เก็บเข้าคลังทองแล้ว" : "เก็บไม่สำเร็จ: " + (await r.text()));
  } finally { setBusy(goldenAddBtn, false); }
  loadGolden();
};
const goldenRefreshBtn = $("#golden-refresh");
if (goldenRefreshBtn) goldenRefreshBtn.onclick = loadGolden;
const schedCreateBtn = $("#sched-create");
if (schedCreateBtn) schedCreateBtn.onclick = async () => {
  const target = (($("#sched-golden") || {}).value || "").trim();
  if (!target) { toast("ยังไม่มีสคริปต์ทองให้ตั้งเวลา — เก็บรอบปัจจุบันเข้าคลังก่อน"); return; }
  const body = {
    name: (($("#sched-name") || {}).value || "").trim() || target,
    kind: "golden", target,
    interval_minutes: parseInt(($("#sched-interval") || {}).value || "1440", 10),
    enabled: true,
    webhook_url: (($("#sched-webhook") || {}).value || "").trim(),
    max_repair_attempts: ($("#sched-repair") || {}).checked ? 1 : 0,
  };
  setBusy(schedCreateBtn, true, "กำลังสร้าง…");
  try {
    const r = await apiFetch("/api/schedules", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    toast(r.ok ? "สร้างตารางเวลาแล้ว" : "สร้างไม่สำเร็จ: " + (await r.text()));
  } finally { setBusy(schedCreateBtn, false); }
  loadSchedules();
};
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
if (settingsResetBtn) settingsResetBtn.onclick = () => resetSettingsDefaults();
const effortControlsEl = $("#effort-controls");
if (effortControlsEl) effortControlsEl.addEventListener("click", (e) => {
  const btn = e.target.closest(".effort-btn");
  if (!btn || btn.disabled || settingsSaving) return;
  const v = btn.dataset.effort || "";
  if (settingsData && (settingsData.reasoning_effort || "") === v) return;
  saveReasoningEffort(v);
});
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
loadStorage();
loadGolden();
loadSchedules();
