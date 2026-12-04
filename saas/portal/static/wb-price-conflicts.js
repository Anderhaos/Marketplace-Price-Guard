(() => {
  "use strict";
  const dialog=document.getElementById("wb-conflicts");
  if(dialog){
    const form=document.getElementById("wb-conflict-form");
    const rows=[...form.querySelectorAll("[data-conflict-key]")];
    const selected=new Map();
    const update=()=>{
      rows.forEach(row=>row.querySelectorAll("[data-side]").forEach(b=>b.setAttribute("aria-pressed",String(selected.get(row.dataset.conflictKey)===b.dataset.side))));
      form.querySelector("#wb-conflict-count").textContent=selected.size+" из "+rows.length;
      form.querySelector("button[type=submit]").disabled=selected.size!==rows.length;
      form.elements.choices.value=JSON.stringify(Object.fromEntries(selected));
    };
    form.addEventListener("click",event=>{
      const button=event.target.closest("button");
      if(!button)return;
      if(button.dataset.side){
        selected.set(button.closest("[data-conflict-key]").dataset.conflictKey,button.dataset.side);update();
      }else if(button.dataset.chooseAll){
        rows.forEach(row=>selected.set(row.dataset.conflictKey,button.dataset.chooseAll));update();
      }else if(button.hasAttribute("data-conflicts-close"))dialog.close();
    });
    document.querySelectorAll("[data-conflicts-open]").forEach(b=>b.addEventListener("click",()=>dialog.showModal()));
    form.addEventListener("submit",event=>{if(selected.size!==rows.length)event.preventDefault();});
    update();
    // Display newly detected conflicts on the next dashboard load. Closing
    // does not submit or discard the durable conflict.
    if(!document.querySelector("dialog[open]"))dialog.showModal();
    return;
  }
  const status=document.querySelector("[data-price-state][data-status-url]");
  if(!status||!["queued","ready","sending","submitted"].includes(status.dataset.priceState))return;
  let dirty=false, checks=0;
  document.addEventListener("input",()=>{dirty=true;});
  const timer=setInterval(async()=>{
    if(++checks>120){clearInterval(timer);return;}
    if(document.hidden)return;
    try{
      const response=await fetch(status.dataset.statusUrl,{credentials:"same-origin",cache:"no-store"});
      if(!response.ok){clearInterval(timer);return;}
      const data=await response.json();
      if(!["queued","ready","sending","submitted","conflict"].includes(data.state)){clearInterval(timer);return;}
      if(data.state!=="conflict")return;
      clearInterval(timer);
      if(!dirty&&!document.querySelector("dialog[open]")&&!["INPUT","TEXTAREA","SELECT"].includes(document.activeElement?.tagName)){
        location.reload();
      }else{
        const link=document.createElement("a");link.href=location.pathname+location.search+"#wb-conflicts";
        link.textContent="Обнаружены конфликты — открыть";link.addEventListener("click",e=>{e.preventDefault();location.reload();});status.append(link);
      }
    }catch(error){/* Next bounded local status check; no WB request. */}
  },15000);
})();
