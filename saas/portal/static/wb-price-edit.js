(() => {
  "use strict";
  const form = document.getElementById("wb-bulk-price-form");
  if (!form) return;
  const checks = Array.from(document.querySelectorAll(".wb-price-select"));
  const all = document.getElementById("wb-select-all");
  const count = document.getElementById("wb-selected-count");
  function sync() {
    const n = checks.filter(c => c.checked).length;
    count.textContent = "Выбрано: " + n;
    form.dataset.selectionEmpty = String(n === 0);
    all.checked = checks.length > 0 && n === checks.length;
    all.indeterminate = n > 0 && n < checks.length;
    form.querySelectorAll("button[type=submit]").forEach(b=>b.disabled=n===0);
  }
  all.addEventListener("change", () => { const next=!checks.some(c=>c.checked);checks.forEach(c => {c.checked=next;});sync(); });
  checks.forEach(c => c.addEventListener("change", sync));
  sync();
  document.querySelectorAll("[data-price-edit-toggle]").forEach(button => button.addEventListener("click", () => {
    const panel = document.getElementById(button.dataset.priceEditToggle);
    if (!panel) return;
    panel.hidden = !panel.hidden;
    button.setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) panel.querySelector("input[type=number]").focus();
  }));
})();
