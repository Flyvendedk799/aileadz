/* Only a revision marker crosses tabs. Each page reloads its own authenticated view. */
(function () {
  const key = "fm:profile-revision";
  let timer;
  function refresh() {
    clearTimeout(timer);
    timer = setTimeout(() => window.dispatchEvent(new Event("fm:profile-changed")), 150);
  }
  window.fmProfileChanged = function () {
    try { localStorage.setItem(key, String(Date.now())); } catch (_) { /* storage disabled */ }
  };
  window.addEventListener("storage", event => { if (event.key === key) refresh(); });
  window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
  document.addEventListener("fm:cv-applied", window.fmProfileChanged);
})();
