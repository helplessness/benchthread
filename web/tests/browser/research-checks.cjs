// Run with an isolated scripts/tests/research_controls_fixture.py handshake and fresh data.
// No background model, browser profile, or credentials from the user's workspace.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
assert.match(config.origin, /^http:\/\/127\.0\.0\.1:\d+$/);
assert.ok(config.start.startsWith(config.origin+'/start/'));
const out = process.argv[3];
if (out) fs.mkdirSync(out, {recursive:true});

async function run(browser) {
  const context = await browser.newContext({viewport:{width:1000,height:1760}});
  await context.route('**/*', r=>new URL(r.request().url()).origin===config.origin ? r.continue() : r.abort());
  const page = await context.newPage(), errors = [];
  page.setDefaultTimeout(7000);
  page.on('pageerror', error=>errors.push(error.message));
  page.on('response', r=>{
    if (r.url().includes('/api/research/') && r.status()>=400)
      errors.push([r.status(), new URL(r.url()).pathname]);
  });
  const work = page.locator('.rd-work').first();
  const button = name=>work.getByRole('button',{name,exact:true});
  const label = name=>work.getByLabel(name,{exact:true});
  const fill = (name,value)=>label(name).fill(value);
  const ready = ()=>page.locator('.rd-work[aria-busy="false"]').first().waitFor();
  const summary = text=>work.locator('.rd-judgment').filter({hasText:text}).first();
  async function api(endpoint) {
    const res = await context.request.get(config.origin+'/api/research/'+endpoint);
    assert.equal(res.status(),200,endpoint);
    return res.json();
  }
  const project='projects/'+config.project;
  async function details() {
    const qs = await api(project+'/questions');
    assert.equal(qs.items.length,1);
    return api(project+'/questions/'+qs.items[0].question_id);
  }
  async function checkWidth() {
    const bad=await work.locator('form:visible,.rd-fields:visible,label:visible,.rd-judgment:visible').evaluateAll(
      nodes=>nodes.filter(n=>n.clientWidth && n.scrollWidth>n.clientWidth+4).map(n=>n.tagName+' '+n.className));
    assert.deepEqual(bad,[]);
  }
  const capture = (file,node)=>out && node.screenshot({animations:'disabled',path:path.join(out,file+'.png')});
  await page.goto(config.start);
  await ready();
  const initial=await api(project+'/experiments');
  assert.equal((await api('autonomy')).active,false);
  const click=name=>page.getByRole('button',{name,exact:true}).click();
  await click('设置');
  await click('开启科研建议');
  await page.getByRole('button',{name:'关闭科研建议',exact:true}).waitFor();
  await click('关闭设置窗口');
  await button('刷新研究记录').click();
  await button('跟踪新问题').click();
  await work.locator('[name=text]').fill('仪器漂移和负载变化，哪个更能解释偏差？');
  await work.locator('[name=rule]').selectOption('discriminate');
  await button('添加解释').click();
  await fill('解释 1','仪器漂移');
  await fill('解释 1 成立时的下一步','复核校准');
  await fill('解释 1 对后续结果的预测（可选）','  明日仍偏高  ');
  await fill('解释 2','待移除');
  await fill('解释 2 成立时的下一步','暂缓');
  await fill('解释 3','负载变化');
  await fill('解释 3 成立时的下一步','核对负载记录');
  await fill('解释 3 对后续结果的预测（可选）','空载后恢复');
  await fill('本次可用额度','4');
  await fill('检查 1 名称','双仪器对照');
  assert.equal(await label('检查 1 成本').inputValue(),'');
  assert.equal(await label('当前可取得').isChecked(),false);
  await label('当前可取得').check();
  await fill('检查 1 成本','4');
  await fill('仪器漂移 的预测','不一致');
  await fill('待移除 的预测','弃用');
  await fill('负载变化 的预测','一致');
  await button('移除解释 2').click();
  for (const [i,name,cost,a,b] of [[2,'标准件读数','2','漂移','正常'],[3,'重复原测量','1','偏高','偏高']]) {
    await button('添加检查').click();
    await fill('检查 '+i+' 名称',name);
    await fill('检查 '+i+' 成本',cost);
    await label('当前可取得').nth(i-1).check();
    await label('仪器漂移 的预测').nth(i-1).fill(a);
    await label('负载变化 的预测').nth(i-1).fill(b);
  }
  await checkWidth();
  await capture('comparison',work.locator('form').filter({hasText:'开始跟踪'}).first());
  await page.setViewportSize({width:390,height:850});
  await checkWidth();
  await button('开始跟踪').click();
  await button('复查问题').waitFor();
  const plan=(await details()).question.revisit_when.comparison;
  assert.deepEqual(plan.choices[0].predictions,{w1:'不一致',w3:'一致'});
  assert.deepEqual(plan.worlds.map(w=>[w.id,w.forecast]),[['w1','明日仍偏高'],['w3','空载后恢复']]);
  await work.getByText('问题原版和历次修订',{exact:true}).click();
  await work.getByText(/仪器漂移 预测为不一致，负载变化 预测为一致/).waitFor();
  await work.getByText(/后续预测为「明日仍偏高」/).waitFor();
  await work.getByText(/解释 1 · 仪器漂移 → 复核校准/).waitFor();
  await button('复查问题').click();
  await work.getByText(/已按现有材料复查/).first().waitFor();
  await ready();
  const advice=summary('建议核对「标准件读数」');
  await advice.waitFor();
  await advice.locator('summary').filter({hasText:'候选方案'}).click();
  await advice.getByText(/已有成本更低/).waitFor();
  await advice.getByText(/相同结果仍可能对应不同决定/).waitFor();
  await checkWidth();
  await capture('suggestion',advice);
  assert.equal((await details()).decision.action,'REQUEST_INPUT');
  await page.reload();
  await advice.waitFor();
  const editPlan=async ()=>{
    const more=work.locator('details.rd-more').filter({has:page.getByRole('button',{name:'修订条件',includeHidden:true})});
    if (!await more.evaluate(el=>el.open)) await more.locator('summary').first().click();
    await button('修订条件').click();
  };
  const savePlan=async ()=>{
    await button('保存新版本').click();
    await button('保存新版本').waitFor({state:'hidden'});
    await ready();
    await button('复查问题').click();
    await work.getByText(/已按现有材料复查/).first().waitFor();
    await ready();
  };
  const reviseBudget=async value=>{
    await editPlan();
    assert.equal(await label('负载变化 的预测').nth(1).inputValue(),'正常');
    assert.equal(await label('解释 2 对后续结果的预测（可选）').inputValue(),'空载后恢复');
    await fill('本次可用额度',value);
    await savePlan();
  };
  await reviseBudget('1');
  const blocked=summary('暂不判断，也不追加检查');
  await blocked.waitFor();
  await capture('blocked',blocked);
  assert.equal((await details()).decision.required_information,'');
  await reviseBudget('4');
  await advice.waitFor();
  assert.deepEqual((await details()).question.revisit_when.comparison,plan);
  await button('添加材料').click();
  assert.equal(await work.locator('form select').filter({hasText:'建议核对'}).inputValue(),'标准件读数');
  await work.locator('input[name=source]:visible').fill('复测原始记录');
  await work.locator('input[name=value]:visible').fill('正常');
  await button('保存材料').click();
  const result=summary('建议均为「核对负载记录」');
  await result.waitFor();
  await ready();
  await result.getByText('负载变化',{exact:true}).waitFor();
  await result.getByText(/预计「空载后恢复」。仍需后续实测/).waitFor();
  await checkWidth();
  await capture('review',result);
  const reviewed=(await details()).decision;
  assert.equal(reviewed.action,'REVIEW');
  assert.deepEqual(reviewed.check_advice.remaining,['w3']);
  await button('查看原材料').click();
  await button('更正材料').click();
  await work.locator('input[name=value]:visible').fill('读数异常，无法分类');
  await button('确认更正').click();
  await button('确认更正').waitFor({state:'hidden'});
  await button('复查问题').click();
  const stopped=summary('暂不判断');
  await stopped.waitFor();
  await ready();
  assert.equal((await details()).decision.action,'CHECK_DATA');
  assert.equal(await stopped.getByText('规则预测',{exact:true}).count(),0);
  await capture('stop',stopped);
  await editPlan();
  await fill('解释 1 成立时的下一步','核对负载记录');
  for (const title of ['仪器漂移','负载变化']) {
    await label(title+' 的预测').nth(1).fill('读数异常，无法分类');
  }
  await savePlan();
  const partial=summary('后续结果仍有分歧，暂不预测');
  await partial.waitFor();
  await checkWidth();
  await capture('partial',partial);
  const state=(await details()).decision;
  assert.equal(state.action,'REVIEW');
  assert.equal(state.check_advice.forecast,'');
  assert.deepEqual(state.check_advice.remaining,['w1','w3']);
  assert.deepEqual((await api(project+'/experiments')).experiments,initial.experiments);
  assert.equal((await api('autonomy')).active,false);
  assert.deepEqual(errors,[]);
  console.log('PASS comparison, lower-cost discriminator, forecast readback, correction, abstention, unresolved forecast, unchanged experiments and autonomy');
}
(async()=>{
  const browser=await chromium.launch({headless:true});
  try {await run(browser);}
  finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
