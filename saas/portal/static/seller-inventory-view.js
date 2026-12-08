(() => {
  "use strict";
  const grid = document.getElementById("inventory-products");
  const controls = document.querySelector(".inventory-view-switch");
  if (!grid || !controls) return;
  // Enhance native frequency selects only when JS is available. The select
  // remains the submitted source of truth; no automatic save or new values.
  document.querySelectorAll("select[data-frequency-select]").forEach(select => {
    const menu=document.createElement("details");
    menu.className="frequency-menu";
    const trigger=document.createElement("summary");
    trigger.setAttribute("aria-label",select.getAttribute("aria-label") || "Частота проверок");
    const panel=document.createElement("div");
    panel.className="frequency-menu-panel";
    panel.setAttribute("role","group");
    panel.setAttribute("aria-label","Доступные интервалы");
    const options=[...select.options].filter(o=>!o.disabled);
    const buttons=options.map(option=>{
      const button=document.createElement("button");
      button.type="button";
      button.textContent=option.textContent;
      button.dataset.frequencyValue=option.value;
      button.addEventListener("click",()=>{
        select.value=option.value;
        select.dispatchEvent(new Event("change",{bubbles:true}));
        menu.open=false;
        trigger.focus();
      });
      panel.append(button);
      return button;
    });
    const refresh=()=>{
      trigger.textContent=select.selectedOptions[0]?.textContent || "Выберите интервал";
      buttons.forEach(button=>button.setAttribute("aria-pressed",String(button.dataset.frequencyValue===select.value)));
    };
    select.addEventListener("change",refresh);
    menu.append(trigger,panel);
    select.after(menu);
    select.dataset.enhanced="1";
    refresh();
    menu.addEventListener("keydown",event=>{
      if(event.key==="Escape" && menu.open){event.preventDefault();menu.open=false;trigger.focus();}
    });
    document.addEventListener("pointerdown",event=>{if(menu.open&&!menu.contains(event.target))menu.open=false;});
  });
  const key = "nosale.inventory.layout.v1";
  let saved;
  try { saved = localStorage.getItem(key); } catch (_) {}
  const mode = saved === "list" || saved === "cards" ? saved : (matchMedia("(max-width:639px)").matches ? "list" : "cards");
  const buttons = [...controls.querySelectorAll("[data-inventory-view]")];
  const setView = (value, remember) => {
    grid.dataset.view = value;
    buttons.forEach(b => b.setAttribute("aria-pressed", String(b.dataset.inventoryView === value)));
    if (remember) { try { localStorage.setItem(key, value); } catch (_) {} }
  };
  const setExpanded = (card, expanded) => {
    const b = card.querySelector("[data-product-expand]");
    if (!b) return;
    card.classList.toggle("is-expanded", expanded);
    b.setAttribute("aria-expanded", String(expanded));
    b.firstChild.textContent = expanded ? "Свернуть " : "Настроить ";
  };
  controls.dataset.ready = "1";
  setView(mode, false);
  buttons.forEach(b => b.addEventListener("click", () => setView(b.dataset.inventoryView, true)));
  grid.addEventListener("click", event => {
    const button = event.target.closest("[data-product-expand], [data-price-edit-toggle]");
    if (!button) return;
    const card = button.closest(".product-card");
    if (button.hasAttribute("data-price-edit-toggle")) {
      if (grid.dataset.view === "list") setExpanded(card, true);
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
