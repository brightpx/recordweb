// RecordWeb injected collector: user-action timeline only.
// Network capture is authoritative in Python (Playwright); this script
// records *what the user did* so entries can be correlated by time.
// Input values are never sent — only field identity + length.
(() => {
  if (window.__rwInstalled) return;
  window.__rwInstalled = true;
  const send = (obj) => {
    try { console.log("__RW__" + JSON.stringify({ t: Date.now(), ...obj })); } catch (e) {}
  };
  const describe = (el) => {
    if (!el || !(el instanceof Element)) return {};
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || undefined,
      name: el.getAttribute("name") || undefined,
      // innerText only — never el.value (could be a filled password field)
      text: (el.innerText || "").trim().slice(0, 80) || undefined,
    };
  };
  document.addEventListener("click", (e) => send({ type: "click", ...describe(e.target) }), true);
  document.addEventListener("input", (e) => {
    const d = describe(e.target);
    delete d.text;
    d.valueLength = (e.target.value || "").length;
    send({ type: "input", ...d });
  }, true);
  document.addEventListener("submit", (e) => send({ type: "submit", ...describe(e.target) }), true);
  window.addEventListener("popstate", () => send({ type: "nav", url: location.href }));
  send({ type: "nav", url: location.href });
})();
