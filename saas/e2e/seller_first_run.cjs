/* Headless Chrome browser acceptance: isolated, synthetic, read-only WB seller. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createPwaTransport} = require('./pwa_transport.cjs');
const puppeteer = require(process.env.NOSALE_PUPPETEER_PACKAGE || 'puppeteer');
const base = process.env.NOSALE_E2E_URL || 'http://127.0.0.1:8941';
const chrome = process.env.NOSALE_E2E_CHROME;
const snapshotDir = process.env.NOSALE_E2E_SHOTS || '/tmp/nosale-e2e-shots';
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(base) || !chrome) throw Error('Refusing nonlocal browser fixture');
const sellerEmail = "seller-browser-"+Date.now()+"@example.test";
const timeline = [];
const step = (name, detail) => { timeline.push({step:name,detail:detail||'PASS'});console.log('PASS '+name+' '+(detail||'')); };
(async () => {
  fs.mkdirSync(snapshotDir,{recursive:true});
  const browser=await puppeteer.launch({executablePath:chrome,headless:true,args:['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-first-run','--no-default-browser-check','--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream']});
  const page=await browser.newPage();
  const failures=[];
  page.on('pageerror',e=>failures.push(e.message));
  await page.setViewport({width:1365,height:860,deviceScaleFactor:1});
  // The legacy UI matrix uses Puppeteer request interception (including a synthetic bank).
  // Chromium interception and SW navigation do not reliably compose; exercise the
  // real worker in the dedicated PWA block below, with interception disabled.
  await page.setBypassServiceWorker(true);
  await page.setRequestInterception(true);
  const syntheticBank='https://merch.securepaytb.ru/order/nosale-synthetic-browser';
  page.on('request',req=>{
    if(req.url().startsWith(base+'/')) req.continue();
    else if(req.url()===syntheticBank && req.isNavigationRequest()) req.respond({status:200,contentType:'text/html',body:'<!doctype html><title>Synthetic bank</title><h1>Синтетическая банковская страница</h1>'});
    else req.abort();
  });
  const goto=async path => {const options={waitUntil:'domcontentloaded',timeout:16000};let r=page.url()===base+path?await page.reload(options):await page.goto(base+path,options);if(!r)throw Error('No response '+path);assert.ok([200,302].includes(r.status()),path+': HTTP '+r.status());return r;};
  const waitText=async (needle,timeout=10000) => {await page.waitForFunction(s=>document.body.innerText.includes(s),{timeout},needle);};
  const submit=async selector => {await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded',timeout:16000}),page.click(selector)]);};
  // Real pointer-down geometry and label displacement, without submitting
  // a form: release outside the control. Use real existing buttons.
  const checkButtonPress=async (targetPage,selector,label)=>{
    await targetPage.waitForSelector('html[data-nosale-button-press="ready"]');
    const el=await targetPage.waitForSelector(selector,{visible:true});
    await el.scrollIntoView();
    await el.hover();
    await new Promise(r=>setTimeout(r,220));
    const read=()=>el.evaluate(node=>{
      const rect=node.getBoundingClientRect();
      const style=getComputedStyle(node);
      const walker=document.createTreeWalker(node,NodeFilter.SHOW_TEXT);
      let textNode;
      while((textNode=walker.nextNode())&&!textNode.textContent.trim()){}
      let textTop=null;
      if(textNode){const range=document.createRange();range.selectNodeContents(textNode);textTop=range.getBoundingClientRect().top;}
      return {x:rect.x,y:rect.y,w:rect.width,h:rect.height,textTop,
        pt:parseFloat(style.paddingTop),pb:parseFloat(style.paddingBottom),
        shadow:style.boxShadow,pressed:node.classList.contains('nosale-pressed')};
    });
    const before=await read();
    await targetPage.mouse.move(before.x+before.w/2,before.y+before.h/2);
    await targetPage.mouse.down();
    const down=await read();
    assert.ok(down.pressed,label+' missing pressed state');
    assert.ok(down.shadow.includes('inset')&&down.shadow.includes('0.22'),label+' missing darkening '+down.shadow);
    for(const k of ['x','y','w','h'])assert.ok(Math.abs(before[k]-down[k])<=0.6,label+' outer geometry changed '+JSON.stringify({before,down}));
    if(before.textTop!==null)assert.ok(Math.abs(down.textTop-before.textTop-2)<=0.6,label+' label must move exactly 2px '+JSON.stringify({before,down}));
    else assert.ok(Math.abs((down.pt-before.pt+before.pb-down.pb)/2-2)<=0.6,label+' input content shift');
    await targetPage.mouse.move(2,2);
    await targetPage.mouse.up();
    assert.equal((await read()).pressed,false,label+' pressed state not released');
  };
  try {
    // Preserve the original email-first welcome appearance at the public root.
    await goto('/');
    assert.equal(new URL(page.url()).pathname, '/', 'root must stay clean without ?next=/');
    assert.ok(await page.$('#welcome-headline'), 'original welcome design missing');
    assert.ok(await page.$('#welcome-auth input[name="email"]'), 'original email form missing');
    assert.equal(await page.$('.public-landing'), null, 'unrequested marketing redesign still visible');
    const publicMeta = await page.evaluate(() => ({
      canonical: document.querySelector('link[rel="canonical"]')?.href,
      description: document.querySelector('meta[name="description"]')?.content,
      gutter: getComputedStyle(document.documentElement).scrollbarGutter,
      mainLeft: document.querySelector('main.shell').getBoundingClientRect().left
    }));
    assert.equal(publicMeta.canonical, 'https://nosale.pro/');
    assert.ok(publicMeta.description.includes('Wildberries'));
    assert.ok(publicMeta.gutter.includes('stable'), 'scrollbar gutter must be reserved');
    assert.ok((await page.$eval('.welcome-trial-card',e=>e.innerText)).includes('С первого включения защиты'));
    assert.ok(await page.$('#welcome-product-details .welcome-demo'), 'labelled control example missing');
    assert.ok((await page.$eval('.welcome-demo',e=>e.innerText)).includes('не реальные данные'));
    await checkButtonPress(page,'#welcome-auth button[type="submit"]','public login button');
    step('shared_button_press_public_2px');
    await page.screenshot({path:snapshotDir+'/00-original-welcome-desktop.png',fullPage:true});
    for (const width of [390,320]) {
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
      await goto('/');
      const state = await page.evaluate(() => ({
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        original: !!document.querySelector('.welcome-story') && !!document.querySelector('.welcome-panel'),
        headerHeight: document.querySelector('.site-header').getBoundingClientRect().height
      }));
      assert.ok(state.overflow <= 1, 'Original welcome has mobile overflow at '+width+': '+JSON.stringify(state));
      assert.ok(state.original, 'Original welcome layout missing at '+width);
      assert.ok(await page.$eval('#welcome-auth button[type=submit]',b=>b.getBoundingClientRect().top < 760),'Email action must be near first screen at '+width);
      assert.ok(await page.evaluate(()=>document.querySelector('#welcome-product-details').getBoundingClientRect().top>=document.querySelector('#welcome-auth').getBoundingClientRect().bottom),'Details must not precede the email form on mobile');
      await page.screenshot({path:snapshotDir+'/00-original-welcome-mobile-'+width+'.png',fullPage:true});
    }
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/login/');
    assert.ok(await page.$('#welcome-headline'));
    const loginMainLeft = await page.$eval('main.shell',el=>el.getBoundingClientRect().left);
    assert.ok(Math.abs(publicMeta.mainLeft-loginMainLeft)<=1,
      'Original home and login must share identical left boundary');
    const noScrollbarShift = await page.evaluate(() => {
      const header = document.querySelector('.header-inner');
      const main = document.querySelector('main.shell');
      const was = main.style.display;
      main.style.display = 'none';
      const shortLeft = header.getBoundingClientRect().left;
      const tall = document.createElement('div');
      tall.style.flex = '0 0 200vh';
      document.body.appendChild(tall);
      const tallLeft = header.getBoundingClientRect().left;
      tall.remove();
      main.style.display = was;
      return Math.abs(shortLeft-tallLeft);
    });
    assert.ok(noScrollbarShift <= 1,'Scrollbar causes page to jump: '+noScrollbarShift);
    const alignment = async () => page.evaluate(() => {
      const story = document.querySelector('.welcome-story')?.getBoundingClientRect();
      const form = document.querySelector('.welcome-panel')?.getBoundingClientRect();
      const brand = document.querySelector('.site-header .brand')?.getBoundingClientRect();
      return {left:story?.left,storyTop:story?.top,panelTop:form?.top,brandX:brand?.left,brandY:brand?.top};
    });
    const loginPosition = await alignment();
    assert.ok(Math.abs(loginPosition.storyTop-loginPosition.panelTop)<=1,
      'Login columns are not top-aligned: '+JSON.stringify(loginPosition));
    assert.ok(await page.$('input[name="email"]'));
    step('original_design_restored_with_seo_no_layout_shift');
    await page.type('input[name="email"]',sellerEmail);
    await submit('button[type=submit]');
    assert.ok(page.url().endsWith('/auth/code/'),'expected email verification, got '+page.url());
    const codePosition = await alignment();
    assert.ok(Math.abs(codePosition.storyTop-codePosition.panelTop)<=1,'Code columns not top aligned');
    assert.ok(Math.abs(codePosition.brandX-loginPosition.brandX)<=1 && Math.abs(codePosition.brandY-loginPosition.brandY)<=1,
      'Brand/header moves between login and email code steps');
    await page.screenshot({path:snapshotDir+'/01-code.png'});
    step('email_registration_code_page');
    await page.type('input[name="code"]','0007');
    await submit('button[type=submit]');
    assert.ok(page.url().endsWith('/auth/pin/'));
    const pinPosition = await alignment();
    assert.ok(Math.abs(pinPosition.storyTop-pinPosition.panelTop)<=1,'PIN columns not top aligned');
    assert.ok(Math.abs(pinPosition.brandX-loginPosition.brandX)<=1 && Math.abs(pinPosition.brandY-loginPosition.brandY)<=1,
      'Brand/header moves between login and PIN registration');
    step('email_otp_verified');
    await page.type('input[name="pin"]','8394');
    await page.type('input[name="confirm_pin"]','8394');
    await page.click('input[name="accept_offer"]');
    await page.click('input[name="accept_data"]');
    await submit('button[type=submit]');
    assert.ok(page.url().endsWith('/'));
    await page.waitForSelector('#wb-setup');
    assert.ok((await page.content()).includes('3 дня бесплатно'));
    step('new_account_and_wb_onboarding');
    await page.type('#onboarding-token','not-a-jwt');
    await submit('.setup-submit');
    await waitText('Не удалось определить права токена');
    step('reject_invalid_wb_token_no_trial');
    const payload=Buffer.from(JSON.stringify({acc:1,s:(1<<1)|(1<<3),sid:'12345678-0000-4000-8000-000000000001'})).toString('base64url');
    const syntheticToken='header.'+payload+'.signature';
    await page.$eval('#onboarding-token',e=>e.value='');
    await page.type('#onboarding-token',syntheticToken);
    await submit('.setup-submit');
    await waitText('Загружаем товары',10000).catch(()=>{});
    step('valid_wb_token_accepted_readonly');
    // A real server worker, not a browser stub, reads two synthetic WB objects.
    let ready=false;
    for(let i=0;i<12;i++){
      await goto('/');
      const text=await page.evaluate(()=>document.body.innerText);
      if(text.includes('Browser fixture item A') && text.includes('Browser fixture item B')){ready=true;break;}
      await new Promise(r=>setTimeout(r,850));
    }
    assert.ok(ready,'First import did not unlock local setup with 2 real ORM-backed synthetic goods');
    assert.ok(await page.$('#os-title'),'First successful import must show the locked rule setup');
    assert.equal(await page.$eval('#os-default-limit',e=>e.value),'','No dangerous default zero in onboarding');
    assert.equal(await page.$('.compact-summary'),null,'Import must not unlock the working dashboard');
    await page.screenshot({path:snapshotDir+'/02-onboarding-rules.png',fullPage:true});
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    const setupMobile=await page.evaluate(()=>({
      overflow:document.documentElement.scrollWidth-document.documentElement.clientWidth,
      control:!!document.querySelector('#os-default-limit'),
      itemCount:document.querySelectorAll('.os-item').length,
      sections:getComputedStyle(document.querySelector('.os-grid')).gridTemplateColumns.split(' ').filter(Boolean).length,
    }));
    assert.ok(setupMobile.overflow<=1,'Onboarding setup must not overflow a 390px phone: '+JSON.stringify(setupMobile));
    assert.equal(setupMobile.sections,1,'Mobile setup must stack to one column');
    assert.ok(setupMobile.control && setupMobile.itemCount===2,'Mobile setup must include both real products');
    await page.screenshot({path:snapshotDir+'/02-onboarding-rules-mobile-390.png',fullPage:true});
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    const before=await page.evaluate(()=>document.body.innerText);
    assert.ok(before.includes('Три бесплатных дня начнутся только после этого действия'));
    step('initial_inventory_unlocks_rules_not_trial','2 synthetic WB items');
    await goto('/?q=Browser%20fixture%20item%20B');
    assert.ok(await page.$('#os-title'),'Search must preserve mandatory setup gate');
    assert.equal(await page.evaluate(()=>document.querySelectorAll('.os-item').length),1,'Search must select only matching product');
    assert.ok((await page.evaluate(()=>document.body.innerText)).includes('Browser fixture item B'));
    await goto('/?q=this-product-does-not-exist');
    assert.ok((await page.evaluate(()=>document.body.innerText)).includes('По запросу товаров не найдено'));
    await goto('/');
    step('rule_setup_search_and_empty_result','Search stays inside locked onboarding');
    await page.$eval('#os-default-limit',el=>{el.value='25'});
    await submit('.os-actions button[name="action"][value="save_setup"]');
    await waitText('Лимиты сохранены только в NoSale');
    assert.ok(await page.$('#os-title'),'Local setup must not create trial or open dashboard');
    const csrfForTrial=await page.$eval('input[name="csrfmiddlewaretoken"]',el=>el.value);
    const activated=await page.evaluate(async token=>{
      const result=await fetch('/__e2e/activate-trial/',{
        method:'POST',credentials:'same-origin',
        headers:{'X-CSRFToken':token,'Content-Type':'application/x-www-form-urlencoded'},
        body:new URLSearchParams({
          action:'start_trial',default_allowed_discount:'25',
          limit_79001:'',limit_79002:''
        }).toString()
      });
      return {status:result.status,json:await result.json()};
    },csrfForTrial);
    assert.equal(activated.status,200,'Synthetic activation should reuse production setup handler');
    assert.equal(activated.json.ok,true,'Explicit start must create one trial after local rules');
    await goto('/');
    await page.waitForSelector('#early-access-dialog[open]',{visible:true});
    await page.screenshot({path:snapshotDir+'/02-early-access.png',fullPage:true});
    await page.click('#early-access-ack');
    await goto('/');
    assert.equal(await page.$eval('#early-access-dialog',el=>el.open),false,'Early access must not reopen automatically after acknowledgment');
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await page.click('.v10-mobile-menu > summary');
    // Wait for the new document and inline dialog handlers before clicking.
    await submit('.v10-mobile-menu [data-v10-section-link="help"]');
    await page.waitForSelector('[data-v10-settings][data-active-section="help"]');
    await page.locator('[data-feedback-open]').click();
    await page.waitForSelector('#early-access-dialog[open]',{visible:true});
    const feedbackGeometry=await page.$eval('#early-access-dialog',el=>{const r=el.getBoundingClientRect();return {width:r.width,left:r.left,right:r.right,viewport:innerWidth,open:el.open}});
    assert.ok(feedbackGeometry.open&&feedbackGeometry.width<=feedbackGeometry.viewport&&feedbackGeometry.left>=0&&feedbackGeometry.right<=feedbackGeometry.viewport,'Early-access dialog fits mobile '+JSON.stringify(feedbackGeometry));
    await page.waitForSelector('#early-access-feedback-form',{visible:true});
    assert.equal(await page.$eval('#feedback-email',el=>el.value),sellerEmail,'Prefill authenticated email');
    assert.ok(!(await page.content()).includes('office@svdev.pro'),'Feedback recipient must not appear in client page');
    await page.$eval('#feedback-email',el=>el.value='reply-fixture@example.test');
    await page.type('#feedback-subject','Browser feedback fixture');
    await page.type('#feedback-message','Synthetic user report');
    await page.screenshot({path:snapshotDir+'/02-early-access-feedback-mobile.png',fullPage:true});
    await page.click('#feedback-send');
    await page.waitForFunction(()=>document.querySelector('#early-access-status').dataset.state==='ok');
    assert.equal(await page.$eval('#feedback-message',el=>el.value),'','Clear after confirmed delivery');
    await page.click('#early-access-close');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    step('early_access_popup_feedback_and_mobile');
    await page.screenshot({path:snapshotDir+'/02-dashboard-desktop.png',fullPage:true});
    const text=await page.evaluate(()=>document.body.innerText);
    assert.ok(text.includes('Browser fixture item A')&&text.includes('Browser fixture item B'));
    assert.ok(await page.$('body.seller-dashboard-page'));
    step('trial_granted_after_explicit_activation','one locked setup and one grant');
    assert.equal(await page.$eval('.guard-state',e=>e.textContent.trim()),'Только чтение');
    assert.equal(await page.$eval('.compact-switch input',e=>e.checked),false);
    const openProduct=async(id)=>{
      const selector=id?'[data-product-expand][aria-controls="product-details-'+id+'"]':'[data-product-expand]';
      await page.waitForSelector(selector,{visible:true});
      if(await page.$eval(selector,b=>b.getAttribute('aria-expanded'))!=='true')await page.click(selector);
      await page.waitForSelector(id?'#product-details-'+id:'.product-card-detail',{visible:true});
    };
    await page.click('[data-inventory-view=cards]');
    assert.ok(await page.$$eval('.product-tile',cards=>cards.every(c=>c.querySelector('.tile-photo-meta .v10-status')&&c.querySelector('.tile-price')&&c.querySelector('.tile-minimum')&&c.querySelector('.row-actions')&&getComputedStyle(c.querySelector('.product-card-detail')).display==='none')),'Reference tiles must have compact data and no visible rule forms');
    const reference=await page.evaluate(()=>{const q=s=>document.querySelector(s),r=s=>q(s).getBoundingClientRect();return {header:r('.site-header').height,sidebar:r('.v10-sidebar').width,photo:r('.tile-image').height,photoWidth:r('.tile-image').width,status:r('.tile-photo-meta').height,title:parseFloat(getComputedStyle(q('.tile-identity h3')).fontSize),search:r('.inventory-search-form').width,sort:r('.inventory-sort-form').width,inlineForms:q('.product-card-detail').getBoundingClientRect().height};});
    assert.ok(Math.abs(reference.header-49)<=1&&Math.abs(reference.sidebar-208)<=1&&Math.abs(reference.photo-reference.photoWidth)<=2&&reference.status>=24&&reference.status<=40&&reference.title===15&&Math.abs(reference.search-160)<=1&&Math.abs(reference.sort-44)<=1&&reference.inlineForms===0,'Approved reference geometry '+JSON.stringify(reference));
    assert.ok(await page.$$eval('.product-tile',cards=>cards.every(c=>{const p=c.querySelector('.tile-image').getBoundingClientRect(),b=c.querySelector('.tile-photo-meta').getBoundingClientRect();return b.left>=p.left&&b.bottom<=p.bottom&&b.top>=p.top&&!c.querySelector('.tile-check')})),'Status overlays the photo; date not visible');
    await page.screenshot({path:snapshotDir+'/v10-reference-cards-1365-dark.png'});
    await page.evaluate(() => {
      const grid=document.querySelector('.products-grid');
      const first=grid.querySelector('.product-card');
      for(let i=0;i<5;i++) {
        const clone=first.cloneNode(true);
        clone.dataset.layoutClone='true';
        grid.appendChild(clone);
      }
    });
    const sizes=[2560,1920,1700,1699,1536,1366,1300,1299,1024,980,979,768,640,639,390,320];
    for(const width of sizes) {
      await page.setViewport({width,height:900,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      const state=await page.evaluate(()=>{
        const grid=document.querySelector('.products-grid');
        const cards=[...grid.querySelectorAll('.product-card')];
        const content=document.querySelector('main.shell').getBoundingClientRect();
        const header=document.querySelector('.header-inner').getBoundingClientRect();
        const rects=cards.map(card=>card.getBoundingClientRect());
        const sizes=getComputedStyle(grid).gridTemplateColumns.split(' ').filter(Boolean).length;
         const gap=parseFloat(getComputedStyle(grid).columnGap)||0;
         const sidebar=document.querySelector('.v10-sidebar').getBoundingClientRect();
        return {
          width:innerWidth,pageWidth:document.documentElement.scrollWidth,
          cols:sizes,contentWidth:content.width,headerWidth:header.width,expected:Math.max(1,Math.floor((grid.clientWidth+gap+1)/(240+gap))),gridWidth:grid.clientWidth,sidebarWidth:innerWidth>=900?sidebar.width:0,
          firstRow:rects.slice(0,sizes).every(r=>Math.abs(r.top-rects[0].top)<2),
          nextRow:rects.length<=sizes||rects[sizes].top>rects[0].top+8,
          minCardWidth:Math.min(...rects.map(r=>r.width)),
          maxCardOverflow:Math.max(...cards.map(el=>el.scrollWidth-el.clientWidth)),
          photoError:Math.max(...cards.map(el=>{const r=el.querySelector('.tile-image').getBoundingClientRect();return Math.abs(r.width-r.height)})),
          photoInnerError:Math.max(...cards.map(el=>{const r=el.querySelector('.tile-image').getBoundingClientRect(),p=el.querySelector('.product-image').getBoundingClientRect();return Math.max(Math.abs(r.width-p.width),Math.abs(r.height-p.height))})),
        };
      });
      assert.equal(state.cols,state.expected,'Unexpected reference columns '+JSON.stringify(state));
      assert.ok(state.contentWidth>0 && state.contentWidth<=width-state.sidebarWidth+2,'Workspace width '+JSON.stringify(state));
      assert.ok(Math.abs(state.contentWidth+state.sidebarWidth-state.headerWidth)<=16,'Header, sidebar and workspace alignment '+JSON.stringify(state));
      assert.ok(state.pageWidth<=width+2,'Horizontal overflow '+JSON.stringify(state));
      assert.ok(state.firstRow && state.nextRow,'Product placement invalid '+JSON.stringify(state));
      assert.ok(state.minCardWidth>=Math.min(240,state.gridWidth)-2,'Cramped product cards '+JSON.stringify(state));
      assert.ok(state.maxCardOverflow<=2,'Card content overflows '+JSON.stringify(state));
      assert.ok(state.photoError<=2&&state.photoInnerError<=2,'Reference square photo must survive every viewport and scroll row '+JSON.stringify(state));
      if([1920,1536,980,768,390].includes(width)){
        await page.screenshot({path:snapshotDir+'/responsive-'+width+'.png',fullPage:true});
      }
    }
    await page.evaluate(()=>document.querySelectorAll('.products-grid [data-layout-clone]').forEach(n=>n.remove()));
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    step('product_grid_breakpoints_320_to_2560_including_five_across');
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await goto('/');
    await page.click('[data-inventory-view=list]');
    const compact=await page.evaluate(()=>{
      const card=document.querySelector('.product-card');
      return {height:card.getBoundingClientRect().height,thumb:card.querySelector('.product-image').getBoundingClientRect().width,
              detail:getComputedStyle(card.querySelector('.product-card-detail')).display,
              overflow:document.documentElement.scrollWidth-innerWidth};
    });
    assert.ok(compact.height<245 && compact.thumb<=64 && compact.detail==='none' && compact.overflow<=1,'Compact catalogue '+JSON.stringify(compact));
    await page.screenshot({path:snapshotDir+'/standard-compact-list-390.png',fullPage:true});
    await page.click('[data-product-expand]');
    assert.equal(await page.$eval('[data-product-expand]',b=>b.getAttribute('aria-expanded')),'true');
    assert.ok(await page.$eval('.product-card .product-rule',e=>e.getBoundingClientRect().height>0));
    await page.screenshot({path:snapshotDir+'/standard-compact-expanded-390.png',fullPage:true});
    await goto('/?q=Browser%20fixture%20item%20B');
    assert.equal(await page.$eval('#inventory-products',e=>e.dataset.view),'list');
    assert.equal(await page.$$eval('.product-card',els=>els.length),1);
    assert.ok(await page.$eval('.product-card h3',e=>e.textContent.includes('item B')));
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await page.evaluate(()=>localStorage.removeItem("nosale.inventory.layout.v1"));
    await goto('/');
    assert.equal(await page.$eval('#inventory-products',e=>e.dataset.view),'list');
    assert.ok(await page.$eval('.inventory-list-header',e=>e.getBoundingClientRect().height>0));
    await page.click('[data-product-expand]');
    await page.waitForSelector('.v10-context .product-rule',{visible:true});
    await page.screenshot({path:snapshotDir+'/standard-context-editor-1365.png'});
    await page.click('.v10-context-head button');
    await page.waitForFunction(()=>!document.querySelector('.v10-context'));
    assert.ok(await page.$('.product-card .product-card-detail'),'Editor must restore original server forms');
    await page.screenshot({path:snapshotDir+'/standard-working-table-1365.png'});
    await page.click('[data-inventory-view=cards]');
    step('standard_compact_list_search_persistence_and_readonly_status');
    for(const width of [1920,1365,390,320]){
      await page.setViewport({width,height:900,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/');
      const toolbar=await page.evaluate(()=>{
        const r=s=>document.querySelector(s).getBoundingClientRect();
        const active=document.querySelector('[data-inventory-view][aria-pressed=true]');
        const inactive=document.querySelector('[data-inventory-view][aria-pressed=false]');
        return {header:r('.site-header').height,search:r('.inventory-search-form').top,sort:r('.inventory-sort-form').top,
          mode:r('.inventory-view-switch').top,sync:r('.wb-sync-form').top,
          chips:r('.wb-filter-chips').top,first:r('.product-card').top,
          active:getComputedStyle(active).backgroundColor,inactive:getComputedStyle(inactive).backgroundColor,
          overflow:document.documentElement.scrollWidth-innerWidth};
      });
      assert.notEqual(toolbar.active,toolbar.inactive,'Selected layout needs distinct fill');
      assert.ok(toolbar.overflow<=1,'Toolbar overflow '+JSON.stringify(toolbar));
      if(width>=1365){assert.ok(toolbar.header<=58,'Compact header: '+JSON.stringify(toolbar));assert.ok(Math.max(toolbar.search,toolbar.sort,toolbar.chips)-Math.min(toolbar.search,toolbar.sort,toolbar.chips)<16,'One row for filters and search: '+JSON.stringify(toolbar));assert.ok(toolbar.mode<toolbar.search && toolbar.sync<toolbar.search,'View and sync belong in header '+JSON.stringify(toolbar));assert.ok(Math.abs(toolbar.mode-toolbar.sync)<12,'Header actions align '+JSON.stringify(toolbar));}
      assert.ok(toolbar.chips<=toolbar.first,'Filters must precede products');
      await page.screenshot({path:snapshotDir+'/standard-toolbar-'+width+'.png'});
      assert.equal(await page.$('[data-frequency-select]'),null,'Catalogue must not contain cadence settings');
      assert.ok(await page.$('#wb-price-freshness'),'Catalogue keeps checking information');
      await goto('/settings/');
      assert.equal(await page.$eval('#v10-subscription-summary',el=>el.getClientRects().length),0,'Subscription must not be visible on Settings');
      assert.equal(await page.$$eval('.current-subscription-summary',els=>els.length),1);
      assert.ok(await page.$('#subscription-payment .workspace-tariff-cards'));
      assert.ok(await page.$('.v10-sidebar .nav-settings'));
      await page.click('[data-wb-base-frequency] .frequency-menu summary');
      assert.ok(await page.$eval('[data-wb-base-frequency] .frequency-menu-panel',e=>{const r=e.getBoundingClientRect();return r.left>=0&&r.right<=innerWidth+1;}));
      await page.keyboard.press('Escape');
      assert.equal(await page.$eval('[data-wb-base-frequency] .frequency-menu',e=>e.open),false);
    }
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    step('standard_unified_toolbar_and_frequency_menu');
    const priceEditorMode=async enabled=>page.evaluate(async flag=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/price-editor/',{method:'POST',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},
        body:new URLSearchParams({enabled:flag?'1':'0'})});
      return response.ok;
    },enabled);
    assert.ok(await priceEditorMode(true));
    await goto('/');
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await page.click('[data-inventory-view=batch]');
    assert.ok(await page.$eval('#wb-bulk-price-form button[type=submit]',e=>e.disabled),'Empty batch cannot submit');
    await page.click('.wb-price-select');
    assert.equal(await page.$eval('#wb-selected-count',e=>e.textContent),'Выбрано: 1');
    assert.ok(await page.$eval('#wb-bulk-price-form input[name=price]',e=>e.getBoundingClientRect().height>0));
    await page.click('.wb-price-select');
    assert.ok(await page.$eval('#wb-bulk-price-form button[type=submit]',e=>e.disabled));
    await page.click('[data-inventory-view=list]');
    await openProduct(79001);
    await page.click('[data-price-edit-toggle="wb-edit-79001"]');
    assert.ok(await page.$eval('.product-card',e=>e.classList.contains('is-expanded')));
    await page.waitForSelector('#wb-edit-79001:not([hidden])',{visible:true});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Mobile single editor overflows');
    await page.type('#wb-edit-79001 input[name=price]','1500');
    await page.$eval('#wb-edit-79001 input[name=discount]',el=>el.value='20');
    await submit('#wb-edit-79001 button[type=submit]');
    await waitText('Проверка изменений');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Mobile preview overflows');
    assert.ok((await page.content()).includes('1200 → 1500'));
    await page.screenshot({path:snapshotDir+'/standard-price-preview-mobile.png',fullPage:true});
    await submit('.wb-preview-confirm button');
    await page.waitForSelector('[data-price-state="queued"]');
    assert.ok((await page.content()).includes('900.00')||(await page.content()).includes('900,00'),'Original observed price must remain');
    await submit('.wb-price-status button');
    await page.waitForSelector('[data-price-state="cancelled"]');
    await page.click('[data-inventory-view=batch]');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await page.click('#wb-select-all');
    assert.equal(await page.$eval('#wb-selected-count',el=>el.textContent),'Выбрано: 2');
    await page.type('#wb-bulk-price-form input[name=price]','1800');
    await page.$eval('#wb-bulk-price-form input[name=discount]',el=>el.value='15');
    await submit('#wb-bulk-price-form button');
    assert.equal(await page.evaluate(()=>document.querySelectorAll('.wb-preview-row').length),2);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Desktop bulk preview overflows');
    await page.screenshot({path:snapshotDir+'/standard-price-preview-desktop.png',fullPage:true});
    await submit('.wb-preview-confirm button');
    await page.waitForSelector('[data-price-state="queued"]');
    await submit('.wb-price-status button');
    await page.waitForSelector('[data-price-state="cancelled"]');
    step('standard_manual_price_single_mobile_bulk_desktop_confirm_cancel_no_provider_write');
    await page.click('[data-inventory-view=batch]');
    await page.click('#wb-select-all');
    await page.type('#wb-bulk-price-form input[name=price]','1800');
    await page.$eval('#wb-bulk-price-form input[name=discount]',el=>el.value='15');
    await submit('#wb-bulk-price-form button');
    await submit('.wb-preview-confirm button');
    await page.waitForSelector('[data-price-state="queued"]');
    const conflictFixture=async restore=>page.evaluate(async flag=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/price-conflict/',{method:'POST',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},
        body:new URLSearchParams({restore:flag?'1':'0'})});
      if(!response.ok)throw Error('Conflict fixture HTTP '+response.status);
      return response.json();
    },restore);
    const conflict=await conflictFixture(false);
    assert.ok(conflict.ok);assert.equal(conflict.count,4);
    await goto('/');
    await page.waitForSelector('#wb-conflicts[open]',{visible:true});
    assert.ok(await page.$eval('#wb-conflict-form button[type=submit]',b=>b.disabled));
    await page.click('[data-choose-all="nosale"]');
    assert.equal(await page.$eval('#wb-conflict-count',el=>el.textContent),'4 из 4');
    await page.click('.wb-conflict-row [data-side="wb"]');
    assert.ok(await page.$eval('.wb-conflict-row [data-side="wb"]',b=>b.getAttribute('aria-pressed')==='true'));
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      // Chromium can reload the page when isMobile/hasTouch changes.
      // Re-create the synthetic long list at each viewport, not before.
      await page.waitForSelector('#wb-conflicts[open]',{visible:true});
      await page.evaluate(()=>{
        const list=document.querySelector('.wb-conflict-list'),first=list.firstElementChild;
        list.querySelectorAll('[data-layout-clone]').forEach(n=>n.remove());
        for(let i=0;i<60;i++){let clone=first.cloneNode(true);clone.dataset.layoutClone='true';list.append(clone);}
      });
      const geometry=await page.evaluate(()=>{
        const d=document.querySelector('#wb-conflicts'),l=d.querySelector('.wb-conflict-list'),f=d.querySelector('.wb-conflict-footer');
        const before=f.getBoundingClientRect().top;l.scrollTop=l.scrollHeight;
        return {width:d.getBoundingClientRect().width,viewport:innerWidth,overflow:l.scrollWidth-l.clientWidth,
          count:l.children.length,scroll:l.scrollHeight>l.clientHeight,fixed:Math.abs(before-f.getBoundingClientRect().top)<1};
      });
      assert.ok(geometry.count===64&&geometry.width<=geometry.viewport&&geometry.overflow<=2&&geometry.scroll&&geometry.fixed,'Conflict layout '+JSON.stringify(geometry));
      const contrasts=await page.evaluate(()=>{
        const rgb=s=>s.match(/[\d.]+/g).map(Number);
        const lum=c=>c.slice(0,3).map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((a,v,i)=>a+v*[.2126,.7152,.0722][i],0);
        const d=document.querySelector('#wb-conflicts'), bg=rgb(getComputedStyle(d).backgroundColor);
        const ratio=(el,back)=>{const cs=rgb(getComputedStyle(el).color),alpha=cs[3]??1;
          const fg=cs.slice(0,3).map((v,i)=>v*alpha+back[i]*(1-alpha));const a=lum(fg),b=lum(back);
          return (Math.max(a,b)+.05)/(Math.min(a,b)+.05)};
        return [ratio(d,bg),ratio(d.querySelector('.wb-conflict-name span'),bg),ratio(d.querySelector('.wb-conflict-head p'),bg)];
      });
      assert.ok(contrasts.every(c=>c>=4.5),'Conflict text must have WCAG AA contrast '+JSON.stringify(contrasts));
      await page.screenshot({path:snapshotDir+'/standard-conflicts-'+width+'.png'});
    }
    await page.evaluate(()=>document.querySelectorAll('.wb-conflict-list [data-layout-clone]').forEach(n=>n.remove()));
    await page.click('.wb-conflict-footer [data-conflicts-close]');
    assert.equal(await page.$eval('#wb-conflicts',d=>d.open),false);
    await page.click('[data-conflicts-open]');
    await page.click('[data-choose-all="wb"]');
    await submit('#wb-conflict-form button[type=submit]');
    await page.waitForSelector('[data-price-state="confirmed"]');
    assert.ok((await conflictFixture(true)).ok);
    await goto('/');
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await openProduct(79001);
    await page.evaluate(()=>document.querySelector('#wb-club-79001').closest('details').open=true);
    await page.$eval('#wb-club-79001 input[name=discount]',el=>el.value='10');
    await submit('#wb-club-79001 button');
    await waitText('Проверка изменений');
    assert.ok((await page.content()).includes('5% → 10%'));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Club preview overflow');
    await submit('.wb-preview-confirm button');
    await page.waitForSelector('[data-price-state="queued"]');
    await submit('.wb-price-status form button');
    await page.waitForSelector('[data-price-state="cancelled"]');
    assert.ok(await page.evaluate(async()=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/price-conflict/',{method:'POST',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},body:'sizes=1'});
      return response.ok;
    }));
    await goto('/');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await page.click('[data-inventory-view=list]');
    const sizeCard=await page.$eval('#wb-size-79002',el=>el.closest('.product-card').querySelector('[data-product-expand]').getAttribute('aria-expanded'));
    if(sizeCard!=='true') await page.click('[aria-controls="product-details-79002"]');
    await page.waitForSelector('.v10-context #wb-size-79002');
    await page.evaluate(()=>document.querySelector('#wb-size-79002').closest('details').open=true);
    await page.waitForSelector('#wb-size-79002 button',{visible:true});
    await page.select('#wb-size-79002 select','7900202');
    await page.type('#wb-size-79002 input[name=price]','1100');
    await submit('#wb-size-79002 button');
    await waitText('Проверка изменений');
    assert.ok((await page.content()).includes('950 → 1100'));
    await submit('.wb-preview-confirm button');
    await page.waitForSelector('[data-price-state="queued"]');
    await submit('.wb-price-status form button');
    await page.waitForSelector('[data-price-state="cancelled"]');
    assert.ok((await conflictFixture(true)).ok);
    assert.ok(await page.evaluate(async()=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/price-conflict/',{method:'POST',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},body:'quarantine=1'});
      return response.ok;
    }));
    await goto('/?filter=quarantine');
    await page.click('[data-inventory-view=cards]');
    await openProduct();
    await waitText('Цена не принята WB');
    assert.equal(await page.$$eval('.products-grid .product-card',els=>els.length),1);
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await openProduct();
      await page.waitForSelector('.wb-quarantine-card',{visible:true});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Quarantine card overflow');
    }
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    assert.ok(await page.evaluate(async()=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/price-conflict/',{method:'POST',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},body:'promotion=1'});
      return response.ok;
    }));
    await goto('/?promotion=799&scope=candidates');
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await page.click('[data-inventory-view=batch]');
    await page.click('#wb-select-all');
    await page.waitForSelector('button[value="preview_promotion"]',{visible:true});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Promotion selection overflow');
    await submit('button[value="preview_promotion"]');
    await waitText('Подтвердить вступление');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Promotion preview overflow');
    await submit('.wb-preview-confirm button');
    await page.waitForSelector('[data-price-state="queued"]');
    await submit('.wb-price-status form button');
    await page.waitForSelector('[data-price-state="cancelled"]');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    // Same durable confirmation flow, directly from the campaign dialog.
    await goto('/promotions/');
    for(const width of [1365,390,320]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await page.click('[data-promo-open="promo-participants-799"]');
      const dialog='#promo-participants-799';
      await page.waitForSelector(dialog+'[open]',{visible:true});
      const selectAll=dialog+' [data-promo-select-all]';
      const submitButton=dialog+' [data-promo-submit]';
      await page.waitForFunction(sel=>document.querySelector(sel).disabled,{},submitButton);
      await page.click(selectAll);
      assert.equal(await page.$eval(dialog+' [data-promo-selected]',el=>el.textContent),'Выбрано: 1');
      assert.equal(await page.$eval(submitButton,el=>el.disabled),false);
      assert.ok(await page.$eval(dialog+' .v10-promo-dialog-body',el=>el.scrollWidth<=el.clientWidth+2),'Enrollment dialog horizontal overflow');
      await page.screenshot({path:snapshotDir+'/promotion-enrollment-'+width+'.png'});
      if(width!==320){
        await page.click(selectAll);
        await page.click(dialog+' [data-promo-close]');
      }
    }
    await submit('#promo-participants-799 [data-promo-submit]');
    await waitText('Подтвердить вступление');
    await waitText('Назад к акциям');
    await submit('.wb-preview-confirm button');
    assert.equal(new URL(page.url()).pathname,'/promotions/');
    await page.waitForSelector('[data-promo-operation="queued"]');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Enrollment operations overflow');
    assert.equal(await page.$('#promo-enroll-799'),null,'A pending write blocks another enrollment');
    await submit('[data-promo-operation="queued"] form button');
    await page.waitForSelector('[data-promo-operation="cancelled"]');
    assert.equal(new URL(page.url()).pathname,'/promotions/');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    assert.ok(await priceEditorMode(false));
    await goto('/promotions/');
    assert.equal(await page.$('[data-promo-enroll]'),null,'Read-only mode must hide enrollment controls');
    step('standard_promotion_dialog_enrollment_preview_confirm_cancel_mobile');
    step('standard_promotion_enrollment_preview_confirm_cancel_mobile');
    step('standard_quarantine_filter_desktop_mobile_no_provider_write');
    step('standard_special_price_club_mobile_size_desktop_preview_cancel');
    await goto('/');
    step('standard_conflict_compact_list_bulk_choice_and_no_provider_write');
    // Same compact product card; a floor is saved locally even in read-only.
    await page.click('[data-inventory-view=cards]');
    const floorForm='form[action="/products/79001/floor/"]';
    for (const width of [1365,390,360]) {
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await openProduct(79001);
      await page.waitForSelector(floorForm,{visible:true});
      const geometry=await page.evaluate(selector=>{
        const form=document.querySelector(selector);
        return {page:document.documentElement.scrollWidth,viewport:innerWidth,form:form.scrollWidth,client:form.clientWidth};
      },floorForm);
      assert.ok(geometry.page<=geometry.viewport+2&&geometry.form<=geometry.client+2,'Minimum price editor overflow '+JSON.stringify(geometry));
    }
    await page.$eval(floorForm+' input[name=price_floor_rub]',el=>el.value='950');
    await submit(floorForm+' button');
    await waitText('Минимальная цена продавца: 950 ₽');
    await openProduct(79001);
    await waitText('Цена продавца ниже минимума 950 ₽');
    assert.equal(await page.$eval(floorForm+' input[name=price_floor_rub]',el=>el.value),'950');
    await page.screenshot({path:snapshotDir+'/standard-price-floor-mobile.png',fullPage:true});
    await page.$eval(floorForm+' input[name=price_floor_rub]',el=>el.value='');
    await submit(floorForm+' button');
    await waitText('Минимальная цена удалена');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    step('standard_minimum_price_mobile_desktop_local_rule');
    // Read-only permits local policy editing without any WB discount upload.
    assert.ok(await page.$('.compact-limit-form button:not([disabled])'));
    await page.click('[data-v10-quick-trigger="limit"]');
    await page.waitForSelector('input[name="default_allowed_discount"]',{visible:true});
    await page.$eval('input[name="default_allowed_discount"]',field => { field.value='25'; });
    await submit('.compact-limit-form button[type="submit"]');
    await waitText('Предел 25% сохранён только в NoSale');
    assert.equal(await page.$eval('input[name="default_allowed_discount"]',n=>n.value),'25');
    step('readonly_local_limit_saved_without_wb_write');
    await openProduct(79001);
    const overrideToggle=await page.waitForFunction(()=>{
      const form=[...document.querySelectorAll('.product-rule')].find(f=>
        new URL(f.action).pathname.includes('/79001/') && f.getClientRects().length &&
        f.querySelector('label.toggle')?.getClientRects().length);
      return form?.querySelector('label.toggle') || false;
    });
    const overrideLabel=overrideToggle.asElement();
    assert.ok(overrideLabel,'Visible product-specific no-discount switch');
    await Promise.all([
      page.waitForNavigation({waitUntil:'domcontentloaded',timeout:16000}),
      overrideLabel.click(),
    ]);
    await waitText('Правило сохранено в NoSale');
    await openProduct(79001);
    const localRule=await page.evaluate(()=>document.body.innerText);
    assert.ok(localRule.includes('Локальное правило'));
    step('readonly_local_product_override_saved_without_wb_write');
    // All chips refer to the real current store's products, never mock categories.
    await goto('/?filter=no_discount&sort=default');
    assert.equal(await page.$$eval('.products-grid .product-card',els=>els.length),1,
      'No-discount chip must select only products with a 0% override');
    assert.ok(await page.$('.wb-filter-chip.is-active[aria-current="page"][href*="filter=no_discount"]'));
    await Promise.all([
      page.waitForNavigation({waitUntil:'domcontentloaded',timeout:16000}),
      page.select('#inventory-sort','name')
    ]);
    assert.equal(new URL(page.url()).searchParams.get('sort'),'name',
      'Sorting dropdown must submit a real query');
    assert.equal(new URL(page.url()).searchParams.get('filter'),'no_discount',
      'Sorting must preserve selected filter');
    await goto('/?filter=all&sort=name');
    const titlesSorted=await page.$$eval('.products-grid .product-card h3',
      els=>els.map(el=>el.textContent.trim()));
    assert.deepEqual(titlesSorted,[...titlesSorted].sort((a,b)=>a.localeCompare(b,'ru')),
      'Products must be sorted alphabetically');
    assert.equal(titlesSorted.length,2);
    assert.deepEqual(await page.$$eval('.wb-filter-chip',els=>els.map(e=>new URL(e.href).searchParams.get('filter')).filter(f=>f!=='stale')),['all','attention','no_discount'],
      'Reference filters include Attention and omit empty Corrected; freshness may depend on elapsed time');
    const attentionCount=await page.$$eval('.wb-filter-chip',els=>Number(els.find(e=>new URL(e.href).searchParams.get('filter')==='attention').textContent.match(/\d+/)?.[0]||0));
    await goto('/?filter=attention');
    assert.equal(await page.$$eval('.products-grid .product-card',els=>els.length),attentionCount,'Attention badge matches real filtered cards');
    await goto('/');
    step('real_inventory_chip_filters_and_sorting');
    const setFreshnessFixture=async stale=>page.evaluate(async value=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const r=await fetch('/__e2e/price-freshness/',{method:'POST',headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},body:'stale='+value});
      return r.ok;
    },stale);
    assert.ok(await setFreshnessFixture('1'));
    for(const width of [1365,390]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width===390,hasTouch:width===390});
      await goto('/?filter=stale');
      await page.waitForSelector('#wb-price-freshness');
      assert.ok(await page.$eval('#wb-price-freshness',e=>{const count=e.querySelector('strong');return !!count && count.title.includes('1 из 2') && /1\s*(?:из|\/)\s*2/.test(count.innerText);}), 'Freshness count must remain accurate in both compact and full variants');
      assert.equal(await page.$$eval('.products-grid .product-card',els=>els.length),1);
      assert.ok(await page.$('[data-price-freshness="stale"]'));
      assert.ok((await page.$eval('.products-grid',e=>e.innerText)).includes('79002'));
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'freshness filter overflow '+width);
      await page.screenshot({path:snapshotDir+'/standard-price-freshness-'+width+'.png',fullPage:true});
    }
    assert.ok(await setFreshnessFixture('0'));
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    step('standard_observed_price_freshness_desktop_mobile');
    // Only real WB functionality must be visible: no fake marketplace themes
    // or duplicate links to the same notifications screen.
    assert.equal(await page.$('details.marketplace-picker'),null,
      'Old fake marketplace preview switcher must not return');
    assert.ok(await page.$('details.seller-marketplace-menu > summary[aria-label="Выбор магазина"]'));
    assert.equal(await page.$('.wb-dashboard-store'),null,'Store name belongs only to the header');
    await page.click('details.seller-marketplace-menu > summary');
    assert.ok(await page.$('details.seller-marketplace-menu[open]'));
    assert.ok(await page.$('details.seller-marketplace-menu .seller-marketplace-option.is-selected'));
    assert.ok(await page.$('details.seller-marketplace-menu a.seller-marketplace-manage[href="/settings/#store-connections"]'),
      'Store connections must be available from settings');
    assert.equal(await page.$('details.seller-marketplace-menu .seller-marketplace-option.is-disabled[aria-disabled="true"]'),null,
      'Ozon must not remain a disabled placeholder');
    await page.screenshot({path:snapshotDir+'/marketplace-selector-desktop.png'});
    await page.click('details.seller-marketplace-menu > summary');
    assert.equal(await page.$('#theme-preview-banner'),null,
      'Decorative marketplace preview banner must be removed');
    assert.equal(await page.$('script[src*="marketplace-previews.js"]'),null);
    const navState=await page.evaluate(()=>{
      const top=document.querySelector('.site-header .site-nav'), side=document.querySelector('.v10-sidebar');
      return {primary:[...side.querySelectorAll('.v10-primary a')].map(a=>a.textContent.trim()),
        service:[...side.querySelectorAll('.v10-service a')].map(a=>a.getAttribute('href')),
        notificationLinks:top.querySelectorAll('a[href="/notifications/"]').length,
        bell:!!top.querySelector('a.nav-notifications svg'),
        bellCount:top.querySelector('.nav-notification-count')?.textContent.trim(),
        bellActive:top.querySelector('a.nav-notifications')?.getAttribute('aria-label'),
        hasWBLinks:[...document.querySelectorAll('.wb-quick-links a')].map(a=>a.href)};
    });
    assert.ok(navState.primary.includes('Товары')&&navState.primary.includes('Акции')&&navState.primary.includes('История'));
    assert.equal(navState.notificationLinks,1,'One header notification entry');
    assert.ok(navState.bell && /^\d+$/.test(navState.bellCount) && navState.bellActive.includes('Уведомления'));
    assert.ok(navState.service.includes('/billing/'),'Billing is a direct destination');
    assert.ok(navState.service.includes('/settings/?section=settings'),'Settings is a direct destination');
    assert.ok(navState.service.includes('/settings/?section=stores#store-connections'),'Store connections are a direct destination');
    assert.ok(navState.service.includes('/settings/?section=account#common-settings'),'Account is a direct destination');
    assert.ok(!navState.service.includes('/finance/'),'Disabled finance must not be visible');
    assert.ok(navState.hasWBLinks.includes('https://www.wildberries.ru/'));
    assert.ok(navState.hasWBLinks.includes('https://seller.wildberries.ru/'));
    await page.screenshot({path:snapshotDir+'/05-simplified-navigation.png'});
    step('minimal_real_marketplace_navigation_with_no_duplicates');
    await goto('/assistant/');
    assert.ok(page.url().endsWith('/notifications/'), 'Retired assistant URL must redirect to scheduled messages');
    assert.equal(await page.$('form[action="/push/preferences/"]'),null,'Notification feed must not contain settings');
    assert.equal(await page.$('#push-enable'),null,'Push controls belong to settings');
    assert.equal(await page.$('#assistant-question'), null, 'Free AI chat must not be visible');
    const summaryWidth=await page.evaluate(()=>({
      width:window.innerWidth,pageWidth:document.documentElement.scrollWidth
    }));
    assert.ok(summaryWidth.pageWidth<=summaryWidth.width+2);
    await page.screenshot({path:snapshotDir+'/06-smart-summaries-desktop.png',fullPage:true});
    step('smart_summaries_replace_interactive_chat');
    await goto('/billing/');
    await waitText('Пробный период');
    const subscriptionText = await page.evaluate(()=>document.body.innerText);
    assert.ok(subscriptionText.toLowerCase().includes('standard'),'trial should have Standard capabilities');
    step('trial_remains_active_after_setup_activation');
    await goto('/settings/?section=stores');
    assert.ok(await page.$('main details.store-settings-accordion[data-marketplace="wb"]'),'WB store accordion missing');
    if(!(await page.$eval('main details.store-settings-accordion[data-marketplace="wb"]',el=>el.open)))await page.click('main details.store-settings-accordion[data-marketplace="wb"] > summary');
    await page.waitForSelector('main details.store-settings-accordion[open] .compact-settings-info .compact-settings-form',{visible:true});
    assert.equal(await page.$eval('#notification-settings',el=>el.getClientRects().length),0,'Notifications must be hidden on Stores');
    assert.equal(await page.$eval('#common-settings',el=>el.getClientRects().length),0,'Account must be hidden on Stores');
    assert.equal(await page.evaluate(()=>document.querySelectorAll('#notification-settings form[action="/push/preferences/"]').length),1,'Single notification form');
    await goto('/settings/?section=settings');
    await page.setViewport({width:1920,height:900,deviceScaleFactor:1});
    await page.waitForSelector('#notification-settings form[action="/push/preferences/"]',{visible:true});
    assert.equal(await page.$eval('#notification-settings',el=>el.tagName),'SECTION','Inline notification settings');
    assert.equal(await page.$('.settings-section-nav'),null,'No nested navigation');
    await page.screenshot({path:snapshotDir+'/03-notification-settings-desktop.png',fullPage:true});
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    assert.ok(await page.$eval('#notification-settings',el=>el.getBoundingClientRect().width<=innerWidth),'Settings fit mobile viewport');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Settings have no horizontal overflow');
    await page.screenshot({path:snapshotDir+'/03-notification-settings-mobile.png',fullPage:true});
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await checkButtonPress(page,'#notification-settings button[type="submit"]','seller settings action');
    await goto('/billing/');
    await checkButtonPress(page,'[data-payment-open]','seller subscription link');
    assert.equal(await page.$eval('#subscription-payment',el=>el.open),false,'Payment dialog must be closed initially');
    assert.ok(await page.$eval('#v10-payment-history',el=>el.getBoundingClientRect().height>0),'Payment history is a separate visible card');
    await page.click('[data-payment-open]');
    await page.waitForSelector('#subscription-payment[open] .workspace-tariff-cards',{visible:true});
    await page.click('[data-payment-close]');
    assert.equal(await page.$eval('#subscription-payment',el=>el.open),false,'Payment dialog closes');
    // Visual acceptance against recovered reference, not only navigation/DOM.
    for(const width of [1365,390,320]){
      await page.setViewport({width,height:900,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      for(const theme of ['dark','light']){
        await page.evaluate(t=>{localStorage.setItem('nosale.v10.theme',t);},theme);
        for(const [route,name,selectors] of [
          ['/billing/','billing',['#v10-subscription-summary','#v10-payment-history']],
          ['/settings/?section=settings','settings',['.v10-protection-section','#subscription-settings','#notification-settings']],
          ['/settings/?section=help','help',['.v10-help-grid>.v10-service-card:first-child','.v10-help-grid>.v10-service-card:last-child']]
        ]){
          await goto(route);
          for(const selector of selectors)await page.waitForSelector(selector,{visible:true});
          if(name==='settings'){
            await page.waitForSelector('#notification-settings .ds-switch[aria-checked=true]',{visible:true});
            const switchPalette=await page.evaluate(()=>{
              const probe=document.createElement('span');document.body.append(probe);
              const color=token=>{probe.style.backgroundColor='var('+token+')';return getComputedStyle(probe).backgroundColor};
              const expected={on:color('--ds-accent'),off:color('--ds-switch-off')};probe.remove();
              return [...document.querySelectorAll('[data-v10-settings] .ds-switch')].filter(el=>el.getClientRects().length).map(el=>({checked:el.getAttribute('aria-checked'),actual:getComputedStyle(el).backgroundColor,expected:expected[el.getAttribute('aria-checked')==='true'?'on':'off']}));
            });
            assert.ok(switchPalette.length>=3,'Kit switches must render');
            for(const s of switchPalette)assert.equal(s.actual,s.expected,'Switch state must use correct Kit token '+JSON.stringify(s));
          }
          const geometry=await page.evaluate(({selectors,name})=>{
            const boxes=selectors.map(s=>document.querySelector(s).getBoundingClientRect());
            const control=document.querySelector(name==='billing'?'[data-payment-open]':name==='help'?'[data-feedback-open]':'#notification-settings button[type=submit]');
            const computed=getComputedStyle(control);
            const ref=document.createElement('span');ref.style.backgroundColor='var(--ds-accent)';document.body.append(ref);
            const accent=getComputedStyle(ref).backgroundColor;ref.remove();
            return {boxes:boxes.map(r=>({x:r.x,y:r.y,w:r.width,h:r.height,b:r.bottom})),accent,actual:computed.backgroundColor,radius:parseFloat(computed.borderRadius),overflow:document.documentElement.scrollWidth-innerWidth,theme:document.documentElement.dataset.theme,header:!!document.querySelector('.v10-service-header-icon')};
          },{selectors,name});
          assert.equal(geometry.theme,theme,'Theme follows selected Kit preset');
          assert.ok(geometry.header,'Real store status in global header');
          assert.equal(geometry.actual,geometry.accent,'Primary button must use the exact Kit accent');
          assert.ok(geometry.radius<24,'Primary action is a Kit rounded rectangle, not a legacy pill');
          assert.ok(geometry.overflow<=2,'Service screen overflow '+JSON.stringify(geometry));
          for(let i=1;i<geometry.boxes.length;i++){
            const a=geometry.boxes[i-1],b=geometry.boxes[i];
            assert.ok(Math.abs(a.x-b.x)<=1&&Math.abs(a.w-b.w)<=1&&b.y>=a.b,'Reference cards must stack vertically: '+name+' '+JSON.stringify(geometry));
          }
          if(width>=900)assert.ok(Math.abs(geometry.boxes[0].w-780)<=1,'Reference card width is 780px');
          await page.screenshot({path:snapshotDir+'/v10-service-'+name+'-'+width+'-'+theme+'.png',fullPage:true});
        }
      }
    }
    await page.evaluate(()=>localStorage.setItem('nosale.v10.theme','dark'));
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    step('v10_service_reference_geometry_and_kit_accent');
    await goto('/settings/?section=account');
    await page.waitForSelector('#common-settings',{visible:true});
    assert.equal(await page.$eval('#notification-settings',el=>el.getClientRects().length),0,'Settings must be hidden on Account');
    await goto('/settings/?section=help');
    await page.waitForSelector('[data-feedback-open]',{visible:true});
    await page.click('[data-feedback-open]');
    await page.waitForSelector('#early-access-dialog[open]',{visible:true});
    await checkButtonPress(page,'#early-access-close','seller close button');
    await page.keyboard.press('Escape');
    step('shared_button_press_seller_2px');
    step('seller_settings_access');
    await goto('/notifications/');
    assert.equal(await page.$('main details'),null,'Notification reports must not be hidden behind disclosures');
    assert.equal(await page.$('#notification-settings'),null);
    await waitText('Здесь пока нет событий');
    step('routine_sync_does_not_spam_important_notifications');
    await page.screenshot({path:snapshotDir+'/03-notifications.png'});
    await goto('/history/');
    assert.equal(await page.$('main details'),null,'History days and events should be visible by default');
    await waitText('Проверок: 1');
    // Select the catalog-check row explicitly; other events may precede it.
    const checkButton='[data-history-detail^="history-check-"]';
    assert.ok(await page.$eval(checkButton,el=>el.closest('.v10-event-row').innerText.includes('Проверок: 1')));
    await page.click(checkButton);
    await page.waitForSelector('#history-detail-dialog[open]');
    assert.ok(await page.$eval('#history-detail-dialog [data-history-body]',el=>el.innerText.includes('Проверок: 1') && el.innerText.includes('Проверка каталога')));
    await page.click('#history-detail-dialog form button');
    await page.waitForFunction(()=>!document.querySelector('#history-detail-dialog').open);
    await page.click('#history-filters button[value=check]');
    await page.waitForFunction(()=>document.querySelector('#history-filters button[value=check]').getAttribute('aria-pressed')==='true');
    await page.type('#history-filters input[name=q]','unlikely-history-query-xyz');
    await page.waitForFunction(()=>document.querySelector('#history-results').innerText.includes('Нет событий'));
    await page.$eval('#history-filters input[name=q]',el=>{el.value='';el.dispatchEvent(new Event('input',{bubbles:true}));});
    await page.waitForFunction(()=>document.querySelector('#history-results').innerText.includes('Проверок: 1'));
    await page.select('#history-filters select[name=period]','week');
    await page.waitForFunction(()=>new URLSearchParams(location.search).get('period')==='week');
    await page.click('#history-filters button[value=all]');
    await page.waitForFunction(()=>document.querySelector('#history-filters button[value=all]').getAttribute('aria-pressed')==='true');
    step('successful_wb_check_is_recorded_in_history');
    await goto('/settings/');
    const csrfForPromoFixture=await page.$eval('input[name="csrfmiddlewaretoken"]',el=>el.value);
    const seeded=await page.evaluate(async csrf => {
      const response=await fetch('/__e2e/seed-promotions/',{
        method:'POST',credentials:'same-origin',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},
        body:'seed=synthetic'
      });
      return {status:response.status,json:await response.json()};
    },csrfForPromoFixture);
    assert.equal(seeded.status,200,'Isolated promo fixture must be seeded: '+JSON.stringify(seeded));
    assert.equal(seeded.json.campaigns,6);
    assert.equal(seeded.json.reports,6);
    await goto('/');
    const beforeInboxUrl=page.url();
    assert.equal(await page.$eval('#notification-inbox',el=>el.open),false);
    assert.equal(await page.evaluate(()=>document.querySelectorAll('#notification-inbox .notice-row').length),0,'No feed query until the bell is opened');
    const bellGeometry=await page.$eval('.nav-notifications',el=>{
      const badge=el.querySelector('.nav-notification-count'),svg=el.querySelector('svg'),original=badge.textContent,style=badge.getAttribute('style');
      const read=()=>{const r=el.getBoundingClientRect(),i=svg.getBoundingClientRect(),b=badge.getBoundingClientRect();return [r.width,r.height,i.x-r.x,i.y-r.y,i.width,i.height,b.height,getComputedStyle(badge).position]};
      badge.style.display='';badge.textContent='1';const one=read();badge.textContent='99';const two=read();badge.textContent=original;if(style===null)badge.removeAttribute('style');else badge.setAttribute('style',style);return {one,two};
    });
    assert.deepEqual(bellGeometry.one,bellGeometry.two,'Unread count must not move bell or change badge height');
    assert.deepEqual(bellGeometry.one.slice(4),[20,20,18,'absolute']);
    await page.click('.nav-notifications');
    const inboxRect=()=>page.$eval('#notification-inbox',el=>{const r=el.getBoundingClientRect();return [r.x,r.y,r.width,r.height];});
    const inboxInitial=await inboxRect();
    await page.waitForSelector('#notification-inbox[open] .notice-list .notice-row',{visible:true});
    const inboxLoaded=await inboxRect();
    assert.deepEqual(inboxLoaded,inboxInitial,'Inbox geometry is fixed during initial loading');
    assert.equal(page.url(),beforeInboxUrl,'Bell opens a popup without navigation');
    assert.equal(await page.evaluate(()=>document.querySelectorAll('#notification-inbox .notice-list .notice-row').length),6);
    await waitText('Synthetic seller report 6');
    await page.waitForFunction(()=>Number(document.querySelector('.nav-notification-count').textContent)<6);
    const tabsRect=()=>page.$eval('#notification-inbox .notice-tabs',el=>{const r=el.getBoundingClientRect();return [r.x,r.y,r.width,r.height];});
    const tabsInitial=await tabsRect();
    await page.click('#notification-inbox .notice-tabs a[href="?type=errors"]');
    assert.deepEqual(await inboxRect(),inboxLoaded,'Inbox geometry is fixed while filtering');
    assert.ok(await page.$('#notification-inbox .notice-tabs'),'Filters remain mounted while fetching');
    await page.waitForSelector('#notification-inbox .notice-empty',{visible:true});
    assert.deepEqual(await inboxRect(),inboxLoaded,'Empty filter must not collapse inbox');
    assert.deepEqual(await tabsRect(),tabsInitial,'Filter controls must not move');
    await page.click('#notification-inbox .notice-tabs a[href="?type=reports"]');
    await page.waitForSelector('#notification-inbox .notice-list .notice-row',{visible:true});
    assert.deepEqual(await inboxRect(),inboxLoaded,'Populated filter must not resize inbox');
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    assert.ok(await page.$eval('#notification-inbox',el=>el.getBoundingClientRect().width<=innerWidth),'Inbox fits mobile');
    await page.screenshot({path:snapshotDir+'/03-notification-inbox-mobile.png'});
    await page.keyboard.press('Escape');
    await page.waitForFunction(()=>!document.querySelector('#notification-inbox').open);
    assert.equal(page.url(),beforeInboxUrl,'Closing returns to the same screen');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    step('notification_inbox_popup_and_read_receipts');
    await goto('/promotions/');
    assert.equal(await page.$$eval('.promo-action-line',els=>els.length),3);
    assert.equal(await page.$$eval('.promo-action-quiet-row',els=>els.length),3);
    await waitText('Открыть товары (1) и настроить');
    await waitText('Подтверждённые условия синтетической акции');
    const candidateLink=await page.$eval('.promo-action-manage-link[href*="scope=candidates"]',
      el=>el.getAttribute('href'));
    await goto(candidateLink);
    await waitText('Browser fixture item B');
    assert.equal(await page.$$eval('.products-grid .product-card',els=>els.length),1,
      'Only saved campaign candidates from the selected shop');
    assert.equal(await page.$eval('input[name="promotion_id"]',el=>el.value),'714');
    assert.ok(await page.$('.promo-inventory-price'));
    await goto('/promotions/');
    assert.ok(await page.$('.promo-audit-filters a[href*="filter=price_drop"]'));
    assert.ok(await page.$('.promo-audit-filters a[href*="filter=attention"]') || await page.$('.promo-action-stat'));
    assert.ok(await page.$('.promo-audit-filters a[href*="filter=unknown"]'));
    await goto('/promotions/?filter=price_drop');
    assert.equal(await page.$$eval('.promo-action-line',els=>els.length),1);
    await waitText('Плановая цена ниже');
      const participantButton=await page.$('.promo-action-line [data-promo-open]');
      const participantGeometry=()=>participantButton.evaluate(el=>{
        const css=getComputedStyle(el),r=document.createRange();r.selectNodeContents(el);
        const lines=new Set([...r.getClientRects()].filter(b=>b.width>0).map(b=>Math.round(b.top)));
        return {width:el.getBoundingClientRect().width,height:el.getBoundingClientRect().height,lines:lines.size,left:parseFloat(css.paddingLeft),right:parseFloat(css.paddingRight)};
      });
      const participantBefore=await participantGeometry();
      assert.equal(participantBefore.lines,1,'Participant button label must stay on one line');
      assert.ok(participantBefore.left>=12&&participantBefore.right>=12,'Participant button needs horizontal breathing room');
      await participantButton.hover();
      await page.mouse.down();
      const participantPressed=await participantGeometry();
      assert.equal(participantPressed.lines,1,'Pressed participant button must not wrap');
      assert.ok(Math.abs(participantPressed.width-participantBefore.width)<1&&Math.abs(participantPressed.height-participantBefore.height)<1,'Pressed button geometry must remain stable');
      await page.mouse.up();
    await page.waitForSelector('.v10-promo-dialog[open]',{visible:true});
    assert.ok(await page.$('.v10-promo-dialog[open] .v10-promo-product'),'Confirmed participant cards');
    await page.click('.v10-promo-dialog[open] [data-promo-close]');
    assert.equal(await page.$('.v10-promo-dialog[open]'),null);
    const more=await page.$('[data-promo-more]:not([hidden])');
    if(more){await more.click();assert.equal(await more.evaluate(el=>el.getAttribute('aria-expanded')),'true');assert.ok(await more.evaluate(el=>el.closest('[data-promo-description]').querySelector('[data-promo-preview]').hidden));await more.click();}
    const participantLink=await page.$eval('.promo-action-manage-link[href*="scope=participants"]',
      el=>el.getAttribute('href'));
    await goto(participantLink);
    await waitText('Browser fixture item A');
    assert.equal(await page.$$eval('.products-grid .product-card',els=>els.length),1);
    await goto('/promotions/?filter=unknown');
    assert.equal(await page.$$eval('.promo-action-quiet-row',els=>els.length),1);
    await waitText('Синтетическая акция без подтверждения');
    await goto('/promotions/');
    for(const width of [1365,390,320]){
      await page.setViewport({width,height:900,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/promotions/');
      for(const id of [715,713,712,714]){
        await page.click('[data-promo-open="promo-participants-'+id+'"]');
        const selector='#promo-participants-'+id;
        await page.waitForSelector(selector+'[open]',{visible:true});
        const data=await page.$eval(selector,el=>{
          const r=el.getBoundingClientRect(),body=el.querySelector('.v10-promo-dialog-body'),foot=el.querySelector('footer').getBoundingClientRect();
          return {height:r.height,width:r.width,top:r.top,bottom:r.bottom,viewport:innerWidth,screenHeight:innerHeight,
            footer:foot.bottom,scroll:getComputedStyle(body).overflowY,bodyWidth:body.clientWidth,bodyScroll:body.scrollWidth,
            count:el.querySelector('[data-promo-count="not-joined"]').textContent.trim(),joined:el.querySelector('[data-promo-count="joined"]').textContent.trim(),auto:!!el.querySelector('[data-promo-auto-diagnostics]'),products:el.querySelectorAll('.v10-promo-product').length};
        });
        assert.ok(Math.abs(data.height-(width<640?884:680))<2,'Fixed participation dialog height '+JSON.stringify(data));
        assert.ok(data.width<=width&&data.top>=0&&data.bottom<=data.screenHeight&&data.footer<=data.bottom,'Dialog stays in viewport');
        assert.equal(data.scroll,'auto');assert.ok(data.bodyScroll<=data.bodyWidth+2,'Dialog body must not overflow horizontally');
        if(id===715){assert.equal(data.count,'2');assert.equal(data.joined,'0');assert.equal(data.auto,true);assert.equal(data.products,0);}
        if(id===713)assert.equal(data.count,'—','Missing data is not zero');
        if(id===712)assert.ok(data.products>0);
        if(id===715||id===714)await page.screenshot({path:snapshotDir+'/promotion-panel-'+id+'-'+width+'.png'});
        await page.click(selector+' [data-promo-close]');
      }
    }
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    step('real_campaign_filters_and_seller_product_evidence');
    const workspaceRoutes=['/','/settings/','/notifications/','/promotions/','/history/','/stores/','/billing/'];
    for(const width of [1920,390]){
      await page.setViewport({width,height:900,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      let expected=null;
      for(const route of workspaceRoutes){
        await goto(route);
        const geometry=await page.evaluate(()=>{
          const main=document.querySelector('main.shell').getBoundingClientRect();
          const header=document.querySelector('.header-inner').getBoundingClientRect();
          const footer=document.querySelector('.site-footer .shell').getBoundingClientRect();
          return {
            mainWidth:main.width,headerWidth:header.width,footerWidth:footer.width,sidebarWidth:innerWidth>=900?document.querySelector('.v10-sidebar').getBoundingClientRect().width:0,
            mainLeft:main.left,headerLeft:header.left,footerLeft:footer.left,
            width:document.documentElement.scrollWidth,
            viewport:document.documentElement.clientWidth,
            shared:document.body.classList.contains('seller-workspace-page'),
          };
        });
        assert.ok(geometry.shared,'Shared seller layout missing on '+route);
        assert.ok(geometry.width<=geometry.viewport+2,'Horizontal overflow '+route+' at '+width);
        assert.ok(Math.abs(geometry.mainWidth+geometry.sidebarWidth-geometry.headerWidth)<=16,'Header/main/sidebar width differs '+route+': '+JSON.stringify(geometry));
        assert.ok(geometry.footerWidth===0||geometry.footerWidth<=geometry.mainWidth,'Service footer must not overflow its destination '+route);
        assert.ok(Math.abs(geometry.mainLeft-geometry.headerLeft-geometry.sidebarWidth)<=2,'Header/main alignment differs '+route);
        assert.ok(await page.$('.site-footer a[href="/offer/"]'),'Legal terms remain available from the service footer');
        if(expected===null)expected=geometry.mainWidth;
        assert.ok(Math.abs(expected-geometry.mainWidth)<=16,'Inconsistent page width '+route+' at '+width);
        const target={
          '/notifications/':'.notice-list',
          '/settings/':'.subscription-settings',
          '/history/':'.v10-history-card',
          '/stores/':'.workspace-columns',
          '/billing/':'#v10-subscription-summary'
        }[route];
        if(route==='/settings/'){
          assert.equal(await page.$('.settings-section-nav'),null,'No nested settings navigation');
          assert.ok(await page.$eval('.v10-protection-section',el=>!el.hidden&&el.getBoundingClientRect().height>0),'Protection is in settings');
          assert.ok(await page.$eval('[data-v10-section=stores]',el=>el.hidden),'Stores are separate');
          assert.ok(await page.$eval('[data-v10-section=account]',el=>el.hidden),'Account is separate');
        }
        if(target){
          const panels=await page.$eval(target,el=>{
            const styles=getComputedStyle(el);
            const r=el.getBoundingClientRect();
            return {display:styles.display,width:r.width,columns:styles.gridTemplateColumns};
          });
          if(route==='/history/' || route==='/settings/')assert.ok(panels.width>0,'Page content is visible: '+route);else assert.equal(panels.display,'grid','Page must use structured cards: '+route);
          assert.ok(panels.width<=geometry.mainWidth+1,'Grid exceeds shell: '+route);
          if(route==='/notifications/'){
            const tracks=panels.columns.split(' ').filter(Boolean).length;
            const targetTracks=route==='/notifications/'?1:(width>760?2:1);
            assert.equal(tracks,targetTracks,'Panels must adapt to viewport '+width+' '+route);
          }
        }
        if(route==='/history/'){
          const layout=await page.evaluate(()=>{
            const feed=document.querySelector('#history-results');
            const bounds=feed.getBoundingClientRect();
            const rows=[...feed.querySelectorAll('.v10-event-row')];
            const boxes=rows.map(row=>row.getBoundingClientRect());
            const search=document.querySelector('.v10-history-search').getBoundingClientRect();
            const period=document.querySelector('.v10-history-period').getBoundingClientRect();
            return {count:rows.length,flat:boxes.every((r,i)=>Math.abs(r.left-bounds.left)<3&&Math.abs(r.right-bounds.right)<3&&(!i||r.top>=boxes[i-1].bottom-1)),overflow:rows.some(r=>r.scrollWidth>r.clientWidth+2),fields:search.right<=period.left+1&&search.width>0,filters:document.querySelectorAll('#history-filters .ds-chip').length};
          });
          assert.ok(layout.count>0 && layout.flat && !layout.overflow && layout.fields,'History must be a single responsive journal: '+JSON.stringify(layout));
          assert.equal(layout.filters,5);
          await page.screenshot({path:snapshotDir+'/history-'+width+'.png'});
        }
        if(route==='/notifications/' || route==='/history/' || route==='/stores/'){
          assert.equal(await page.$('main details'),null,'No informational accordions on '+route+' at '+width);
        }
        if(route==='/notifications/'){
          const reportLayout=await page.evaluate(()=>{
            const grid=document.querySelector('.notice-list');
            const bounds=grid.getBoundingClientRect();
            const cards=[...grid.querySelectorAll('.notice-row')];
            const boxes=cards.map(card=>card.getBoundingClientRect());
            const tops=[...new Set(boxes.map(box=>Math.round(box.top)))];
            const rows=tops.map(top=>boxes.filter(box=>Math.abs(box.top-top)<2));
            return {
              count:cards.length,
              rowCounts:rows.map(row=>row.length),
              fill:rows.every(row=>
                Math.abs(Math.min(...row.map(box=>box.left))-bounds.left)<3 &&
                Math.abs(Math.max(...row.map(box=>box.right))-bounds.right)<3),
              overflow:cards.some(card=>card.scrollWidth>card.clientWidth+2)
            };
          });
          assert.equal(reportLayout.count,6,'Six synthetic reports expected');
          assert.ok(reportLayout.fill,'Orphan report row: '+JSON.stringify(reportLayout));
          assert.equal(reportLayout.overflow,false,'Overflow in report cards');
          if(width===1920)assert.deepEqual(reportLayout.rowCounts,[1,1,1,1,1,1]);
          if(width===390)assert.deepEqual(reportLayout.rowCounts,[1,1,1,1,1,1]);
        }
        if(route==='/promotions/') {
          assert.ok(await page.$('.v10-promo-overview'),'Reference calendar overview');
          if(width===1920)assert.ok(await page.evaluate(()=>{const a=document.querySelector('.promo-audit-filters').getBoundingClientRect(),b=document.querySelector('.v10-promo-filter-form').getBoundingClientRect();return Math.abs((a.top+a.bottom-b.top-b.bottom)/2)<5&&b.left>=a.right-1}),'One-line reference toolbar');
          assert.ok(await page.$eval('.promo-audit-filters',el=>el.scrollWidth<=el.clientWidth+1),'Campaign filters must not be clipped');
          assert.equal(await page.$$eval('.promo-action-overview--three .promo-action-stat',els=>els.length),0);
          assert.equal(await page.$('.page-hero'),null);
          assert.equal(await page.$$eval('.promo-action-line',els=>els.length),3);
          assert.equal(await page.$$eval('.promo-action-quiet-row',els=>els.length),3);
          assert.equal(await page.$('main details:not(.v10-promo-cohort):not(.v10-promo-conditions)'),null,'Only conditions and product cohorts are progressive disclosures');
          const layout=await page.evaluate(() => {
            const list=document.querySelector('.promo-action-list');
            const rows=[...document.querySelectorAll('.promo-action-line,.promo-action-quiet-row')];
            const b=list.getBoundingClientRect();
            return {
              listDisplay:getComputedStyle(list).display,
              outside:rows.some(el=>el.getBoundingClientRect().right>b.right+2),
              overflow:rows.some(el=>el.scrollWidth>el.clientWidth+2),
              quietHeights:rows.filter(el=>el.classList.contains('promo-action-quiet-row')).map(el=>el.getBoundingClientRect().height),
              mainHeights:rows.filter(el=>el.classList.contains('promo-action-line')).map(el=>el.getBoundingClientRect().height),
            };
          });
          assert.equal(layout.listDisplay,'grid');
          assert.ok(!layout.outside && !layout.overflow,'Campaign overflow at '+width+': '+JSON.stringify(layout));
          assert.ok(await page.$$eval('.promo-action-quiet-row .v10-promo-metrics',els=>els.length===3),'All campaigns use factual metrics');
          assert.equal(await page.$('.promo-action-line .promo-action-main-fact'),null,'Campaign metrics are not duplicated');
          assert.ok(await page.evaluate(()=>[...document.querySelectorAll('.promo-action-line')].every(card=>card.querySelectorAll('.v10-promo-metrics>div').length===4)),'All four factual metrics remain present for each campaign');
          assert.ok(await page.$$eval('.v10-unified-promo .v10-promo-heading',els=>els.length===6),'Unified campaign headings');
        }
        if(route==='/') {
          const accessBadge=await page.evaluate(()=>{
            const early=document.querySelector('.site-header .early-access-trigger');
            const earlyBox=early?.getBoundingClientRect();
            const badge=document.querySelector('.site-header .seller-header-access');
            const brand=document.querySelector('.site-header .brand');
            const selector=document.querySelector('.site-header .seller-marketplace-menu');
            const nav=document.querySelector('.site-header .site-nav');
            const box=badge?.getBoundingClientRect();
            const brandBox=brand.getBoundingClientRect();
            const selectorBox=selector?.getBoundingClientRect();
            const navBox=nav.getBoundingClientRect();
            return {
              exists:!!badge,text:badge?.textContent.trim(),
              earlyText:early?.querySelector('.early-full')?.textContent.trim(),earlyHeight:earlyBox?.height,earlyLeft:earlyBox?.left,earlyRight:earlyBox?.right,earlyTop:earlyBox?.top,earlyInNav:!!early?.closest('.site-nav'),badgeHeight:box?.height,
              badgeLeft:box?.left,badgeRight:box?.right,badgeTop:box?.top,
              brandRight:brandBox.right,brandTop:brandBox.top,navTop:navBox.top,
              selectorLeft:selectorBox?.left,selectorRight:selectorBox?.right,selectorTop:selectorBox?.top,
              selectorPresent:!!selector,selectorWidth:selectorBox?.width,
              lowerBadge:!!document.querySelector('main .trial-strip'),
              viewport:window.innerWidth
            };
          });
          assert.ok(accessBadge.exists,'Trial badge must appear in the seller header');
          assert.ok(accessBadge.text.includes('Пробный доступ'),
            'Real seller trial state must be shown in header');
          assert.equal(accessBadge.lowerBadge,false,'Do not duplicate trial badge below the shop name');
          assert.ok(accessBadge.selectorPresent,'Selected seller store must appear in header');
          assert.ok(accessBadge.selectorWidth>0 && accessBadge.badgeRight<=width+1,'Store and access must fit viewport');
          if(width>=900){
            assert.ok(accessBadge.selectorLeft>=accessBadge.brandRight-2,'Store follows logo');
            assert.ok(accessBadge.badgeLeft>=accessBadge.selectorRight-2,'Access follows store');
            assert.ok(Math.abs(accessBadge.selectorTop-accessBadge.brandTop)<=10,'Store/logo baseline');
            assert.ok(Math.abs(accessBadge.badgeTop-accessBadge.brandTop)<=10,'Access/logo baseline');
            assert.equal(accessBadge.earlyHeight,0,'Early access moved out of the reference header');
            assert.ok(await page.$('.v10-service [data-v10-section-link="help"]'),'Help remains available in sidebar');
          }else assert.ok(await page.$('.v10-mobile-menu [data-v10-section-link="help"]'),'Help remains in mobile menu');
          await page.click('details.seller-marketplace-menu > summary');
          assert.ok(await page.$('details.seller-marketplace-menu[open]'));
          await page.waitForFunction(() => {
            const panel=document.querySelector('details.seller-marketplace-menu[open] .seller-marketplace-options');
            if(!panel) return false;
            const box=panel.getBoundingClientRect();
            return box.left>=8 && box.right<=window.innerWidth-8;
          }, {timeout:2000});
          await page.screenshot({path:snapshotDir+'/marketplace-selector-'+width+'.png'});
          await page.click('details.seller-marketplace-menu > summary');
          const filterToolbar=await page.evaluate(()=>{
            const chipBar=document.querySelector('.wb-filter-chips');
            const links=document.querySelector('.wb-quick-links');
            const chipsRect=chipBar.getBoundingClientRect();
            const linksRect=links.getBoundingClientRect();
            return {
              chipsLeft:chipsRect.left,chipsRight:chipsRect.right,
              linksLeft:linksRect.left,
              chipsTop:chipsRect.top,linksTop:linksRect.top,
              chipCount:chipBar.querySelectorAll('a.wb-filter-chip').length,
              selected:chipBar.querySelectorAll('a[aria-current="page"]').length,
              scrollWidth:chipBar.scrollWidth,clientWidth:chipBar.clientWidth,
            };
          });
          assert.ok(filterToolbar.chipCount>=2,'At least All and Above Limit must be visible');
          assert.equal(filterToolbar.selected,1,'One and only one chip must be selected');
          assert.ok(filterToolbar.scrollWidth<=filterToolbar.clientWidth+2,'Filter chips must not clip');
          assert.ok(filterToolbar.linksTop>=filterToolbar.chipsTop,'External links are secondary');
          const stats=await page.$$eval('.summary-cell--control,.summary-check-state,.summary-cell--limit',cells=>cells.map(el=>({top:el.getBoundingClientRect().top,height:el.getBoundingClientRect().height})));
          assert.equal(stats.length,3,'Protection, freshness, rule controls preserved');
          await page.waitForSelector('[data-v10-quick-trigger="limit"]',{visible:true});
          await page.click('[data-v10-quick-trigger="limit"]');
          await page.waitForSelector('#dashboard-discount-limit',{visible:true});
          const controls=await page.$eval('#dashboard-discount-limit',el=>({label:document.querySelector('label[for="'+el.id+'"]')?.htmlFor,visible:el.getBoundingClientRect().width>0,overflow:document.documentElement.scrollWidth-innerWidth}));
          assert.equal(controls.label,'dashboard-discount-limit');
          assert.ok(controls.visible && controls.overflow<=2,'Accessible compact rule form');
          await page.keyboard.press('Escape');
          await page.waitForFunction(()=>document.querySelector('[data-v10-quick-trigger="limit"]').getAttribute('aria-expanded')==='false');
        }
        if(route!=='/'){
          await page.screenshot({
            path:snapshotDir+'/workspace-'+route.replaceAll('/','-').replace(/^-|-$/g,'')+'-'+width+'.png',
            fullPage:width>=768
          });
        }
      }
      step('seller_workspace_shared_geometry_'+width,'7 routes, responsive cards and no overflow');
    }
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await goto('/');
    await waitText('Browser fixture item A');
    await page.screenshot({path:snapshotDir+'/04-dashboard-mobile.png',fullPage:true});
    const mobileDimensions = await page.evaluate(()=>({
      width:window.innerWidth, pageWidth:document.documentElement.scrollWidth,
    }));
    assert.ok(mobileDimensions.pageWidth <= mobileDimensions.width+2,
      'Unexpected horizontal overflow: '+JSON.stringify(mobileDimensions));
    step('mobile_dashboard_without_horizontal_overflow',JSON.stringify(mobileDimensions));
    await page.click('.v10-mobile-menu > summary');
    await page.waitForFunction(()=>{
      const panel=document.querySelector('.v10-mobile-menu[open] .v10-mobile-links');
      if(!panel)return false;
      const rect=panel.getBoundingClientRect();
      return rect.left>=0 && rect.right<=window.innerWidth+2;
    },{timeout:2000});
    const menuVisible=await page.$eval('.v10-mobile-menu .v10-mobile-links',x=>{
      const r=x.getBoundingClientRect();
      const test=document.elementFromPoint(r.left+20,r.top+20);
      return {
        visible:r.width>190 && r.left>=0 && r.right<=window.innerWidth+2
          && !!(test && x.contains(test)),
        left:r.left,right:r.right,viewport:window.innerWidth,
        hit:test?.tagName || null,
      };
    });
    assert.ok(menuVisible.visible,'Compact extra menu must remain usable at 390px: '+JSON.stringify(menuVisible));
    assert.ok(await page.$('.v10-mobile-menu[open] a[href*="section=stores"]'));
    assert.ok(await page.$('.v10-primary a[href="/history/"]'));
    await page.screenshot({path:snapshotDir+'/05-simplified-navigation-mobile.png'});
    step('compact_more_menu_usable_on_mobile');
    await goto('/assistant/');
    const mobileAssistant=await page.evaluate(()=>({
      width:window.innerWidth,pageWidth:document.documentElement.scrollWidth,
    }));
    assert.ok(mobileAssistant.pageWidth<=mobileAssistant.width+2,
      'Mobile summaries have horizontal overflow: '+JSON.stringify(mobileAssistant));
    await page.screenshot({path:snapshotDir+'/07-summaries-mobile.png',fullPage:true});
    step('smart_summaries_mobile_no_horizontal_overflow');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    // Exercise Smart UI with an isolated grant, mocked AI and no WB write.
    const smartMode=async enabled=>page.evaluate(async flag=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/smart-mode/',{method:'POST',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},
        body:new URLSearchParams({enabled:flag?'1':'0'})});
      if(!response.ok)throw Error('Smart fixture HTTP '+response.status);
      return response.json();
    },enabled);
    assert.ok((await smartMode(true)).ok);
    await goto('/smart/');
    assert.ok(await page.$('.smart-shell'));
    assert.equal(await page.$eval('#smart-command textarea',el=>el.disabled),true);
    await page.click('.smart-consent input[name="ai_consent"]');
    await submit('.smart-consent button');
    // Voice UI: no capture without explicit per-page consent, permission
    // denial falls back to text; fake microphone exercises real AudioWorklet.
    await page.waitForSelector('#smart-mic');
    await page.click('#smart-mic');
    await waitText('Подтвердите отправку записи');
    await page.click('#smart-voice-consent');
    await page.evaluate(()=>{
      const media=navigator.mediaDevices;
      window.__smartOriginalGum=media.getUserMedia.bind(media);
      media.getUserMedia=async()=>{throw new DOMException('fixture denied','NotAllowedError');};
    });
    await page.click('#smart-mic');
    await waitText('Доступ к микрофону не разрешён');
    await page.evaluate(()=>{
      navigator.mediaDevices.getUserMedia=async constraints=>{
        const stream=await window.__smartOriginalGum(constraints);
        window.__smartFixtureTracks=stream.getTracks();
        return stream;
      };
    });
    await page.click('#smart-mic');
    await waitText('Запись… нажмите микрофон');
    await page.click('#smart-voice-cancel');
    await waitText('Запись отменена');
    assert.ok(await page.evaluate(()=>window.__smartFixtureTracks.every(t=>t.readyState==='ended')));
    assert.equal(await page.$eval('#smart-command textarea',el=>el.value),'');
    await page.click('#smart-mic');
    await waitText('Запись… нажмите микрофон');
    await new Promise(r=>setTimeout(r,850));
    await page.click('#smart-mic');
    await page.waitForFunction(()=>document.querySelector('#smart-command textarea').value.includes('скидка 0 процентов'),{timeout:12000});
    assert.ok(await page.evaluate(()=>window.__smartFixtureTracks.every(t=>t.readyState==='ended')));
    assert.equal(await page.$('.smart-proposal'),null,'Voice transcription must not prepare or queue a price');
    await page.screenshot({path:snapshotDir+'/smart-voice-editable.png',fullPage:true});
    // The seller can edit transcript before separately submitting it.
    await page.$eval('#smart-command textarea',el=>el.value='WB 79001 цена 123456 скидка 0%');
    await submit('#smart-command button[type="submit"]');
    step('smart_voice_permission_cancel_record_edit_no_auto_send');
    await waitText('Ничего не отправлено в WB');
    assert.ok(await page.$('.smart-proposal button[name="confirmed"]'));
    assert.ok(await page.evaluate(()=>document.querySelector('.smart-proposal').innerText.includes('123456')));
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/smart/');
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Smart chat overflow '+width);
      assert.ok(await page.$('.smart-proposal button[name="confirmed"]'));
      await page.screenshot({path:snapshotDir+'/smart-chat-'+width+'.png',fullPage:true});
    }
    await submit('.smart-proposal button[value="cancel"]');
    await waitText('Отменено');
    assert.equal(await page.$('.smart-proposal button[name="confirmed"]'),null);
    // Real economics form: save explicit zero/nonzero costs, check calculated
    // contribution and responsive layout, without submitting any WB action.
    await goto('/promotions/798/economics/');
    await waitText('Сценарная акция E2E');
    await waitText('Не все расходы');
    const econ='#economics-79002';
    await page.waitForSelector(econ+' input[name="cost_rub"]',{visible:true});
    for(const [name,value] of Object.entries({cost_rub:'300',commission_pct:'10',logistics_rub:'50',
      returns_rub:'20',other_rub:'10',target_margin_pct:'15'})){
      await page.$eval(econ+' input[name="'+name+'"]',(el,v)=>{el.value=v;},value);
    }
    await submit(econ+' button[type="submit"]');
    await waitText('Сценарные расходы сохранены');
    assert.ok(await page.$eval(econ,el=>/Вклад 250[,.]00 ₽/.test(el.innerText)));
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/promotions/798/economics/');
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Economics overflow '+width);
      await page.$eval(econ+' details',el=>el.open=true);
      assert.equal(await page.$eval(econ+' input[name="cost_rub"]',el=>Number(el.value)),300);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Economics form overflow '+width);
      await page.$eval(econ+' .promo-econ-history',el=>el.open=true);
      await waitText('К перечислению за проданные товары');
      const history=await page.$eval(econ+' .promo-econ-history',el=>el.innerText);
      assert.match(history,/650[,.]00/);
      assert.match(history,/Комиссия: WB 12[,.]00% \/ сценарий 10[,.]00%/);
      assert.match(history,/Логистика: WB 50[,.]00 ₽ \/ сценарий 50[,.]00 ₽/);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'History overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-economics-'+width+'.png',fullPage:true});
    }
    step('smart_promo_economics_saved_scenario_mobile_desktop_no_write');
    await goto('/promotions/797/economics/');
    await waitText('Подходящая акция E2E');
    const eligible='#economics-79003';
    for(const [name,value] of Object.entries({cost_rub:'300',commission_pct:'10',logistics_rub:'50',
      returns_rub:'20',other_rub:'10',target_margin_pct:'15'})){
      await page.$eval(eligible+' input[name="'+name+'"]',(el,v)=>{el.value=v;},value);
    }
    await submit(eligible+' button[type="submit"]');
    await waitText('Подходит по сценарию');
    assert.equal(await page.$('#promo-proposals input[name="confirmed"]'),null);
    await page.click(eligible+' input[name="candidate"]');
    await submit('#promo-select button[type="submit"]');
    await waitText('Предложение подготовлено');
    await waitText('Вступление в акцию · 1 товаров');
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/promotions/797/economics/');
      assert.ok(await page.$('#promo-proposals input[name="confirmed"][required]'));
      assert.equal(await page.$eval('#promo-proposals input[name="confirmed"]',el=>el.checked),false);
      assert.match(await page.$eval('#promo-proposals',el=>el.innerText),/900[,.]00 → 800[,.]00/);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Smart promo approval overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-promo-approval-'+width+'.png',fullPage:true});
    }
    await submit('#promo-proposals button[value="cancel_promo"]');
    await waitText('Предложение отменено');
    assert.equal(await page.$('#promo-proposals input[name="confirmed"]'),null);
    step('smart_promo_selected_exact_preview_cancel_no_write');
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/finance/');
      await waitText('Операции за период');
      await waitText('WB вернул 204');
      await waitText('Логистика: 50');
      assert.ok(await page.$('input[name="date_from"]'));
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Finance period overflow '+width);
      await page.screenshot({path:snapshotDir+'/finance-period-'+width+'.png',fullPage:true});
    }
    await submit('form:has(input[name="action"][value="revoke"]) button');
    await waitText('Подключить финансовые отчёты');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Логистика: 50'));
    await goto('/promotions/798/economics/');
    assert.equal(await page.$(econ+' .promo-econ-history'),null);
    assert.ok(await page.$eval(econ,el=>/Вклад 250[,.]00 ₽/.test(el.innerText)));
    step('finance_period_synthetic_read_only_desktop_mobile_revoke');
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/smart/ads/');
      await waitText('Реклама E2E');
      await waitText('ДРР прямых заказов');
      assert.match(await page.evaluate(()=>document.body.innerText),/6000[,.]00/);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Advertising overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-ads-'+width+'.png',fullPage:true});
    }
    await page.waitForSelector('button[value="pause_prepare"]',{visible:true});
    await submit('button[value="pause_prepare"]');
    await waitText('Пауза кампании 701');
    await waitText('Подготовлено — проверьте статус');
    assert.equal(await page.$('button[value="pause_confirm"]'),null);
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/smart/ads/');
      assert.ok(await page.$('button[value="pause_preflight"]'));
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Advertising pause overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-ads-pause-'+width+'.png',fullPage:true});
    }
    await submit('#ad-pauses button[value="pause_cancel"]');
    await waitText('Отменено');
    assert.equal(await page.$('button[value="pause_preflight"]'),null);
    step('smart_ad_pause_prepare_cancel_no_write');
    await submit('button[value="revoke"]');
    await waitText('Отдельный базовый токен');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Реклама E2E'));
    step('smart_ads_catalog_stats_budget_mobile_desktop_revoke');
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/smart/fulfillment/');
      await waitText('Остатки и поставки WB');
      await waitText('Проверьте потребность в поставке FBW.');
      await waitText('Склад E2E');
      await waitText('Поставка 70101');
      await waitText('Неполная выборка');
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Fulfillment overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-fulfillment-'+width+'.png',fullPage:true});
    }
    await submit('button[value="revoke_supplies"]');
    await waitText('Базовый токен «Поставки»');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Поставка 70101'));
    await submit('button[value="revoke_analytics"]');
    await waitText('Подключение аналитики');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Склад E2E'));
    step('smart_fulfillment_stock_orders_supplies_mobile_desktop_revoke');
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/smart/content/');
      await waitText('Карточки и отзывы WB');
      await waitText('Карточка E2E');
      await waitText('Новое описание E2E');
      await waitText('Вопрос E2E');
      await waitText('Локальный ответ E2E');
      await waitText('Отзыв E2E');
      await waitText('Ответ на проверке E2E');
      await waitText('На модерации');
      await waitText('Новое название E2E');
      await waitText('Сверить результат');
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Content overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-content-'+width+'.png',fullPage:true});
    }
    await submit('button[value="revoke_content"]');
    await waitText('Базовый токен «Контент»');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Новое описание E2E'));
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Новое название E2E'));
    await submit('button[value="revoke_feedback"]');
    await waitText('Базовый токен «Вопросы и отзывы»');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Вопрос E2E'));
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('Ответ на проверке E2E'));
    step('smart_content_card_questions_feedback_drafts_mobile_desktop_revoke');
    for(const width of [1365,390,360]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
      await goto('/smart/analytics/');
      await waitText('Аналитика WB');
      await waitText('Выборка завершена');
      await waitText('Заказов меньше прошлого периода');
      await page.evaluate(()=>document.querySelectorAll('article details').forEach(el=>el.open=true));
      await waitText('из 7 дней');
      await waitText('тестовый запрос');
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Analytics overflow '+width);
      await page.screenshot({path:snapshotDir+'/smart-analytics-'+width+'.png',fullPage:true});
    }
    await submit('button[value="revoke"]');
    await waitText('Отдельный базовый токен');
    assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('тестовый запрос'));
    assert.ok((await smartMode(false)).ok);
    step('smart_analytics_funnel_search_mobile_desktop_revoke');
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    step('smart_chat_scoped_synthetic_proposal_mobile_desktop_no_write');
    // The real worker gets a separate loopback origin with controllable
    // transport. CDP offline mode alone is tab-scoped and does not guarantee
    // the worker's own fetch cannot reach Django.
    const transport=await createPwaTransport(base);
    let pwaPage,pwaCDP;
    try {
      pwaPage=await browser.newPage();
      pwaPage.on('pageerror',e=>failures.push(e.message));
      pwaCDP=await pwaPage.createCDPSession();
      await pwaCDP.send("Network.enable");
      await pwaCDP.send("Network.setBlockedURLs",{urls:["https://*","http://example.test/*",base+"/*"]});
      const pwaGo=async path=>{
        const url=transport.origin+path;
        const opts={waitUntil:'domcontentloaded',timeout:16000};
        const response=pwaPage.url()===url?await pwaPage.reload(opts):await pwaPage.goto(url,opts);
        assert.ok(response,'PWA navigation returned no response '+path);
        return response;
      };
      await pwaPage.setViewport({width:1365,height:844,deviceScaleFactor:1});
      assert.equal((await pwaGo('/?pwa-online=1')).status(),200);
      await pwaPage.waitForFunction(()=>navigator.serviceWorker && navigator.serviceWorker.controller,{timeout:15000});
      const pwa=await pwaPage.evaluate(async()=>{
        const reg=await navigator.serviceWorker.ready;
        const manifest=await (await fetch('/manifest.webmanifest',{cache:'no-store'})).json();
        const names=await caches.keys();
        const assets=[];
        for(const name of names.filter(n=>n.startsWith('mpnosale-public-icons-'))){
          const cache=await caches.open(name);
          assets.push(...(await cache.keys()).map(req=>new URL(req.url).pathname));
        }
        return {display:manifest.display,id:manifest.id,scope:reg.scope,assets:assets.sort(),controlled:!!navigator.serviceWorker.controller};
      });
      assert.equal(pwa.display,'standalone');assert.equal(pwa.id,'/');
      assert.equal(pwa.scope,transport.origin+'/');assert.ok(pwa.controlled);
      assert.deepEqual(pwa.assets,['/favicon.svg','/static/icons/mpno-192.png','/static/icons/mpno-512.png']);
      for(const width of [1365,390]){
        await pwaPage.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width<640,hasTouch:width<640});
        assert.equal((await pwaGo('/?pwa-online='+width)).status(),200);
        await pwaPage.waitForFunction(()=>document.body.innerText.includes('Browser fixture item A'));
        // Prove the actual transport rejects a POST while the tab still
        // believes it is online. No mutation reaches the synthetic origin.
        const postPath='/smart/voice/?offline-post='+width;
        transport.setOffline(true);
        try {
          const failed=await pwaPage.evaluate(async path=>{
            try{await fetch(path,{method:'POST',body:'synthetic-offline'});return false;}catch(_){return true;}
          },postPath);
          assert.ok(failed,'Offline POST must not be queued or answered from cache');
          assert.ok(transport.dropped.some(r=>r.method==='POST'&&r.path===postPath),'POST must actually reach the disconnected transport');
          assert.ok(!transport.forwarded.some(r=>r.method==='POST'&&r.path===postPath),'Offline POST forwarded upstream');
          await pwaPage.setOfflineMode(true);
          await pwaPage.waitForFunction(()=>!document.getElementById('nosale-pwa-offline').hidden,{timeout:5000});
          const offlinePath='/?offline-check='+width;
          const response=await pwaGo(offlinePath);
          assert.equal(response.status(),503);
          assert.ok(response.fromServiceWorker(),'Offline 503 must be generated by the actual Service Worker');
          assert.ok(transport.dropped.some(r=>r.method==='GET'&&r.path===offlinePath),'Worker network request must be rejected by disconnected transport');
          assert.ok(!transport.forwarded.some(r=>r.path===offlinePath),'Offline navigation reached upstream');
          await pwaPage.waitForFunction(()=>document.body.innerText.includes('Нет подключения'));
          assert.equal(await pwaPage.evaluate(()=>document.body.innerText.includes('Browser fixture item A')),false);
          assert.ok(await pwaPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Offline page overflow');
          await pwaPage.screenshot({path:snapshotDir+'/pwa-offline-'+width+'.png',fullPage:true});
        }finally{
          transport.setOffline(false);
          await pwaPage.setOfflineMode(false);
        }
        assert.equal((await pwaGo('/?pwa-reconnect='+width)).status(),200);
        await pwaPage.waitForFunction(()=>document.body.innerText.includes('Browser fixture item A'));
        assert.ok(!transport.forwarded.some(r=>r.method==='POST'&&r.path===postPath),'Offline mutation replayed on reconnect');
      }
    }finally{
      if(pwaCDP)await pwaCDP.detach();
      if(pwaPage)await pwaPage.close();
      await transport.close();
    }
    step('pwa_public_cache_only_offline_no_mutations_desktop_mobile');
    // CSRF-protected POST logout through actual page form (do not handcraft cookie).
    await goto('/settings/?section=account');
    const logout=await page.$('#common-settings form[action="/logout/"]');
    if(!logout) throw Error('No logout form found');
    await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),page.$eval('#common-settings form[action="/logout/"]',f=>f.submit())]);
    await goto('/login/');
    await page.type('input[name="email"]',sellerEmail);
    await submit('button[type=submit]');
    await page.waitForSelector('input[name=pin]');
    await page.type('input[name=pin]','8394');
    await submit('button[type=submit]');
    await waitText('Browser fixture item A');
    step('existing_seller_relogin_via_pin');
    // Verify password recovery ends in a logged-in dashboard, not a second login.
    await goto('/settings/?section=account');
    const recoveryLogout=await page.$('#common-settings form[action="/logout/"]');
    assert.ok(recoveryLogout, 'recovery prerequisite: dashboard logout unavailable');
    await Promise.all([
      page.waitForNavigation({waitUntil:'domcontentloaded'}),
      page.$eval('#common-settings form[action="/logout/"]',f=>f.submit())
    ]);
    await goto('/password-reset/');
    await page.type('input[name="email"]',sellerEmail);
    await submit('button[type=submit]');
    assert.ok(page.url().endsWith('/auth/code/'),'recovery must issue email challenge');
    await page.type('input[name="code"]','0007');
    await submit('button[type=submit]');
    assert.ok(page.url().endsWith('/auth/pin/'),'recovery email must verify');
    await page.type('input[name="pin"]','5269');
    await page.type('input[name="confirm_pin"]','5269');
    await submit('button[type=submit]');
    assert.ok(page.url().endsWith('/'), 'PIN recovery must auto-login to dashboard');
    await waitText('Browser fixture item A');
    assert.ok(await page.$('.v10-account'),'recovered account is not authenticated');
    await page.screenshot({path:snapshotDir+'/08-recovery-auto-login.png',fullPage:true});
    step('recovery_email_code_new_pin_auto_login');
    const stores = await page.evaluate(async () => {
      const csrf = document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response = await fetch('/__e2e/seed-ozon/', {method:'POST', headers:{'X-CSRFToken':csrf}});
      if (!response.ok) throw new Error('Ozon fixture failed');
      return response.json();
    });
    const dimensions = () => page.evaluate(() => {
      const card = document.querySelector('.product-card');
      const image = card.querySelector('.product-image');
      return {cardWidth:Math.round(card.getBoundingClientRect().width),
        imageHeight:Math.round(image.getBoundingClientRect().height),
        hasLimit:!!document.querySelector('.compact-limit-form'),
        hasRule:!!card.querySelector('.product-rule')};
    });
    await goto('/');
    await waitText('Browser fixture item A');
    const previousViewport = page.viewport();
    await page.click('[data-inventory-view=cards]');
    const wbDimensions = await dimensions();
    const chooseStore = async id => {
      await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),
        page.$eval('form[action="/stores/select/'+id+'/"]', f=>f.submit())]);
    };
    // Use real store selection and verify shared rendered geometry.
    await chooseStore(stores.ozon);
    await waitText('Ozon fixture item 1');
    assert.deepEqual(await dimensions(),wbDimensions);
    assert.ok(await page.$eval('input[name="enabled"]',el=>el.disabled));
    await page.screenshot({path:snapshotDir+'/08-ozon-shared-desktop.png',fullPage:true});
    await page.click('[data-v10-quick-trigger="limit"]');
    await page.waitForSelector('.compact-limit-form input[name="default_allowed_discount"]',{visible:true});
    await page.$eval('.compact-limit-form input[name="default_allowed_discount"]',el=>el.value='13');
    page.once('dialog', d=>d.accept());
    await submit('.compact-limit-form button[type=submit]');
    assert.ok((await page.content()).includes('25%'));
    await page.setViewport({width:390,height:844});
    await page.screenshot({path:snapshotDir+'/08-ozon-shared-mobile.png',fullPage:true});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1));
    await page.setViewport(previousViewport);
    await chooseStore(stores.wb);
    await waitText('Browser fixture item A');
    step('ozon_shared_catalog_percent_policy');
    const checkoutEnabled=await page.evaluate(async () => {
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const response=await fetch('/__e2e/enable-checkout/',{method:'POST',headers:{'X-CSRFToken':csrf}});
      return response.ok;
    });
    assert.ok(checkoutEnabled);
    await goto('/billing/');
    await page.click('[data-payment-open]');
    await page.waitForSelector('form[action="/billing/checkout/"] button',{visible:true});
    const checkoutCsp=await page.evaluate(()=>document.querySelector('form[action="/billing/checkout/"]').method);
    assert.equal(checkoutCsp,'post');
    await page.click('form[action="/billing/checkout/"] button');
    await page.waitForFunction(()=>location.hostname==='merch.securepaytb.ru' && document.title==='Synthetic bank',{timeout:15000});
    assert.equal(page.url(),syntheticBank,'CSP must not block verified bank navigation');
    await goto('/billing/');
    await waitText('Ожидает оплаты');
    await submit('a[href*="/billing/return/?payment="]');
    await page.waitForSelector('a[href*="checkout=1"]',{visible:true});
    await page.click('a[href*="checkout=1"]');
    await page.waitForFunction(()=>location.hostname==='merch.securepaytb.ru' && document.title==='Synthetic bank',{timeout:15000});
    await goto('/');
    step('checkout_bank_navigation_and_resume_under_csp');
    const setTierFixture=async enabled=>page.evaluate(async value=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const r=await fetch('/__e2e/standard-tiers/',{method:'POST',headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},body:'enabled='+value});
      return r.ok;
    },enabled);
    assert.ok(await setTierFixture('1'));
    for(const width of [1365,390]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width===390,hasTouch:width===390});
      await goto('/billing/');
      await page.click('[data-payment-open]');
      await page.waitForSelector('#subscription-payment[open]',{visible:true});
      for(const name of ['Standard S','Standard M','Standard L'])await waitText(name);
      const cards=await page.evaluate(()=>Array.from(document.querySelectorAll('.workspace-tariff')).filter(e=>e.querySelector('h3')?.textContent.startsWith('Standard')).map(e=>e.querySelector('h3').textContent.trim()));
      assert.deepEqual(cards,['Standard S','Standard M','Standard L']);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'tier cards overflow');
      await page.screenshot({path:snapshotDir+'/standard-tiers-'+width+'.png',fullPage:true});
    }
    await goto('/settings/?section=stores');
    assert.equal(await page.$('.store-settings-add'),null,'connected sellers must not get extra connection CTA');
    await waitText('Достигнут лимит кабинетов');
    assert.ok(await setTierFixture('0'));
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    step('standard_size_tiers_desktop_mobile_and_single_cabinet');
    const priorityFixture=async enabled=>page.evaluate(async value=>{
      const csrf=document.querySelector('input[name="csrfmiddlewaretoken"]').value;
      const r=await fetch('/__e2e/priority-allocation/',{method:'POST',headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},body:'enabled='+value});
      return r.ok;
    },enabled);
    assert.ok(await priorityFixture('1'));
    await goto('/settings/');
    await page.waitForSelector('[data-wb-priority-form]');
    await page.click('[data-wb-base-frequency] .frequency-menu summary');
    await page.waitForSelector('[data-wb-base-frequency] .frequency-menu[open] [data-frequency-value="30"]',{visible:true});
    // The entire dropdown must remain above later cards in the same page.
    assert.ok(await page.$eval('[data-wb-base-frequency] .frequency-menu-panel button:last-child',e=>{
      const r=e.getBoundingClientRect();
      return document.elementFromPoint(r.left+r.width/2,r.top+r.height/2)?.closest('button')===e;
    }),'Frequency menu is obscured by a later settings card');
    await page.screenshot({path:snapshotDir+'/standard-frequency-menu-desktop.png'});
    await page.click('[data-wb-base-frequency] [data-frequency-value="30"]');
    assert.equal(await page.$eval('[data-wb-base-frequency] select',e=>e.value),'30');
    await submit('[data-wb-base-frequency] button[type=submit]');
    assert.equal(await page.$eval('[data-wb-base-frequency] select',e=>e.value),'30');
    // Exercise the actual enhanced picker and pointer controls, not the
    // hidden native select. Anchor navigation can put a form under the sticky
    // header; center and verify the real hit target before every pointer action.
    const priorityForm='[data-wb-priority-form]';
    const priorityClick=async selector=>{
      const el=await page.waitForSelector(selector,{visible:true});
      await el.evaluate(node=>node.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'}));
      await page.waitForFunction(sel=>{
        const node=document.querySelector(sel);
        if(!node||node.disabled)return false;
        const r=node.getBoundingClientRect();
        const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
        return !!hit&&(hit===node||node.contains(hit));
      },{timeout:5000},selector);
      await el.click();
    };
    const openPriority=async()=>{
      if(!await page.$eval('.priority-settings',e=>e.open))await priorityClick('.priority-settings>summary');
      await page.waitForSelector(priorityForm+' .frequency-menu summary',{visible:true});
    };
    const choosePriority=async value=>{
      await openPriority();
      if(!await page.$eval(priorityForm+' .frequency-menu',e=>e.open))
        await priorityClick(priorityForm+' .frequency-menu summary');
      await priorityClick(priorityForm+' [data-frequency-value="'+value+'"]');
      assert.equal(await page.$eval(priorityForm+' select',e=>e.value),value);
    };
    const checkPriority=async all=>{
      const ids=await page.evaluate(sel=>Array.from(document.querySelectorAll(sel),e=>e.value),priorityForm+' input[name="priority_ids"]');
      assert.ok(ids.length>=2);
      for(const id of (all?ids:ids.slice(0,1))){
        const selector=priorityForm+' input[name="priority_ids"][value="'+id+'"]';
        if(!await page.$eval(selector,e=>e.checked))await priorityClick(selector);
        assert.equal(await page.$eval(selector,e=>e.checked),true);
      }
    };
    const submitPriority=async()=>{
      assert.ok(await page.$eval(priorityForm,e=>e.checkValidity()));
      await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded',timeout:16000}),
        priorityClick(priorityForm+' button[type=submit]')]);
    };
    await choosePriority('5');
    await checkPriority(true);
    await submitPriority();
    await waitText('Ускоренные проверки · 2/2');
    for(const width of [1365,390]){
      await page.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width===390,hasTouch:width===390});
      await goto('/');
      await waitText('Приоритет: 5 мин.');
      assert.equal(await page.evaluate(()=>Array.from(document.querySelectorAll('[data-priority-minutes="5"]')).filter(e=>e.getBoundingClientRect().height>0&&e.title.includes('Запрошено 5 мин.')&&e.dataset.effectiveMinutes).length),2);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'priority form overflow '+width);
      await page.screenshot({path:snapshotDir+'/standard-priority-'+width+'.png',fullPage:true});
    }
    await goto('/settings/');
    await choosePriority('inherit');
    await checkPriority(false);
    await submitPriority();
    await waitText('Ускоренные проверки · 1/2');
    assert.ok(await priorityFixture('0'));
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    step('standard_priority_frequency_bulk_single_desktop_mobile');

    // Changing mobile emulation may reload the page; open the accordion afterwards.
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await goto('/settings/?section=stores');
    const wbShopSelector='details.store-settings-accordion[data-marketplace="wb"]';
    const wbShop=await page.waitForSelector(wbShopSelector,{visible:true});
    assert.ok(wbShop);
    if(!(await wbShop.evaluate(el=>el.open)))await page.click(wbShopSelector+' > summary');
    const keyForm=wbShopSelector+'[open] .compact-token-action form[data-wb-token-form]';
    await page.waitForSelector(keyForm+' textarea',{visible:true});
    await page.waitForSelector(keyForm+' button[type=submit]',{visible:true});
    const settingsUrl=page.url();
    await page.$eval(keyForm+' textarea',el=>el.value='invalid-key');
    await page.click(keyForm+' button[type=submit]');
    await page.waitForSelector('#wb-token-progress[open]');
    await page.waitForFunction(()=>!document.querySelector('#wb-token-progress-close').disabled);
    assert.ok(await page.$eval('#wb-token-progress-message',el=>el.textContent.includes('Не удалось определить права токена')));
    assert.equal(page.url(),settingsUrl);
    assert.ok(await page.$eval('#wb-token-progress',el=>el.getBoundingClientRect().width<=innerWidth));
    await page.click('#wb-token-progress-close');
    await page.$eval(keyForm+' textarea',(el,token)=>el.value=token,syntheticToken.replace(/\.signature$/,'.replacement'));
    await page.click(keyForm+' button[type=submit]');
    await page.waitForSelector('#wb-token-progress[open]');
    await page.waitForFunction(()=>!document.querySelector('#wb-token-progress-close').disabled);
    assert.ok(await page.$eval('#wb-token-progress-message',el=>el.textContent.includes('Ключ сохранён')));
    assert.equal(page.url(),settingsUrl);
    await page.screenshot({path:snapshotDir+'/wb-token-reconnect-mobile.png',fullPage:true});
    const previousConnections=await page.$('#store-connections');
    await page.click('#wb-token-progress-close');
    await page.waitForFunction(el=>!el.isConnected,{},previousConnections);
    await page.waitForSelector(keyForm,{visible:true});
    await previousConnections.dispose();
    assert.equal(page.url(),settingsUrl);
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/');
    await waitText('Browser fixture item A');
    assert.equal(await page.$('#wb-setup'),null);
    step('wb_token_replace_modal_without_onboarding_redirect_mobile');
    // Expired trial: BeClients-style hard paywall that cannot be dismissed.
    // This endpoint exists only inside the isolated test fixture.
    const expiryCsrf=await page.$eval('input[name="csrfmiddlewaretoken"]',el=>el.value);
    const expired=await page.evaluate(async csrf => {
      const response=await fetch('/__e2e/expire-trial/',{
        method:'POST',credentials:'same-origin',
        headers:{'X-CSRFToken':csrf,'Content-Type':'application/x-www-form-urlencoded'},
        body:'synthetic=1'
      });
      return response.ok;
    },expiryCsrf);
    assert.ok(expired,'synthetic trial expiry fixture failed');
    await goto('/');
    await page.waitForFunction(() => document.querySelector('#nosale-trial-end-dialog')?.matches(':modal'));
    const paywall=await page.evaluate(() => {
      const modal=document.querySelector('#nosale-trial-end-dialog');
      return {
        modal:modal.matches(':modal'),
        text:modal.innerText,
        close:!!modal.querySelector('[data-trial-end-close]'),
        checkoutCount:modal.querySelectorAll('form[action="/billing/checkout/"]').length,
        logoutCount:modal.querySelectorAll('form[action="/logout/"]').length,
        enquiryLinks:[...modal.querySelectorAll('.trial-end-dialog__action a')].map(a=>a.getAttribute('href')),
        ctaTop:[...modal.querySelectorAll('.trial-end-dialog__action a')].map(a=>a.getBoundingClientRect().top),
        modalWidth:modal.getBoundingClientRect().width,
        disabledCount:modal.querySelectorAll('button[disabled]').length
      };
    });
    assert.ok(paywall.modal && !paywall.close,'expired trial must be non-dismissible');
    assert.ok(paywall.text.includes('599 ₽') && !paywall.text.includes('990 ₽'),'only Standard tariff must be visible');
    assert.ok(!paywall.text.includes('Всё из Standard'),'disabled Smart must be hidden');
    assert.equal(paywall.checkoutCount,0,'disabled bank must never expose fake checkout');
    assert.equal(paywall.disabledCount,0,'No dead disabled CTAs in the paywall');
    assert.equal(paywall.enquiryLinks.length,1,'Standard must have a real support contact action');
    assert.ok(paywall.enquiryLinks.every(url=>url.startsWith('mailto:support@nosale.pro?subject=NoSale')),
      'No inert or fabricated payment links');
    assert.equal(paywall.ctaTop.length,1,'Single Standard CTA expected');
    assert.ok(paywall.modalWidth>=700 && paywall.modalWidth<=820,'Desktop paywall must be readable');
    assert.equal(paywall.logoutCount,1,'paywall must allow logout');
    await page.keyboard.press('Escape');
    assert.ok(await page.$eval('#nosale-trial-end-dialog',el=>el.matches(':modal')),
      'Escape must not dismiss the expired trial dialog');
    await page.screenshot({path:snapshotDir+'/09-expired-trial-hard-paywall.png'});
    await page.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
    await goto('/');
    const mobilePaywall=await page.evaluate(() => {
      const modal=document.querySelector('#nosale-trial-end-dialog');
      const cards=[...modal.querySelectorAll('.trial-end-dialog__plan')];
      return {
        modal:modal.matches(':modal'),
        overflow:document.documentElement.scrollWidth-document.documentElement.clientWidth,
        modalWidth:modal.getBoundingClientRect().width,
        cardLefts:cards.map(x=>x.getBoundingClientRect().left),
        cardTops:cards.map(x=>x.getBoundingClientRect().top)
      };
    });
    assert.ok(mobilePaywall.modal,'mobile paywall should block dashboard');
    assert.ok(mobilePaywall.overflow<=1,'mobile paywall must not horizontally overflow');
    assert.ok(mobilePaywall.modalWidth<=390,'mobile paywall must fit viewport');
    assert.equal(mobilePaywall.cardLefts.length,1,'Single Standard card on mobile');
    await page.screenshot({path:snapshotDir+'/09-expired-trial-mobile.png'});
    await page.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
    await goto('/settings/');
    assert.ok(await page.$eval('#nosale-trial-end-dialog',el=>el.matches(':modal')),
      'seller must not bypass paywall by direct settings navigation');
    await goto('/billing/');
    assert.ok(await page.$eval('#nosale-trial-end-dialog',el=>el.matches(':modal')),
      'seller must not bypass paywall via subscription page');
    step('expired_trial_hard_paywall_prices_escape_and_navigation_blocked');
    await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),
      page.click('.trial-end-dialog__logout')]);
    assert.ok((await page.content()).includes('welcome-headline') ||
      new URL(page.url()).pathname === '/login/','logout must work from hard paywall');
    step('expired_trial_logout_remains_available');
    // Separate synthetic seller: 429 during first sync must NOT start trial
    // or open a fictional inventory dashboard.
    const secondEmail='seller-rate-limit-'+Date.now()+'@example.test';
    await goto('/login/');
    await page.type('input[name="email"]',secondEmail);
    await submit('button[type=submit]');
    await page.type('input[name="code"]','0007');
    await submit('button[type=submit]');
    await page.type('input[name="pin"]','7328');
    await page.type('input[name="confirm_pin"]','7328');
    await page.click('input[name="accept_offer"]');
    await page.click('input[name="accept_data"]');
    await submit('button[type=submit]');
    const limitedPayload=Buffer.from(JSON.stringify({
      acc:1,s:(1<<1)|(1<<3),sid:'12345678-0000-4000-8000-000000000002',nosale_e2e_scenario:'429'
    })).toString('base64url');
    await page.type('#onboarding-token','header.'+limitedPayload+'.signature');
    await submit('.setup-submit');
    let rateLimited=false;
    for(let i=0;i<15;i++){
      await goto('/');
      const screenText=await page.evaluate(()=>document.body.innerText);
      if(screenText.includes('Ожидаем разрешения WB') ||
         screenText.includes('Wildberries ограничил частоту запросов')){
        rateLimited=true;break;
      }
      await new Promise(r=>setTimeout(r,800));
    }
    assert.ok(rateLimited,'WB 429 must show a retry cooldown instead of unlocking dashboard');
    assert.ok(await page.$('button[disabled]'),'retry should be disabled until cooldown expires');
    assert.ok(!(await page.content()).includes('Browser fixture item A'),
      '429 store must never inherit inventory from another seller');
    step('wb_429_first_import_rate_limit_and_tenant_isolation');
    const ownerOnly=await page.goto(base+'/admin/control/economics/',{waitUntil:'domcontentloaded',timeout:16000});
    assert.equal(ownerOnly.status(),403,'seller must not access the API economics or service secret');
    assert.equal(await page.$('input[name="secret"]'),null,'owner secret form leaked to seller');
    assert.equal(await page.$('#nosale-trial-end-dialog'),null,'admin denial must not display seller paywall');
    assert.equal(await page.$('[data-early-access-open]'),null,'admin denial must not display seller early-access control');
    assert.equal(await page.$('.v10-sidebar'),null,'admin denial must not display seller sidebar');
    step('api_economics_owner_only');
    // Separate browser context; actual owner auth, no seller privilege changes.
    const ownerContext=await browser.createBrowserContext();
    try {
      const ownerPage=await ownerContext.newPage();
      ownerPage.on('pageerror',e=>failures.push(e.message));
      await ownerPage.setViewport({width:1365,height:860,deviceScaleFactor:1});
      await ownerPage.setBypassServiceWorker(true);
      await ownerPage.setRequestInterception(true);
      ownerPage.on('request',req=>req.url().startsWith(base+'/')?req.continue():req.abort());
      const ownerGo=async path=>{const response=await ownerPage.goto(base+path,{waitUntil:'domcontentloaded',timeout:16000});assert.equal(response.status(),200,path);};
      const ownerSubmit=async selector=>{await Promise.all([ownerPage.waitForNavigation({waitUntil:'domcontentloaded',timeout:16000}),ownerPage.click(selector)]);};
      await ownerGo('/login/?next=/admin/');
      await ownerPage.type('input[name="email"]','economics-owner@example.test');
      await ownerSubmit('button[type=submit]');
      await ownerPage.type('input[name="pin"]','7316');
      await ownerSubmit('button[type=submit]');
      assert.equal(new URL(ownerPage.url()).pathname,'/admin/code/');
      assert.equal(await ownerPage.$('.v10-sidebar'),null,'Owner code screen must not display seller navigation');
      await ownerPage.type('input[name="code"]','0007');
      await ownerSubmit('form.welcome-form:has(input[name="code"]) button[type=submit]');
      assert.equal(new URL(ownerPage.url()).pathname,'/admin/');
      await ownerGo('/admin/control/economics/');
      await ownerPage.waitForSelector('.econ-tabs');
      assert.equal(await ownerPage.$('.econ form'),null,'overview must not expose all mutation forms');
      assert.equal(await ownerPage.evaluate(()=>document.querySelectorAll('.econ-tabs a').length),9);
      assert.equal(await ownerPage.$eval('.econ-tabs [aria-current="page"]',el=>el.textContent),'Обзор');
      assert.ok(await ownerPage.$('.econ .owner-stat-grid'));
      assert.ok(await ownerPage.$('.econ .owner-service a[href="?tab=connection"]'));
      await ownerPage.screenshot({path:snapshotDir+'/10-owner-economics-desktop.png',fullPage:true});
      for(const width of [1365,390,360]){
        await ownerPage.setViewport({width,height:860,deviceScaleFactor:1});
        await ownerGo('/admin/control/economics/?tab=smart');
        assert.equal(await ownerPage.$eval('.econ-tabs [aria-current="page"]',el=>el.textContent),'Smart: приёмка');
        assert.equal(await ownerPage.$('.econ form'),null,'acceptance must not expose write forms');
        const txt=await ownerPage.$eval('.econ',el=>el.innerText);
        for(const label of ['NO-GO','Критерии готовности','Контуры R6','Ограничения и внешняя приёмка']){
          assert.ok(txt.includes(label),'missing Smart acceptance '+label);
        }
        assert.equal(await ownerPage.evaluate(()=>document.querySelectorAll('[data-smart-method]').length),26);
        assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Smart acceptance overflow '+width);
        await ownerPage.screenshot({path:snapshotDir+'/owner-smart-acceptance-'+width+'.png',fullPage:true});
      }
      step('smart_acceptance_owner_readonly_desktop_mobile');
      for(const width of [1365,390,360]){
        await ownerPage.setViewport({width,height:860,deviceScaleFactor:1});
        await ownerGo('/admin/control/economics/?tab=simulation&kind=smart');
        assert.equal(await ownerPage.evaluate(()=>document.querySelectorAll('[data-smart-scenario-method]').length),26);
        assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),'Smart scenario overflow '+width);
      }
      await ownerPage.type('input[name="price_kopeks"]','299000');
      await ownerSubmit('form input[name="_panel"][value="smart-scenario"] ~ button[type="submit"]');
      await ownerPage.waitForSelector('#smart-scenario-result');
      assert.ok((await ownerPage.$eval('#smart-scenario-result',el=>el.innerText)).includes('Продажа Smart не разрешена'));
      await ownerPage.screenshot({path:snapshotDir+'/owner-smart-scenario-360.png',fullPage:true});
      step('smart_economics_scenario_owner_desktop_mobile');
      await ownerPage.setViewport({width:1365,height:860,deviceScaleFactor:1});
      await ownerGo('/admin/control/economics/?tab=connection');
      assert.ok(await ownerPage.$('input[name="secret"][type="password"]'));
      assert.ok(await ownerPage.$('select[name="wb_card_refresh_minutes"]'),'card frequency must be a dropdown');
      const connectionLayout=await ownerPage.evaluate(()=>{
        const form=document.querySelector('#wb-secret-form');
        const fields=[...form.querySelectorAll('.owner-field')];
        return {fields:fields.map(el=>el.getBoundingClientRect().top),
                submit:document.querySelector('button[form="wb-secret-form"]')?.form?.id,
                grid:getComputedStyle(form).gridTemplateColumns};
      });
      assert.equal(connectionLayout.submit,'wb-secret-form');
      assert.ok(connectionLayout.fields.length===2&&Math.abs(connectionLayout.fields[0]-connectionLayout.fields[1])<2,'secret fields must share desktop row');
      const frequencyChoices=await ownerPage.evaluate(()=>Array.from(document.querySelectorAll('select[name="wb_card_refresh_minutes"] option')).map(o=>[o.value,o.textContent.trim()]));
      for(const [value,label] of [['1440','1 раз в сутки'],['720','2 раза в сутки'],['360','4 раза в сутки']]){
        assert.ok(frequencyChoices.some(o=>o[0]===value&&o[1]===label),'missing frequency '+label);
      }
      assert.equal(await ownerPage.$('input[name="_panel"][value="import-price"]'),null);
      assert.equal(await ownerPage.$eval('.econ-panel',el=>getComputedStyle(el).borderTopStyle),'solid');
      await ownerPage.screenshot({path:snapshotDir+'/10-owner-economics-connection.png',fullPage:true});
      await ownerGo('/admin/control/economics/?tab=prices');
      assert.ok(await ownerPage.$('input[type="file"]'));
      assert.equal(await ownerPage.$('input[name="secret"]'),null);
      await checkButtonPress(ownerPage,'form.econ-price-activation button','owner primary action');
      await checkButtonPress(ownerPage,'.owner-website-link','owner link button');
      step('shared_button_press_owner_2px');
      const activateForm='form.econ-price-activation';
      await ownerPage.waitForSelector(activateForm);
      await ownerPage.click(activateForm+' button');
      assert.equal(await ownerPage.$eval('#owner-action-progress',el=>el.hidden),true,'invalid form must not enter pending state');
      await ownerPage.click(activateForm+' input[name="confirm_full"]');
      await ownerPage.waitForSelector('html[data-owner-actions-ready="true"]',{timeout:5000});
      // Probe the same native SubmitEvent handler synchronously in the
      // browser, before navigation can destroy its DOM. Cancel this probe
      // only; the actual validated button click below is a real POST.
      const feedback=await ownerPage.$eval(activateForm,form=>{
        const button=form.querySelector('button[type="submit"]');
        const makeEvent=()=>new SubmitEvent('submit',{bubbles:true,cancelable:true,submitter:button});
        const first=makeEvent();
        form.dispatchEvent(first);
        const snapshot={busy:form.getAttribute('aria-busy'),button:button.textContent,
          spinner:button.classList.contains('is-submitting'),
          progress:!document.querySelector('#owner-action-progress').hidden};
        const second=makeEvent();
        form.dispatchEvent(second);
        snapshot.duplicateBlocked=second.defaultPrevented;
        first.preventDefault();
        return snapshot;
      });
      assert.deepEqual(feedback,{busy:'true',button:'Выполняется…',spinner:true,progress:true,duplicateBlocked:true});
      await ownerPage.waitForFunction(()=>document.querySelector('#owner-action-progress').hidden);
      let postCount=0;
      const countPost=req=>{if(req.method()==='POST'&&req.url().includes('/admin/control/economics/'))postCount++;};
      ownerPage.on('request',countPost);
      await ownerSubmit(activateForm+' button');
      ownerPage.off('request',countPost);
      assert.equal(postCount,1,'expected exactly one actual activation POST');
      await ownerPage.waitForSelector('.owner-flashes.is-floating .owner-flash');
      assert.ok(await ownerPage.$eval('.owner-flash',el=>el.textContent.includes('активирована')));
      assert.equal(await ownerPage.$eval('.owner-flashes',el=>getComputedStyle(el).position),'fixed');
      assert.equal(await ownerPage.$(activateForm),null,'active version must not expose activation');
      await ownerPage.screenshot({path:snapshotDir+'/10-owner-price-activation-feedback.png',fullPage:true});
      await ownerPage.click('.owner-flash-dismiss');
      assert.equal(await ownerPage.$('.owner-flash'),null);
      step('owner_actual_price_activation_feedback_and_duplicate_guard');
      for(const width of [1365,390]){
        await ownerPage.setViewport({width,height:844,deviceScaleFactor:1,isMobile:width===390,hasTouch:width===390});
        await ownerGo('/admin/control/economics/?tab=simulation');
        await ownerPage.evaluate(()=>{
          for(const [name,value] of Object.entries({stores:100,products:1000,price_reads:72,card_reads:4,write_units:0,promotion_calls:6,customers:100})){
            document.querySelector('input[name="'+name+'"]').value=String(value);
          }
        });
        await ownerSubmit('form:has(input[name="_panel"][value="scenario"]) button[type="submit"]');
        await ownerPage.waitForSelector('#standard-queue-result');
        await ownerPage.waitForSelector('#standard-tier-matrix');
        const txt=await ownerPage.$eval('.econ',el=>el.innerText);
        for(const term of ['Standard S','Standard M','Standard L','7200','4000','verified_signed']){
          assert.ok(txt.includes(term),'missing Standard economic result '+term);
        }
        assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Standard calculator overflow '+width);
        await ownerPage.screenshot({path:snapshotDir+'/owner-standard-queue-'+width+'.png',fullPage:true});
        await ownerGo('/admin/control/economics/?tab=limits');
        await ownerPage.waitForSelector('#package-projection');
        assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'package projection overflow '+width);
        await ownerPage.screenshot({path:snapshotDir+'/owner-package-projection-'+width+'.png',fullPage:true});
      }
      step('standard_queue_and_package_projection_owner_desktop_mobile');

      await ownerPage.setViewport({width:390,height:844,deviceScaleFactor:1,isMobile:true,hasTouch:true});
      await ownerGo('/admin/control/economics/');
      assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1),'owner economics overflows mobile viewport');
      await ownerPage.screenshot({path:snapshotDir+'/10-owner-economics-mobile.png',fullPage:true});
      await ownerGo('/admin/control/economics/?tab=limits');
      assert.ok(await ownerPage.$('input[name="_panel"][value="save-budget"]'));
      assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1),'budget settings overflow mobile viewport');
      step('owner_economics_tabs_desktop_mobile_real_stepup');
      // Audit all custom owner routes, every registered model list, and
      // reachable first-row detail/add forms. All requests are GET only.
      const custom=[
        ['/admin/','overview'],['/admin/control/ai/','ai'],['/admin/control/mcp/','mcp'],
        ['/admin/control/operations/','operations'],['/admin/control/tariffs/','tariffs'],
        ['/admin/integrations/','integrations'],['/admin/devices/','devices'],
        ...['overview','connection','usage','prices','limits','reconcile','simulation','recovery'].map(t=>['/admin/control/economics/?tab='+t,'economics-'+t])
      ];
      const nativeSeed='/admin/auth/user/';
      await ownerPage.setViewport({width:1365,height:860,deviceScaleFactor:1,isMobile:false,hasTouch:false});
      await ownerGo(nativeSeed);
      await checkButtonPress(ownerPage,'#changelist-search input[type="submit"]','native search submit');
      step('shared_button_press_native_admin_2px');
      const nativeLists=await ownerPage.evaluate(()=>Array.from(new Set(
        Array.from(document.querySelectorAll('#nav-sidebar a[href]')).map(a=>a.getAttribute('href'))
        .filter(h=>/^\/admin\/[^/]+\/[^/]+\/$/.test(h)&&!h.endsWith('/add/'))
      )));
      assert.ok(nativeLists.length>=18,'registered admin model lists not discovered: '+nativeLists.length);
      const detailRoutes=new Set();
      for(const path of nativeLists){
        await ownerGo(path);
        const links=await ownerPage.evaluate(()=>Array.from(document.querySelectorAll('#result_list tbody th a[href],.object-tools a.addlink')).map(a=>new URL(a.href).pathname));
        const detail=links.find(link=>link.endsWith('/change/'));
        if(detail){
          detailRoutes.add(detail);
          await ownerGo(detail);
          const nested=await ownerPage.evaluate(()=>Array.from(document.querySelectorAll('.object-tools a[href],.submit-row a.deletelink[href]')).map(a=>new URL(a.href).pathname).filter(h=>h.endsWith('/history/')||h.endsWith('/delete/')));
          for(const link of nested)detailRoutes.add(link);
          await ownerGo(path);
        }
        for(const link of links)if(link.endsWith('/add/'))detailRoutes.add(link);
        if(path.includes('/subscriptionpayment/')){
          const refund=await ownerPage.evaluate(()=>Array.from(document.querySelectorAll('#result_list a[href]')).map(a=>new URL(a.href).pathname).find(h=>h.includes('/refund/')));
          if(refund)detailRoutes.add(refund);
        }
      }
      assert.ok(detailRoutes.size>=10,'nested admin forms not discovered');
      assert.ok([...detailRoutes].some(h=>h.includes('/refund/')),'refund confirmation route not discovered');
      const nativeRoutes=[...nativeLists,...detailRoutes];
      let audited=0;
      for(const width of [1365,390]){
        await ownerPage.setViewport({width,height:860,deviceScaleFactor:1,isMobile:width===390,hasTouch:width===390});
        for(const [path,name] of custom){
          await ownerGo(path);
          assert.ok(await ownerPage.$('.owner-main'),path+' missing owner shell');
          assert.ok(await ownerPage.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1),path+' horizontal overflow '+width);
          if(width===390)assert.ok(await ownerPage.evaluate(()=>getComputedStyle(document.querySelector('.owner-navigation:last-of-type')).display!=='none'),path+' mobile secondary navigation hidden');
          await ownerPage.screenshot({path:snapshotDir+'/11-admin-'+name+'-'+width+'.png',fullPage:true});
          audited++;
        }
        for(const path of nativeRoutes){
          await ownerGo(path);
          assert.ok(await ownerPage.$('.nosale-native-brand'),path+' missing shared native skin');
          const controls=await ownerPage.evaluate(()=>{
            const nav=document.querySelector('.nosale-native-nav');
            const search=document.querySelector('#searchbar');
            return {navWidth:nav?.getBoundingClientRect().width||0,navHeight:nav?.getBoundingClientRect().height||0,
                    firstLinkWidth:nav?.querySelector('a')?.getBoundingClientRect().width||0,
                    searchWidth:search?search.getBoundingClientRect().width:null};
          });
          assert.ok(controls.navWidth>=200&&controls.navHeight>=32&&controls.firstLinkWidth>=35,path+' navigation unusable '+width+' '+JSON.stringify(controls));
          if(controls.searchWidth!==null)assert.ok(controls.searchWidth>=100,path+' search field too narrow '+width+' '+JSON.stringify(controls));
          // Admin tables can scroll locally; the page itself must fit.
          const geometry=await ownerPage.evaluate(()=>({page:document.documentElement.scrollWidth,viewport:window.innerWidth}));
          assert.ok(geometry.page<=geometry.viewport+1,path+' horizontal overflow '+width+' '+JSON.stringify(geometry));
          const name=path.replace(/^\/admin\//,'').replace(/[^a-zA-Z0-9]+/g,'-');
          await ownerPage.screenshot({path:snapshotDir+'/12-native-'+name+'-'+width+'.png'});
          audited++;
        }
      }
      step('complete_admin_layout_matrix',audited+' route/viewport checks; '+nativeLists.length+' native lists, '+detailRoutes.size+' nested forms');

    } finally { await ownerContext.close(); }

    assert.deepEqual(failures,[],'JavaScript errors: '+JSON.stringify(failures));
    step('no_browser_javascript_exceptions');
    console.log('BROWSER_E2E_PASS stages='+timeline.length);
    fs.writeFileSync(snapshotDir+'/result.json',JSON.stringify({outcome:'PASS',timeline},null,2));
  } catch(error){
    const info={outcome:'FAIL',error:String(error.stack||error),url:page.url(),timeline,failures};
    fs.writeFileSync(snapshotDir+'/result.json',JSON.stringify(info,null,2));
    await page.screenshot({path:snapshotDir+'/failure.png',fullPage:true}).catch(()=>{});
    console.error('BROWSER_E2E_FAIL',info);
    process.exitCode=1;
  } finally {
    await browser.close();
  }
})().catch(e=>{console.error(e);process.exit(1)});
