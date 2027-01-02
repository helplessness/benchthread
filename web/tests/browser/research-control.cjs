// Real Solid components and isolated HTTP API. Never use an existing account.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const output = process.argv[3];
const desktop = !!process.argv[4];
const prefix = desktop ? 'electron' : 'chrome';
assert.match(config.origin,/^http:\/\/127\.0\.0\.1:\d+$/);
assert.ok(config.start.startsWith(config.origin+'/start/'));
fs.mkdirSync(output,{recursive:true});
const failures = [], issues = [];
const endpoint = '/api/research/projects/'+config.project;
let browser, context, page;
// Keep only fields from the generated lab. The one-time entry URL and account config stay out of reports.
const saveReceipt=(key,details)=>fs.writeFileSync(path.join(output,prefix+'-'+key+'.json'),JSON.stringify(details,null,2)+'\n',{mode:0o600});
async function captureNextDownload() {
  await page.evaluate(()=>{
    delete window.reviewBytes;
    const click=HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click=function() {
      if (!this.download || !this.href.startsWith('blob:')) return click.call(this);
      HTMLAnchorElement.prototype.click=click;
      window.reviewBytes=fetch(this.href).then(res=>res.arrayBuffer()).then(bytes=>Array.from(new Uint8Array(bytes)));
    };
  });
}
const button = (name,root=page)=>root.getByRole('button',{name,exact:true});
const field = (name,root=page)=>root.locator('[name="'+name+'"]').filter({visible:true}).last();
const work = p=>p.locator('.rd-work').first();
const text = (label,root=page)=>root.getByText(label,{exact:true});
const wait = async (locator)=>locator.first().waitFor({state:'visible',timeout:6500});
const click = async (label,root=page)=>button(label,root).click();
const fill = async (name,value,root=page)=>field(name,root).fill(String(value));
const settings = ()=>page.locator('.rd.settings-page');
async function settleDialog() {
  // Sample the painted dialog after it enters the top layer and after resize.
  await page.evaluate(async()=>{
    const frames=()=>new Promise(resolve=>requestAnimationFrame(resolve));
    await frames();
    const entering=[...document.querySelectorAll('dialog.research-dialog[open]')]
      .flatMap(el=>el.getAnimations()).filter(a=>a.animationName==='research-dialog-enter');
    await Promise.allSettled(entering.map(a=>a.finished));
    await frames();
  });
}
const screenshot = async key=>{
  if (key.startsWith('first-')) await settleDialog();
  await page.screenshot({path:path.join(output,prefix+'-'+key+'.png'),animations:'disabled'});
};
// Check the computed foreground against the nearest painted surface, including
// the native dialog portal. A dark screenshot above the fold can miss this.
async function legibleText(locator) {
  const ratios=await locator.evaluateAll(nodes=>{
    const canvas=document.createElement('canvas');
    const ctx=canvas.getContext('2d',{willReadFrequently:true});
    function luminance(color) {
      ctx.clearRect(0,0,1,1);
      ctx.fillStyle=color;
      ctx.fillRect(0,0,1,1);
      const [r,g,b,a]=Array.from(ctx.getImageData(0,0,1,1).data,n=>{
        const x=n/255;
        return x<=.04045?x/12.92:((x+.055)/1.055)**2.4;
      });
      return a===1 ? .2126*r+.7152*g+.0722*b+.05 : null;
    }
    return nodes.map(el=>{
      const fg=luminance(getComputedStyle(el).color);
      for(let parent=el;parent;parent=parent.parentElement) {
        const bg=luminance(getComputedStyle(parent).backgroundColor);
        if(bg && fg)return Math.max(bg,fg)/Math.min(bg,fg);
      }
      return 0;
    });
  });
  assert.ok(ratios.length && Math.min(...ratios)>=4.5,'text contrast '+Math.min(...ratios).toFixed(2));
}
async function api(url,action='GET') {
  const res=await context.request.fetch(config.origin+url,{method:action,headers:{'X-Test-Action':'isolated'}});
  assert.equal(res.status(),200,url);
  return res.json();
}
function watch(p) {
  p.setDefaultTimeout(5000);
  p.on('pageerror',error=>failures.push(String(error.stack).slice(0,500)));
  p.on('response',r=>{
    if (r.url().includes('/api/research/') && r.status()>=400)
      issues.push([r.status(),new URL(r.url()).pathname]);
  });
}
async function load(p=page) {
  await p.goto(config.start);
  await wait(button('刷新研究记录',p));
  await p.locator('.rd-work[aria-busy="false"]').first().waitFor();
}
async function validWidth(tag) {
  const bad=await page.locator('.rd:visible,.rd form:visible,.rd .rd-fields:visible,.rd label:visible').evaluateAll(els=>
    els.filter(el=>el.clientWidth>0 && el.scrollWidth>el.clientWidth+4).slice(0,4)
      .map(el=>[el.tagName,el.className,el.clientWidth,el.scrollWidth,el.innerText.slice(0,40)]));
  assert.deepEqual(bad,[],tag+' width '+JSON.stringify(bad));
}
async function setSize(width,height) {
  if (desktop) {
    const cdp = await context.newCDPSession(page);
    await cdp.send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
  }
  else await page.setViewportSize({width,height});
  await page.waitForFunction(w=>Math.abs(innerWidth-w)<=2,width);
}
async function openSettings() {
  await click('设置');
  await wait(settings().getByRole('heading',{name:'科研建议'}));
}
async function closeSettings() {
  await click('关闭设置窗口');
  await settings().waitFor({state:'hidden'});
}
async function prepare() {
  const initial=await api('/api/research/autonomy');
  const prefs=await api('/api/research/notice-preferences');
  assert.equal(initial.capabilities.mode,'off');
  assert.equal(initial.enabled,false);
  assert.equal(prefs.settings.feishu || prefs.settings.desktop,false);
  assert.equal((await api('/fixture/snapshot','POST')).project,config.project);
  await openSettings();
  await wait(button('开启科研建议'));
  await click('开启科研建议');
  await wait(button('仅保存预览'));
  const group=settings(), frequency=group.getByLabel('研究频率');
  for (const k of ['low','normal','frequent','custom','never','normal']) {
    await frequency.selectOption(k);
    if(k!=='never')assert.equal(await group.getByLabel('每日轮数').inputValue(),({low:1,normal:4,frequent:12,custom:12})[k].toString());
  }
  const limits=group.locator('.rd-options').filter({hasText:'可用时段与用量限制'}).first();
  if (!await limits.evaluate(e=>e.open)) await limits.locator('summary').first().click();
  await group.getByLabel('允许开始').fill('00:00');
  await group.getByLabel('允许结束').fill('00:00');
  await group.getByLabel('单次输出 token').fill('48');
  await group.getByLabel('每日请求数').first().fill('3');
  await frequency.selectOption('low');
  await frequency.selectOption('never');
  await frequency.selectOption('frequent');
  assert.equal(await group.getByLabel('每日请求数').first().inputValue(),'3');
  await frequency.selectOption('normal');
  await group.getByLabel('月费用上限').first().fill('0.25');
  const extra=group.locator('summary').filter({hasText:'单次与每日费用上限'});
  await extra.click();
  await group.getByLabel('每日费用上限').first().fill('0.02');
  await group.getByLabel('单次费用上限').first().fill('0.01');
  await group.getByLabel(/温度补偿与仪器漂移/).first().check();
  await group.getByLabel('后台模型').selectOption('local/offline-smolvlm');
  await wait(group.getByText(/单次最多 0.008048 USD，每日约 0 – 0.02 USD/));
  const tokens=group.getByLabel('每日 token').first(), cost=group.getByLabel('单次费用上限').first();
  if (!await limits.evaluate(e=>e.open)) await limits.locator('summary').first().click();
  await tokens.fill('8500.5');
  assert.equal(await group.locator('.rd-estimate').count(),0);
  assert.ok(!(await tokens.evaluate(el=>el.validity.valid)));
  await tokens.fill('32000');
  await cost.fill('0.0000009');
  await cost.blur();
  assert.equal(await cost.inputValue(),'0.0000009');
  await click('核对并启用');
  assert.equal(await button('确认启用后台研究').count(),0);
  assert.ok(!(await api('/api/research/autonomy')).enabled);
  await cost.fill('0.01');
  await cost.blur();
  await wait(group.getByText(/单次最多 0.008048 USD，每日约 0 – 0.02 USD/));
  console.log('PASS UX F05 invalid token draft and sub-micro fee cannot raise the cap or enable a request');
  if (!desktop) {
    const peer=await context.newPage();
    watch(peer);
    await peer.goto(page.url());
    await click('设置',peer);
    await wait(button('仅保存预览',peer));
    await peer.getByLabel('研究频率').selectOption('low');
    await click('仅保存预览',peer);
    await wait(peer.getByText(/预览已保存/));
    await peer.close();
    await click('仅保存预览');
    await wait(button('保留草稿并重新核对'));
    assert.ok(issues.some(([status,url])=>status===409 && url.endsWith('/autonomy')));
    assert.equal(await button('仅保存预览').isDisabled(),true);
    assert.equal((await api('/api/research/autonomy')).preview.frequency,'low');
    assert.equal(await frequency.inputValue(),'normal');
    assert.equal(await group.getByLabel('每日费用上限').first().inputValue(),'0.02');
    await click('保留草稿并重新核对');
    console.log('PASS F11 dual-window stale settings rejected, active state updated, local draft and caps preserved');
  }
  await click('仅保存预览');
  await wait(group.getByText(/预览已保存/));
  const preview=await api('/api/research/autonomy');
  assert.equal(preview.enabled,false); assert.equal(preview.preview.monthly_micros,250000);
  assert.equal(preview.preview.daily_micros,20000); assert.equal(preview.preview.per_request_micros,10000);
  assert.equal(preview.preview.max_requests,3);
  assert.equal((await api('/fixture/analyze','POST')).state,'idle');
  await setSize(390,810);await validWidth('settings');
  await group.getByLabel('研究频率').scrollIntoViewIfNeeded();await screenshot('settings-narrow');
  await setSize(1140,860);
  await click('核对并启用');
  await wait(button('确认启用后台研究'));await screenshot('confirm-cost');
  await click('确认启用后台研究');
  await wait(button('暂停研究'));
  assert.equal((await api('/api/research/autonomy')).active,true);
  assert.equal(await group.getByLabel('暂停时长').inputValue(),'0');
  await click('暂停研究');await wait(button('按生效设置恢复研究'));
  const paused=(await api('/api/research/autonomy')).settings;
  const at=new Date(paused.paused_until*1000);
  assert.equal(at.toLocaleTimeString('en-GB',{timeZone:paused.timezone,hourCycle:'h23'}),'00:00:00');
  console.log('PASS F05 F06 F10 changed frequency retained stricter caps, fee range, pause to local midnight');
  assert.equal((await api('/fixture/analyze','POST')).state,'idle');
  await click('按生效设置恢复研究');await wait(button('暂停研究'));
  const mode=group.getByLabel('通知方式');
  for (const value of ['digest','smart','involved','silent'])await mode.selectOption(value);
  await click('保存科研提醒');await wait(settings().getByText(/科研通知偏好已保存/));
  assert.equal((await api('/api/research/autonomy')).active,true);
  await closeSettings();
  await click('刷新研究记录');await wait(button('跟踪新问题'));
  console.log('PASS F01 F02 F07 F11 F12 explicit preview, enable, pause, resume, independent switches');
}

async function question() {
  await click('跟踪新问题');
  await fill('text','新一批样本的覆盖范围是否足够？');
  await field('rule').selectOption('field_available');
  await validWidth('new question');
  assert.equal(await work(page).locator('form textarea:visible').count(),0);
  assert.equal(await work(page).locator('form input:visible').count(),1);
  await screenshot('question');
  await click('开始跟踪');
  await wait(button('复查问题'));
  await click('添加材料');
  await fill('source','实验室台账');
  await fill('value','LAB_APPROVED 12 samples');
  await click('保存材料');
  await wait(button('查看原材料'));
  await wait(work(page).getByText(/已补充样本数/));
  const original=(await api(endpoint+'/questions')).items[0];
  const details=()=>api(endpoint+'/questions/'+encodeURIComponent(original.question_id));
  const beforeAnalysis=await details();
  assert.equal((await api(endpoint+'/experiments')).experiments.length,1);
  assert.equal((await api('/api/research/autonomy')).entries.length,0);
  const status=work(page).getByLabel('本课题后台研究');
  await wait(status.getByText(/今日还可用 4 轮、3 次请求/));
  async function setCap(value) {
    await openSettings();
    await settings().locator('summary').filter({hasText:'单次与每日费用上限'}).click();
    await settings().getByLabel('单次费用上限').first().fill(value);
    await click('核对并启用');await click('确认启用后台研究');
    await wait(settings().getByText(/后台研究设置已生效/));
    await closeSettings();
  }
  const subs=work(page).locator('.rd-discovery');
  await subs.locator('summary').first().focus();await page.keyboard.press('Enter');
  await click('定期检查',subs);
  assert.equal(await subs.getByLabel('外部订阅').inputValue(),'');
  await subs.getByLabel('外部订阅').selectOption('cs.LG');
  assert.equal(await field('confirm_public').isChecked(),false);
  assert.equal(await field('confirm_public').evaluate(el=>el.checkValidity()),false);
  await setSize(372,810);await validWidth('E10 source controls');await subs.scrollIntoViewIfNeeded();
  assert.ok(await subs.evaluate(el=>el.scrollHeight<=el.clientHeight+3),'do not clip consent inside nested scroll');
  await screenshot('tracking-privacy');
  await subs.getByLabel('外部订阅').selectOption('');
  await page.evaluate(()=>window.addEventListener('tcode:research-changed',e=>{
    if(e.detail.kind==='record') window.discoveryChanged=e.detail;
  }));
  const start=page.waitForResponse(r=>r.url().includes('/discoveries/subscription')&&r.request().method()==='PATCH');
  await click('确认定期检查',subs);await wait(button('关闭定期检查',subs));
  const subscribed=await start;
  const revision=(await subscribed.json()).revision, initial=subscribed.request().postDataJSON();
  await click('调整来源',subs);
  await subs.getByLabel('检查间隔').selectOption('3');
  await subs.getByLabel('外部订阅').selectOption('cs.LG');
  await field('confirm_public').check();
  const announce=()=>page.evaluate(()=>{
    const ch=new BroadcastChannel('tcode:research-changed');
    ch.postMessage(window.discoveryChanged);ch.close();
  });
  // The other window revokes while this renderer is reading an older snapshot.
  const snapshot=url=>url.origin===config.origin && url.pathname.endsWith('/discoveries');
  let ready, giveBack;
  const requested=new Promise(resolve=>{ready=resolve;});
  const unblocked=new Promise(resolve=>{giveBack=resolve;});
  await page.route(snapshot,async route=>{
    const response=await route.fetch();
    ready();await unblocked;await route.fulfill({response});
  },{times:1});
  await announce();
  await Promise.race([requested,page.waitForTimeout(4900).then(()=>{throw Error('missing peer refresh');})]);
  const peer=await context.request.patch(subscribed.url(),{data:{...initial,operation_id:'peer-stop',expected_revision:revision,
    enabled:false,confirm:false,category:'',confirm_public:false}});
  assert.equal(peer.status(),200);
  await announce();giveBack();
  await wait(button('已核对，保留我的选择',subs));
  await wait(subs.getByText(/定期检查当前已关闭/));
  assert.equal(await field('confirm_public').count(),0);
  assert.equal(await subs.getByLabel('检查间隔').inputValue(),'3');
  assert.equal(await subs.getByLabel('外部订阅').inputValue(),'cs.LG');
  assert.equal(await button('确认更新范围',subs).count(),0);
  await validWidth('update subscription draft');
  await screenshot('subscription-stale');
  await click('已核对，保留我的选择',subs);
  assert.equal(await field('confirm_public').isChecked(),false);
  await subs.getByLabel('外部订阅').selectOption('');
  await click('确认定期检查',subs);await wait(button('关闭定期检查',subs));
  await wait(subs.getByText(/每 3 天/));
  console.log('PASS E10 E12 peer revoked during slow list read, choices kept, public permission cleared');
  await click('关闭定期检查',subs);await wait(subs.getByText(/已关闭本问题的定期检查/));
  await subs.locator('summary').first().click();
  await setSize(1140,860);
  console.log('PASS E10 local subscription, keyboard and public scope off, no external requests');
  await setCap('0.000001');
  assert.equal((await api('/fixture/analyze','POST')).state,'per_request_cost_limit');
  assert.equal((await api('/api/research/autonomy')).entries.length,0);
  await click('刷新研究记录');
  await wait(status.getByText(/本次预留超过单次费用上限/));
  await status.scrollIntoViewIfNeeded();
  await screenshot('limit');
  await setCap('0.01');
  assert.equal((await api('/fixture/analyze','POST')).state,'settled');
  assert.equal((await api('/fixture/analyze','POST')).state,'idle');
  const account=await api('/api/research/autonomy');
  assert.ok(account.usage.tokens>0 && account.entries[0].state==='settled');
  await click('刷新研究记录');
  await wait(status.getByText(/今日还可用 3 轮、2 次请求/));
  assert.equal(await status.getByText(/上次跳过分析/).count(),0);
  await openSettings();await wait(button('关闭后台研究'));
  await wait(settings().getByText(/今日结算/));await wait(settings().getByText(/今日可用/));
  await settings().getByRole('heading',{name:'本账号的共享用量'}).scrollIntoViewIfNeeded();
  await screenshot('ledger');
  console.log('PASS F04 F05 F06 F12 blocked request cost, no spend, matching project and shared balances after actual inference');
  await click('关闭后台研究');
  await wait(settings().getByText(/已关闭后台研究/));
  await screenshot('usage');
  assert.equal((await api('/api/research/autonomy')).enabled,false);
  await closeSettings();
  const review=work(page).locator('.rd-method-review');
  await review.locator('summary').first().click();
  await click('按原件独立复算',review);
  await wait(review.getByText(/与原判断一致/));
  for (const stage of ['delivered','adopt','validation_failed']) {
    await wait(review.getByText('补记个人反馈'));
    if(!(await field('stage').count())) await review.getByText('补记个人反馈').click();
    await field('stage').selectOption(stage);
    await click('保存方法记录');
    await wait(work(page).getByText(/问题记录已更新/));
  }
  await click('停止跟踪');await click('确认停止跟踪');await wait(button('重新跟踪'));
  await click('重新跟踪');await wait(button('复查问题'));
  await click('暂缓跟踪');await fill('until','2038-01-02T10:00');await click('确认暂缓');await wait(button('恢复跟踪'));
  await click('恢复跟踪');await wait(button('暂缓跟踪'));
  await click('查看原材料');await click('撤回材料');await field('reason').selectOption('来源撤回');await click('确认撤回');
  await wait(work(page).getByText(/原材料已变化/));
  await click('按原材料回放');await wait(work(page).getByText(/此事件仅供查阅|按原版依据重算一致/));
  const afterReview=await details();
  const afterAccount=await api('/api/research/autonomy');
  assert.equal(afterAccount.entries.length,1);
  assert.equal(afterAccount.enabled,false);
  assert.equal((await api(endpoint+'/execution')).offers.length,0);
  assert.equal((await api(endpoint+'/experiments')).experiments.length,1);
  saveReceipt('question-trace',{
    id:original.question_id,revision:original.revision,rule:original.revisit_when,
    initial:beforeAnalysis.decision?.action,materials:beforeAnalysis.decision?.input_ids,
    stages:afterReview.method_events.map(({stage,recorded_at,decision_id})=>({stage,recorded_at,decision_id})),
    end:afterReview.decision?.action,tracking:afterReview.question.tracking_state,
    offers:0,additional_experiments:0,model_before:0,blocked_by_fee:1,ledger:afterAccount.entries,
    usage:afterAccount.usage,external_charge:0,enabled_at_end:afterAccount.enabled,
  });
  console.log('PASS Q01 Q03 Q05 Q09 F12 real local model tokens',account.usage.tokens);
}

async function limitedConsent() {
  const lab=work(page), state=()=>api(endpoint+'/execution');
  await click('完成原实验…',lab);
  await click('确认冻结并复查',lab);
  await wait(button('同意并执行本次',lab));
  const pending=await state();
  assert.equal(pending.preference.mode,'ask');
  assert.equal(pending.offers[0].state,'pending');
  assert.equal(pending.offers[0].allow_scope,true);
  assert.equal(pending.remaining,2);
  const entry=lab.locator('.rd-execute');
  await entry.locator('summary').filter({hasText:'执行依据与范围'}).click();
  await click('设置限定授权…',entry);
  await wait(button('确认范围并执行本次',entry));
  await click('取消',entry);
  assert.equal((await state()).offers[0].state,'pending');
  await setSize(375,812);
  await openSettings();
  const permission=settings().locator('section[aria-label="课题执行权限"]');
  const selected=async name=>{
    const selected=button(name,permission);
    await wait(selected);
    assert.equal(await selected.getAttribute('aria-pressed'),'true');
    assert.equal(await selected.evaluate(el=>getComputedStyle(el).opacity),'1','current choice must be legible');
  };
  await selected('确认后执行');
  await click('限定范围自动执行…',permission);
  const card=permission.locator('.rd-confirm');
  const runCount=card.getByLabel('最多运行'), duration=card.getByLabel('有效时间');
  assert.equal(await runCount.inputValue(),'1');
  assert.equal(await duration.inputValue(),'1');
  await runCount.selectOption('2');
  await duration.selectOption('8');
  await validWidth('scope consent');
  assert.equal((await state()).offers[0].state,'pending');
  assert.equal((await state()).preference.mode,'ask');
  const submit=button('确认范围并执行本次',permission);
  await submit.scrollIntoViewIfNeeded();await screenshot('limited-review');
  await submit.focus(); await page.keyboard.press('Enter');
  await wait(button('撤销限定授权',permission));
  await wait(permission.getByText(/已用 1 ?\/ ?2 次/));
  const status=await state();
  assert.equal(status.preference.mode,'limited');
  assert.equal(status.preference.used,1);
  assert.equal(status.offers[0].state,'settled');
  assert.equal(status.preference.scope.count,2);
  assert.equal(status.offers.filter(o=>o.run_id).length,1);
  assert.doesNotMatch(await permission.innerText(),/不回复都不会开始|默认先发待办/);
  assert.match(await permission.innerText(),/无需逐次确认/);
  await validWidth('limited grant');
  await permission.scrollIntoViewIfNeeded();
  await screenshot('limited-active');
  await closeSettings();
  await openSettings();
  await wait(button('撤销限定授权',permission));
  await click('撤销限定授权',permission);
  await wait(permission.getByText(/默认先发待办/));
  await selected('确认后执行');
  const after=await state();
  assert.equal(after.preference.mode,'ask');
  assert.equal(after.offers.filter(o=>o.run_id).length,1);
  assert.equal(after.offers[0].run_id,status.offers[0].run_id);
  assert.equal((await api('/api/research/autonomy')).enabled,false);
  console.log('PASS E01 E03 E06 E07 E12 scope preview/cancel, keyboard confirmation, one real run, explicit opt-out after reopen, no replay');
}

async function labs(permissionsOnly=false) {
  await click('实验计划');
  await click('登记计划');
  await work(page).locator('.rd-options summary').filter({hasText:'未达标时'}).click();
  assert.equal(await button('实验计划').getAttribute('aria-pressed'),'true');
  await field('met').selectOption('REPLICATE');
  await click('独立复测一次后停止并复核');
  assert.equal(await field('next').inputValue(),'独立复测一次后停止并复核');
  await field('met').selectOption('VERIFY');
  await fill('purpose','校准后能否将仪器漂移限制在 3 nm 以内？');
  await field('alt').selectOption({index:1});
  await field('missed').selectOption('BRANCH');
  for (const [key,value] of Object.entries({metric:'漂移量',unit:'nm',method:'仪器03',conditions:'25°C',threshold:'3',next:'核对采样时段分布'}))
    await fill(key,value);
  if (!permissionsOnly) assert.equal(await field('question').inputValue(),'');
  await click('对照旧策略');
  await wait(work(page).getByText(/已保存对照记录/));
  assert.equal((await api(endpoint+'/research-plans')).plan,null);
  await click('预览计划');await click('确认保存计划');
  await wait(work(page).getByText(/已确认计划/));
  const saved=await api(endpoint+'/research-plans');
  assert.equal(saved.plan_revision,1);
  assert.equal(saved.plan.prospective,true);
  assert.equal(saved.plan.observation.unit,'nm');
  assert.ok(saved.plan.alternative?.statement.includes('采样'));
  async function add(name,values,role,unit='nm') {
    await click('添加材料');
    await fill('source',name);
    await field('role').selectOption(role);
    if(role==='independent') await field('independent').check();
    if (role==='observation') assert.ok(await field('baseline').inputValue(),'auto-select sole matching baseline');
    if (unit!=='nm') {
      await work(page).locator('.rd-options summary').filter({hasText:'沿用计划'}).click();
      await fill('unit',unit);
    }
    for (const [i,v] of values.split(' ').entries()) await work(page).getByLabel('读数 '+(i+1),{exact:true}).fill(v);
    if (name==='首批') await screenshot('material');
    await click('保存材料');
    await wait(work(page).getByText(/材料已保存/));
  }
  const entry=name=>work(page).locator('.rd-entry').filter({hasText:name}).first();
  const select=async names=>{
    for (const name of names) await entry(name).getByRole('checkbox').check();
  };
  const judge=async (want,names=[],commit=true)=>{
    await select(names);
    const res=page.waitForResponse(r=>r.url().includes('/route-decisions/preview')&&r.request().method()==='POST');
    await click('预览判断');
    const result=await (await res).json();
    assert.equal(result.decision?.action,want,JSON.stringify(result).slice(0,220));
    await wait(button('保存本次判断'));
    if (commit) {
      await click('保存本次判断');await wait(work(page).getByText(/已保存判断/));
      const list=await api(endpoint+'/route-decisions');
      assert.equal(list.items[0].action,want);
    }
    return result.decision;
  };
  await add('校准基线','9 10 11','baseline');
  if (permissionsOnly) {
    await add('原批次读数','1 2 3','observation');
    await add('第二批读数','1.5 2 3','independent');
    await judge('CONCLUDE',['原批次读数','第二批读数']);
    return limitedConsent();
  }
  await add('首批','1','observation');
  const a4=await judge('REQUEST_INPUT');
  assert.match(a4.summary,/已有 1 次，最低 3 次。请按 25°C、仪器03 再补 2 次 nm 读数/);
  await setSize(390,810);await validWidth('A04'); await screenshot('A04');
  await page.reload();await wait(button('实验计划'));await click('实验计划');
  await wait(work(page).getByText(/已有 1 次，最低 3 次。请按 25°C、仪器03 再补 2 次 nm 读数/));
  await entry('首批').getByRole('button',{name:'查看原材料'}).click();
  await click('更正材料');
  assert.equal(await work(page).getByLabel('读数 1',{exact:true}).inputValue(),'1');
  await work(page).getByLabel('读数 2',{exact:true}).fill('2');
  await work(page).getByLabel('读数 3',{exact:true}).fill('3');await click('确认更正');await wait(work(page).getByText(/原材料已变化/));
  const a1=await judge('VERIFY');
  assert.equal(a1.observation.delta,-8);
  assert.equal(a1.observation.mean,2);
  await validWidth('A01');await setSize(1140,860);
  await click('按原材料回放');await wait(work(page).getByText(/按原版依据重算一致/));
  await click('暂停计划');await wait(button('恢复建议'));
  await click('采纳建议');await click('确认采纳建议');await wait(work(page).getByText(/复核已记录/));
  assert.equal((await api(endpoint+'/continuation')).continuation.phase,'user_paused');
  await click('恢复建议');await wait(button('暂停计划'));
  await add('单位变更','1 2 3','observation','mm');
  const a3=await judge('CHECK_DATA',['单位变更']);
  assert.match(a3.summary,/单位/);
  await add('超限读数','10 11 12','observation');
  const a2=await judge('BRANCH',['超限读数']);
  assert.equal(a2.observation.delta,1);
  assert.match(a2.summary,/时段/);
  await add('独立核对','2 2 2','independent');
  await judge('CONCLUDE',['首批（版本 2）','独立核对']);
  await work(page).locator('.rd-judgment').first().scrollIntoViewIfNeeded();await screenshot('independent');
  console.log('PASS A01 A02 A03 A04 D01-lab D03 Q10 source, replay, re-open, correction, independent validation, pause');
  // The second view has its own renderer and a stale version. Never launch
  // another visible BrowserWindow in the desktop test.
  if (desktop) await page.evaluate(()=>{
    const frame = document.createElement('iframe');
    frame.name='peer';frame.src=location.href;frame.style='position:fixed;inset:0 0 auto auto;width:480px;height:690px;z-index:1000';
    document.body.appendChild(frame);
  });
  const peer=desktop?page.frameLocator('iframe[name=peer]'):await context.newPage();
  if (!desktop) {
    watch(peer);
    await peer.goto(page.url());
    assert.equal(context.pages().length,2);
    await peer.locator('.rd-work[aria-busy="false"]').first().waitFor();
  }
  await click('实验计划',peer);
  await click('不采纳',peer);
  const input=peer.getByLabel('复核说明');
  await input.fill('保留第二窗口草稿');
  if (desktop) await page.evaluate(()=>document.querySelector('iframe[name=peer]').style.left='-1000px');
  await click('采纳建议');await click('确认采纳建议');await wait(work(page).getByText(/复核已记录/));
  if (desktop) await page.evaluate(()=>document.querySelector('iframe[name=peer]').style.left='auto');
  await click('确认不采纳',peer);
  await wait(peer.locator('.rd-error'));
  assert.equal(await input.inputValue(),'保留第二窗口草稿');
  assert.ok(issues.some(([status,url])=>status===409 && url.endsWith('/review')));
  if (desktop) await page.evaluate(()=>document.querySelector('iframe[name=peer]').remove());
  if (!desktop) await peer.close();
  await click('核对在途与用量');
  await wait(work(page).getByText(/已更新计划状态/));
  const state=(await api(endpoint+'/continuation')).continuation;
  assert.equal(state.runs_started,0);assert.equal(state.active_runs,0);
  console.log('PASS D02 stale review 409 preserves draft, zero new runs',desktop?'two in-window views':'two Chromium pages');
}

async function methods() {
  const area=work(page).locator('.rd-methods');
  const open=area.locator(':scope > summary').first();
  const url=endpoint+'/methods?experiment_id='+encodeURIComponent(config.experiment);
  await setSize(380,840);
  await open.focus();await page.keyboard.press('Enter');
  await click('登记研究设计',area);
  await area.getByLabel('复核目的').selectOption('explore');
  await validWidth('D06 register');
  const options=area.getByText('联合预测与分析选项',{exact:true});
  await options.focus();await page.keyboard.press('Enter');
  const extra=area.getByLabel('其他比较（选填）',{exact:true});
  await extra.fill('偏差幅度',{timeout:3500});await extra.press('Enter');
  await wait(button('移除偏差幅度',area));
  await extra.fill('偏差幅度');
  assert.ok(await button('添加比较',area).isDisabled());
  await click('移除偏差幅度',area);
  assert.equal(await extra.inputValue(),'');
  await extra.fill('偏差幅度');
  await click('添加比较',area);
  await extra.fill('峰值偏移');
  await area.getByLabel('多次比较').selectOption('bonferroni');
  await validWidth('D06 optional comparisons');
  await click('确认登记设计',area);
  await wait(area.getByText(/研究设计已保存/));
  await click('复核数据',area);
  assert.equal(await area.getByLabel('数据来源').inputValue(),'prior');
  await click('确认本次复核',area);
  await wait(area.getByText(/已保存复核结果/));
  const first=await api(url);
  assert.equal(first.protocols[0].timing,'retrospective');
  const registered=first.protocols[0].body;
  assert.deepEqual(registered.comparisons,[registered.rule.metric,'偏差幅度','峰值偏移']);
  assert.equal(registered.multiple,'bonferroni');
  const history=area.locator('summary').filter({hasText:/设计 v1 · 探索性研究/});
  await history.click();
  await wait(area.getByText(/其他比较 · 偏差幅度、峰值偏移/));
  await history.click();
  console.log('PASS D06 E08 keyboard secondary comparisons, de-duplication, removal and registered history');
  assert.equal(first.datasets[0].metadata.input_ids.length,1);
  await click('复核数据',area);
  await area.getByLabel('数据来源').selectOption('manual');
  for(const [i,n] of [85,82,85].entries()) await area.getByLabel('读数 '+(i+1),{exact:true}).fill(String(n));
  await click('确认本次复核',area);
  await wait(area.getByText(/均值 84 nm · 标准差 1.73205/));
  await click('复核数据',area);
  await area.getByLabel('数据来源').selectOption('import');
  const csv='对象编号\t读数\t样本\t无关\n'+Array.from({length:45},(_,i)=>'u'+i+'\t'+(i+1)+'\ts'+i+'\tUNMAPPED_PRIVATE\n').join('');
  await area.locator('input[type=file]').setInputFiles({name:'单元.tsv',mimeType:'text/tab-separated-values',buffer:Buffer.from(csv)});
  await wait(area.getByText(/45 行 · 预览 1、2、3、4/));
  assert.equal(await area.getByLabel('独立单元列').inputValue(),'对象编号');
  await validWidth('E08 import');
  await area.locator('form').scrollIntoViewIfNeeded();await screenshot('method-import');
  await click('确认保存原件并复核',area);
  await wait(area.getByText(/均值 23 nm/));
  await click('核对读数',area);
  await click('后 20 行',area);
  await click('更正第 25 行',area);
  await area.locator('input[name=replacement]').fill('70');
  await click('保存更正',area);
  await wait(area.getByText(/均值 24 nm/));
  const next=await api(url);
  assert.equal(next.datasets.length,4);
  assert.equal(next.datasets[0].metadata.edit_row,24);
  assert.equal(next.datasets[1].stale,true);
  assert.doesNotMatch(JSON.stringify(next),/UNMAPPED_PRIVATE/);
  const original=await context.request.get(config.origin+endpoint+'/methods/datasets/'+next.datasets[1].dataset_id+'/original');
  assert.equal(await original.text(),csv);
  await click('记录重试条件',area);
  await area.locator('[name=issue]').selectOption('quality');
  await click('保存重试条件',area);
  await wait(area.getByText(/取得同口径的有效读数/));
  await validWidth('D06 E08');
  await area.scrollIntoViewIfNeeded();await screenshot('method-review');
  await open.click();
  await setSize(1140,860);
  console.log('PASS D06 E08 registered design, saved batch, three manual readings, mapped TSV, original, edit 25, failure note');
}

async function handoffAndSources(){
  await setSize(390,840);
  const scope=work(page);
  await button('查看原材料',scope).first().click();
  const review=scope.locator('.rd-sources');
  await review.locator('summary').first().click();
  await wait(review.getByText(/受影响记录/));
  await validWidth('D07 impact');
  await click('收起材料',scope);
  await click('判断历史');
  const box=scope.locator('.rd-handoff');
  await box.locator('summary').first().click();await click('选择交接内容',box);
  await box.locator('input[name=e]').first().check();
  await click('预览交接内容',box);
  await wait(box.getByText(/包含 0 个读数/));
  await box.locator('input[name=readings]').check();
  assert.equal(await button('确认下载交接包',box).count(),0);
  await click('预览交接内容',box);
  await wait(box.getByText(/包含 [1-9]\d* 个读数/));
  await validWidth('E09 preview');
  await box.scrollIntoViewIfNeeded();await screenshot('handoff-preview');
  // Capture response bytes and suppress only the OS save dialog, on both clients.
  const zip=page.waitForResponse(r=>r.url().includes('/handoffs/download?'));
  await captureNextDownload();
  await click('确认下载交接包',box);
  const payload=await zip;
  assert.equal(payload.status(),200);
  await wait(box.getByText(/研究包已生成/));
  const bytes=Buffer.from(await page.evaluate(()=>window.reviewBytes));
  assert.equal(bytes[0],80);
  for (let i=0;i<2;i++) {
    await click('返回交接列表',box);await click('导入交接包',box);
    await box.locator('input[type=file]').setInputFiles({name:'review.researchpack.zip',mimeType:'application/zip',buffer:bytes});
    await click('预览交接内容',box);await click('确认只读导入',box);
    await wait(box.getByText(i?/已打开原有交接记录/:/已导入只读历史/));
    await box.getByLabel('查看内容').selectOption('decision');
    await box.locator('.rd-entry > summary').first().click();
    await wait(box.locator('.rd-entry[open]'));
    const steps=(await box.locator('.rd-entry p').allTextContents()).filter(t=>t.startsWith('下一步 · '));
    assert.ok(steps.length);
    assert.deepEqual(steps.filter(t=>/^下一步 · (?:[a-z]+_[a-z_]+|evidence|manual)$/.test(t)),[]);
    for (const message of ['采样时段分布','核对两份材料的单位','独立复核批次','补齐同一条件下的读数']) {
      assert.ok(steps.includes('下一步 · '+message));
    }
    const decision=box.locator('.rd-entry').filter({hasText:'下一步 · 独立复核批次'}).first();
    if (!(await decision.evaluate(d=>d.open))) await decision.locator('summary').click();
    await decision.scrollIntoViewIfNeeded();
    await validWidth('E09 history');
    if (i===1) await screenshot('handoff-decision');
  }
  assert.equal((await api(endpoint+'/handoffs')).items.length,1);
  await click('移除此副本',box);
  await click('取消',box);
  assert.equal((await api(endpoint+'/handoffs')).items.length,1);
  await click('移除此副本',box);
  await validWidth('R19-07 local copy withdrawal');
  await screenshot('handoff-withdraw');
  await click('确认移除',box);
  await wait(box.getByText('已从当前课题移除只读副本。',{exact:true}));
  assert.equal(await box.locator('.rd-entry').count(),0);
  assert.equal((await api(endpoint+'/handoffs')).items.length,0);
  assert.ok(await box.locator('summary').first().evaluate(el=>el===document.activeElement));
  await page.waitForTimeout(100);
  assert.ok(await box.getByText('已从当前课题移除只读副本。',{exact:true}).isVisible());
  await validWidth('R19-07 history returns to list');
  assert.ok(await scope.locator('.rd-decisions button small').evaluateAll(labels=>labels.length>0 &&
    labels.every(n=>n.clientHeight<=parseFloat(getComputedStyle(n).lineHeight)*1.5)));
  await screenshot('handoff-removed');
  console.log('PASS R19-07 local withdrawal, cancel, scope, focus and empty history');
  assert.equal((await api(endpoint+'/continuation')).continuation.runs_started,0);
  await click('实验计划');await setSize(1140,860);
  console.log('PASS D07 D08 E09 source tree, v2 ZIP preview, download bytes, readonly history, duplicate import');
}

const inbox = ()=>page.locator('.rd-inbox');
const bell = ()=>page.locator('details.studio-notices > summary');
const notice = title=>inbox().locator('.notice-rows button.rd-notice').filter({hasText:title}).first();
const before = '/api/research/notice-preferences';
async function openInbox() {
  await wait(bell());
  await bell().focus();await page.keyboard.press('Enter');
  const tab=page.locator('button[data-kind=research]');
  await wait(tab);
  if (await tab.getAttribute('aria-pressed')!=='true') await tab.click();
  await wait(inbox());
}
async function reminders() {
  const group=settings().locator('form').filter({hasText:'科研动态提醒'});
  assert.equal((await api(before)).entries.length,0);
  await openSettings();
  await group.getByLabel('通知方式').selectOption('involved');
  await group.getByLabel(/温度补偿与仪器漂移/).check();
  await group.getByLabel(/系统弹窗/).check();
  assert.ok(await group.getByLabel('飞书主动推送').isDisabled());
  if (desktop) {
    const status=await page.evaluate(()=>window.tcodeDesktop.researchNotificationAccess(false));
    console.log('N12 permission state (read-only):',status);
    if (process.platform==='darwin') {
      assert.ok(['allowed','quiet','denied','not_determined'].includes(status));
      if(status==='not_determined'){
        await wait(button('请求本机通知权限'));
        await button('请求本机通知权限').scrollIntoViewIfNeeded();
        await screenshot('notification-permission');
        assert.equal(await page.evaluate(()=>window.tcodeDesktop.researchNotificationAccess(false)),status);
      }
    }
  }
  const quiet=group.locator('.rd-options').filter({hasText:'免打扰与简报'});
  if (!await quiet.evaluate(e=>e.open)) await quiet.locator('summary').click();
  await group.getByLabel('免打扰开始').fill('00:00');
  await group.getByLabel('免打扰结束').fill('00:00');
  await click('保存科研提醒');
  await wait(button('确认开启推送'));
  assert.equal((await api(before)).settings.desktop,false);
  await click('确认开启推送');
  await wait(settings().getByText(/科研通知偏好已保存/));
  const prefs=await api(before);
  assert.ok(prefs.settings.desktop && !prefs.settings.feishu);
  assert.equal((await api('/api/research/autonomy')).enabled,false);
  assert.equal(prefs.entries.length,0);
  await closeSettings();
  const {notice:id}=await api('/fixture/change','POST');
  assert.ok(id);
  const received=page.waitForResponse(async response=>{
    if(!response.url().includes('/notice-deliveries/') || response.request().method()!=='POST')return false;
    if(!desktop)return response.url().includes('claim');
    return response.url().includes('receipt');
  },{timeout:55000});
  await page.reload();
  const receipt=await received;
  assert.equal(receipt.status(),200);
  const saved=(await api(before)).entries;
  assert.equal(saved.length,desktop?1:0);
  if (desktop) {
    assert.equal(saved[0].channel,'desktop');
    assert.equal(saved[0].state,(await receipt.json()).state);
    console.log('Native receipt',saved[0].state);
    assert.equal(saved[0].state,process.env.RESEARCH_EXPECT_NATIVE || 'suppressed');
  }
  const state=await api('/api/research/notices/'+encodeURIComponent(id));
  assert.equal(state.unread,true);
  assert.equal(state.level,3);
  await page.reload();await wait(bell());
  await openInbox();await wait(notice('校准结果已有实质变化'));
  await setSize(390,810);await validWidth('inbox');
  await screenshot('inbox');
  const brief=inbox().getByRole('region',{name:'简报内容'});
  const summary=inbox().locator('summary').filter({hasText:'今日简报'});
  await summary.click();await wait(brief.getByText('后台研究用量'));
  await validWidth('brief');await screenshot('brief');
  await brief.locator('.rd-notice').first().click();await wait(button('返回动态'));
  await click('返回动态');await summary.click();await brief.waitFor({state:'hidden'});
  assert.ok((await api('/api/research/notices/'+encodeURIComponent(id))).unread);
  console.log('PASS N11 on-demand brief, metered totals, open and return retain unread');
  await setSize(1140,860);
  const shown=notice('校准结果已有实质变化');
  await wait(shown);await shown.focus();await page.keyboard.press('Enter');
  await wait(button('返回动态'));
  await page.waitForFunction(()=>document.activeElement?.innerText==='返回动态');
  await click('标为已读',inbox());
  await wait(inbox().getByText(/已标记阅读的版本/));
  await click('暂缓提醒',inbox());
  await click('下次有变化再提醒',inbox());
  await wait(inbox().getByText(/已暂缓至下一次实质变化/));
  assert.ok((await api('/api/research/notices/'+encodeURIComponent(id))).until_change);
  await click('清除提醒偏好');
  await button('清除提醒偏好').waitFor({state:'hidden'});
  await click('暂缓提醒',inbox());
  await fill('until','2038-01-02T10:00',inbox());
  await click('确认暂缓',inbox());
  await wait(button('清除提醒偏好'));
  await click('清除提醒偏好');
  await button('清除提醒偏好').waitFor({state:'hidden'});
  await inbox().locator('summary').filter({hasText:'反馈'}).click();
  await click('与我无关');
  await wait(button('清除提醒偏好'));
  await screenshot('preference');
  const live=await api('/api/research/notices/'+encodeURIComponent(id));
  assert.ok(!live.unread && live.muted && live.feedback==='irrelevant');
  // The server holds the committed write until after Escape without replacing its response.
  await api('/fixture/hold-receipt','POST');
  const clearPath='/api/research/notices/'+encodeURIComponent(id)+'/actions';
  const returned=page.waitForResponse(r=>new URL(r.url()).pathname===clearPath && r.request().method()==='POST');
  try {
    await click('清除提醒偏好');
    await api('/fixture/wait-saved','POST');
    await button('返回动态').focus();await page.keyboard.press('Escape');
    await wait(shown);
    assert.ok(await page.evaluate(()=>document.activeElement.matches('button.rd-notice,button.notice-kind')));
  } finally { await api('/fixture/release-receipt','POST'); }
  assert.equal((await returned).status(),200);
  await page.waitForFunction(()=>document.querySelector('.rd-inbox .rd-notice:enabled'));
  await wait(shown);
  assert.equal(await button('返回动态').count(),0);
  assert.equal((await api('/api/research/notices/'+encodeURIComponent(id))).muted,false);
  console.log('PASS N08 N09 Escape while preference is saving, late receipt does not reopen detail');
  await notice('校准后能否').click();
  await click('查看判断与依据');
  const modal=page.getByRole('dialog',{name:'查看科研动态'});
  await wait(modal);await wait(modal.locator('.rd-judgment'));await screenshot('from-bell');
  await page.keyboard.press('Escape');await modal.waitFor({state:'hidden'});
  await openInbox();await wait(button('科研动态全部已读'));
  await click('科研动态全部已读');await wait(button('确认全部已读'));
  const fresh=await api('/fixture/change','POST');
  await click('确认全部已读');await wait(inbox().getByText(/已标记 \d+ 条科研动态/));
  const items=await api('/api/research/notices');
  assert.deepEqual(items.items.filter(n=>n.unread).map(n=>n.notice_id),[fresh.notice]);
  assert.equal((await api(before)).entries.length,desktop?1:0);
  await bell().click();await inbox().waitFor({state:'hidden'});
  await openSettings();
  await group.getByLabel('通知方式').selectOption('silent');
  await click('保存科研提醒');await wait(settings().getByText(/科研通知偏好已保存/));await closeSettings();
  assert.equal((await api(before)).settings.desktop,false);
  console.log('PASS N05 N07 N08 N12 N16 F11 inbox, feedback, keyboard, read snapshot, receipt, opt-out');
}

async function privateReminder() {
  const run=action=>api('/fixture/'+action,'POST');
  const group=settings().locator('form').filter({hasText:'科研动态提醒'});
  const choice=group.getByLabel('飞书主动推送');
  const configure=async()=>{
    await openSettings();
    await group.getByLabel('通知方式').selectOption('involved');
    await group.getByLabel(/温度补偿与仪器漂移/).check();
  };
  assert.ok((await run('bind-second')).connected);
  try {
    await configure();
    await wait(group.getByText(/只接收工作区 second 的动态/));
    assert.ok(await choice.isDisabled());
    await closeSettings();
    assert.ok((await run('bind-lab')).connected);
    await configure();
    await choice.check();
    await click('保存科研提醒');
    await wait(button('确认开启推送'));
    assert.ok(!(await api(before)).settings.feishu);
    assert.doesNotMatch(await group.innerText(),/ou_isolated|om_isolated|ou_bot/);
    await wait(group.getByText(/工作区 lab 的已绑定飞书私聊/));
    await screenshot('private-confirm');
    await click('确认开启推送');
    await wait(settings().getByText(/科研通知偏好已保存/));
    await closeSettings();
    assert.ok((await api(before)).settings.feishu);
    assert.deepEqual(await run('send-due'),{state:'idle',calls:0});
    const item=await run('change');
    // A live input/foreground lease can suppress a send until the next idle heartbeat.
    const start=Date.now();
    let receipt=await run('send-due');
    while (receipt.state==='idle' && Date.now()-start<52000) {
      assert.equal(receipt.calls,0);
      await new Promise(resolve=>setTimeout(resolve,700));
      receipt=await run('send-due');
    }
    assert.deepEqual(receipt,{state:'accepted',calls:1});
    assert.deepEqual(await run('send-due'),{state:'idle',calls:1});
    assert.ok((await api('/api/research/notices/'+encodeURIComponent(item.notice))).unread);
    assert.ok(!(await api('/api/research/autonomy')).enabled);
    await openSettings();
    await group.locator('summary').filter({hasText:'近期投递回执'}).click();
    await wait(group.getByText(/飞书.*渠道已接收/));
    await screenshot('private-receipt');
    await group.getByLabel('通知方式').selectOption('silent');
    await click('保存科研提醒');
    await wait(settings().getByText(/科研通知偏好已保存/));
    await closeSettings();
    await run('change');
    assert.deepEqual(await run('send-due'),{state:'idle',calls:1});
  } finally { await run('disconnect'); }
  console.log('PASS N10 N13 N14 F11 mismatch blocked, manual opt-in, one local test receipt, no repeat or automatic read, disabled');
}

async function convenience() {
  await click('跟踪新问题');
  await page.getByLabel('从现有记录选择问题').selectOption({index:1});
  assert.ok((await field('text').inputValue()).length>0);
  await click('开始跟踪');
  await wait(button('复查问题'));
  const existing=(await api(endpoint+'/questions')).items[0];
  assert.equal(existing.origin_refs.length,1);
  assert.equal(existing.revisit_when.type,'source_changed');
  await click('跟踪新问题');
  await fill('text','是否继续验证 B？');
  await field('rule').selectOption('paired_count');
  const groups=page.getByLabel('选择分组汇总');
  await groups.setInputFiles({name:'results.tsv',mimeType:'text/tab-separated-values',
    buffer:Buffer.from('组名\tA答对数\tB答对数\t样本数\t备注\t样本批次\t标签版本\n甲\t72\t60\t80\tPRIVATE_COLUMN\tS-12\tv1\n乙\t8\t10\t20\tPRIVATE_COLUMN\tS-12\tv1\n')});
  await wait(work(page).getByText(/已读入 2 组/));
  await fill('threshold','10');
  assert.equal(await field('sample').inputValue(),'');
  await click('沿用表中信息 · 批次 S-12，标签 v1');
  assert.equal(await field('version').inputValue(),'v1');
  await field('same').check();await field('disjoint').check();
  await setSize(390,810);await validWidth('paired');await screenshot('paired');
  const sent=page.waitForRequest(r=>r.url().includes('/questions') && r.method()==='POST');
  await click('开始跟踪');
  assert.ok(!(await sent).postData().includes('PRIVATE_COLUMN'));
  await wait(work(page).getByText(/现有汇总限定仅 B 答对 2 至 18 个/));
  const aud=work(page).locator('.rd-method-review');
  await aud.locator('summary').first().click();
  await click('按原件独立复算',aud);
  await wait(aud.getByText(/仅 B 答对 2 至 18 个/));
  await click('试用最小证据法',aud);
  await field('before',aud).selectOption('sample_details');
  await field('data_kind',aud).selectOption('simulation');
  assert.equal(await aud.locator('input:visible,textarea:visible').count(),0);
  await validWidth('method trial');await aud.scrollIntoViewIfNeeded();await screenshot('review-independent');
  await click('登记这次试用',aud);await wait(aud.getByText(/已登记核对方式/));
  await click('添加材料');
  assert.equal(await field('sample').inputValue(),'S-12');
  assert.equal(await field('label_version').inputValue(),'v1');
  await fill('count','2');
  assert.equal(await field('source').count(),0);
  await click('保存材料');
  await wait(work(page).getByText(/达不到 10 个的门槛/));
  if(!(await aud.evaluate(el=>el.open))) await aud.locator('summary').first().click();
  await click('锁定本次预测',aud);
  await wait(aud.getByText(/已锁定。等待/));
  await aud.locator('summary').filter({hasText:'本课题的方法验证范围'}).click();
  await wait(aud.getByText(/模拟 1/));
  assert.equal(await button('整理工作流草稿',aud).count(),0);
  console.log('PASS E11 independent check before reveal, trial opt-in, locked prediction, simulation excluded');
  const unchanged=await api(endpoint+'/continuation');
  await click('添加材料');
  await fill('count','16');
  await work(page).locator('summary').filter({hasText:'来源版本'}).first().click();
  await fill('source','独立核对表');await click('保存材料');
  await button('保存材料').waitFor({state:'hidden'});
  const leads=work(page).locator('.rd-discovery');
  await leads.locator('summary').first().click();
  await click('对照课题材料',leads);
  await wait(button('作为新问题跟踪',leads));
  await validWidth('D10 contrast');await leads.scrollIntoViewIfNeeded();await screenshot('new-leads');
  assert.ok(await leads.evaluate(el=>el.scrollHeight<=el.clientHeight+3),'lead actions stay in document flow');
  await click('作为新问题跟踪',leads);
  await wait(work(page).getByText(/已打开跟踪问题，未启动实验/));
  assert.equal((await api(endpoint+'/questions')).items[0].origin_refs.length,2);
  assert.deepEqual((await api(endpoint+'/continuation')).continuation,unchanged.continuation);
  console.log('PASS D10 E10 contrast to tracked question without experiment execution');
  await setSize(1140,860);
  await click('实验计划');
  assert.equal(await work(page).getByLabel('关联实验').inputValue(),config.experiment);
  await click('添加材料');await click('从表格选列');
  const readings=page.getByLabel('选择读数表');
  const file=values=>({name:'export.csv',mimeType:'text/csv',buffer:Buffer.from('value,other\n'+values.map(v=>v+',PRIVATE_COLUMN\n').join(''))});
  await readings.setInputFiles({name:'export.csv',mimeType:'text/csv',buffer:Buffer.from('value\n"12')});
  await wait(work(page).getByText(/引号不完整/));
  assert.equal(await readings.inputValue(),'');
  await readings.setInputFiles(file(['2','','3']));
  await wait(work(page).getByText(/将记录 3 个数值/));
  await click('保存材料');
  await wait(work(page).getByText(/读数缺失/));
  await readings.setInputFiles(file(Array.from({length:1000},(_,i)=>i)));
  await wait(work(page).getByText(/将记录 1000 个数值/));
  const upload=page.waitForRequest(r=>r.url().includes('/decision-inputs') && r.method()==='POST');
  await click('保存材料');
  assert.ok(!(await upload).postData().includes('PRIVATE_COLUMN'));
  await wait(work(page).getByText(/1000 个读数/));
  const row=(await api(endpoint+'/decision-inputs')).items.find(r=>r.source==='export.csv');
  assert.equal(row.batch.count,1000);assert.ok(!row.batch.values);
  assert.equal((await api(endpoint+'/decision-inputs/'+row.input_id)).batch.values[999],999);
  const block=work(page).locator('.rd-entry').filter({hasText:'1000 个读数'}).first();
  await click('查看原材料',block);
  const material=work(page).getByRole('region',{name:'原材料'});
  await wait(material.getByText(/1–12 \/ 1000/));
  await click('下一页读数',material);await wait(material.getByText(/13–24 \/ 1000/));
  assert.equal(await material.locator('.rd-values li').count(),12);
  await click('更正材料',material);
  await work(page).getByLabel('只改一个读数').check();
  await fill('previous_index','1000');await fill('replacement_value','-1.25');
  await wait(work(page).getByText(/原值 999/));await field('reason').selectOption('录入有误');
  await field('previous_index').scrollIntoViewIfNeeded();await screenshot('one-reading');
  await click('确认更正');
  await button('确认更正').waitFor({state:'hidden'});
  await wait(work(page).getByText(/材料已保存|原材料已变化/));
  const corrected=(await api(endpoint+'/decision-inputs')).items.find(r=>r.supersedes_id===row.input_id);
  assert.ok(corrected);
  const prior=(await api(endpoint+'/decision-inputs/'+row.input_id));
  const actual=(await api(endpoint+'/decision-inputs/'+corrected.input_id));
  assert.equal(prior.batch.values[999],999);assert.ok(prior.stale);
  assert.deepEqual(actual.batch.values,[...prior.batch.values.slice(0,-1),-1.25]);
  console.log('PASS UX B04 paged readings, one correction of 1000, 999 unchanged, original version intact');
  console.log('PASS UX Q01 Q06 Q07 existing hypothesis 0 text entries; mapped TSV; verified one count; 1000 readings from CSV, missing cell rejected, other column stays local');
}

async function reconnect() {
  const path=config.origin+'/api/research/projects/*/questions?*';
  const original=work(page);
  await page.route(path,route=>route.abort('internetdisconnected'),{times:1});
  await click('刷新研究记录');
  await wait(original.locator('.rd-error'));
  await click('刷新研究记录');
  await original.locator('.rd-error').waitFor({state:'hidden'});
  await page.locator('.rd-work[aria-busy="false"]').waitFor();
  let finish, initiated;
  const received=new Promise(res=>{initiated=res;});
  const late=new Promise(res=>{finish=res;});
  await page.route(path,async route=>{
    const response=await route.fetch();
    initiated();await late;
    await route.fulfill({response});
  },{times:1});
  await click('刷新研究记录');await received;
  await click('切换工作区');
  await wait(text('第二工作区'));
  const settled=page.waitForResponse(r=>r.url().includes('/questions?')&&r.status()===200);
  finish();await settled;
  await page.waitForFunction(()=>!document.querySelector('.studio-notices:not([hidden])'));
  assert.equal(await page.locator('.rd-work').count(),0);
  assert.doesNotMatch(await page.locator('body').innerText(),/校准|样本|数据复核/);
  await click('切换工作区');
  await wait(button('实验计划'));await click('实验计划');
  await wait(original.getByText(/1000 个读数/));
  await click('停止计划');await click('确认停止计划');
  await wait(original.getByText(/已更新计划状态/));
  assert.equal((await api(endpoint+'/continuation')).continuation.status,'stopped');
  console.log('PASS D02 D03 N15 disconnect retry, stale workspace response ignored, stop preserves usage');
  let release, ready;
  const started=new Promise(res=>{ready=res;});
  const paused=new Promise(res=>{release=res;});
  await page.route(path,async route=>{
    const response=await route.fetch();
    assert.equal(response.status(),200);
    assert.ok((await response.json()).items.length>0);
    ready();await paused;
    await route.fulfill({response});
  },{times:1});
  await click('刷新研究记录');await started;
  await click('切换账号');await wait(text('第二账号'));
  const latest=page.waitForResponse(r=>r.url().includes('/questions?')&&r.status()===200);
  release();await latest;
  assert.equal((await api('/api/auth/me')).user.user_id,'isolated-beta');
  assert.equal((await api('/api/research/notices')).items.length,0);
  assert.equal((await api('/api/research/autonomy')).entries.length,0);
  await openSettings();await wait(button('开启科研建议'));
  assert.equal(await page.locator('.rd-work').count(),0);
  assert.doesNotMatch(await page.locator('body').innerText(),/校准|样本|数据复核|独立核对/);
  console.log('PASS D02 N15 two authenticated accounts, delayed first response hidden, no inherited grants or usage');
}

async function firstQuestion() {
  await click('开启科研建议',settings());
  await wait(button('前往研究中心'));
  await click('前往研究中心');
  const form=page.getByRole('form',{name:'从一个问题开始'});
  const input=form.getByRole('textbox');
  await wait(input);
  assert.equal(await form.locator('input,textarea,select').count(),1);
  assert.equal(await button('创建课题并跟踪').isDisabled(),true);
  const title='同一批读数是否可以复现？';
  await input.fill(title);
  await screenshot('first-question');
  await input.press('Enter');
  await wait(page.getByRole('dialog',{name:'问题与判断'}));
  const center=await api('/api/research/center?workspace_id=lab');
  assert.equal(center.current_project.title,title);
  const root='/api/research/projects/'+center.current_project.research_id;
  assert.equal((await api(root+'/questions?workspace_id=lab')).items.length,1);
  assert.equal((await api(root+'/continuation?workspace_id=lab')).continuation,null);
  assert.equal((await api(root+'/experiments?workspace_id=lab')).experiments.length,0);
  assert.match(center.current_project.research_id,/^research-[a-f0-9]{32}$/);
  await page.waitForLoadState('networkidle');
  assert.equal(await page.getByText(/进度暂时无法读取/).count(),0);
  assert.equal(await button('整理论文为课题知识').count(),0);
  assert.equal((await api('/api/research/autonomy')).enabled,false);
  await wait(work(page).getByText(title,{exact:true}));
  assert.equal(await page.getByRole('dialog',{name:'问题与判断'}).getByRole('heading',{name:'问题与判断'}).count(),1);
  const panel=work(page);
  await wait(button('添加材料',panel));
  assert.equal(await button('采纳建议',panel).count(),0);
  assert.equal(await button('持续研究设置').count(),0);
  await screenshot('first-tracked');
  await setSize(390,810);
  await validWidth('first tracked');
  await screenshot('first-narrow');
  await click('添加材料',panel);
  await wait(button('保存材料',panel));
  assert.equal(await panel.locator('form input:visible:not([type=checkbox]), form textarea:visible, form select:visible').count(),1);
  await fill('value','3.2',panel);
  await validWidth('first material');
  await screenshot('first-material');
  const checkTargets=await panel.locator('label.rd-check:visible').evaluateAll(labels=>
    labels.map(label=>label.control?.type==='checkbox' ? label.getBoundingClientRect().height : 0));
  assert.ok(checkTargets.length && Math.min(...checkTargets)>=28,'the entire checkbox label should be easy to select');
  assert.ok(await button('保存材料',panel).evaluate(el=>{
    const bounds=el.getBoundingClientRect(), viewport=el.closest('.research-dialog-content').getBoundingClientRect();
    return bounds.bottom<=viewport.bottom && bounds.top>=viewport.top;
  }),'save action should fit on initial phone view');
  await click('保存材料',panel);
  await wait(panel.getByText(/材料已保存/));
  const inputs=await api(root+'/decision-inputs?workspace_id=lab');
  assert.equal(inputs.items.length,1);
  assert.match(inputs.items[0].source,/^手动记录/);
  await click('复查问题',panel);
  await wait(panel.getByText(/已按现有材料复查/));
  await wait(button('采纳建议',panel));
  assert.equal((await api('/api/research/autonomy')).enabled,false);
  await click('返回',page.getByRole('dialog',{name:'问题与判断'}));
  await wait(button('问题与判断'));
  assert.equal(await page.getByText('暂时没有明确的未决问题',{exact:true}).count(),0);
  await click('换色');
  await wait(page.locator('.studio-shell[data-tone=dark]'));
  await click('问题与判断');
  await wait(button('采纳建议',panel));
  await validWidth('tracked dark');
  await screenshot('first-dark');
  const budgets=page.getByRole('dialog',{name:'问题与判断'}).locator('summary').filter({hasText:'持续研究控制与预算'});
  await budgets.focus();
  await legibleText(budgets);
  await budgets.press('Enter');
  const section=budgets.locator('..');
  await wait(section.getByText('最多运行次数',{exact:true}));
  await legibleText(section.locator('h3:visible, p:visible, .research-budget-field > :is(span,small,input):visible'));
  await validWidth('dark budget controls');
  await budgets.evaluate(el=>el.scrollIntoView({block:'start'}));
  await screenshot('first-dark-budget');
  await budgets.press('Enter');
  assert.equal(await section.evaluate(el=>el.open),false);
  assert.equal((await api(root+'/continuation?workspace_id=lab')).continuation,null);
  console.log('PASS D02 E12 keyboard and contrast in dark continuation controls, no continuation started');
  console.log('PASS UX Q01 from empty workspace to first question and first observation, one short field each, no experiment or background request');
}

async function localOwner() {
  await page.goto(config.start);
  await openSettings();
  const read=()=>api('/api/research/autonomy');
  const initial=await read(), title='校准后还需哪些信息？';
  assert.ok(initial.capabilities.manual_desktop);
  assert.ok(!initial.capabilities.service && !initial.enabled && !initial.entries.length);
  await click('开启科研建议');
  await wait(button('前往研究中心'));
  await click('前往研究中心');
  const form=page.getByRole('form',{name:'从一个问题开始'});
  await form.getByRole('textbox').fill(title);
  await form.getByRole('textbox').press('Enter');
  await wait(page.getByRole('dialog',{name:'问题与判断'}));
  const project=(await api('/api/research/center?workspace_id=lab')).current_project.research_id;
  assert.equal((await api('/api/research/projects?workspace_id=lab')).projects[0].research_id,project);
  await wait(button('添加材料',work(page)));
  await click('自主研究设置',work(page));
  await wait(button('仅保存预览'));
  const group=settings();
  await group.getByLabel('研究频率').selectOption('low');
  const pick=group.getByLabel(new RegExp(title)).first();
  await wait(pick);
  await pick.check();
  await group.getByLabel('后台模型').selectOption('local/offline-smolvlm');
  await group.getByLabel('月费用上限').first().fill('0.1');
  const limits=group.locator('.rd-options').filter({hasText:'可用时段与用量限制'}).first();
  if (!await limits.evaluate(e=>e.open)) await limits.locator('summary').first().click();
  await group.getByLabel('允许开始').fill('00:00');
  await group.getByLabel('允许结束').fill('00:00');
  await group.getByLabel('单次输出 token').fill('48');
  await click('仅保存预览');
  await wait(group.getByText(/预览已保存/));
  assert.ok(!(await read()).enabled);
  await click('核对并启用');
  await wait(button('确认启用后台研究'));
  await screenshot('owner-confirm');
  await click('确认启用后台研究');
  await wait(button('暂停研究'));
  const ready=await read();
  assert.ok(ready.enabled && !ready.entries.length);
  assert.equal(ready.settings.projects[0].research_id,project);
  await closeSettings();
  const panel=work(page);
  await panel.locator('summary').filter({hasText:'更多操作'}).click();
  await click('修订条件',panel);
  await field('rule').selectOption('field_available');
  await click('保存新版本',panel);
  await wait(button('复查问题',panel));
  await click('添加材料',panel);
  await fill('source','本地台账',panel);
  await fill('value','LAB_APPROVED 12 samples',panel);
  await click('保存材料',panel);
  await wait(panel.getByText(/材料已保存/));
  console.log('PASS F01 Q01 fresh DesktopGate owner, opt-in from dialog, project selected, preview and permissions verified');
  // No test tick. The app scheduler must discover the grant and eligible input itself.
  const started=Date.now();
  // While the scheduler settles, issue the same reads as reopening settings,
  // the project picker and the bell. The native SQLite lifecycle must stay live.
  const parallelReads=(async()=>{
    if(process.env.RESEARCH_PARALLEL_READS!=='1') return;
    await new Promise(resolve=>setTimeout(resolve,21500));
    for(let i=0;i<46;i++){
      await Promise.all([read(),api('/api/research/notice-preferences'),
        api('/api/research/projects?workspace_id=lab'),api('/api/research/notices')]);
      await new Promise(resolve=>setTimeout(resolve,160));
    }
    console.log('PASS E12 46 rounds of four concurrent reads during scheduler settlement');
  })().then(()=>null,error=>error);
  let account=await read();
  while (!account.entries.some(e=>e.state==='settled') && Date.now()-started<67000) {
    await new Promise(resolve=>setTimeout(resolve,500));
    account=await read();
  }
  console.log('Scheduled receipt after',Date.now()-started,'ms',account.entries.map(e=>[e.state,e.tokens,e.reason]),account.blocked);
  assert.equal(account.entries.length,1);
  assert.equal(account.usage.requests,1);
  assert.equal(account.usage.in_flight,0);
  assert.equal(account.entries[0].tokens,account.usage.tokens);
  assert.ok(account.usage.tokens>0 && account.usage.spent_micros>0 && account.usage.spent_micros<=100000);
  await click('自主研究设置',panel);
  await wait(button('关闭后台研究'));
  await group.locator('summary').filter({hasText:'最近的请求与费用'}).click();
  await wait(group.getByText(/已结算/));
  await screenshot('owner-receipt');
  const failure=await parallelReads;
  if(failure) throw failure;
  await click('关闭后台研究',group);
  await wait(group.getByText(/已关闭后台研究/));
  const closed=await read();
  assert.ok(!closed.enabled && closed.entries.length===1);
  assert.equal((await api('/api/research/notice-preferences')).settings.desktop,false);
  console.log('PASS F07 F12 real owner scheduler, single local receipt and disabled',account.usage.tokens,account.usage.spent_micros);
}

async function flow() {
  const go = async label=>click(label);
  const sid=async()=>(await api('/fixture/flow','POST')).sessions[0];
  await page.goto(config.start);
  const dialog=page.getByRole('dialog',{name:'目标模式',exact:true});
  const goal=async()=>(await api('/api/sessions/'+initial.id+'/goal?workspace_id=lab')).goal;
  let initial,project,ex;
  if (!config.reopened) {
    assert.equal((await api('/fixture/flow','POST')).sessions.length,0);
    await openSettings();await go('开启科研建议');await wait(button('仅保存预览'));await closeSettings();
    await go('新建对话');
    const mode=page.getByRole('switch',{name:'目标模式',exact:true,disabled:false});
    // The switch is disabled until the initial session GET resolves.
    await mode.waitFor({state:'visible'});
    await mode.focus();
    assert.ok(await mode.evaluate(el=>el===document.activeElement));
    await page.keyboard.press('Space');
    assert.equal(await mode.isChecked(),true);
    await page.getByLabel('聊天输入').fill('比较温度补偿实验中，仪器校准后漂移能否保持在 3 nm 以内。');
    await go('发送');
    await wait(button('查看目标状态'));
    initial=await sid();
    assert.equal(initial.count,1);assert.ok(initial.goal_id);assert.ok(!initial.research_id);
    // Trigger the same deterministic scans as the service. No fake candidates,
    // chat messages, project bindings or SQL fixtures.
    for (const action of ['reconcile','attribution/run','topics/run']) {
      const res=await context.request.post(config.origin+'/api/research/'+action+'?workspace_id=lab',{data:{}});
      assert.equal(res.status(),200,action);
      const data=await res.json();assert.equal(data.status,'completed');
      if(action==='topics/run') assert.equal(data.report.candidate_created_count,1);
    }
    assert.equal((await api('/api/research/projects')).count,0);
    await go('打开研究中心');
    const candidate=page.getByRole('button',{name:/温度补偿实验中/}).first();
    await wait(candidate);await screenshot('flow-candidate');await candidate.click();
    await go('确认为正式课题');
    const confirmed=page.waitForResponse(r=>r.url().includes('/confirm')&&r.request().method()==='POST');
    await go('确认继续');
    const added=await (await confirmed).json();
    assert.deepEqual(added.bound_session_ids,[initial.id]);
    project=added.project.research_id;
    assert.equal((await sid()).research_id,project);
    assert.equal((await goal()).research_id,project);
    console.log('PASS D01 session bootstrap, from-chat objective, topic discovery, explicit confirmation binds session to project');
    const endpoint='/api/research/projects/'+project;
    await go('课题假说');
    await go('新增假说');
    await page.getByLabel('假说陈述（必填）').fill('温度补偿能降低漂移');
    await go('创建草案');
    await go('批准');
    await wait(button('撤回'));
    await go('课题实验');
    await go('新建实验记录');
    const hy=page.getByLabel('已批准假说');
    assert.ok(await hy.inputValue(),'select the only approved hypothesis');
    assert.equal(await page.getByLabel('实验名称').getAttribute('placeholder'),'验证 · 温度补偿能降低漂移');
    await screenshot('flow-experiment');
    await go('仅创建实验记录');
    await wait(page.getByText(/实验记录已创建/));
    ex=(await api(endpoint+'/experiments')).experiments[0];
    assert.equal(ex.title,'验证 · 温度补偿能降低漂移');
    await go('打开对话');
    await go('查看目标状态');
    await click('关联已有实验',dialog);
    assert.equal(await dialog.getByLabel('本课题的实验').inputValue(),ex.experiment_id);
    await click('确认关联',dialog);
    await wait(dialog.getByText(/已关联，尚未写入/));
    assert.equal((await goal()).experiment.experiment_id,ex.experiment_id);
    console.log('PASS D01 confirmed hypothesis, created experiment without dispatch, linked Goal');
    await screenshot('flow-lab');
    await click('等待实验数据',dialog);
    await click('补充重复读数',dialog);
    assert.equal(await dialog.getByLabel('等待哪些数据').inputValue(),'补充重复读数');
    await click('取消设置',dialog);
  } else {
    initial=await sid();project=initial.research_id;
    assert.ok(project && initial.goal_id);
    ex=(await api('/api/research/projects/'+project+'/experiments')).experiments[0];
    assert.equal((await goal()).experiment.experiment_id,ex.experiment_id);
  }
  const endpoint='/api/research/projects/'+project;
  const batchForm=dialog.locator('form.goal-entry');
  const lab=work(dialog);
  const record=async (name,values,prior,correction=false)=>{
    if (!correction) await click('记录批次',dialog);
    if (!prior) {
      for (const [key,value] of Object.entries({指标:'漂移量',单位:'nm',实验条件:'25°C','方法（可选）':'仪器03',最少重复次数:'3',均值阈值:'3'}))
        await batchForm.getByLabel(key,{exact:true}).fill(value);
    } else {
      if (!correction) await batchForm.getByLabel(/对照基线/).selectOption(prior);
      else {
        await batchForm.getByLabel('更正原因').selectOption('补全读数');
        assert.equal(await batchForm.getByLabel(/对照基线/).inputValue(),prior);
      }
      assert.equal(await batchForm.getByLabel('方法（可选）').inputValue(),'仪器03');
      assert.equal(await batchForm.getByLabel('均值阈值').inputValue(),'3');
    }
    assert.equal(await batchForm.locator('textarea').count(),0);
    if (!prior) {
      for (const [i,x] of values.entries()) await batchForm.getByLabel('读数 '+(i+1),{exact:true}).fill(String(x));
      await click('预览并核对',batchForm);
      await wait(button('仅保存记录',batchForm));
      assert.equal((await goal()).batches?.length||0,0);
      await click('返回修改',batchForm);
      await click('导入 CSV / TSV',batchForm);
      await click('切换为手动填写',batchForm);
      assert.equal(await batchForm.getByLabel('读数 1',{exact:true}).inputValue(),String(values[0]));
      await screenshot('flow-numbers');
      for (let i=0;i<3;i++) await click('增加一个读数',batchForm);
      assert.equal(await batchForm.locator('input[name=reading]').count(),6);
      assert.equal(await button('增加一个读数',batchForm).count(),0);
      console.log('PASS UX D01 wait shortcut, short numeric inputs, preview and file switch preserve draft; at most 6 cells');
    }
    await click('导入 CSV / TSV',batchForm);
    const csv=prior?'读取序号,漂移量\n'+values.map((v,i)=>'PRIVATE_COLUMN_'+i+','+v+'\n').join(''):'漂移量\n'+values.join('\n')+'\n';
    await batchForm.locator('input[type=file]').setInputFiles({name:name+'.csv',mimeType:'text/csv',buffer:Buffer.from(csv)});
    await wait(batchForm.getByLabel('读数列名'));
    assert.equal(await batchForm.getByLabel('读数列名').inputValue(),'漂移量');
    if(!prior) await screenshot('flow-file');
    const n=(await goal()).batches?.length || 0;
    await click('预览并核对',batchForm);
    await wait(button('仅保存记录',batchForm));
    assert.equal((await goal()).batches?.length || 0,n);
    await click('仅保存记录',batchForm);
    await wait(dialog.getByText(/已保存，目标按当前状态处理/));
    const batches=(await goal()).batches;
    assert.equal(batches.length,n+1);
    const row=batches[n];
    assert.equal(row.label,name);
    assert.deepEqual(row.values,values);
    if (prior) assert.equal(!!row.sha256,false);
    else assert.match(row.sha256,/^[a-f0-9]{64}$/);
    return row;
  };
  async function openLab() {
    await dialog.locator('summary').filter({hasText:'问题、实验计划与科研建议'}).click();
    await click('实验计划',dialog);
  }
  let base,first,a4;
  const chooseSource=async (source,role)=>{
    await click('添加材料',lab);
    const notebook=field('notebook',lab);
    const option=notebook.locator('option').filter({hasText:source}).first();
    await notebook.selectOption(await option.getAttribute('value'));
    await field('role',lab).selectOption(role);
    if(role==='observation') assert.ok(await field('baseline',lab).inputValue());
    if(role==='independent') await field('independent',lab).check();
    await click('保存材料',lab);
    await wait(lab.getByText(/材料已保存/));
  };
  async function judge(want,names=[]) {
    for(const name of names) await lab.locator('.rd-entry').filter({hasText:name}).first().getByRole('checkbox').check();
    const res=page.waitForResponse(r=>r.url().includes('/route-decisions/preview')&&r.request().method()==='POST');
    await click('预览判断',lab);
    const result=await (await res).json();
    assert.equal(result.decision?.action,want,JSON.stringify(result).slice(0,500));
    await click('保存本次判断',lab);
    await wait(lab.getByText(/已保存判断/));
    assert.equal((await api(endpoint+'/route-decisions')).items[0].action,want);
    return result.decision;
  }
  if (!config.reopened) {
    base=await record('校准基线',[9,10,11]);
    first=await record('首批',[1],base.id);
    await click('保存实验快照',dialog);
    await click('确认保存快照',dialog);
    await wait(dialog.getByText(/快照已保存/));
    await openLab();
    await click('登记计划',lab);
    for (const [key,value] of Object.entries({metric:'漂移量',unit:'nm',method:'仪器03',conditions:'25°C',threshold:'3',repeats:'3'}))
      assert.equal(await field(key,lab).inputValue(),value,key);
    await click('预览计划',lab);
    await click('确认保存计划',lab);
    await wait(lab.getByText(/已确认计划/));
    const saved=await api(endpoint+'/research-plans');
    assert.equal(saved.plan.prospective,false);
    assert.equal(saved.plan.experiment_id,ex.experiment_id);
    assert.equal(saved.plan.hypothesis_revision,1);
    await chooseSource('已保存 · 校准基线','baseline');
    await chooseSource('当前目标 · 首批','observation');
    a4=await judge('REQUEST_INPUT');
    assert.match(a4.summary,/已有 1 次，最低 3 次/);
    await lab.locator('.rd-judgment').first().scrollIntoViewIfNeeded();await screenshot('flow-A04');
    console.log('PASS D01 CSV upload, column privacy, immutable Goal snapshot, prefilled plan, baseline and A04');
    await click('返回',dialog);
    if (process.env.RESEARCH_RESTART==='1') {
      assert.ok((await api('/fixture/restart','POST')).restarting);
      console.log('Exiting first client and server',config.pid,process.pid);
      return;
    }
    await page.reload();
  } else {
    [base,first]=(await goal()).batches;
    assert.deepEqual(base.values,[9,10,11]);assert.deepEqual(first.values,[1]);
    a4=(await api(endpoint+'/route-decisions')).items[0];
    assert.equal(a4.action,'REQUEST_INPUT');
    assert.equal((await api('/api/research/autonomy')).enabled,false);
    assert.equal((await api('/fixture/flow','POST')).runs,0);
    console.log('PASS D03 fresh backend and client recovered persisted A04',config.pid,process.pid);
  }
  await go('查看目标状态');await openLab();
  await wait(lab.getByText(/已有 1 次，最低 3 次/));
  await click(first.label,dialog);
  await click('更正这批数据',dialog);
  const updated=await record('首批（更正）',[1,2,3],base.id,true);
  assert.equal(updated.supersedes_id,first.id);
  assert.equal(updated.delta,-8);
  await click('刷新研究记录',lab);
  await wait(lab.getByText(/原材料已变化|原始批次已更正|待复核|需复核|已失效/));
  await chooseSource('当前目标 · 首批（更正）','observation');
  const a1=await judge('VERIFY');
  assert.equal(a1.observation.mean,2);assert.equal(a1.observation.delta,-8);
  const independent=await record('独立核对',[2,2,2],base.id);
  assert.notEqual(independent.id,updated.id);
  await click('刷新研究记录',lab);
  await lab.locator('[aria-busy=true]').first().waitFor({state:'hidden'});
  await chooseSource('当前目标 · 独立核对','independent');
  const conclusion=await judge('CONCLUDE',['首批（更正）','独立核对']);
  await click('采纳建议',lab);await click('确认采纳建议',lab);
  await wait(lab.getByText(/复核已记录/));
  await lab.locator('.rd-judgment').first().scrollIntoViewIfNeeded();await screenshot('flow-conclude');
  const after=await api('/fixture/flow','POST');
  assert.equal(after.runs,0);
  assert.equal(after.sessions.length,1);
  assert.equal(after.sessions[0].research_id,project);
  const decisions=(await api(endpoint+'/route-decisions')).items;
  assert.deepEqual(decisions.map(d=>[d.kind,d.action]),[
    ['review','CONCLUDE'],['evaluate',conclusion.action],['evaluate',a1.action],['invalidate','REVIEW'],['evaluate',a4.action]]);
  assert.equal(decisions[0].review.action,'accept');
  assert.equal(decisions[0].supersedes_id,decisions[1].decision_id);
  const facts=(await api(endpoint+'/decision-inputs')).items;
  assert.deepEqual(facts.filter(m=>m.stale).map(m=>m.source),['首批']);
  assert.deepEqual(after.files,[base.sha256+'.csv']);
  const raw=await context.request.get(config.origin+'/api/sessions/'+initial.id+'/goal/'+initial.goal_id+'/batches/'+base.id+'/original?workspace_id=lab');
  assert.equal(raw.status(),200);
  assert.equal((await raw.body()).toString(),'漂移量\n9\n10\n11\n');
  assert.ok(!issues.some(([status,path])=>!path.endsWith('/wiki/job') || status!==400));
  console.log('PASS D01 re-open, correction supersedes original, A01, independent sample, accepted, no workflow runs',after.files);
  const currentGoal=await goal();
  console.log('Goal before hand-off',currentGoal.status, 'experiment',ex.status);
  if (await button('暂停目标',dialog).isVisible()) {
    await click('暂停目标',dialog);
    await wait(button('继续目标',dialog));
  }
  await wait(button('完成原实验…',lab));await click('完成原实验…',lab);
  await click('确认冻结并复查',lab);
  await wait(lab.getByText(/原实验已冻结/));
  let review=await api(endpoint+'/execution');
  console.log('Execution status',review.reason,review.offers[0]?.state,review.offers[0]?.waiting);
  assert.equal(review.offers[0]?.state,'waiting_goal');
  await click('交给当前计划',lab);
  const approve=button('同意并执行本次',lab);
  await wait(approve);
  const notice=await api('/api/research/notices/'+review.offers[0].notice_id);
  assert.equal(notice.original_channel,'research_execution');
  assert.equal(notice.pending,true);
  assert.equal((await api('/fixture/flow','POST')).runs,0);
  await setSize(390,810);
  await page.evaluate(()=>window.addEventListener('tcode:research-changed',e=>{
    if(e.detail.kind==='execution') window.lastConsentChange=e.detail;
  }));
  await click('暂缓',lab);await wait(button('重新查看待办',lab));
  assert.equal((await api('/fixture/flow','POST')).runs,0);
  await click('重新查看待办',lab);await wait(approve);
  const card=lab.locator('.rd-execute');
  const actions=config.origin+'/**/execution/actions*';
  // Another owner tab defers this exact revision before our approval reaches the server.
  let peerStatus;
  await page.route(actions, async route=>{
    const body=route.request().postDataJSON();
    const r=await route.fetch({postData:{...body,action:'defer',operation_id:'tab-'+body.operation_id}});
    peerStatus=r.status();
    await route.continue();
  },{times:1});
  const stale=page.waitForResponse(r=>r.url().includes('/execution/actions'));
  await approve.click();
  assert.equal((await stale).status(),409);
  assert.equal(peerStatus,200);
  await wait(card.getByRole('alert'));
  assert.equal(await approve.isEnabled(),false);
  await click('重新核对',card);
  await wait(button('重新查看待办',card));
  assert.equal((await api('/fixture/flow','POST')).runs,0);
  await click('重新查看待办',card);await wait(approve);
  console.log('PASS D03 E05 stale consent blocked, synchronized to the other tab without dispatch');
  assert.equal(await card.locator('input,textarea').count(),0);
  await validWidth('approval');
  await wait(card.locator('.rd-consent button.rd-primary:enabled'));
  await approve.focus();
  const refreshed=page.waitForResponse(r=>r.url().includes('/execution?')&&r.request().method()==='GET');
  await page.evaluate(()=>{
    const peer=new BroadcastChannel('tcode:research-changed');
    peer.postMessage(window.lastConsentChange);
    peer.close();
  });
  assert.equal((await refreshed).status(),200);
  await screenshot('execution-approval');
  const batchButtons=await dialog.locator('.goal-batches .goal-disclose:visible').evaluateAll(nodes=>
    nodes.map(el=>Math.min(el.getBoundingClientRect().height,el.getBoundingClientRect().width)));
  assert.ok(batchButtons.length && Math.min(...batchButtons)>=28,'batch target '+Math.min(...batchButtons));
  console.log('PASS E08 E12 original readings remain accessible from the narrow approval view');
  assert.equal(await approve.evaluate(node=>node===document.activeElement&&!node.disabled),true);
  // Lose just the acknowledgement. A slow in-flight approval must not accept a second Enter.
  let confirm, release;
  const completed=new Promise(resolve=>{confirm=resolve;});
  const drop=new Promise(resolve=>{release=resolve;});
  await page.route(actions,async route=>{
    const r=await route.fetch();
    confirm(r.status());
    await drop;
    await route.abort('internetdisconnected');
  },{times:1});
  await page.keyboard.press('Enter');
  try {
    assert.equal(await completed,200);
    await wait(card.getByText(/正在核对原记录/));
    assert.equal(await approve.isEnabled(),false);
    await page.keyboard.press('Enter');
    assert.equal((await api('/fixture/flow','POST')).runs,1);
  } finally { release(); }
  await wait(card.getByRole('alert'));
  await click('重新核对',card);
  await wait(button('下载复核报告',lab));
  console.log('PASS D03 E05 E12 slow consent and lost response, refresh resolved the original operation');
  review=await api(endpoint+'/execution');
  const received=review.offers[0];
  assert.equal(received.state,'settled');
  assert.equal(received.result.actual.runs,1);assert.equal(received.result.actual.requests,0);
  assert.equal(received.result.results.observation.delta,-8);
  assert.equal((await api('/fixture/flow','POST')).runs,1);
  const child=(await api(endpoint+'/experiments')).experiments.find(e=>e.experiment_id===received.experiment_id);
  assert.equal(child.workflow_run_id,received.run_id);assert.equal(child.status,'completed');
  await validWidth('result');await screenshot('execution-result');
  await captureNextDownload();
  const file=page.waitForResponse(r=>r.url().includes('/experiments/'+child.experiment_id+'/outputs/0?'));
  await click('下载复核报告',lab);
  assert.equal((await file).status(),200);
  await page.waitForFunction(()=>!!window.reviewBytes);
  const bytes=Buffer.from(await page.evaluate(()=>window.reviewBytes));
  assert.equal(require('node:crypto').createHash('sha256').update(bytes).digest('hex'),received.result.artifact.sha256);
  assert.deepEqual(JSON.parse(bytes).results,received.result.results);
  console.log('PASS E03 downloaded original report with independently verified SHA-256');
  await page.reload();await go('查看目标状态');await openLab();
  await wait(button('下载复核报告',lab));
  assert.equal((await api('/fixture/flow','POST')).runs,1);
  console.log('PASS D01 E01 E02 E03 E04 E12 explicit handoff, deferred, keyboard approval, real local stage and receipt after reopen');
  await click('返回',dialog);
  await openSettings();
  const permission=settings().locator('section[aria-label="课题执行权限"]').first();
  await wait(button('确认后执行',permission));
  await permission.locator('summary').filter({hasText:'执行记录与对账'}).click();
  await wait(permission.getByText(/本地受理 1 次/));
  await wait(permission.getByText(received.run_id,{exact:true}));
  await validWidth('audit history');
  await permission.getByText(received.run_id,{exact:true}).scrollIntoViewIfNeeded();
  await screenshot('execution-audit');
  await captureNextDownload();await click('导出对账摘要',permission);
  await page.waitForFunction(()=>!!window.reviewBytes);
  const audit=JSON.parse(Buffer.from(await page.evaluate(()=>window.reviewBytes)).toString());
  assert.equal(audit.dispatch.recent[0].run_id,received.run_id);
  assert.equal(audit.dispatch.recent[0].decision_id,received.decision_id);
  assert.deepEqual(audit.dispatch.errors,{});
  assert.equal(audit.mode,'ask');
  assert.equal(audit.account.usage.requests||0,0);
  const recent=await api(endpoint+'/execution/audit?run_id='+encodeURIComponent(received.run_id));
  assert.deepEqual(recent.dispatch.recent,audit.dispatch.recent);
  const item=recent.dispatch.recent[0];
  assert.equal(item.notice_id,received.notice_id);
  assert.equal(item.experiment_id,child.experiment_id);
  assert.equal(item.mode,'once');
  assert.equal(item.accepted,true);
  assert.equal(item.operation_id,received.dispatch_id);
  const timeline=(await api(endpoint+'/route-decisions')).items;
  assert.ok(timeline.some(d=>d.decision_id===item.decision_id));
  saveReceipt('execution-trace',{
    origin:{experiment_id:ex.experiment_id,baseline_sha256:base.sha256,rows:base.values.length},
    plan_revision:received.plan_revision,limits:received.limits,generation:received.generation,
    timeline:timeline.slice().reverse().map(({decision_id,revision,kind,action,supersedes_id,quality,input_ids,review})=>
      ({decision_id,revision,kind,action,supersedes_id,quality,input_ids,review:review?.action})),
    sources:received.inputs,notice_channel:notice.original_channel,consent:received.offer_id,
    before_approval:0,stale_status:409,after_approval:1,after_reload:1,actual:received.result.actual,
    report_sha256:received.result.artifact.sha256,results:JSON.parse(bytes).results,
    receipt:item,errors:recent.dispatch.errors,
  });
  await click('仅建议',permission);
  await wait(permission.getByText(/只保留建议/));
  assert.equal((await api(endpoint+'/execution')).preference.mode,'suggest');
  await click('确认后执行',permission);
  await wait(permission.getByText(/默认先发待办/));
  assert.equal((await api(endpoint+'/execution')).preference.mode,'ask');
  assert.equal((await api('/fixture/flow','POST')).runs,1);
  console.log('PASS R6 E03 E07 audit and preference changes never replay a prior action');

}

async function historyReview() {
  const caption='主动回顾历史，发现新问题';
  const live=process.env.RESEARCH_HISTORY_LIVE;
  const scope=()=>page.locator('.rh-review:visible').first();
  const root=endpoint+'/history-review';
  const count=Number(process.env.RESEARCH_HISTORY_COUNT || 0);
  if(count){
    assert.equal((await api('/fixture/seed-'+(count===1?'one':'many'),'POST')).count,count);
  }
  await openSettings();await click('开启科研建议');await wait(button('仅保存预览'));
  const group=settings();
  await group.getByLabel('研究频率').selectOption('normal');
  await group.getByLabel(/温度补偿与仪器漂移/).first().check();
  await group.getByLabel('后台模型').selectOption('local/offline-smolvlm');
  const limits=group.locator('.rd-options').filter({hasText:'可用时段与用量限制'}).first();
  if (!await limits.evaluate(e=>e.open)) await limits.locator('summary').first().click();
  await group.getByLabel('允许开始').fill('00:00');
  await group.getByLabel('允许结束').fill('00:00');
  const check=group.getByRole('checkbox',{name:caption});
  assert.equal(await check.isChecked(),false);
  assert.equal((await api(root)).enabled,false);
  await check.check();await wait(group.locator('.rh-scope'));
  assert.equal(await group.locator('.rh-scope input[required],.rh-scope textarea').count(),0);
  await click('核对并启用');await wait(button('确认启用后台研究'));
  assert.equal((await api(root)).enabled,false);
  await click('确认启用后台研究');
  await wait(button('关闭历史回顾',group));
  assert.ok((await api(root)).enabled);
  await click('关闭历史回顾',group);
  await wait(group.getByText(/已关闭此课题/));
  assert.equal((await api(root)).enabled,false);
  await closeSettings();
  if(live) {
    await api(live==='model'?'/fixture/seed-model':'/fixture/seed-history','POST');
    const before=await api('/api/research/autonomy');
    assert.equal(before.entries.length,0);
    assert.equal((await api(root)).enabled,false);
  }
  await click('刷新研究记录');await wait(button(caption,scope()));
  await button(caption,scope()).focus();await page.keyboard.press('Enter');
  await wait(button('确认开启',scope()));
  await setSize(390,810);await validWidth('scope');
  const panel=scope().locator('.rd-confirm');
  await panel.scrollIntoViewIfNeeded();await screenshot('history-scope-'+count);
  await wait(panel.getByText(/仅限课题.*温度补偿与仪器漂移/));
  await wait(scope().getByText(/127\.0\.0\.1/));
  assert.equal(await scope().locator('input[required],textarea,form').count(),0);
  await click('确认开启',scope());
  await wait(scope().locator('summary').filter({hasText:'历史回顾'}));
  const active=(await api('/api/research/autonomy'));
  assert.equal(active.history.length,1);
  assert.ok(active.history[0].grant_revision);
  const reminders=await api('/api/research/notice-preferences');
  assert.deepEqual(reminders.history_projects,[]);
  assert.equal(reminders.settings.desktop,false);
  assert.equal(reminders.settings.feishu,false);
  if(live!=='model'){
    assert.equal(active.entries.length,0);
    await wait(page.getByLabel('本课题后台研究').getByText(/有合适的材料才调用模型/));
  }
  console.log('PASS H37 no new required input, two keyboard/click steps, project size',count);
  if(count)return;
  if(!live && !desktop) {
    // Display-only states on the empty test account. Restore the real API
    // before exercising discovery, notices, adoption or revocation.
    const original=await api(root);
    const match=url=>url.pathname===root;
    for(const [reason,headline,explanation] of [
      ['not_testable','依据不足','缺少可核对的依据'],
      ['insufficient','依据不足','不足以提出可核对的问题'],
      ['indistinguishable','依据不足','不能区分两种解释'],
      ['confounded','部分记录暂时无法比较','缺少可比的记录或明细'],
      ['invalid_output','有模型回复无法核验','模型回复无法核验，已跳过'],
    ]) {
      await page.route(match,route=>route.request().method()==='GET'
        ? route.fulfill({json:{...original,status:'exhausted',scanned:4,excluded:0,remaining:0,
            next_check:null,reasons:{[reason]:1},items:[]}})
        : route.continue());
      try {
        await page.reload();
        const heading=scope().locator('summary').filter({hasText:headline}).first();
        await wait(heading);
        if(!await heading.evaluate(el=>el.parentElement.open))await heading.click();
        await wait(scope().locator('.rh-progress').getByText(explanation));
        await validWidth('history reason '+reason);
        assert.equal(await scope().locator('form,input,textarea').count(),0);
        if(reason==='not_testable')await screenshot('history-uncertain');
      } finally {
        await page.unroute(match);
      }
    }
    await page.reload();await wait(scope().locator('summary').filter({hasText:'历史回顾'}).first());
    assert.deepEqual((await api(root)).reasons,original.reasons);
    console.log('PASS history progress labels distinguish untestable, unavailable and malformed results without inputs');
  }
  if(live==='model'){
    const header=scope().locator('summary').filter({hasText:'历史回顾'}).first();
    await header.click();
    // Match the settled receipt only. The adjacent reservation also contains a token amount.
    const usage=scope().locator('.rh-progress p').filter({hasText:/^最近一次模型核对\s*[1-9][0-9]* token$/});
    const checking=scope().locator('.rh-progress').getByText(/最近一次模型核对.*已提交，等待回执/);
    await usage.or(checking).first().waitFor({state:'visible',timeout:98000});
    if(await checking.isVisible()) {
      assert.match(await header.innerText(),/正在核对资料/);
      const progress=await scope().innerText();
      assert.doesNotMatch(progress,/本轮回顾完成|没有发现值得提醒|最早下次检查/);
      assert.match(progress,/本次暂留 [1-9][0-9]* token/);
      await checking.scrollIntoViewIfNeeded();
      await screenshot('history-inflight');
      console.log('PASS H37 H39 H44 W14 live model shown in progress, no premature empty result or lease countdown');
    }
    await usage.waitFor({state:'visible',timeout:98000});
    assert.doesNotMatch(await scope().innerText(),/本次暂留/);
    const state=await api(root), ledger=await api('/api/research/autonomy');
    assert.equal(ledger.entries.length,1);
    const receipt=ledger.entries[0];
    assert.equal(receipt.state,'settled');
    assert.equal(receipt.tokens,state.latest_usage.tokens);
    assert.equal(receipt.request_id,state.latest_usage.request_id);
    const left=ledger.project_usage.find(p=>p.research_id===state.budget.research_id).remaining;
    assert.deepEqual(left,state.budget.remaining);
    await wait(page.getByText('今日还可用 '+left.rounds+' 轮、'+left.requests+' 次请求、'+left.tokens+' token',{exact:false}));
    if(state.reasons?.invalid_output) {
      assert.equal(state.items.length,0);
      await wait(scope().locator('.rh-progress').getByText(/模型回复无法核验/));
      await wait(header.getByText(/模型回复无法核验/));
    }
    await usage.scrollIntoViewIfNeeded();
    await validWidth('live history review');
    await screenshot('history-local-receipt');
    saveReceipt('history-local-usage',{request:receipt.request_id,state:receipt.state,tokens:receipt.tokens,
      remaining:left,coverage:state.coverage,reasons:state.reasons,proposals:state.items.length});
    console.log('PASS H44 W07 W12 authorized background model without manual analyze',receipt.request_id,
      receipt.tokens,JSON.stringify(state.reasons),state.items.length);
    return;
  }
  if(live) {
    await button('查看问题与依据',scope()).waitFor({state:'visible',timeout:41000});
    console.log('PASS H16 H44 W07 W12 old materials, no analyze endpoint or manual refresh');
  } else {
    await api('/fixture/seed-history','POST');
    await api('/fixture/analyze','POST');
  }
  const list=await api(root);
  assert.equal(list.items.length,1,JSON.stringify(list));
  const {question,finding_id:key}=list.items[0];
  // Leave the same project mounted. The existing completion hint should
  // bring the suggestion into view without a click, reload or a new timer.
  await button('查看问题与依据',scope()).waitFor({state:'visible',timeout:41000});
  assert.equal((await api('/api/research/autonomy')).entries.length,0);
  console.log('PASS H38 W13 active project received the comparison without refresh or another request');
  await page.reload();await wait(button('查看问题与依据',scope()));
  await click('换色');
  const trigger=button('查看问题与依据',scope());
  await validWidth('one history lead');
  const brief=await scope().ariaSnapshot();
  assert.ok(brief.includes('button "查看问题与依据"') && brief.includes('heading "'+question+'"'));
  assert.equal(await scope().locator('[role=status][aria-live=polite]').count(),1);
  await wait(text(question,scope()));await trigger.scrollIntoViewIfNeeded();await screenshot('history-narrow');
  await trigger.focus();await page.keyboard.press('Enter');
  await wait(button('跟踪',scope()));await wait(text(question,scope()));
  assert.equal(await scope().locator('h3').evaluate(el=>document.activeElement===el),true);
  assert.equal(await scope().locator('details[open]').count(),0);
  const folded=await scope().ariaSnapshot();
  assert.ok(folded.includes('button "跟踪"') && folded.includes('两种可能的解释'));
  assert.ok(!folded.includes('原件版本'));
  await scope().locator('summary').filter({hasText:'两种可能'}).click();
  await wait(scope().getByText(/何时停止判断/));
  assert.equal(await scope().locator('textarea,input[required]').count(),0);
  await scope().locator('summary').filter({hasText:'依据与反例'}).click();
  await wait(scope().getByText(/回顾两次评测时发现/));
  await scope().locator('.rh-cite button').first().click();
  await wait(scope().locator('blockquote'));await validWidth('evidence');
  const expanded=await scope().ariaSnapshot();
  assert.ok(expanded.includes('原件版本') && expanded.includes('R1') && expanded.includes('[expanded]'));
  saveReceipt('history-accessibility',{brief,folded,expanded});
  const detail=await api(root+'/'+key);
  saveReceipt('history-trajectory',{coverage:list.coverage,checked:list.scanned,reasons:list.reasons,
    excluded:list.excluded,question,key,via:detail.via,verified:detail.scientific_status,
    evidence:detail.sources,alternatives:detail.alternatives,unknowns:detail.unknowns,next:detail.minimum_check,
    stop:detail.stop_when,request:detail.request_id,model_calls:0,history:live?'scheduled':'fixture'});
  console.log('PASS H38 accessible name, heading, folded text and expanded source in Chromium accessibility tree');
  await screenshot('history-sources');
  await page.keyboard.press('Escape');await scope().locator('blockquote').waitFor({state:'hidden'});
  await page.keyboard.press('Escape');await wait(trigger);
  assert.ok(await trigger.evaluate(el=>el===document.activeElement));
  await setSize(1140,860);
  await click('跟踪新问题');
  await fill('text','暂未提交的草稿');
  await openInbox();
  const card=inbox().locator('.rd-notice').last();await wait(card);await card.click();
  const linked=inbox().getByRole('region',{name:'历史回顾'});
  await wait(text(question,linked));await validWidth('inline detail');await screenshot('history-bell');
  assert.equal(await page.getByRole('dialog',{name:'查看科研动态'}).count(),0);
  assert.equal(await field('text').inputValue(),'暂未提交的草稿');
  await click('稍后',linked);await click('下周',linked);await wait(button('撤销',linked));
  assert.equal((await api(root+'/'+key)).state,'snoozed');
  await click('撤销',linked);await wait(button('跟踪',linked));
  await click('返回动态',inbox());await linked.waitFor({state:'hidden'});
  assert.equal(await field('text').inputValue(),'暂未提交的草稿');
  console.log('PASS H38 same candidate without parent, keyboard focus, folded evidence, bell, draft, undo');
  await page.reload();await wait(button('查看问题与依据',scope()));
  await click('查看问题与依据',scope());await wait(button('跟踪',scope()));
  await scope().locator('summary').filter({hasText:'依据与反例'}).click();
  await scope().locator('.rh-cite button').first().click();await wait(scope().locator('blockquote'));
  await page.evaluate(()=>window.dispatchEvent(new Event('offline')));
  await wait(button('重试',scope()));
  assert.ok(!(await scope().textContent()).includes(question));
  await page.evaluate(()=>window.dispatchEvent(new Event('online')));
  await wait(button('查看问题与依据',scope()));
  const hold=url=>url.pathname.endsWith('/history-review/'+key);
  let release, started;
  const gate=new Promise(r=>release=r),ready=new Promise(r=>started=r);
  await page.route(hold,async route=>{
    const response=await route.fetch();started();await gate;
    await route.fulfill({response}).catch(()=>{});
  });
  await click('查看问题与依据',scope());await ready;
  await click('切换工作区');await wait(text('第二工作区'));release();
  await page.unroute(hold);await page.waitForTimeout(120);
  assert.equal(await text(question).count(),0);
  await click('切换工作区');await wait(button('查看问题与依据',scope()));
  await click('查看问题与依据',scope());await wait(button('跟踪',scope()));await click('跟踪',scope());
  await wait(button('打开已跟踪问题',scope()));
  const result=await api(endpoint+'/questions');
  assert.equal(result.items.length,1);
  assert.equal((await api('/api/research/autonomy')).entries.length,0);
  await openSettings();await click('关闭历史回顾',settings());await wait(settings().getByText(/已关闭此课题/));
  await closeSettings();
  await wait(button(caption,scope()));
  assert.ok(!(await scope().textContent()).includes(question));
  assert.equal((await api(root)).enabled,false);
  assert.ok((await api('/api/research/autonomy')).active);
  await click('切换账号');await wait(text('第二账号'));
  assert.equal(await scope().count(),0);
  console.log('PASS H34 H35 H36 H39 disconnect, delayed old response, scope, switch account, adopt, revoke');
}

async function main() {
  if (desktop) {
    const address=fs.readFileSync(process.argv[4],'utf8').split('\n')[0];
    assert.match(address,/^\d+$/);
    browser=await chromium.connectOverCDP('http://127.0.0.1:'+address);
    context=browser.contexts()[0];page=context.pages()[0];
    assert.ok(page);
  } else {
    browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_EXECUTABLE || undefined,
      args:['--disable-background-networking','--disable-sync','--disable-extensions','--no-first-run']});
    context=await browser.newContext({viewport:{width:1140,height:860},locale:'zh-CN'});
    // Only intercept egress here. Page-level delayed responses own their loopback routes.
    await context.route(url=>url.origin!==config.origin,route=>route.abort());
    page=await context.newPage();
  }
  watch(page);
  try {
    if (config.local) {
      await localOwner();
      assert.deepEqual(failures,[]);
      return;
    }
    if (!config.project) {
      await flow();
      assert.deepEqual(failures,[]);
      return;
    }
    await load();
    if(process.env.RESEARCH_HISTORY_ONLY==='1'){
      await historyReview();assert.deepEqual(failures,[]);return;
    }
    if (process.env.RESEARCH_SCOPE_ONLY==='1') {
      await openSettings(); await click('开启科研建议');
      await wait(button('仅保存预览'));
      await closeSettings(); await click('刷新研究记录'); await wait(button('跟踪新问题'));
      await labs(true);
      assert.deepEqual(failures,[]);
      return;
    }
    await prepare();
    await question();
    await labs();
    await methods();
    await handoffAndSources();
    await reminders();
    await privateReminder();
    await convenience();
    await reconnect();
    await firstQuestion();
    assert.deepEqual(failures,[]);
  } catch(e) {
    await screenshot(config.local?'owner-failure':config.project?'failure':'flow-failure').catch(()=>{});
    console.error(failures,issues,await page.locator('.rd-error:visible').allTextContents().catch(()=>[]));
    if(String(e.stack||'').includes(config.start)) e.stack=e.stack.replaceAll(config.start,'isolated entry');
    if(String(e.message||'').includes(config.start)) e.message=e.message.replaceAll(config.start,'isolated entry');
    throw e;
  } finally {
    if (desktop) await page.evaluate(()=>location.hash='finish-research-test').catch(()=>{});
    else await browser.close();
  }
}
main().catch(err=>{console.error(err);process.exitCode=1;});
