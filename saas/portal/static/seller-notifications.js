/* Shared notification feed. GET is read-only; receipts are sent only for visible rows. */
(() => {
  function updateCount(count, center) {
    if (!Number.isSafeInteger(count) || count < 0) throw new Error('invalid count');
    const navCount = document.querySelector('.nav-notification-count');
    if (navCount) {
      navCount.textContent = String(count);
      navCount.style.display = count === 0 ? 'none' : '';
    }
    document.querySelector('.nav-notifications')?.setAttribute('aria-label', 'Уведомления, непрочитано: ' + count);
    const heading = center?.querySelector('.notice-center-head .compact-page-count');
    if (heading) {
      heading.textContent = count ? count + ' новых тем' : '';
      heading.style.display = count === 0 ? 'none' : '';
    }
    const markAll = center?.querySelector('.notice-center-head form');
    if (markAll) markAll.style.display = count === 0 ? 'none' : '';
  }

  function observeFeed(center, isVisible) {
    const csrf = center?.querySelector('.notice-center-head input[name="csrfmiddlewaretoken"]')?.value;
    if (!center || !csrf || !('IntersectionObserver' in window)) return async () => {};
    const nodes = [...center.querySelectorAll('.notice-row[data-notice-source][data-notice-id]')];
    const pending = new Map();
    let stopped = false, timer = null, inflight = null;
    const visible = () => !stopped && isVisible() && document.visibilityState === 'visible';
    const schedule = () => {
      if (timer !== null || !visible()) return;
      timer = window.setTimeout(() => { timer = null; send(); }, 200);
    };
    function send() {
      if (inflight || !pending.size || !visible()) return;
      const batch = [...pending.values()].slice(0,24);
      for (const row of batch) pending.delete(row.source+':'+row.id);
      inflight = (async () => {
        let success = false;
        try {
          const res = await fetch(center.dataset.viewedUrl, {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type':'application/json','X-CSRFToken':csrf},
            body: JSON.stringify({
              events:batch.filter(x=>x.source==='event').map(x=>x.id),
              reports:batch.filter(x=>x.source==='report').map(x=>x.id)
            })
          });
          if (!res.ok) throw new Error('read receipt not accepted');
          const result = await res.json();
          updateCount(result.unread, center);
          success = true;
          for (const row of batch) {
            row.node.querySelector('.notice-new')?.remove();
            row.node.removeAttribute('data-notice-source');
            row.node.removeAttribute('data-notice-id');
          }
        } catch (_) {
          // No confirmed receipt: keep the unread marker. Reopening can retry.
        } finally {
          inflight = null;
          if (success && pending.size) schedule();
        }
      })();
    }
    const observer = new IntersectionObserver(entries => {
      if (!visible()) return;
      for (const entry of entries) {
        if (!entry.isIntersecting || entry.intersectionRect.height < Math.min(72,entry.boundingClientRect.height*.45)) continue;
        const node=entry.target, source=node.dataset.noticeSource, id=Number(node.dataset.noticeId);
        if (!['event','report'].includes(source) || !Number.isSafeInteger(id) || id<1) continue;
        pending.set(source+':'+id,{source,id,node});
        observer.unobserve(node);
      }
      if (pending.size) schedule();
    }, {threshold:[0,.15,.45]});
    const onVisibility = () => {
      if (!visible()) return;
      for (const node of nodes) {
        if (node.dataset.noticeId) { observer.unobserve(node); observer.observe(node); }
      }
      if (pending.size) schedule();
    };
    nodes.forEach(node=>observer.observe(node));
    document.addEventListener('visibilitychange',onVisibility);
    return async () => {
      stopped=true;
      observer.disconnect();
      document.removeEventListener('visibilitychange',onVisibility);
      if (timer!==null) window.clearTimeout(timer);
      pending.clear();
      if (inflight) await inflight;
    };
  }

  const standalone = document.querySelector('main .notice-center[data-viewed-url]');
  let stopStandalone=observeFeed(standalone,()=>!document.querySelector('dialog[open]'));
  const dialog=document.getElementById('notification-inbox');
  const bell=document.querySelector('.nav-notifications');
  if (!dialog || !bell || typeof dialog.showModal!=='function') return;
  const feed=document.getElementById('notification-inbox-feed');
  const status=document.getElementById('notification-inbox-status');
  const body=document.getElementById('notification-inbox-body');
  let stop=async()=>{}, controller=null, version=0, current=new URL(dialog.dataset.feedUrl,location.origin);
  let barrier=Promise.resolve(), marking=false;
  function resetObserver() {
    const previous=stop;
    stop=async()=>{};
    barrier=Promise.all([barrier,previous()]).then(()=>{});
    return barrier;
  }
  function showStatus(text) {
    status.textContent=text; status.hidden=!text;
  }
  async function load(url) {
    const stamp=++version;
    controller?.abort();
    controller=new AbortController();
    const signal=controller.signal;
    await resetObserver();
    if (stamp!==version || !dialog.open) return;
    current=new URL(url,location.origin);
    current.searchParams.set('popup','1');
    const previousCenter=feed.querySelector('.notice-center');
    feed.setAttribute('aria-busy','true');
    const targetType=current.searchParams.get('type')||'all';
    feed.querySelectorAll('.notice-tabs a').forEach(link=>{
      const selected=new URL(link.getAttribute('href'),current).searchParams.get('type')===targetType;
      link.toggleAttribute('data-pending',selected);
    });
    if (!previousCenter) showStatus('Загрузка уведомлений…');
    else showStatus('');
    try {
      const res=await fetch(current,{credentials:'same-origin',cache:'no-store',signal,headers:{'Accept':'application/json'}});
      if (!res.ok || res.redirected) throw new Error('load failed');
      const data=await res.json();
      if (stamp!==version || !dialog.open) return;
      if (typeof data.html!=='string') throw new Error('invalid feed');
      const template=document.createElement('template');
      template.innerHTML=data.html;
      const incoming=template.content.querySelector('.notice-center[data-viewed-url]');
      if (!incoming) throw new Error('missing feed');
      feed.replaceChildren(template.content);
      const center=feed.querySelector('.notice-center[data-viewed-url]');
      const list=center.querySelector('.notice-list');
      if(list) list.scrollTop=0;
      body.scrollTop=0;
      updateCount(data.unread,center);
      showStatus('');
      stop=observeFeed(center,()=>dialog.open);
    } catch (error) {
      if (error.name==='AbortError' || stamp!==version || !dialog.open) return;
      showStatus('Не удалось загрузить уведомления. Повторите попытку.');
      if (previousCenter) stop=observeFeed(previousCenter,()=>dialog.open);
    } finally {
      if (stamp===version) {
        feed.removeAttribute('aria-busy');
        feed.querySelectorAll('[data-pending]').forEach(link=>link.removeAttribute('data-pending'));
      }
    }
  }
  bell.addEventListener('click',async event=>{
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button!==0) return;
    event.preventDefault();
    if (dialog.open) return;
    dialog.showModal();
    await stopStandalone();
    if (dialog.open) load(dialog.dataset.feedUrl);
  });
  document.getElementById('notification-inbox-close').addEventListener('click',()=>dialog.close());
  dialog.addEventListener('click',event=>{
    if (event.target!==dialog) return;
    const r=dialog.getBoundingClientRect();
    if (event.clientX<r.left || event.clientX>r.right || event.clientY<r.top || event.clientY>r.bottom) dialog.close();
  });
  dialog.addEventListener('close',()=>{
    ++version;
    controller?.abort();
    resetObserver();
    feed.removeAttribute('aria-busy');
    feed.replaceChildren();
    showStatus('Загрузка уведомлений…');
    stopStandalone=observeFeed(standalone,()=>!document.querySelector('dialog[open]'));
  });
  feed.addEventListener('click',event=>{
    const link=event.target.closest('.notice-tabs a,.notice-pages a');
    if (!link || marking || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    load(new URL(link.getAttribute('href'),dialog.dataset.feedUrl.startsWith('http')?dialog.dataset.feedUrl:new URL(dialog.dataset.feedUrl,location.origin)));
  });
  feed.addEventListener('submit',async event=>{
    const form=event.target.closest('.notice-center-head form');
    if (!form) return;
    event.preventDefault();
    if (marking) return;
    marking=true;
    const button=form.querySelector('button');
    if (button) button.disabled=true;
    const stamp=version;
    try {
      await resetObserver();
      const data=new FormData(form);
      data.set('popup','1');
      const res=await fetch(form.action,{method:'POST',credentials:'same-origin',body:data});
      if (!res.ok || res.redirected) throw new Error('read failed');
      const result=await res.json();
      updateCount(result.unread,feed.querySelector('.notice-center'));
      if (dialog.open && stamp===version) await load(current);
    } catch (_) {
      if (dialog.open && stamp===version) {
        showStatus('Не удалось отметить уведомления прочитанными. Повторите попытку.');
        stop=observeFeed(feed.querySelector('.notice-center'),()=>dialog.open);
      }
    } finally {marking=false;if (button) button.disabled=false;}
  });
})();
