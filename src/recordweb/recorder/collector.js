// RecordWeb injected collector: user-action timeline + click recording.
// Network capture is authoritative in Python (Playwright) or the MITM
// addon; this script records *what the user did* so it can be replayed.
// Click Mode adds selector/point/viewport so playback can find targets
// again. Input values are masked unless __rwClickOptions.values is set.
(() => {
  if (window.__rwInstalled) return;
  window.__rwInstalled = true;
  const opts = window.__rwClickOptions || {};
  const send = (obj) => {
    const payload = { t: Date.now(), url: location.href,
                      viewport: { w: window.innerWidth, h: window.innerHeight }, ...obj };
    try {
      if (opts.transport === "beacon") {
        // Loopback beacon receiver (MITM addon or the recorder's own
        // beacon server). Loopback is a secure context, so HTTPS pages may
        // fetch it (no mixed-content block), and Chrome bypasses the proxy
        // for loopback so it lands directly on the recorder. Also queue
        // locally as a fallback if the fetch is blocked (e.g. CSP).
        (window.__rwQueue = window.__rwQueue || []).push(payload);
        if (window.__rwQueue.length > 1000) {
          window.__rwQueue.splice(0, window.__rwQueue.length - 1000);
        }
        fetch(opts.beacon_url || "https://recordweb.invalid/clicks", {
          method: "POST", body: JSON.stringify(payload), keepalive: true,
        }).catch(() => {});
      } else {
        (window.__rwQueue = window.__rwQueue || []).push(payload);
        if (window.__rwQueue.length > 1000) {
          window.__rwQueue.splice(0, window.__rwQueue.length - 1000);
        }
        if (opts.transport !== "queue") {
          console.log("__RW__" + JSON.stringify(payload));
        }
      }
    } catch (e) {}
  };
  // On navigation the in-page queue would die with the document; flush
  // whatever is left through the console channel (handled by _on_console).
  window.addEventListener("pagehide", () => {
    const q = window.__rwQueue || [];
    for (const p of q) {
      try { console.log("__RW__" + JSON.stringify(p)); } catch (e) {}
    }
    window.__rwQueue = [];
  });
  const cssFor = (el) => {
    if (!el || !(el instanceof Element)) return undefined;
    if (el.id) return "#" + CSS.escape(el.id);
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 5) {
      let part = node.tagName.toLowerCase();
      if (node.id) { parts.unshift("#" + CSS.escape(node.id)); break; }
      const parent = node.parentElement;
      if (parent) {
        const sibs = Array.from(parent.children).filter(c => c.tagName === node.tagName);
        if (sibs.length > 1) part += `:nth-of-type(${sibs.indexOf(node) + 1})`;
      }
      parts.unshift(part);
      node = node.parentElement;
    }
    return parts.join(" > ") || undefined;
  };
  const clickableOf = (el) => {
    if (!(el instanceof Element)) return el;
    return el.closest("button, a, input, select, textarea, label, [role=\"button\"]") || el;
  };
  const normText = (s) => (s || "").replace(/\s+/g, " ").trim();
  const implicitRole = (el) => {
    const tag = el.tagName;
    if (tag === "BUTTON") return "button";
    if (tag === "A") return el.hasAttribute("href") ? "link" : null;
    if (tag === "SELECT") return "combobox";
    if (tag === "TEXTAREA") return "textbox";
    if (tag === "INPUT") {
      const t = (el.getAttribute("type") || "text").toLowerCase();
      if (["button", "submit", "reset"].includes(t)) return "button";
      if (t === "checkbox") return "checkbox";
      if (t === "radio") return "radio";
      return "textbox";
    }
    return null;
  };
  const labelTextOf = (el) => {
    const labs = [];
    try {
      if (el.labels) for (const l of el.labels) labs.push(normText(l.innerText));
      const lb = el.getAttribute("aria-labelledby");
      if (lb) for (const lid of lb.split(/\s+/)) {
        const n = document.getElementById(lid);
        if (n) labs.push(normText(n.innerText || n.textContent || ""));
      }
    } catch (e) {}
    return labs.filter(Boolean).join(" ").trim().slice(0, 80);
  };
  const accessibleNameOf = (el) =>
    normText(el.getAttribute("aria-label") || labelTextOf(el) || (el.innerText || "")).slice(0, 80);
  const generatedLikeId = (id) =>
    !!id && (/_[a-z]{2,5}_\d+$/.test(id) || /_\d{3,}$/.test(id) || /^[0-9a-fA-F-]{36}$/.test(id));
  const qsa = (sel) => {
    try { return Array.from(document.querySelectorAll(sel)); } catch (e) { return []; }
  };
  // Playwright-codegen-style scoring at action time: candidates are
  // verified against the live DOM and the lowest-score unique match (or
  // the lowest-score near match with index <= 5) wins.
  const bestLocator = (el, f) => {
    const cands = [];
    const push = (spec, score, els) => {
      const idx = els.indexOf(el);
      if (idx < 0) return;
      cands.push({ spec, score, count: els.length, index: idx });
    };
    if (f.testId) {
      const attr = el.hasAttribute("data-testid") ? "data-testid"
        : el.hasAttribute("data-test-id") ? "data-test-id" : "data-test";
      push(["testid", f.testId], 1, qsa(`[${attr}="${f.testId.replace(/"/g, '\\"')}"]`));
    }
    const name = accessibleNameOf(el);
    if (f.role && name) {
      const els = qsa("*").filter((e) => {
        const r = e.getAttribute("role") || implicitRole(e);
        return r === f.role && accessibleNameOf(e) === name;
      });
      push(["role", f.role, name], 100, els);
    }
    if (el.placeholder) {
      push(["css", `[placeholder="${el.placeholder.replace(/"/g, '\\"')}"]`], 120,
        qsa(`[placeholder="${el.placeholder.replace(/"/g, '\\"')}"]`));
    }
    if (f.label) {
      const els = [];
      for (const l of document.querySelectorAll("label")) {
        if (normText(l.innerText) === f.label && l.control) els.push(l.control);
      }
      push(["label", f.label], 140, els);
    }
    const text = normText(el.innerText || "").slice(0, 80);
    if (text) {
      const els = qsa("body *").filter((e) => normText(e.innerText || "") === text);
      const minimal = els.filter((e) => !els.some((o) => o !== e && e.contains(o)));
      push(["text", text, true], 180, minimal.length ? minimal : els);
    }
    if (el.id && !generatedLikeId(el.id)) {
      push(["css", "#" + CSS.escape(el.id)], 500, qsa("#" + CSS.escape(el.id)));
    }
    if (f.css) push(["css", f.css], 10000000, qsa(f.css));
    cands.sort((a, b) => a.score - b.score);
    return cands.find((c) => c.count === 1) || cands.find((c) => c.index <= 5) || cands[0] || null;
  };
  const describe = (el) => {
    if (!el || !(el instanceof Element)) return {};
    let labelText;
    try {
      labelText = labelTextOf(el) || undefined;
    } catch (e) { labelText = undefined; }
    const typeAttr = (el.getAttribute("type") || "").toLowerCase();
    const role = el.getAttribute("role")
      || (el.tagName === "BUTTON" ? "button"
        : el.tagName === "A" && el.hasAttribute("href") ? "link"
        : el.tagName === "SELECT" ? "combobox"
        : el.tagName === "INPUT" && ["button", "submit", "reset"].includes(typeAttr) ? "button"
        : (el.tagName === "INPUT" || el.tagName === "TEXTAREA") ? "textbox"
        : undefined);
    const fields = {
      tag: el.tagName.toLowerCase(),
      id: el.id || undefined,
      name: el.getAttribute("name") || undefined,
      css: cssFor(el),
      text: (el.innerText || "").trim().slice(0, 80) || undefined,
      role,
      ariaLabel: el.getAttribute("aria-label") || undefined,
      label: labelText,
      placeholder: el.getAttribute("placeholder") || undefined,
      testId: el.getAttribute("data-testid") || el.getAttribute("data-test-id")
        || el.getAttribute("data-test") || undefined,
      type: typeAttr || undefined,
    };
    try {
      const best = bestLocator(el, fields);
      if (best) {
        fields.best = { spec: best.spec, score: best.score, count: best.count, index: best.index };
      }
    } catch (e) {}
    return fields;
  };
  document.addEventListener("click", (e) => {
    const target = clickableOf(e.target);
    send({ type: "click", selector: describe(target),
           point: { x: Math.round(e.clientX), y: Math.round(e.clientY) } });
  }, true);
  const inputTimers = new Map();
  // Combobox search text is an option label, not a secret: capture it
  // even when general input values are masked, so codegen can replay
  // the typed-search + Enter selection as a choose action. Native
  // <select> values are internal entity ids and stay masked.
  const isComboboxInput = (el) => el instanceof Element && el.tagName !== "SELECT"
    && (el.getAttribute("role") === "combobox" || !!el.closest('[role="combobox"]'));
  const sendInput = (el) => {
    const sensitive = el.type === "password"
      || /(cc-|credit|card|cvv|otp)/i.test(el.autocomplete || "");
    // opts.values is an explicit opt-in (agent recordings: maximal
    // fidelity) — capture the real value even for sensitive fields;
    // otherwise only combobox search text (non-sensitive) is kept.
    const value = opts.values ? el.value
      : (isComboboxInput(el) && !sensitive ? el.value : null);
    send({ type: "input", selector: describe(el),
           input: { value, value_length: (el.value || "").length, field_type: el.type },
           point: { x: Math.round(el.getBoundingClientRect().left + el.getBoundingClientRect().width / 2),
                    y: Math.round(el.getBoundingClientRect().top + el.getBoundingClientRect().height / 2) } });
  };
  document.addEventListener("input", (e) => {
    const el = e.target;
    if (!(el instanceof Element)) return;
    const key = cssFor(el) || el.id || "field";
    clearTimeout(inputTimers.get(key));
    inputTimers.set(key, setTimeout(() => {
      inputTimers.delete(key);
      sendInput(el);
    }, 500));
  }, true);
  const SPECIAL_KEYS = ["Enter", "Tab", "ArrowDown", "ArrowUp", "Escape"];
  document.addEventListener("keydown", (e) => {
    if (!SPECIAL_KEYS.includes(e.key)) return;
    const el = e.target;
    if (!(el instanceof Element)) return;
    if (!(el.matches("input, select, textarea, [contenteditable]"))) return;
    const key = cssFor(el) || el.id || "field";
    if (inputTimers.has(key)) {
      clearTimeout(inputTimers.get(key));
      inputTimers.delete(key);
      sendInput(el);
    }
    send({ type: "key", key: e.key, selector: describe(el) });
  }, true);
  document.addEventListener("change", (e) => {
    const el = e.target;
    if (!(el instanceof Element)) return;
    if (!(el.matches("input, select, textarea, [contenteditable]"))) return;
    const key = cssFor(el) || el.id || "field";
    if (inputTimers.has(key)) {
      clearTimeout(inputTimers.get(key));
      inputTimers.delete(key);
    }
    sendInput(el);
  }, true);
  document.addEventListener("blur", (e) => {
    const el = e.target;
    if (!(el instanceof Element)) return;
    const key = cssFor(el) || el.id || "field";
    if (inputTimers.has(key)) {
      clearTimeout(inputTimers.get(key));
      inputTimers.delete(key);
      sendInput(el);
    }
  }, true);
  document.addEventListener("submit", (e) => send({ type: "submit", selector: describe(e.target) }), true);
  window.addEventListener("popstate", () => send({ type: "nav", url: location.href }));
  let scrollTimer = null;
  window.addEventListener("scroll", () => {
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(() => send({ type: "scroll", scroll_x: window.scrollX, scroll_y: window.scrollY }), 300);
  }, true);
  send({ type: "nav", url: location.href });
})();
