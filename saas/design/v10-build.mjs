import { build } from 'esbuild';
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import { dirname, join } from 'node:path';
import { defaultPreset, extendPreset, buildThemeCss } from '@anderhaos/design-tokens';
const here=dirname(fileURLToPath(import.meta.url));
const lock=JSON.parse(readFileSync(join(here,'kit.lock.json'),'utf8'));
for(const [file,hash] of Object.entries(lock.packages)){
  if(createHash('sha256').update(readFileSync(join(here,'vendor',file))).digest('hex')!==hash)throw Error('Kit integrity: '+file);
}
const preset=extendPreset(defaultPreset,'nosale','NoSale',{"dark":{"bg":"#101013","surface":"#19191E","surfaceMuted":"#24242A","surfaceElevated":"#2D2C33","text":"#DDDBE1","textMuted":"#AAA7B2","textSubtle":"#96929F","border":"#2D2C33","borderStrong":"#484650","accent":"#714499","accentPressed":"#633A89","accentText":"#C9B0E2","accentMuted":"#33273E","onAccent":"#EEE8F2","danger":"#DA909A","dangerSolid":"#963D50","dangerText":"#DA909A","dangerMuted":"#3C292F","warning":"#D2B37A","warningText":"#D2B37A","warningMuted":"#383226","success":"#86B99F","successSolid":"#3A7657","successText":"#86B99F","successMuted":"#24382E","info":"#9CA8C5","secondary":"#A78ABC","secondaryMuted":"#33273E","secondaryText":"#C9B0E2","tertiary":"#86B6C8","tertiaryMuted":"#23383F","tertiaryText":"#86B6C8","disabledBg":"#2D2C33","disabledText":"#96929F","switchOff":"#4B4855","thumb":"#DDDBE1","glassBg":"rgba(25,25,30,0.94)","glassBorder":"#2D2C33","sheetBg":"#24242A","sheetBorder":"#484650","mediaFilter":"none"},"light":{"bg":"#E9E8ED","surface":"#F5F4F7","surfaceMuted":"#E8E6EC","surfaceElevated":"#F8F7F9","text":"#34323B","textMuted":"#625E6A","textSubtle":"#686470","border":"#D8D5DF","borderStrong":"#B8B4C0","accent":"#714499","accentPressed":"#633A89","accentText":"#693E90","accentMuted":"#E8DFF0","onAccent":"#F3EDF7","danger":"#9B394B","dangerSolid":"#963D50","dangerText":"#96364A","dangerMuted":"#F0DCE2","warning":"#795817","warningText":"#755316","warningMuted":"#EEE4CE","success":"#356B50","successSolid":"#356B50","successText":"#2D6348","successMuted":"#DDEAE1","info":"#485A81","secondary":"#775B92","secondaryMuted":"#E8DFF0","secondaryText":"#693E90","tertiary":"#28657A","tertiaryMuted":"#DCE9EE","tertiaryText":"#28657A","disabledBg":"#DEDBE4","disabledText":"#706C78","switchOff":"#A7A2B0","thumb":"#F5F4F7","glassBg":"rgba(245,244,247,0.94)","glassBorder":"#D8D5DF","sheetBg":"#F5F4F7","sheetBorder":"#B8B4C0","mediaFilter":"none"}});
const dest=join(here,'../portal/static/design/v10');
mkdirSync(dest,{recursive:true});
writeFileSync(join(dest,'theme.css'),buildThemeCss(preset)+'\n');
writeFileSync(join(dest,'service-kit.css'),readFileSync(join(here,'node_modules/@anderhaos/design-react/styles/kit.css'),'utf8'));
await build({entryPoints:[join(here,'seller-v10.jsx')],bundle:true,format:'iife',platform:'browser',minify:true,outfile:join(dest,'seller.js'),define:{'process.env.NODE_ENV':'"production"'},legalComments:'inline',loader:{'.css':'empty'}});
console.log('NoSale v0.10 Kit '+lock.revision+' built');
