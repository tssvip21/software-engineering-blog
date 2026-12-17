(() => {
  "use strict";
  const form = document.querySelector("form[data-backup-preview]");
  if (!form || !window.fetch || !window.DOMParser) return;
  form.addEventListener("submit", async event => {
    const file = form.elements.backup;
    if (!file.files.length || event.defaultPrevented) return;
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    const status = form.querySelector('[role="status"]');
    if (button.disabled) return;
    button.disabled = true;
    status.textContent = "백업을 확인하고 있어요.";
    try {
      const response = await fetch(form.action || location.href, {
        method: "POST", body: new FormData(form), credentials: "same-origin", mode: "same-origin"
      });
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const result = page.querySelector("[data-backup-result]");
      if (!response.ok || !result) {
        status.textContent = response.status === 413 ? "파일 크기 한도를 확인해 주세요."
          : "파일을 확인할 수 없어요. 펫노트 백업 JSON을 다시 선택해 주세요.";
        return;
      }
      // Move the actual input so the confirmation submits the same locally held File.
      // Without JavaScript the server offers a new picker and checks the signed digest.
      const replacement = document.importNode(result, true);
      const placeholder = replacement.querySelector('input[type="file"]');
      const originalPanel = form.closest("[data-backup-result]");
      const originalField = file.parentElement;
      placeholder.replaceWith(file);
      replacement.querySelector('label[for="backup"]').textContent = "미리 본 백업 파일";
      file.addEventListener("change", () => {
        originalField.append(file);
        replacement.replaceWith(originalPanel);
        status.textContent = "";
        if (file.files.length) form.requestSubmit();
        else file.focus();
      }, {once: true});
      originalPanel.replaceWith(replacement);
      const heading = replacement.querySelector("h2");
      heading.tabIndex = -1;
      heading.focus();
    } catch {
      status.textContent = "연결이 끊겼어요. 선택한 파일로 다시 시도해 주세요.";
    } finally {
      button.disabled = false;
    }
  });
})();
