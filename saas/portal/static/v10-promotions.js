document.addEventListener('DOMContentLoaded',()=>{
  document.querySelectorAll('.v10-promo-filter-form select').forEach(el=>el.addEventListener('change',()=>el.form.requestSubmit()));
  document.querySelectorAll('[data-promo-description]').forEach(block=>{
    const preview=block.querySelector('[data-promo-preview]'),full=block.querySelector('[data-promo-full]'),button=block.querySelector('[data-promo-more]');
    if(preview.textContent===full.textContent){button.hidden=true;return;}
    button.addEventListener('click',()=>{const open=button.getAttribute('aria-expanded')!=='true';preview.hidden=open;full.hidden=!open;button.setAttribute('aria-expanded',String(open));button.textContent=open?'Свернуть':'Далее…';});
  });
  document.querySelectorAll('[data-promo-open]').forEach(button=>button.addEventListener('click',()=>{const dialog=document.getElementById(button.dataset.promoOpen);if(dialog&&!dialog.open)dialog.showModal();}));
  document.querySelectorAll('[data-promo-enroll]').forEach(form=>{
    const dialog=form.closest('dialog');
    const boxes=[...form.elements].filter(el=>el.type==='checkbox'&&el.name==='nm_id');
    const all=dialog.querySelector('[data-promo-select-all]');
    const count=dialog.querySelector('[data-promo-selected]');
    const submit=dialog.querySelector('[data-promo-submit]');
    if(!all||!count||!submit)return;
    all.hidden=false;
    const update=()=>{
      const selected=boxes.filter(box=>box.checked).length;
      count.textContent='Выбрано: '+selected;
      submit.disabled=selected===0;
      all.disabled=boxes.length===0;
      all.checked=boxes.length>0&&selected===boxes.length;
      all.indeterminate=selected>0&&selected<boxes.length;
    };
    all.addEventListener('change',()=>{boxes.forEach(box=>{box.checked=all.checked;});update();});
    boxes.forEach(box=>box.addEventListener('change',update));
    update();
  });
  // This is the existing local database status endpoint, not a WB refresh.
  // Never reload a dialog or discard a seller's unsubmitted selection.
  const operation=document.querySelector('[data-promo-status-url]');
  if(operation){
    let checks=0,busy=false;
    const timer=setInterval(async()=>{
      if(++checks>120){clearInterval(timer);return;}
      if(document.hidden||busy)return;
      busy=true;
      try{
        const response=await fetch(operation.dataset.promoStatusUrl,{credentials:'same-origin',cache:'no-store'});
        if(!response.ok){clearInterval(timer);return;}
        const data=await response.json();
        if(data.state!==operation.dataset.promoOperation){
          clearInterval(timer);
          if(!['queued','ready','conflict'].includes(data.state)){
            const button=operation.querySelector('button[type=submit]');
            if(button)button.disabled=true;
          }
          const link=operation.querySelector('[data-promo-status-refresh]');
          if(link)link.textContent='Статус изменился — показать результат';
          if(!document.querySelector('dialog[open]')&&!document.querySelector('input[form^="promo-enroll-"]:checked')&&
             !['INPUT','SELECT','TEXTAREA'].includes(document.activeElement?.tagName))location.reload();
        }
      }catch(error){/* A later bounded local check can recover. */}
      finally{busy=false;}
    },15000);
  }
  document.querySelectorAll('.v10-promo-dialog').forEach(dialog=>{
    dialog.querySelector('[data-promo-close]').addEventListener('click',()=>dialog.close());
    dialog.addEventListener('click',e=>{if(e.target!==dialog)return;const r=dialog.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dialog.close();});
  });
});
