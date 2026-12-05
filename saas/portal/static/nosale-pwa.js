(() => {
  "use strict";
  const install = document.getElementById("nosale-pwa-install");
  const update = document.getElementById("nosale-pwa-update");
  const hint = document.getElementById("nosale-pwa-hint");
  const offline = document.getElementById("nosale-pwa-offline");
  const authenticated = document.body.dataset.nosaleAuthenticated === "1";
  let deferred, registration, updating = false;
  const standalone = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform==="MacIntel" && navigator.maxTouchPoints>1);
  function say(text) { if(hint){hint.textContent=text;hint.hidden=!text;} }
  function connectivity(){if(offline)offline.hidden=navigator.onLine;}
  connectivity();
  addEventListener("online",connectivity);
  addEventListener("offline",connectivity);
  // No background sync. Prevent normal form mutations when definitely offline.
  document.addEventListener("submit",event=>{
    if(!navigator.onLine && (event.target.method||"").toLowerCase()==="post"){
      event.preventDefault();connectivity();
      if(offline)offline.scrollIntoView({block:"nearest"});
    }
  },true);
  // A restored history entry may belong to a prior logged-in user.
  if(authenticated){
    addEventListener("pagehide",()=>{document.documentElement.style.visibility="hidden";});
    addEventListener("pageshow",event=>{
      if(event.persisted){location.reload();}
      else document.documentElement.style.visibility="";
    });
  }
  if(!install || !update || !window.isSecureContext || !("serviceWorker" in navigator))return;
  install.hidden = standalone() || !ios;
  addEventListener("beforeinstallprompt",event=>{
    event.preventDefault();
    deferred=event;install.hidden=standalone();
  });
  install.addEventListener("click",async()=>{
    if(deferred){
      const prompt=deferred;deferred=null;install.hidden=true;
      try{await prompt.prompt();const choice=await prompt.userChoice;
        say(choice.outcome==="accepted"?"Установка запрошена.":"Установка отменена.");
      }catch(_){say("Откройте меню браузера и выберите установку приложения.");}
    }else if(ios){
      say("В Safari: «Поделиться» → «На экран Домой».");
    }
  });
  addEventListener("appinstalled",()=>{deferred=null;install.hidden=true;say("NoSale установлено.");});
  function offerUpdate(){if(registration?.waiting)update.hidden=false;}
  navigator.serviceWorker.addEventListener("controllerchange",()=>{
    if(updating){updating=false;location.reload();}
  });
  update.addEventListener("click",()=>{
    if(!registration?.waiting){update.hidden=true;return;}
    updating=true;update.disabled=true;
    registration.waiting.postMessage({type:"NOSALE_ACTIVATE_UPDATE"});
    say("Применяется обновление.");
  });
  async function register(){
    try{
      registration=await navigator.serviceWorker.register("/sw.js");
      offerUpdate();
      registration.addEventListener("updatefound",()=>{
        const worker=registration.installing;
        worker?.addEventListener("statechange",()=>{
          if(worker.state==="installed"&&navigator.serviceWorker.controller)offerUpdate();
        });
      });
    }catch(_){/* Site remains usable without PWA. */}
  }
  if(document.readyState==="complete")register();else addEventListener("load",register,{once:true});
})();
