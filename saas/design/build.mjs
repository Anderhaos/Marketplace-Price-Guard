import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { Button, Card, IconButton, StatusPill } from '@anderhaos/design-react';
import { buildThemeCss, defaultPreset, extendPreset } from '@anderhaos/design-tokens';
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync, mkdirSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { lint, format } from '@anderhaos/design-lint';

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, '..');
const check = process.argv.includes('--check');
const lock = JSON.parse(readFileSync(join(here, 'kit.lock.json'), 'utf8'));
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
for (const [file, hash] of Object.entries(lock.packages)) {
  if (sha(readFileSync(join(here, 'vendor', file))) !== hash) throw Error('Kit package integrity: '+file);
}
const preset = extendPreset(defaultPreset, 'nosale', 'NoSale', {
  dark: {
    bg:'#08080A', surface:'#171619', surfaceMuted:'#242229', surfaceElevated:'#2A2830',
    text:'#F2F1EE', textMuted:'#C5C0CA', textSubtle:'#A8A3AE',
    border:'rgba(255,255,255,0.12)', borderStrong:'rgba(255,255,255,0.20)',
    accent:'#9238D1', accentPressed:'#7C2CBA', accentText:'#D9B6FF',
    accentMuted:'rgba(146,56,209,0.20)', onAccent:'#FFFFFF'
  }
});
const generated = {};
const out = (path, value) => { generated[path] = value; };
const template = (name, value) => out('portal/templates/design/'+name+'.html',
  '{# Generated from Platform Kits '+lock.revision+'; do not edit. #}\n'+value+'\n');
const render = (component, props, children) => renderToStaticMarkup(h(component, props, children));
const wrapper = render(Card,{padded:true},'NOSALE_CONTENT_SLOT').split('NOSALE_CONTENT_SLOT');
if(wrapper.length!==2)throw Error('Card slot contract changed');
template('card_open',wrapper[0].replace('ds-card--padded','ds-card--padded {{ kit_class }}'));
template('card_close',wrapper[1]);
template('expand',render(Button,{variant:'secondary',block:true,className:'product-expand',
  'data-product-expand':'','aria-expanded':false,'aria-controls':'NOSALE_CONTROL_ID',iconEnd:'chevdown'},
  h('span',{'data-expand-label':''},'Правила')).replace('NOSALE_CONTROL_ID','product-details-{{ product.nm_id }}'));
template('history',render(IconButton,{icon:'clock',label:'История товара',tone:'plain',size:'md',
  'data-history-url':'NOSALE_HISTORY_URL'}).replace('NOSALE_HISTORY_URL','{{ history_url }}'));
template('price_edit',render(Button,{variant:'tonal',className:'wb-edit-open',
  'data-price-edit-toggle':'NOSALE_CONTROL_ID','aria-controls':'NOSALE_CONTROL_ID','aria-expanded':false},
  'Цена и скидка').replaceAll('NOSALE_CONTROL_ID','wb-edit-{{ product.nm_id }}'));
template('status',render(StatusPill,{status:'neutral'},'NOSALE_STATUS_LABEL')
  .replace('ds-status-pill--neutral','ds-status-pill--{{ tone }}').replace('NOSALE_STATUS_LABEL','{{ label }}'));
template('submit',render(Button,{variant:'primary',type:'submit',className:'NOSALE_EXTRA_CLASS'},'NOSALE_LABEL')
  .replace('ds-btn--primary','ds-btn--{{ variant }}').replace('NOSALE_EXTRA_CLASS','{{ kit_class }}').replace('NOSALE_LABEL','{{ label }}'));
out('portal/static/design/vendor/nosale-theme.css',buildThemeCss(preset)+'\n');
out('portal/static/design/vendor/kit.css',readFileSync(fileURLToPath(import.meta.resolve('@anderhaos/design-react/styles.css')),'utf8').replace(/\r\n/g,'\n'));
for(const [path,value] of Object.entries(generated)){
  const full=join(root,path);
  if(check){
    if(!existsSync(full)||readFileSync(full,'utf8')!==value)throw Error('Stale generated kit asset: '+path);
  } else { mkdirSync(dirname(full),{recursive:true});writeFileSync(full,value); }
}
if(check){
  const problems=lint(root,{include:['portal/static/design/screens','portal/templates/design','design/theme'],
    ignore:['node_modules'],allow:['**/theme/**'],off:[],exceptions:{}});
  if(problems.length){console.error(format(problems));process.exit(1);}
}
console.log('Platform Kits '+lock.revision+' '+(check?'verified':'generated')+' '+Object.keys(generated).length+' assets');

