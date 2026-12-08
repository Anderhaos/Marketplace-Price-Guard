(() => {
  "use strict";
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
})();
