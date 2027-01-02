'use strict';
// Exercise the real packaged shell. Use a fresh account, loopback only and no native prompts.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_CORE||'playwright-core');
const {start, origin, local, web}=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
assert.ok(local&&/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)&&start.startsWith(origin+'/start/'));
const dir=process.argv[3];
const desktop=!!process.argv[4];
const profile=desktop?'desktop':web?'web':'local';
(async()=>{
 const browser=desktop ? await chromium.connectOverCDP('http://127.0.0.1:'+Number(fs.readFileSync(process.argv[4],'utf8').split('\n')[0])):
 await chromium.launch({executablePath:process.env.CHROME_EXECUTABLE,headless:true,
 args:['--disable-background-networking','--disable-extensions','--disable-sync','--no-first-run']});
 const context=desktop?browser.contexts()[0]:await browser.newContext({viewport:{width:1260,height:910},locale:'zh-CN'});
 const failures=[],bad=[],blocked=[],files=[];
 await context.route('**/*',route=>{
   const url=new URL(route.request().url());
   if(url.origin===origin) return route.continue();
   blocked.push(url.protocol);return route.abort();
 });
 const page=desktop?context.pages()[0]:await context.newPage();
 const shot=name=>page.screenshot({path:dir+'/'+profile+'-packaged-'+name+'.png',animations:'disabled'});
 page.on('pageerror',e=>failures.push(e.name+':'+e.message.slice(0,140)));
 page.on('response',r=>{const url=new URL(r.url()); if(r.status()>=400) bad.push([r.status(),url.pathname]);if(url.pathname.startsWith('/assets/'))files.push(url.pathname);});
 page.on('dialog',async d=>{bad.push(['unexpected dialog',d.type()]);await d.dismiss();});
 page.setDefaultTimeout(12000);
 try{
   await page.goto(start);
   const button=(name,scope=page)=>scope.getByRole('button',{name,exact:true});
   const api=(path,body,method='POST')=>page.evaluate(async({path,body,method})=>{
     const res=await fetch('/api/research'+path,body?{method,body:JSON.stringify(body),
       headers:{'Content-Type':'application/json'}}:{});
     if(!res.ok) throw Error(path+' '+res.status);
     return res.json();
   },{path,body,method});
   await button('设置').click();
   await button('自主研究',page.locator('.settings-nav')).click();
   const research=page.locator('.rd.settings-page');
   await button('开启科研建议',research).waitFor();
   await shot('defaults');
   const initial=await api('/autonomy');
   assert.equal(initial.enabled,false);
   assert.equal(initial.capabilities.mode,'off');
   await button('开启科研建议',research).click();
   await button('前往研究中心',research).waitFor();
   await shot('settings');
   assert.equal(await research.getByLabel('研究频率').inputValue(),'never');
   await button('前往研究中心',research).click();
   const field=page.getByPlaceholder('用一句话写下你的问题');
   await field.waitFor();
   assert.equal(await page.getByRole('form',{name:'从一个问题开始'}).locator('input,select,textarea').count(),1);
   await shot('first');
   await field.fill('不同温度下漂移是否相同？');
   await button('创建课题并跟踪').click();
   const dialog=page.getByRole('dialog',{name:'问题与判断'});
   await button('添加材料',dialog).waitFor();
   await dialog.getByText('不同温度下漂移是否相同？',{exact:true}).waitFor();
   await shot('tracking');
   await button('返回',dialog).click();
   await button('问题与判断').waitFor();
   await shot('overview');
   await button('设置').click();
   await button('自主研究',page.locator('.settings-nav')).click();
   await button('关闭科研建议',research).waitFor();
   await button('确认后执行',research).waitFor();
   const permission=research.locator('section[aria-label="课题执行权限"]');
   assert.equal(await button('确认后执行',permission).getAttribute('aria-pressed'),'true');
   assert.equal(await button('前往研究中心',research).count(),0);
   await shot('permissions');
   const projects=(await api('/projects')).projects;
   assert.equal(projects.length,1);
   const first=projects[0];
   assert.equal(first.workspace_id,'lab');
   const root='/projects/'+first.research_id;
   assert.equal((await api(root+'/questions')).items.length,1);
   assert.equal((await api(root+'/experiments')).experiments.length,0);
   assert.equal((await api(root+'/execution')).preference.mode,'ask');
   const frequency=research.getByLabel('研究频率');
   await frequency.selectOption('low');
   const check=research.getByLabel(/不同温度下漂移是否相同/).first();
   assert.equal(await check.isChecked(),false);
   await check.check();
   await button('仅保存预览',research).click();
   await button('重新载入设置',research).click();
   await check.waitFor();
   const draft=await api('/autonomy');
   assert.equal(draft.enabled,false);
   assert.equal(draft.preview.projects[0].workspace_id,'lab');
   assert.equal(draft.preview.projects[0].research_id,first.research_id);
   // Only one active project is allowed per workspace. Exercise the other
   // workspace under the same identity, never through another account.
   const other=await api('/first-question?workspace_id=second',{text:'不同批次的读数会变化吗？',expected_revision:0,operation_id:'pkg-2nd-project'});
   const otherStatus=()=>api('/projects/'+other.research_id+'/execution?workspace_id=second');
   assert.equal((await otherStatus()).preference.mode,'ask');
   assert.equal(await permission.count(),1);
   await permission.getByText(/不同温度下漂移/).waitFor();
   await button('仅建议',permission).click();
   const selected=async mode=>{
     const choice=button(mode,permission);
     await page.waitForFunction(mode=>document.querySelector('section[aria-label="课题执行权限"] button[aria-pressed="true"]')?.textContent.trim()===mode,mode);
     assert.equal(await choice.evaluate(el=>getComputedStyle(el).opacity),'1');
     assert.equal(await choice.locator('.rd-selected-tick').count(),1);
   };
   await selected('仅建议');
   assert.equal((await api(root+'/execution')).preference.mode,'suggest');
   assert.equal((await otherStatus()).preference.mode,'ask');
   await shot('selection');
   await button('确认后执行',permission).click();
   await selected('确认后执行');
   assert.equal((await api(root+'/execution')).preference.mode,'ask');
   const account=await api('/autonomy');
   const reminders=await api('/notice-preferences');
   assert.equal(account.enabled,false);
   assert.equal(account.entries.length,0);
   assert.equal(reminders.settings.desktop,false);
   assert.equal(reminders.settings.feishu,false);
   assert.equal(reminders.entries.length,0);
   if(process.env.RESEARCH_PACKAGE_HISTORY==='1'){
     // Archive two historical experiment reports via ordinary APIs before
     // the user opts in. No test-only trigger, model, or analysis request.
     const {hypothesis}=await api(root+'/hypotheses',{statement:'评测结果可能有波动。'});
     await api('/hypotheses/'+hypothesis.hypothesis_id+'/status',{status:'approved',expected_revision:hypothesis.revision});
     for(const result_summary of ['评测总体正确数 180/200，来源甲 150，来源乙 50。',
       '评测总体正确数 156/200，来源甲 50，来源乙 150。']){
       const {experiment}=await api(root+'/experiments',{title:'回看评测',hypothesis_id:hypothesis.hypothesis_id});
       await api('/experiments/'+experiment.experiment_id,{status:'completed',result_summary},'PATCH');
     }
     const history=()=>api(root+'/history-review');
     assert.equal((await history()).enabled,false);
     await frequency.selectOption('normal');
     await check.check();
     await research.getByLabel('后台模型').selectOption('local/offline-smolvlm');
     const limits=research.locator('.rd-options').filter({hasText:'可用时段与用量限制'}).first();
     if(!await limits.evaluate(e=>e.open))await limits.locator('summary').first().click();
     await research.getByLabel('允许开始').fill('00:00');
     await research.getByLabel('允许结束').fill('00:00');
     const opt=research.getByRole('checkbox',{name:'主动回顾历史，发现新问题'});
     assert.equal(await opt.isChecked(),false);
     await opt.check();
     const consent=research.locator('.rh-scope');
     await consent.waitFor();
     assert.equal(await consent.locator('input[required],textarea').count(),0);
     await consent.scrollIntoViewIfNeeded();
     await shot('review-scope');
     await button('核对并启用',research).click();
     await button('确认启用后台研究',research).waitFor();
     assert.equal((await history()).enabled,false);
     await button('确认启用后台研究',research).click();
     await button('关闭历史回顾',research).waitFor();
     assert.equal((await history()).enabled,true);
     await button('关闭设置窗口').click();
     await button('问题与判断').click();
     const review=dialog.locator('.rh-review');
     const view=button('查看问题与依据',review);
     await view.waitFor({timeout:45000});
     await view.scrollIntoViewIfNeeded();
     await shot('review-card');
     const after=await history();
     assert.equal(after.items.length,1);
     assert.equal(after.items[0].via,'local');
     assert.equal((await api(root+'/questions')).items.length,1);
     assert.equal((await api(root+'/experiments')).experiments.length,2);
     // Measure the clicks a researcher would make, from a visible candidate
     // to the first original. This is UI latency, never human reading time.
     const begin=performance.now();
     await view.click();
     await button('跟踪',review).waitFor();
     const detailMs=performance.now()-begin;
     assert.equal(await review.locator('details[open]').count(),0);
     const sources=review.locator('summary').filter({hasText:'依据与反例'});
     await sources.click();
     const cite=review.locator('.rh-cite button').first();
     const sourceBegin=performance.now();
     await cite.click();
     const quotation=review.locator('blockquote');
     await quotation.waitFor();
     const end=performance.now();
     assert.match(await quotation.innerText(),/180\s*\/\s*200|156\s*\/\s*200/);
     await review.getByText(/原件版本/).waitFor();
     assert.equal(await review.locator('input[required],textarea').count(),0);
     const cost={profile,required_text:0,clicks_to_detail:1,clicks_to_original:3,
       detail_ms:Math.round(detailMs),source_click_ms:Math.round(end-sourceBegin),
       card_to_source_ms:Math.round(end-begin),human_reading_time:null};
     fs.writeFileSync(dir+'/'+profile+'-packaged-steps.json',JSON.stringify(cost,null,2));
     console.log('PASS H37 H38 H39 original available before tracking',JSON.stringify(cost));
     await quotation.scrollIntoViewIfNeeded();
     await shot('review-original');
     await cite.click();
     await sources.click();
     await button('跟踪',review).scrollIntoViewIfNeeded();
     await shot('review-evidence');
     await button('跟踪',review).click();
     await button('打开已跟踪问题',review).waitFor();
     assert.equal((await api(root+'/questions')).items.length,2);
     assert.equal((await api(root+'/experiments')).experiments.length,2);
     await button('返回',dialog).click();
     await button('设置').click();
     await button('自主研究',page.locator('.settings-nav')).click();
     await button('关闭历史回顾',research).click();
     await research.getByText(/已关闭此课题/).waitFor();
     assert.equal((await history()).enabled,false);
     assert.equal((await api(root+'/questions')).items.length,2);
     assert.equal((await api('/autonomy')).entries.length,0);
     assert.equal((await api('/notice-preferences')).entries.length,0);
     console.log('PASS H16 H34 H35 H36 H37 H38 W12',profile,'ordinary app, old reports, scheduled local candidate, track, revoke');
   }
   // Desktop service supervisors are deliberately absent from the isolated gate.
   const omitted=web ? [] : ['404 /api/desktop/services','404 /api/desktop/services/config','409 /api/mcp/config'];
   assert.deepEqual(bad.filter(pair=>!omitted.includes(pair.join(' '))),[]);
   assert.deepEqual(failures,[]);
   assert.deepEqual(blocked,[]);
   assert.ok(files.some(path=>path.endsWith('.js')) && files.some(path=>path.endsWith('.css')));
   console.log('PASS E01 E06 E12',profile,'built shell, no active chat, create then Back, default workspace, budget draft, distinct project permissions, no model or delivery');
   console.log('assets',files.length,'isolated supervisor responses',Array.from(new Set(bad.map(p=>p.join(' ')))));
 }catch(error){
    await shot('failure').catch(()=>{});
    console.log('page failures',failures,'responses',bad,'blocked',blocked);
    console.error(String(error.message).replaceAll(start,'local').slice(0,380));process.exitCode=1;
 }finally{
   if(desktop) await page.evaluate(()=>location.hash='finish-research-test').catch(()=>{});
   await browser.close();
 }
})().catch(e=>{console.error(String(e).replaceAll(start,'local').slice(0,380));process.exitCode=1;});
