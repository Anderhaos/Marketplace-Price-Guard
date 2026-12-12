import React,{useEffect,useLayoutEffect,useRef,useState} from 'react';
import {createRoot} from 'react-dom/client';
import {AppIcon,Button,IconButton,Popover,Overlay,Switch} from '@anderhaos/design-react';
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
function ProductContext({frame,grid}){
 const [card,setCard]=useState(null);
 const previous=useRef(null);
 const close=()=>setCard(null);
 useLayoutEffect(()=>{
   frame.classList.toggle('v10-with-context',!!card);
   const old=previous.current;
   if(old&&old!==card){
     old.classList.remove('is-expanded');
     const button=q('[data-product-expand]',old);
     if(button){button.setAttribute('aria-expanded','false');button.firstChild.textContent='Настроить ';}
   }
   previous.current=card;
   return()=>frame.classList.remove('v10-with-context');
 },[card,frame]);
 useEffect(()=>{
   const onOpen=e=>setCard(current=>current===e.detail.card&&!e.detail.open?null:e.detail.open?e.detail.card:current);
   const onMode=()=>close();
   const onResize=e=>{if(e.matches)close()};
   const onKey=e=>{if(e.key==='Escape'&&!document.querySelector('dialog:modal,.ds-popover:not([hidden])'))close()};
   grid.addEventListener('nosale:product-context',onOpen);
   document.addEventListener('nosale:inventory-mode',onMode);
   mobile.addEventListener('change',onResize);
   document.addEventListener('keydown',onKey);
   return()=>{grid.removeEventListener('nosale:product-context',onOpen);document.removeEventListener('nosale:inventory-mode',onMode);mobile.removeEventListener('change',onResize);document.removeEventListener('keydown',onKey)};
 },[grid]);
 if(!card)return null;
 const panel=q('.product-card-detail',card)||previous.current===card&&q('.v10-context-body .product-card-detail');
 if(!panel)return null;
 return <aside className="v10-context" aria-label="Настройки товара">
   <header className="v10-context-head"><h2>Настройки товара</h2><IconButton icon="close" label="Закрыть редактор" onClick={close}/></header>
   <div className="v10-context-body"><div className="v10-context-identity"><strong>{q('.product-card-head h3',card)?.textContent}</strong><span>{q('.product-card-head p',card)?.textContent}</span></div><ServerPanel key={panel.id} panel={panel}/></div>
 </aside>;
}
function Theme(){
 const [theme,setTheme]=useState(document.documentElement.dataset.theme||'dark');
 useEffect(()=>{const sync=()=>setTheme(document.documentElement.dataset.theme);window.addEventListener('nosale:theme',sync);return()=>window.removeEventListener('nosale:theme',sync)},[]);
 return <IconButton icon={theme==='dark'?'sun':'moon'} label="Переключить тему" onClick={()=>{const next=theme==='dark'?'light':'dark';document.documentElement.dataset.theme=next;try{localStorage.setItem('nosale.v10.theme',next)}catch{}window.dispatchEvent(new Event('nosale:theme'))}}/>;
}
function arrange(){
 const workspace=q('.inventory-workspace'),summary=q('.compact-summary');
 if(!workspace||!summary)return;
 const frame=q('.v10-frame'),grid=q('#inventory-products',workspace);
 if(frame&&grid){const node=document.createElement('div');node.className='v10-context-host';frame.append(node);mount(node,<ProductContext frame={frame} grid={grid}/>);}
 const left=q('.v10-header-status'),right=q('.v10-header-actions');
 const state=q('.summary-protection .guard-state',summary),glyph=q('.v10-guard-glyph',summary);
 if(state&&glyph){glyph.title=state.title||state.textContent;glyph.setAttribute('role','img');glyph.setAttribute('aria-label',state.textContent);glyph.removeAttribute('aria-hidden');}
 const control=q('.summary-cell--control',summary),fresh=q('.summary-check-state',summary),total=q('.v10-store-total',summary);
 const actions=q('.v10-quick-actions',summary),mode=q('.inventory-view-switch',workspace),sync=q('.wb-sync-form',workspace)||q('form[action="/ozon/refresh/"]',workspace);
 const moves=[[control,left],[fresh,left],[total,left],[actions,right],[sync,right],[mode,right]].filter(([el,target])=>el&&target).map(([el,target])=>{const marker=document.createComment('v10 position');el.before(marker);return {el,target,marker}});
 const adjust=()=>{for(const {el,target,marker} of moves){if(mobile.matches)marker.after(el);else target.append(el)}document.body.classList.toggle('v10-desktop-catalog',!mobile.matches)};
 adjust();mobile.addEventListener('change',adjust);
 const toolbar=q('.section-head',workspace),controls=q('.inventory-actions',workspace),rail=q('.wb-filter-chips',workspace)||q('.wb-filter-chips');
 if(toolbar&&controls&&rail){toolbar.insertBefore(rail,controls);workspace.classList.add('v10-toolbar')}
 const help=q('.inventory-data-details',workspace),links=q('.wb-quick-links');
 if(help){const anchor=q('.summary-check-state',summary)||q('.summary-check-state');if(anchor){const marker=document.createComment('reference check information');help.before(marker);anchor.append(help);help.classList.add('v10-check-disclosure');if(links)help.append(links);}}
 if(links&&!help){const footer=q('.site-footer .shell');if(footer)footer.append(links);}
 if(toolbar){workspace.querySelectorAll('.compact-context').forEach(el=>{if(!el.querySelector('a,button,input,select,details'))el.hidden=true;});}
}
function NativeFormSwitch({input,legacy}){
 const [checked,setChecked]=useState(input.checked);
 useLayoutEffect(()=>{legacy.hidden=true;return()=>{legacy.hidden=false}},[legacy]);
 useEffect(()=>{const refresh=()=>setChecked(input.checked);input.addEventListener('change',refresh);return()=>input.removeEventListener('change',refresh)},[input]);
 return <Switch label={input.getAttribute('aria-label')} checked={checked} disabled={input.disabled} onChange={v=>{input.checked=v;input.dispatchEvent(new Event('change',{bubbles:true}));setChecked(input.checked)}}/>;
}
function start(){
 if(!document.body.classList.contains('nosale-v10'))return;
 let theme='dark';try{const stored=localStorage.getItem('nosale.v10.theme');if(stored==='light')theme='light'}catch{}
 document.documentElement.dataset.theme=theme;
 document.querySelectorAll('[data-v10-theme]').forEach(node=>mount(node,<Theme/>));
 document.querySelectorAll('[data-v10-icon]').forEach(node=>mount(node,<AppIcon name={node.dataset.v10Icon} size={19}/>));
 document.querySelectorAll('[data-v10-kit-switch]').forEach(legacy=>{
   const input=q('input[type=checkbox]',legacy);if(!input)return;
   const node=document.createElement('span');node.className='v10-native-switch';legacy.after(node);mount(node,<NativeFormSwitch input={input} legacy={legacy}/>);
 });
 arrange();
 const footer=q('.site-footer'),dialog=q('#early-access-dialog'),settings=q('[data-v10-settings]');
 if(footer&&dialog&&!settings){dialog.append(footer);footer.classList.add('v10-service-footer');}
 if(footer&&settings){const account=q('[data-v10-section=account]',settings);if(account){account.append(footer);footer.classList.add('v10-service-footer');}}
 document.querySelectorAll('.v10-mobile-menu [data-early-access-open]').forEach(button=>button.addEventListener('click',()=>{button.closest('details').open=false}));
 document.querySelectorAll('.v10-quick-action').forEach(details=>{
   const panel=q('.v10-quick-panel',details);
   if(!panel)return;
   const node=document.createElement('div');details.after(node);mount(node,<Quick details={details} panel={panel}/>);
 });
 document.body.classList.add('v10-enhanced');
}
document.addEventListener('DOMContentLoaded',start);
