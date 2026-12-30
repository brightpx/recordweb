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
  const describe = (el) => {
    if (!el || !(el instanceof Element)) return {};
    let labelText;
    try {
      const labs = [];
      if (el.labels) for (const l of el.labels) labs.push((l.innerText || "").trim());
      const lb = el.getAttribute("aria-labelledby");
      if (lb) for (const lid of lb.split(/\s+/)) {
        const n = document.getElementById(lid);
        if (n) labs.push((n.innerText || n.textContent || "").trim());
      }
      labelText = labs.filter(Boolean).join(" ").trim().slice(0, 80) || undefined;
    } catch (e) { labelText = undefined; }
    const typeAttr = (el.getAttribute("type") || "").toLowerCase();
    const role = el.getAttribute("role")
      || (el.tagName === "BUTTON" ? "button"
        : el.tagName === "A" && el.hasAttribute("href") ? "link"
        : el.tagName === "SELECT" ? "combobox"
        : el.tagName === "INPUT" && ["button", "submit", "reset"].includes(typeAttr) ? "button"
        : (el.tagName === "INPUT" || el.tagName === "TEXTAREA") ? "textbox"
        : undefined);
    return {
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
  };
  document.addEventListener("click", (e) => {
    const target = clickableOf(e.target);
    send({ type: "click", selector: describe(target),
           point: { x: Math.round(e.clientX), y: Math.round(e.clientY) } });
  }, true);
  const inputTimers = new Map();
  const sendInput = (el) => {
    const sensitive = el.type === "password"
      || /(cc-|credit|card|cvv|otp)/i.test(el.autocomplete || "");
    const value = (opts.values && !sensitive) ? el.value : null;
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
