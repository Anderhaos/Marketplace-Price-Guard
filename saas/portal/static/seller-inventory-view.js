(() => {
  "use strict";
  const grid = document.getElementById("inventory-products");
  const controls = document.querySelector(".inventory-view-switch");
  if (!grid || !controls) return;
  const key = "nosale.inventory.layout.v1";
  let saved;
  try { saved = localStorage.getItem(key); } catch (_) {}
  const mode = saved === "list" || saved === "cards" ? saved : "list";
  const buttons = [...controls.querySelectorAll("[data-inventory-view]")];
  const setView = (value, remember) => {
    grid.dataset.view = value;
    grid.querySelectorAll(".product-card").forEach(card=>{
      card.classList.toggle("ds-card",value==="cards");
      card.classList.toggle("ds-card--padded",value==="cards");
    });
    buttons.forEach(b => b.setAttribute("aria-pressed", String(b.dataset.inventoryView === value)));
    if (remember) { try { localStorage.setItem(key, value); } catch (_) {} }
  };
  const setExpanded = (card, expanded) => {
    const b = card.querySelector("[data-product-expand]");
    if (!b) return;
    card.classList.toggle("is-expanded", expanded);
    b.setAttribute("aria-expanded", String(expanded));
    b.querySelector("[data-expand-label]").textContent = expanded ? "Свернуть" : "Правила";
  };
  controls.dataset.ready = "1";
  setView(mode, false);
  buttons.forEach(b => b.addEventListener("click", () => setView(b.dataset.inventoryView, true)));
  grid.addEventListener("click", event => {
    const button = event.target.closest("[data-product-expand], [data-price-edit-toggle]");
    if (!button) return;
    const card = button.closest(".product-card");
    if (button.hasAttribute("data-price-edit-toggle")) {
      setExpanded(card, true);
    } else {
      setExpanded(card, !card.classList.contains("is-expanded"));
    }
  }, true);
  grid.querySelectorAll(".product-image img").forEach(img => {
    const fallback = () => img.parentElement.classList.add("is-missing");
    img.addEventListener("error", fallback);
    if (img.complete && img.naturalWidth === 0) fallback();
  });
})();
