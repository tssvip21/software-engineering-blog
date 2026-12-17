/* Pending actions belong to the current room member. */
(() => {
  "use strict";
  const context = document.body.dataset.navigationContext;
  const actionPrefix = context ? "taily7:" + context + ":" : null;
  function clearOtherRequests(keep) {
    try {
      for (const key of Object.keys(sessionStorage)) {
        if (key.startsWith("taily7:") && (!keep || !key.startsWith(keep))) sessionStorage.removeItem(key);
      }
    } catch (_) { /* Storage may be unavailable in private browsing. */ }
  }
  // A previous version stored pending writes by room, without an actor.
  // Keep only their opaque receipt tokens; the server checks current ownership.
  const previousEndpoint = document.body.dataset.actionEndpoint7;
  if (actionPrefix && previousEndpoint) {
    const oldPrefix = "taily7:" + previousEndpoint + ":";
    try {
      for (const key of Object.keys(sessionStorage)) {
        if (!key.startsWith(oldPrefix)) continue;
        try {
          const old = JSON.parse(sessionStorage.getItem(key));
          const scoped = actionPrefix + key.slice("taily7:".length);
          if (old && typeof old.token === "string" && /^[0-9a-f-]{36}$/i.test(old.token) &&
              key.startsWith(oldPrefix + old.operation + ":" + old.module + ":") && !sessionStorage.getItem(scoped)) {
            sessionStorage.setItem(scoped, JSON.stringify({previousToken: old.token}));
          }
        } catch (_) { /* A malformed old entry cannot be recovered. */ }
      }
    } catch (_) { /* Storage is optional. */ }
  }
  if (actionPrefix) clearOtherRequests(actionPrefix);
  document.addEventListener("submit", event => {
    if (event.target.matches("form[data-sign-out]")) clearOtherRequests(null);
  });
  window.PetnoteRequests = Object.freeze({clear: () => clearOtherRequests(null)});
})();
