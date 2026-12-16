(() => {
  "use strict";
  const button = document.querySelector("[data-report-print]");
  const status = document.querySelector("[data-report-status]");
  const { roomState, navigationContext } = document.body.dataset;

  button.addEventListener("click", async () => {
    if (button.disabled) return;
    button.disabled = true;
    status.textContent = "열람 권한을 확인하고 있어요.";
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch(roomState, {
        cache: "no-store", credentials: "same-origin", mode: "same-origin", signal: controller.signal,
      });
      const access = response.headers.get("X-Petnote-Access");
      if (response.redirected || [401, 403, 404].includes(response.status) ||
          (access && access !== navigationContext)) {
        document.body.replaceChildren();
        location.reload();
        return;
      }
      if (!response.ok || !access) throw new Error();
      status.textContent = "";
      if (button.isConnected && !document.hidden) window.print();
    } catch {
      status.textContent = "열람 권한을 확인하지 못했어요. 연결을 확인한 뒤 다시 시도해 주세요.";
    } finally {
      clearTimeout(timeout);
      button.disabled = false;
    }
  });
})();
