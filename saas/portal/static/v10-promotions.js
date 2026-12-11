document.addEventListener('DOMContentLoaded',()=>{
  document.querySelectorAll('.v10-promo-filter-form select').forEach(el=>el.addEventListener('change',()=>el.form.requestSubmit()));
  document.querySelectorAll('[data-promo-description]').forEach(block=>{
    const preview=block.querySelector('[data-promo-preview]'),full=block.querySelector('[data-promo-full]'),button=block.querySelector('[data-promo-more]');
    if(preview.textContent===full.textContent){button.hidden=true;return;}
    button.addEventListener('click',()=>{const open=button.getAttribute('aria-expanded')!=='true';preview.hidden=open;full.hidden=!open;button.setAttribute('aria-expanded',String(open));button.textContent=open?'Свернуть':'Далее…';});
  });
  document.querySelectorAll('[data-promo-open]').forEach(button=>button.addEventListener('click',()=>{const dialog=document.getElementById(button.dataset.promoOpen);if(dialog&&!dialog.open)dialog.showModal();}));
  document.querySelectorAll('.v10-promo-dialog').forEach(dialog=>{
    dialog.querySelector('[data-promo-close]').addEventListener('click',()=>dialog.close());
    dialog.addEventListener('click',e=>{if(e.target!==dialog)return;const r=dialog.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dialog.close();});
  });
});
