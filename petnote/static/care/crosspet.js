(() => {
  const panel = document.querySelector("[data-crosspet-state]");
  if (!panel) return;
  const initial = JSON.stringify(JSON.parse(document.getElementById("crosspet-state").textContent));
  let busy = false;
  let last = 0;
  async function check(force = false) {
    if (busy || document.hidden || (!force && Date.now() - last < 10000)) return;
    busy = true;
    last = Date.now();
    try {
      const response = await fetch(panel.dataset.crosspetState, {cache: "no-store", credentials: "same-origin"});
      if (response.status === 403) { window.location.reload(); return; }
      if (!response.ok) return;
      const data = await response.json();
      const deadline = Number(panel.dataset.deadline);
      if (JSON.stringify(data.state) !== initial || (deadline && data.time >= deadline)) window.location.reload();
    } catch { /* Recheck on the next visible interval or when the connection returns. */ }
    finally { busy = false; }
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) check(true); });
  window.addEventListener("pageshow", event => { if (event.persisted) check(true); });
  window.addEventListener("online", () => check(true));
  window.setInterval(check, 30000);
})();
