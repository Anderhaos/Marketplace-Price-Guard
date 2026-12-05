(() => {
  const form = document.getElementById("smart-command");
  if (!form) return;
  const btn = form.querySelector('button[type="submit"]');
  form.addEventListener("submit", event => {
    if (event.defaultPrevented) return;
    btn.disabled = true;
    form.dispatchEvent(new Event("smart-command-submit"));
    btn.textContent = "Обработка…";
    form.setAttribute("aria-busy", "true");
  });
  const history = document.querySelector(".smart-history");
  if (history) history.scrollTop = history.scrollHeight;
  window.addEventListener("pageshow", e => {
    if (e.persisted && form.getAttribute("aria-busy") === "true") location.reload();
  });
})();
