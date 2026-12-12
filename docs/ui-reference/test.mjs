
import {spawn} from 'node:child_process';
import fs from 'node:fs/promises';
const dir=process.cwd();
const chrome='C:/Program Files/Google/Chrome/Application/chrome.exe';
const port=9347;
const proc=spawn(chrome,['--headless=new','--disable-gpu','--no-first-run','--remote-debugging-port='+port,'--user-data-dir='+dir+'/chrome-test-profile','about:blank'],{stdio:'ignore'});
const pause=ms=>new Promise(r=>setTimeout(r,ms));
let tabs;for(let i=0;i<60;i++){try{tabs=await(await fetch('http://127.0.0.1:'+port+'/json/list')).json();break}catch{await pause(250)}}
if(!tabs)throw Error('CDP not available');
const ws=new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl);
await new Promise(r=>ws.addEventListener('open',r,{once:true}));
let id=0;const pending=new Map();ws.addEventListener('message',e=>{const m=JSON.parse(e.data);if(m.id&&pending.has(m.id)){pending.get(m.id)(m);pending.delete(m.id)}});
function c(method,params={}){return new Promise((resolve,reject)=>{let n=++id;pending.set(n,m=>m.error?reject(m.error):resolve(m.result));ws.send(JSON.stringify({id:n,method,params}))})}
const ev=async expression=>(await c('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true})).result.value;
const shot=async name=>fs.writeFile(name,Buffer.from((await c('Page.captureScreenshot',{format:'png'})).data,'base64'));
await c('Page.enable');await c('Emulation.setDeviceMetricsOverride',{width:1440,height:900,deviceScaleFactor:1,mobile:false});await c('Page.navigate',{url:'file:///D:/agent-work/nosale-kit-prototype-20261208/NoSale.html'});await pause(1000);
console.log('desktop',await ev('JSON.stringify({width:innerWidth,scroll:document.documentElement.scrollWidth,rows:document.querySelectorAll(".entry").length,tableTop:document.querySelector(".catalogue").getBoundingClientRect().top})'));
await shot('desktop.png');
await ev('Array.from(document.querySelectorAll("button")).find(b=>b.textContent.includes("Настроить")).click()');await pause(300);
console.log('editor',await ev('JSON.stringify([...document.querySelectorAll(".editor .ds-field__box,.editor .edit-price>.ds-btn,.editor .edit-limit>.ds-btn,.editor .edit-floor>.ds-btn")].map(e=>({x:e.getBoundingClientRect().x,y:e.getBoundingClientRect().y,h:e.getBoundingClientRect().height})))'));
await shot('editor.png');
await ev('Array.from(document.querySelectorAll("button")).find(b=>b.textContent.includes("Настроить")).click()');await pause(150);
await ev('document.querySelector(".entry [role=checkbox]").click()');await pause(150);
console.log('bulk',await ev('!!document.querySelector(".bulk")'));await shot('bulk.png');
await ev('document.querySelector(".bulk button[aria-label=\"Снять выбор\"]").click()');await pause(150);
await c('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});await pause(300);
console.log('mobile',await ev('JSON.stringify({width:innerWidth,scroll:document.documentElement.scrollWidth,body:document.body.scrollWidth})'));await shot('mobile.png');
ws.close();proc.kill();
