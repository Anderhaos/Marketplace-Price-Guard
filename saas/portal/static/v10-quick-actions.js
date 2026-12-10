(() => {
  "use strict";
  const actions=[...document.querySelectorAll(".v10-quick-action")];
  const align=action=>{
    const panel=action.querySelector(".v10-quick-panel");
    panel.style.transform="";
    if(!action.open)return;
    const r=panel.getBoundingClientRect();
    const shift=Math.max(12-r.left,0)-Math.max(r.right-innerWidth+12,0);
    if(shift)panel.style.transform="translateX("+Math.round(shift)+"px)";
  };
  actions.forEach(action=>action.addEventListener("toggle",()=>{
    if(!action.open)return;
    actions.filter(other=>other!==action).forEach(other=>other.open=false);
    align(action);
    action.querySelector("input[type=number]:not([disabled])")?.focus();
  }));
  document.addEventListener("pointerdown",event=>actions.forEach(action=>{
    if(action.open&&!action.contains(event.target))action.open=false;
  }));
  document.addEventListener("keydown",event=>{
    if(event.key!=="Escape")return;
    actions.filter(action=>action.open).forEach(action=>{
      action.open=false;
      action.querySelector("summary").focus();
    });
  });
  window.addEventListener("resize",()=>actions.forEach(align));
})();
