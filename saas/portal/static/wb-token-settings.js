/* Keep settings in place, never send a provider request from polling. */
(() => {
  "use strict";
  const dialog=document.getElementById("wb-token-progress");
  if(!dialog || !dialog.showModal) return;
  const title=document.getElementById("wb-token-progress-title");
  const message=document.getElementById("wb-token-progress-message");
  const next=document.getElementById("wb-token-progress-next");
  const bar=document.getElementById("wb-token-progress-bar");
  const close=document.getElementById("wb-token-progress-close");
  let busy=false, refresh=false, timer=null, generation=0, store=null;
  function show(text,pending=true){message.textContent=text;bar.hidden=!pending;next.hidden=true;}
  function stop(){generation++;if(timer!==null)clearTimeout(timer);timer=null;}
  function open(id,heading,text,locked){
    stop();store=id;refresh=false;busy=locked;title.textContent=heading;show(text);close.disabled=locked;dialog.showModal();
  }
  async function json(response){
    if(response.redirected || !response.headers.get("content-type")?.includes("application/json")) throw Error("Unconfirmed response");
    return response.json();
  }
  function display(data,seq,attempt=0){
    if(!dialog.open || seq!==generation) return;
    busy=false;close.disabled=false;
    const pending=["pending","waiting"].includes(data.state);
    show(data.message,pending);
    if(data.next_at){
      const stamp=new Date(data.next_at);
      if(!Number.isNaN(stamp.valueOf())){next.textContent="Следующая проверка: "+stamp.toLocaleString("ru-RU");next.hidden=false;}
    }
    if(!data.ok || !pending || !data.status_url) return;
    if(attempt>=20){bar.hidden=true;next.textContent="Загрузка продолжится в штатной очереди. Состояние доступно в настройках.";next.hidden=false;return;}
    const url=new URL(data.status_url,location.origin);
    if(url.origin!==location.origin || url.pathname!==location.pathname)return;
    timer=setTimeout(async()=>{
      try{display(await json(await fetch(url,{credentials:"same-origin",cache:"no-store"})),seq,attempt+1);}
      catch{if(seq===generation && dialog.open)show("Не удалось получить состояние. Проверьте синхронизацию в настройках.",false);}
    },3000);
  }
  async function refreshCards(){
    try{
      const response=await fetch(location.pathname,{credentials:"same-origin",cache:"no-store"});
      if(!response.ok || response.redirected)return;
      const doc=new DOMParser().parseFromString(await response.text(),"text/html");
      const old=document.getElementById("store-connections"),fresh=doc.getElementById("store-connections");
      if(!old||!fresh)return;
      const opened=new Set([...old.querySelectorAll(".store-settings-accordion[open]")].map(x=>x.id));
      if(store)opened.add("shop-"+store);
      fresh.querySelectorAll(".store-settings-accordion").forEach(x=>x.open=opened.has(x.id));
      old.replaceWith(fresh);
    }catch{ /* status remains accessible after a normal page reload */ }
  }
  document.addEventListener("submit",async event=>{
    const form=event.target;
    if(!(form instanceof HTMLFormElement)||!form.matches("[data-wb-token-form]"))return;
    event.preventDefault();if(dialog.open||busy)return;
    const body=new FormData(form),action=String(body.get("action")||""),revoke=action.startsWith("revoke");
    // A hidden input named "action" shadows the HTMLFormElement.action property.
    const endpoint=new URL(form.getAttribute("action")||location.pathname,location.origin);if(endpoint.origin!==location.origin)return;
    body.set("settings_tokens","1");
    open(form.dataset.wbStore,revoke?"Отключение доступа":"Проверка API-токена",revoke?"Отключаем отдельный доступ…":"Проверяем и сохраняем ключ…",true);
    const seq=generation;
    try{
      const data=await json(await fetch(endpoint,{method:"POST",body,credentials:"same-origin",cache:"no-store",headers:{"Accept":"application/json"}}));
      form.reset();refresh=Boolean(data.ok);display(data,seq);
    }catch{
      form.reset();refresh=true;
      display({ok:false,state:"unknown",message:"Не удалось получить подтверждение. Проверьте список ключей перед повторной отправкой."},seq);
    }
  });
  document.addEventListener("click",async event=>{
    const button=event.target.closest("[data-wb-token-status]");
    if(!button||dialog.open||busy)return;
    open(button.dataset.wbStore,"Синхронизация WB","Проверяем состояние…",true);refresh=true;const seq=generation;
    try{
      const url=new URL(button.dataset.wbTokenStatus,location.origin);
      if(url.origin!==location.origin||url.pathname!==location.pathname)throw Error("Invalid status");
      display(await json(await fetch(url,{credentials:"same-origin",cache:"no-store"})),seq);
    }catch{display({ok:false,state:"unknown",message:"Состояние пока недоступно."},seq);}
  });
  close.addEventListener("click",()=>{if(!busy)dialog.close();});
  dialog.addEventListener("cancel",event=>{if(busy)event.preventDefault();});
  dialog.addEventListener("close",()=>{stop();busy=false;if(refresh)refreshCards();});
})();
