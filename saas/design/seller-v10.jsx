import React,{useEffect,useLayoutEffect,useRef,useState} from 'react';
import {createRoot} from 'react-dom/client';
import {AppIcon,Button,IconButton,Popover,Overlay} from '@anderhaos/design-react';
const q=(s,r=document)=>r.querySelector(s);
const mount=(node,element)=>createRoot(node).render(element);
const mobile=window.matchMedia('(max-width:899px)');
function ServerPanel({panel}){
 const ref=useRef(null);
 useLayoutEffect(()=>{
   const origin=panel.parentNode,marker=document.createComment('server panel');
   origin.insertBefore(marker,panel);
   ref.current.append(panel);
   return()=>{marker.replaceWith(panel)};
 },[panel]);
 return <div ref={ref} className="v10-server-panel"/>;
}
function Quick({details,panel}){
 const anchor=useRef(null);
 const [open,setOpen]=useState(false),[narrow,setNarrow]=useState(mobile.matches);
 const title=q('summary',details).textContent.trim();
 const label=details.id==='v10-global-discount'?'Общая скидка':'Общий предел скидки';
 useLayoutEffect(()=>{details.hidden=true;return()=>{details.hidden=false}},[details]);
 useEffect(()=>{const change=e=>{setOpen(false);setNarrow(e.matches)};mobile.addEventListener('change',change);return()=>mobile.removeEventListener('change',change)},[]);
 return <div ref={anchor} className="v10-quick-anchor">
   <Button variant="secondary" size="sm" data-v10-quick-trigger={details.id==='v10-global-discount'?'discount':'limit'} aria-haspopup="dialog" aria-expanded={open} onClick={()=>setOpen(!open)}>{title}</Button>
   {narrow?<Overlay open={open} kind="bottom" title={label} label={label} closeLabel="Закрыть" onClose={()=>setOpen(false)}>{open&&<ServerPanel panel={panel}/>}</Overlay>:
   <Popover open={open} anchor={anchor} onClose={()=>setOpen(false)} placement="bottom-end" label={label} role="dialog" width={320}>{open&&<ServerPanel panel={panel}/>}</Popover>}
 </div>;
}
function Theme(){
 const [theme,setTheme]=useState(document.documentElement.dataset.theme||'dark');
 useEffect(()=>{const sync=()=>setTheme(document.documentElement.dataset.theme);window.addEventListener('nosale:theme',sync);return()=>window.removeEventListener('nosale:theme',sync)},[]);
 return <IconButton icon={theme==='dark'?'sun':'moon'} label="Переключить тему" onClick={()=>{const next=theme==='dark'?'light':'dark';document.documentElement.dataset.theme=next;try{localStorage.setItem('nosale.v10.theme',next)}catch{}window.dispatchEvent(new Event('nosale:theme'))}}/>;
}
function arrange(){
 const workspace=q('.inventory-workspace'),summary=q('.compact-summary');
 if(!workspace||!summary)return;
 const left=q('.v10-header-status'),right=q('.v10-header-actions');
 const control=q('.summary-cell--control',summary),fresh=q('.summary-check-state',summary),total=q('.v10-store-total',summary);
 const actions=q('.v10-quick-actions',summary),mode=q('.inventory-view-switch',workspace),sync=q('.wb-sync-form',workspace)||q('form[action="/ozon/refresh/"]',workspace);
 const moves=[[control,left],[fresh,left],[total,left],[actions,right],[mode,right],[sync,right]].filter(([el,target])=>el&&target).map(([el,target])=>{const marker=document.createComment('v10 position');el.before(marker);return {el,target,marker}});
 const adjust=()=>{for(const {el,target,marker} of moves){if(mobile.matches)marker.after(el);else target.append(el)}document.body.classList.toggle('v10-desktop-catalog',!mobile.matches)};
 adjust();mobile.addEventListener('change',adjust);
 const toolbar=q('.section-head',workspace),controls=q('.inventory-actions',workspace),rail=q('.wb-filter-chips',workspace)||q('.wb-filter-chips');
 if(toolbar&&controls&&rail){toolbar.insertBefore(rail,controls);workspace.classList.add('v10-toolbar')}
 const links=q('.wb-quick-links');
 if(links){const row=document.createElement('div');row.className='v10-market-links';row.append(links);workspace.append(row)}
}
function start(){
 if(!document.body.classList.contains('nosale-v10'))return;
 let theme='dark';try{const stored=localStorage.getItem('nosale.v10.theme');if(stored==='light')theme='light'}catch{}
 document.documentElement.dataset.theme=theme;
 document.querySelectorAll('[data-v10-theme]').forEach(node=>mount(node,<Theme/>));
 document.querySelectorAll('[data-v10-icon]').forEach(node=>mount(node,<AppIcon name={node.dataset.v10Icon} size={19}/>));
 arrange();
 document.querySelectorAll('.v10-mobile-menu [data-early-access-open]').forEach(button=>button.addEventListener('click',()=>{button.closest('details').open=false}));
 document.querySelectorAll('.v10-quick-action').forEach(details=>{
   const panel=q('.v10-quick-panel',details);
   if(!panel)return;
   const node=document.createElement('div');details.after(node);mount(node,<Quick details={details} panel={panel}/>);
 });
 document.body.classList.add('v10-enhanced');
}
document.addEventListener('DOMContentLoaded',start);
