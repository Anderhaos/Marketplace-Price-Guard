/* Native validated POST, progressively enhanced. No AJAX retries, guessed
   success, or disabled successful controls in the POST payload. */
(() => {
  "use strict";
  let pending = null, submitter = null, previousAria = null, originalNodes = [];
  const progress = document.getElementById("owner-action-progress");
  const flashes = document.querySelector(".owner-flashes");
  if (flashes) {
    flashes.classList.add("is-floating");
    for (const button of flashes.querySelectorAll(".owner-flash-dismiss")) {
      button.hidden = false;
      button.addEventListener("click", () => button.closest(".owner-flash").remove());
    }
  }
  function reset() {
    if (pending) pending.removeAttribute("aria-busy");
    if (submitter) {
      submitter.classList.remove("is-submitting");
      if (previousAria === null) submitter.removeAttribute("aria-disabled");
      else submitter.setAttribute("aria-disabled", previousAria);
      if (submitter.tagName === "BUTTON") submitter.replaceChildren(...originalNodes);
    }
    pending = null;
    submitter = null;
    originalNodes = [];
    if (progress) progress.hidden = true;
  }
  window.addEventListener("pageshow", event => { if (event.persisted) reset(); });
  document.addEventListener("submit", event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== "post" ||
        event.defaultPrevented) return;
    if (pending) { event.preventDefault(); return; }
    pending = form;
    form.setAttribute("aria-busy", "true");
    submitter = event.submitter;
    if (submitter) {
      previousAria = submitter.getAttribute("aria-disabled");
      submitter.setAttribute("aria-disabled", "true");
      submitter.classList.add("is-submitting");
      if (submitter.tagName === "BUTTON") {
        originalNodes = Array.from(submitter.childNodes);
        submitter.textContent = "Выполняется…";
      }
    }
    if (progress) progress.hidden = false;
    queueMicrotask(() => { if (event.defaultPrevented) reset(); });
  });
  document.documentElement.dataset.ownerActionsReady = "true";
})();
