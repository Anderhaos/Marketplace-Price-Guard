(() => {
 "use strict";
 const root=document.querySelector('[data-v10-settings]');
 const payment=document.getElementById("subscription-payment");
 if(!root||!payment)return;
 const titles={stores:'Магазины',billing:'Подписка',settings:'Настройки',account:'Аккаунт',help:'Помощь'};
 const apply=()=>{
   const hash=location.hash;
   const explicit=new URLSearchParams(location.search).get('section');
   let section=explicit||(root.dataset.billingEntry==='1'?'billing':root.querySelector('.store-settings-accordion[open]')?'stores':'settings');
   if(/^#(store-connections|shop-|finance-settings|wb-token)/.test(hash))section='stores';
   else if(hash==='#subscription-payment'){section='billing';}
   else if(hash==='#common-settings')section='account';
   else if(/^#(checks-|subscription-settings|notification-settings|notification-open)/.test(hash))section='settings';
   if(root.querySelector('[data-v10-section=stores] .errorlist'))section='stores';
   if(section!=='all'&&!Object.hasOwn(titles,section))section='settings';
   root.dataset.activeSection=section;
   root.querySelectorAll('[data-v10-section]').forEach(el=>{el.hidden=section!=='all'&&!el.dataset.v10Section.split(' ').includes(section);});
   const subscription=document.getElementById('subscription-settings');
   if(subscription)subscription.hidden=!['settings','all'].includes(section);
   root.querySelector('[data-v10-settings-title]').textContent=titles[section]||'Настройки';
   document.querySelectorAll('[data-v10-section-link]').forEach(a=>{
     if(a.dataset.v10SectionLink===(section==='all'?'settings':section))a.setAttribute('aria-current','page');
     else a.removeAttribute('aria-current');
   });
 };
 document.querySelectorAll('[data-payment-open]').forEach(link=>link.addEventListener('click',()=>{if(!payment.open)payment.showModal();}));
 payment.querySelector('[data-payment-close]').addEventListener('click',()=>payment.close());
 window.addEventListener('hashchange',apply);apply();
})();
