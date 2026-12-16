/* Trial entry and exit: one start request per click, and a confirmation before the data is deleted. */
(() => {
  "use strict";
  const TITLE = "체험을 종료하시겠어요?";
  const TEXT = "체험 중 등록한 반려동물과 기록은 모두 삭제되며 복구할 수 없습니다.";

  function token() {
    if (window.crypto?.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map(b => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  function dialog() {
    let box = document.getElementById("trial-end-dialog");
    if (box) return box;
    box = document.createElement("dialog");
    box.id = "trial-end-dialog";
    box.className = "trial-dialog";
    box.setAttribute("aria-labelledby", "trial-end-title");
    box.setAttribute("aria-describedby", "trial-end-text");
    const title = document.createElement("h2");
    title.id = "trial-end-title"; title.textContent = TITLE;
    const text = document.createElement("p");
    text.id = "trial-end-text"; text.textContent = TEXT;
    const actions = document.createElement("div");
    actions.className = "trial-dialog-actions";
    const cancel = document.createElement("button");
    cancel.type = "button"; cancel.value = "cancel"; cancel.textContent = "취소";
    const confirm = document.createElement("button");
    confirm.type = "button"; confirm.value = "end"; confirm.className = "is-danger"; confirm.textContent = "체험 종료";
    actions.append(cancel, confirm);
    box.append(title, text, actions);
    cancel.addEventListener("click", () => box.close("cancel"));
    confirm.addEventListener("click", () => box.close("end"));
    document.body.append(box);
    return box;
  }

  function begin(form, event) {
    if (form.dataset.busy === "1") { event.preventDefault(); return; }
    form.dataset.busy = "1";
    const field = form.querySelector("input[name=token]");
    if (field && !field.value) field.value = token();
    const button = form.querySelector("button");
    if (button) {
      button.dataset.label = button.textContent;
      button.textContent = "준비하는 중…";
      button.setAttribute("aria-busy", "true");
      // Disable after the browser has taken this submission.
      setTimeout(() => { button.disabled = true; }, 0);
    }
  }

  function finish(form, event) {
    if (form.dataset.confirmed === "1") return;
    // Ahead of the sign-out handler, which would otherwise clear pending requests on a cancelled exit.
    event.preventDefault();
    event.stopPropagation();
    const box = dialog();
    if (typeof box.showModal !== "function") {
      if (!window.confirm(`${TITLE}\n${TEXT}`)) return;
      submitConfirmed(form);
      return;
    }
    box.returnValue = "";
    box.addEventListener("close", () => { if (box.returnValue === "end") submitConfirmed(form); }, {once: true});
    box.showModal();
    box.querySelector("button[value=cancel]").focus();
  }

  function submitConfirmed(form) {
    form.dataset.confirmed = "1";
    let field = form.querySelector("input[name=confirm]");
    if (!field) {
      field = document.createElement("input");
      field.type = "hidden"; field.name = "confirm"; field.value = "1";
      form.append(field);
    }
    const button = form.querySelector("button");
    if (button) { button.textContent = "종료하는 중…"; button.setAttribute("aria-busy", "true"); }
    if (typeof form.requestSubmit === "function") form.requestSubmit(); else form.submit();
    if (button) setTimeout(() => { button.disabled = true; }, 0);
  }

  document.addEventListener("submit", event => {
    const form = event.target;
    if (form.matches?.("form[data-trial-start]")) begin(form, event);
    else if (form.matches?.("form[data-trial-end]")) finish(form, event);
  }, true);

  // A page restored from the back-forward cache must not keep a busy or confirmed state.
  window.addEventListener("pageshow", () => {
    document.querySelectorAll("form[data-trial-start], form[data-trial-end]").forEach(form => {
      delete form.dataset.busy; delete form.dataset.confirmed;
      form.querySelector("input[name=confirm]")?.remove();
      const button = form.querySelector("button");
      if (button) {
        button.disabled = false; button.removeAttribute("aria-busy");
        if (button.dataset.label) button.textContent = button.dataset.label;
      }
      const field = form.querySelector("input[name=token]");
      if (field) field.value = "";
    });
  });
})();
