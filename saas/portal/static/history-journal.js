(() => {
  const form=document.querySelector('#history-filters');
  const dialog=document.querySelector('#history-detail-dialog');
  if(!form || !dialog) return;
  let timer, controller;
  const query=form.elements.q;
  async function refresh(filter) {
    clearTimeout(timer);
    if(filter) form.elements.kind.value=filter;
    const params=new URLSearchParams(new FormData(form));
    controller?.abort();
    controller=new AbortController();
    const current=controller;
    try {
      const url=location.pathname+'?'+params;
      const response=await fetch(url,{signal:current.signal,credentials:'same-origin'});
      if(!response.ok) throw Error('history');
      const doc=new DOMParser().parseFromString(await response.text(),'text/html');
      const results=doc.querySelector('#history-results');
      if(!results) throw Error('history');
      if(current!==controller) return;
      document.querySelector('#history-results').replaceChildren(...results.childNodes);
      for(const button of form.querySelectorAll('[name=filter]')) button.setAttribute('aria-pressed',String(button.value===form.elements.kind.value));
      history.replaceState(null,'',url);
    } catch(error) {if(error.name!=='AbortError' && current===controller) location.assign(location.pathname+'?'+params);}
  }
  form.addEventListener('submit',e=>{e.preventDefault();refresh(e.submitter?.value);});
  query.addEventListener('input',()=>{clearTimeout(timer);controller?.abort();timer=setTimeout(()=>refresh(),300);});
  form.elements.period.addEventListener('change',()=>refresh());
  document.addEventListener('click',e=>{
    const button=e.target.closest('[data-history-detail]');
    if(!button) return;
    const template=document.getElementById(button.dataset.historyDetail);
    if(!template) return;
    dialog.querySelector('[data-history-body]').replaceChildren(template.content.cloneNode(true));
    dialog.showModal();
  });
})();
