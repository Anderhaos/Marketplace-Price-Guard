(() => {
  "use strict";
  const grid = document.getElementById("inventory-products");
  const controls = document.querySelector(".inventory-view-switch");
  if (!grid || !controls) return;
  const key = "nosale.inventory.layout.v1";
  let saved;
  try { saved = localStorage.getItem(key); } catch (_) {}
  let mode = saved === "list" || saved === "cards" || saved === "batch" ? saved : (document.body.classList.contains("marketplace-ozon")?"cards":"list");
  const workspace=grid.closest(".inventory-workspace");
  const narrow=window.matchMedia("(max-width: 899px)");
  const buttons = [...controls.querySelectorAll("[data-inventory-view]")];
  const setView = (value, remember) => {
    if(value==="batch"&&!controls.querySelector('[data-inventory-view=batch]'))value="cards";
    grid.querySelectorAll(".product-card.is-expanded").forEach(card=>setExpanded(card,false));
    mode=value;
    grid.dataset.view=value==="batch"?(narrow.matches?"cards":"list"):value;
    workspace.dataset.v10Mode=value;
    buttons.forEach(b => b.setAttribute("aria-pressed", String(b.dataset.inventoryView === value)));
    if(value!=="batch")grid.querySelectorAll(".wb-price-select:checked").forEach(box=>{
      box.checked=false;box.dispatchEvent(new Event("change",{bubbles:true}));
    });
    if (remember) { try { localStorage.setItem(key, value); } catch (_) {} }
    document.dispatchEvent(new CustomEvent("nosale:inventory-mode",{detail:value}));
  };
  const setExpanded = (card, expanded) => {
    if(expanded)grid.querySelectorAll(".product-card.is-expanded").forEach(other=>{if(other!==card)setExpanded(other,false)});
    const b = card.querySelector("[data-product-expand]");
    if (!b) return;
    card.classList.toggle("is-expanded", expanded);
    b.setAttribute("aria-expanded", String(expanded));
    b.firstChild.textContent = expanded ? "Свернуть " : "Настроить ";
    if(!narrow.matches)grid.dispatchEvent(new CustomEvent("nosale:product-context",{detail:{card,open:expanded}}));
  };
  const sort=document.getElementById("inventory-sort");
  document.querySelectorAll("[data-sort][data-sort-reverse]").forEach(button=>{
    const active=sort&&[button.dataset.sort,button.dataset.sortReverse].includes(sort.value);
    button.dataset.active=String(!!active);
    if(active)button.append(["price_desc","name_desc","discount","floor_desc","status_desc"].includes(sort.value)?" ↓":" ↑");
    button.addEventListener("click",()=>{
      if(!sort)return;
      sort.value=sort.value===button.dataset.sort?button.dataset.sortReverse:button.dataset.sort;
      sort.form.requestSubmit();
    });
  });
  controls.dataset.ready = "1";
  setView(mode, false);
  narrow.addEventListener("change",()=>setView(mode,false));
  buttons.forEach(b => b.addEventListener("click", () => setView(b.dataset.inventoryView, true)));
  grid.addEventListener("click", event => {
    const button = event.target.closest("[data-product-expand], [data-price-edit-toggle]");
    if (!button) return;
    const card = button.closest(".product-card");
    if (!card) return;
    if (button.hasAttribute("data-price-edit-toggle")) {
      if (!card.classList.contains("is-expanded")) setExpanded(card, true);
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
