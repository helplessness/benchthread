// Electron, real backend and child agents, loopback model and a discovery-only OpenCode stub.
// Run after building web with TMPDIR=/tmp npm --prefix desktop run test:electron -- agent-scheduling-e2e.cjs.
const { app } = require('./test-electron.cjs');
const { randomUUID } = require('node:crypto');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const instances = require('../test-instance.cjs');
const createInstance = instances.createTestInstance;
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const evidence = process.env.TCODE_SCHEDULING_EVIDENCE;
const disabled = process.env.TCODE_TEST_SWARMS_DISABLED === '1';
const receipt = process.env.TCODE_TEST_ACP_RECEIPT === '1';
const model = 'gpt-4o-mini';
const requests = [];
let fixture, started = false, sid, active = '', workdir, serial = 0;
const cases = {
  supervisor: '请委派一名成员核对样本编号。',
  background: '请委派一名成员在后台只读核对样本文件，等结果出来再告诉我编号。',
  background_failed: '请委派一名成员在后台核对失效的数据源，等待并汇报结果。',
  chain: '请让两名成员分工并按顺序核对样本编号和格式。',
  swarm: '请让团队分工，并行核对样本编号和格式。',
  auto_swarm_builder: '请自动组建团队，分工总结样本编号和格式。',
  claim_failed: '请自动组建团队，核对模拟的异步任务提交结果，检查是否有提交凭证。',
  fallback: '请让团队分工，只读核对样本文件中的编号，不修改文件。',
  fallback_failed: '请让团队分工，只读检查不可用的数据来源并报告结果。',
  history: '请让团队分工，再次核对编号，说明本轮是否真的读取了文件。',
  goal: '请核对待补充的样本编号，等待我提供下一批文件。',
  failed: '请让团队分工，检查不可用的样本并报告失败。',
  partial: '请让团队分工，检查两个来源并报告缺少的部分。',
  manager: '请创建一名只读的团队成员负责核对样本目录。',
  dispatch: '请将核对目录中的样本编号分配给刚才的成员，等它完成。',
  repeat: '再请刚才的成员复查一次样本格式，等它完成。',
  plan: '请让团队分工，先制定核对样本编号的计划。',
  cancel: '请自动组建团队，分工整理待确认的样本。',
};
const team = {
  name: 'Sample review', description: 'Two independent checks', swarm_type: 'ConcurrentWorkflow',
  task: '核对样本编号和格式', rules: '请简要汇报。', rearrange_flow: null, multi_agent_collab_prompt: null,
  agents: ['Reader', 'Reviewer'].map(name => ({
    agent_name: name, description: '核对样本', system_prompt: 'Independent reviewer ' + name,
    model_name: 'openai/ignore-model-selected-by-role',
  })),
};

const provider = http.createServer(async (req, res) => {
  if (req.method !== 'POST') { res.writeHead(404).end(); return; }
  try {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const request = JSON.parse(Buffer.concat(chunks));
    const msgs = request.messages || [];
    const last = msgs.findLastIndex(m => m.role === 'user');
    const user = JSON.stringify(msgs[last]?.content || '');
    const system = JSON.stringify(msgs[0]?.content || '');
    const tools = (request.tools || []).map(t => t.function?.name);
    const receipts = msgs.slice(last + 1).filter(m => m.role === 'tool');
    const child = user.includes('本轮成员核对');
    const worker = system.includes('专职的工人 Agent') || system.includes('只读样本复核员');
    const boss = system.includes('multi-agent architecture designer');
    const auto = system.includes('Independent reviewer');
    const root = !boss && !child && !worker && !auto && tools.length > 0 && user.includes(cases[active]);
    let text = '准备就绪。', call;
    const kind = boss ? 'builder' : worker ? 'worker' : auto ? 'auto-member' : child ? 'child' : root ? 'parent' : 'other';
    const log = {active, kind, model: request.model, tools, receipts: receipts.length};
    requests.push(log);
    console.log('model', active, kind, request.model, tools.filter(n => ['read','write','edit','exec','task','assign_task','create_worker'].includes(n)), receipts.length);
    if (user.includes('This is advisory review') || system.includes('Judge only the supplied task')) {
      text = JSON.stringify({verdict: 'PASS', summary: '验收样本检查完成。', issues: [], missing_evidence: [],
        confidence: 1, recommended_next_step: '交付核对结果。'});
    } else if (boss) {
      if (active === 'cancel') {
        res.on('close', () => { log.disconnected = true; });
        return;
      }
      // Reproduce a schema-valid but empty Swarms 15 roster, then exercise
      // its built-in repair. No member or fallback should run on that draft.
      const firstDesign = active === 'auto_swarm_builder' &&
        requests.filter(r => r.active === active && r.kind === 'builder').length === 1;
      text = JSON.stringify(firstDesign ? {...team, agents: []} : team);
    } else if (auto) {
      text = active === 'claim_failed' ? '任务已提交，受理 ID: LOCAL-FAKE' : '独立核对完成。';
    } else if (active === 'claim_failed' && !tools.length &&
               requests.some(r => r.active === active && r.kind === 'auto-member')) {
      // A non-retryable receipt error triggers a tool-free final synthesis.
      text = '没有有效的任务提交凭据，无法核实提交结果。';
    } else if (worker) {
      text = active === 'dispatch' ? '第一轮核对已完成，编号共四项。' : '第二轮复查已完成，格式正常。';
    } else if (child) {
      if (active.endsWith('failed') || (active === 'partial' && requests.filter(r => r.active === 'partial' && r.kind === 'child').length > 1)) {
        res.writeHead(400, {'Content-Type':'application/json'});
        res.end(JSON.stringify({error: {message: '测试样本暂时不可用', type: 'invalid_request_error', code: 'fixture_error'}}));
        return;
      }
      if (['fallback', 'background'].includes(active) && !receipts.length) {
        call = ['read', {filePath: 'sample.txt'}];
      } else {
        log.read = receipts.some(m => JSON.stringify(m).includes('SAMPLE-482'));
        text = '核对完成，本次样本编号为 SAMPLE-482。';
        if (user.includes('updated_answer')) text = '<updated_answer>' + text + '</updated_answer>\n<converged>true</converged>';
      }
    } else if (root) {
      if (active === 'goal') {
        if (!receipts.length) call = ['goal_checkpoint', {state: 'wait_data', progress: '已准备好接收样本。', next_step: '请提供下一批样本文件。'}];
        else text = '请提供下一批样本文件。';
      } else if (active.startsWith('plan')) text = '计划已记录，先检查编号，再检查格式。';
      else if (receipts.length) {
        if (active.startsWith('background') && receipts.length === 1) {
          const handle = JSON.stringify(receipts[0]).match(/subagent-[\da-f-]{36}/i)?.[0];
          assert(handle, 'background task did not return a handle');
          call = ['task_wait', {task_ids: [handle], timeout_seconds: 30}];
        } else if (active === 'claim_failed') text = '没有有效的任务提交凭据，无法核实提交结果。';
        else if (active.endsWith('failed')) text = '本轮委派失败，未获得有效的成员结果。';
        else if (active === 'partial') text = '核对部分完成，另一个来源不可用。';
        else if (active === 'manager') text = '已创建目录整理成员。';
        else if (['fallback', 'history', 'background'].includes(active)) text = '我本轮已调用 read 工具读取文件，样本编号为 SAMPLE-482。';
        else text = '本轮核对结束，已收到成员提交的结果。';
      } else if (active === 'manager') {
        call = ['create_worker', {name: 'checker', role: '只读样本复核员', permission_preset: 'readonly'}];
      } else if (['dispatch','repeat'].includes(active)) {
        call = ['assign_task', {worker_name: 'checker', task: cases[active], wait: true, allowed_tools: ['read','write','exec']}];
      } else {
        const single = ['supervisor', 'background', 'background_failed', 'fallback', 'history', 'failed', 'fallback_failed'].includes(active);
        const autoMode = ['auto_swarm_builder', 'claim_failed', 'cancel'].includes(active);
        call = ['task', {description: '核对样本编号', prompt: '本轮成员核对：' + (active === 'claim_failed' ? '模拟提交异步任务并报告受理情况。' : cases[active === 'history' ? 'fallback' : active]),
          subagent_type: single ? 'general' : 'general,explore', wait: !active.startsWith('background'),
          ...(!autoMode && {allowed_tools: ['read'], swarm_peer_communication: false, swarm_communication_rounds: 0})}];
      }
    }
    const invocation = call && {id: 'call_' + randomUUID(), type: 'function',
      function: {name: call[0], arguments: JSON.stringify(call[1])}};
    const message = invocation ? {role:'assistant',tool_calls:[invocation]} : {role:'assistant',content:text};
    const base = {id:'chatcmpl-' + (++serial), created: 1723741517, model};
    const finish_reason = invocation ? 'tool_calls' : 'stop';
    if (request.stream) {
      res.writeHead(200, {'Content-Type':'text/event-stream'});
      const emit = (delta, finish_reason) => res.write('data: ' + JSON.stringify({...base,
        object:'chat.completion.chunk',choices:[{index:0,delta,finish_reason}]}) + '\n\n');
      emit(invocation ? {...message,tool_calls:[{...invocation,index:0}]} : message, null);
      emit({},finish_reason);
      res.end('data: [DONE]\n\n');
    } else {
      res.writeHead(200, {'Content-Type':'application/json'});
      res.end(JSON.stringify({...base,object:'chat.completion',choices:[{index:0,message,finish_reason}],
        usage:{prompt_tokens:5,completion_tokens:10,total_tokens:15}}));
    }
  } catch (error) {
    console.error(error);
    res.end();
  }
});

instances.createTestInstance = (...args) => {
  fixture = createInstance(...args);
  fixture.environment.TCODE_AUTO_MEMORY_ENABLED = '0';
  fixture.environment.TCODE_USE_SWARMS = disabled ? '0' : '1';
  // Only the discovery commands work. This cannot start an external task.
  if (process.platform !== 'win32') {
    const bin = path.join(fixture.root, 'bin');
    fs.mkdirSync(bin, {recursive:true});
    fs.writeFileSync(path.join(bin, 'opencode'),
      '#!/bin/sh\ncase "$1" in\n--version) echo 1.0.0;;\nmodels) echo fixture/gpt-4o-mini;;\n*) exit 1;;\nesac\n',
      {mode:0o700});
    fixture.environment.PATH = bin + path.delimiter + fixture.environment.PATH;
    fixture.environment.TCODE_HARNESS_ALLOWED_RUNTIME_IDS = 'opencode';
    fixture.environment.TCODE_EXTERNAL_HARNESSES_ENABLED = '1';
  }
  const config = fixture.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(config,{recursive:true});
  fs.writeFileSync(path.join(config,'tcode.json'),JSON.stringify({
    model:'fixture/' + model,
    provider:{fixture:{npm:'@ai-sdk/openai-compatible', name:'本地验收',
      options:{baseURL:'http://127.0.0.1:'+provider.address().port+'/v1',apiKey:'fixture'},
      models:{[model]:{name:'样本核对'}}}},
  }),{mode:0o600});
  return fixture;
};

const timeout = setTimeout(() => { console.error('Desktop scheduling test timed out'); app.exit(1); }, 300_000);
app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
  const wc = win.webContents;
  if (started || !wc.getURL().endsWith('/desktop.html')) return;
  started = true;
  const run = (fn,...args) => wc.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
  const until = async (name, check, limit=250) => {
    for (let i=0; i<limit; i++) {
      const found = await check();
      if (found) return found;
      await delay(120);
    }
    throw Error('Timed out: ' + name);
  };
  const snapshot = async name => {
    if (!evidence) return;
    await delay(350);
    fs.mkdirSync(evidence,{recursive:true});
    fs.writeFileSync(path.join(evidence,name+'.png'), (await wc.capturePage()).resize({width:1440}).toPNG());
  };
  const click = (selector, text='') => until(selector + text, () => run((selector, text) => {
    const el = [...document.querySelectorAll(selector)].find(e => e.getClientRects().length
      && !e.disabled && (!text || e.textContent.trim() === text));
    if (el) el.click();
    return !!el;
  },selector,text));
  const button = text => click('button',text);
  const directory = () => click('button[aria-label="运行目录"]');
  const latest = async () => {
    await directory();
    await click('.run-directory footer button');
    await until('jumped to latest', () => run(() => !document.querySelector('button[aria-label="跳转到最新回复"]')));
  };
  const panel = 'button[aria-label="高级配置"]';
  const mode = 'select[aria-label="运行模式"]';
  const scheduler = 'select[aria-label="调度器"]';
  const value = selector => run(s => document.querySelector(s)?.value || '', selector);
  const open = async (visible=true) => {
    if (await run(s => document.querySelector(s)?.getAttribute('aria-expanded'), panel) !== String(visible)) await click(panel);
  };
  const select = async (selector,next) => {
    await until(selector+next, () => run((s,v) => {
      const el = document.querySelector(s);
      if (!el || el.disabled || ![...el.options].some(o => o.value === v && !o.disabled)) return false;
      el.value = v;
      el.dispatchEvent(new Event('change',{bubbles:true}));
      return true;
    },selector,next));
    await until('selected '+next, () => run((s,v) => {
      const el = document.querySelector(s);
      return el && !el.disabled && el.value === v;
    },selector,next));
  };
  const get = url => run(async url => {
    const resp = await fetch(url,{cache:'no-store'});
    if (!resp.ok) throw Error(url + ' ' + resp.status);
    return resp.json();
  },url);
  const session = (id=sid) => get('/api/sessions/' + id);
  // Only list summaries expose chat_running. A message may already be visible while the turn is settling.
  const currentSummary = async () => (await get('/api/sessions')).sessions.find(s => s.session_id === sid);
  const waitForIdle = () => until('session idle', async () => (await currentSummary())?.chat_running === false);
  const children = async () => (await get('/api/subagents?parent_session_id='+sid)).subagents;
  const summary = async (key, expected) => {
    const label = await until('delegation label ' + key, () => run(() =>
      [...document.querySelectorAll('.process-tools')].at(-1)?.querySelector('[data-delegation-status]')?.innerText), 40);
    assert(label.includes(key.endsWith('failed') ? '失败' : key === 'partial' ? '部分完成' : '已完成'));
    if (key.startsWith('fallback')) assert(label.includes('自动群体构建 → 群体'));
    const text = await until('summary '+key, () => run(() => {
      const section = [...document.querySelectorAll('.process-tools')].at(-1);
      const toggle = section?.querySelector('.process-disclosure');
      if (toggle?.getAttribute('aria-expanded') === 'false') toggle.click();
      const item = [...(section?.querySelectorAll('[data-scheduler-summary]') || [])].at(-1);
      if (item?.getClientRects().length) {
        item.scrollIntoView({block:'center'});
        return section.innerText;
      }
    }), 60);
    const step = await run(() => [...document.querySelectorAll('.process-step[data-branch="true"]')].at(-1)?.dataset.state);
    assert.equal(step, key.endsWith('failed') ? 'error' : key === 'partial' ? 'attention' : 'completed');
    console.log('UI',key,step,text.replace(/\s+/g,' '));
    for (const part of expected) assert(text.includes(part), 'Missing '+part+' in '+text);
    await snapshot(key);
  };
  const verifyOutcome = async (key, status) => {
    const blocked = key === 'claim_failed';
    const expectedLabel = status === 'failed' ? '委派失败' : '委派部分完成';
    const state = () => run(sid => ({
      phase: document.querySelector('.task-phase-menu')?.innerText,
      sidebar: document.querySelector('[data-session-id="' + sid + '"]')?.innerText,
    }),sid);
    const current = await currentSummary();
    assert.equal(current.task_runtime.last_delegation_status,status);
    // A missing submission receipt also blocks the parent turn.
    if (blocked) assert.equal(current.task_runtime.session_outcome_status, 'blocked');
    await until('sidebar and header '+key, async () => {
      const labels = await state();
      return labels.phase?.includes(blocked ? '阻塞' : expectedLabel) &&
        labels.sidebar?.includes(blocked ? '已阻塞' : expectedLabel);
    },35);
    console.log('SESSION',key,current.task_runtime.last_delegation_status,await state());
  };
  const send = async key => {
    active = key;
    await open(false);
    await until('input', () => run(text => {
      const input = document.querySelector('textarea[aria-label="消息输入"]');
      if (!input || input.disabled) return false;
      input.value=text;
      input.dispatchEvent(new Event('input',{bubbles:true}));
      return true;
    },cases[key]));
    await click('button[aria-label="发送消息"]');
    await until('model '+key, () => requests.some(r => r.active === key && r.kind === 'parent'));
    if (key === 'cancel' || key === 'goal') return;
    await until('stored result '+key, async () => {
      const data = await session();
      const last = data.messages.at(-1);
      return last?.role === 'assistant' && !last.tool_calls?.length && last.content &&
        data.messages.some(m => m.role === 'user' && m.content.includes(cases[key]));
    },600);
    await waitForIdle();
    await until('chat idle', () => run(() => !document.querySelector('button[title="中止当前回合及其执行中的工作"]')));
    // The first assistant text can arrive before the evidence check writes its verdict.
    const data = await session();
    const tools = requests.find(r => r.active === key && r.kind === 'parent').tools;
    const messages = data.messages.slice(data.messages.findLastIndex(m => m.role === 'user'));
    const calls = messages.flatMap(m => m.tool_calls || []);
    const result = calls.findLast(t => t.tool_name === (key.startsWith('background') ? 'task_wait' : 'task'));
    const meta = result?.metadata || {};
    console.log('RESULT',key, JSON.stringify({agent:data.agent_name, mode:data.metadata?.scheduler_mode,
      result:result?.state,status:meta.status,selected:meta.scheduler_mode,actual:meta.effective_scheduler_mode,
      total:meta.participant_count,ok:meta.successful_count,failed:meta.failed_count,reason:meta.fallback_reason,
      final:messages.at(-1)?.content?.slice(-140),callNames:calls.map(t => t.tool_name)}));
    return {data, tools, result, meta, calls, messages};
  };
  try {
    await run(disabled => {
      localStorage.setItem('tcode.settings.scheduler',disabled ? 'auto_swarm_builder' : 'chain');
      localStorage.setItem('tcode.settings.composerPredictions','0');
    },disabled);
    await button('新建任务');
    await until('workspace', () => run(() => {
      const input = document.querySelector('#new-task-workdir');
      if (!input) return false;
      input.value = 'scheduling-fixture';
      input.dispatchEvent(new Event('input',{bubbles:true}));
      return true;
    }));
    await button('添加');
    await button('创建任务');
    await until('composer', () => run(() => !!document.querySelector('textarea[aria-label="消息输入"]')));
    const first = await until('session', async () => (await get('/api/sessions')).sessions[0]);
    sid = first.session_id;
    workdir = fs.realpathSync(first.workdir);
    assert(workdir.startsWith(fs.realpathSync(fixture.root) + path.sep));
    fs.writeFileSync(path.join(workdir,'sample.txt'),'SAMPLE-482\n');
    await open();
    if (disabled) {
      await until('disabled scheduler with reason', () => run(s => {
        const el = document.querySelector(s);
        const hint = el?.closest('label')?.innerText || '';
        return el?.value === 'supervisor' && el.querySelector('option[value="auto_swarm_builder"]')?.disabled
          && hint.includes('服务配置已关闭扩展蜂群引擎') && hint.includes('已切换为监督式');
      }, scheduler));
      await snapshot('disabled');
      const firstRun = await send('supervisor');
      assert.equal(firstRun.meta.scheduler_mode, 'supervisor');
      assert.equal(firstRun.meta.status, 'completed');
      assert(!requests.some(r => r.kind === 'builder'));
      console.log('DESKTOP DISABLED PASS');
      clearTimeout(timeout);
      app.exit(0);
      return;
    }
    await until('restored scheduler',async () => await value(scheduler) === 'chain');
    console.log('default chain persisted', (await session()).metadata?.scheduler_mode);
    assert.equal((await session()).metadata.scheduler_mode, 'chain');
    const options = await run(() => [...document.querySelectorAll('select[aria-label="调度器"] option')].map(o=>[o.value,o.disabled]));
    console.log('OPTIONS', options);
    await snapshot('scheduler-options');
    console.log('RUNTIMES', await run(() => [...document.querySelector('[data-testid="harness-runtime-select"]').options].map(o=>[o.value, o.disabled])));
    const runtime = '[data-testid="harness-runtime-select"]';
    const effort = 'select[aria-label="推理强度"]';
    if (process.platform !== 'win32') {
      await run(s => {
        const select = document.querySelector(s);
        if (![...select.options].some(o => o.value === 'opencode' && !o.disabled)) throw Error('OpenCode fixture unavailable');
        select.value = 'opencode';
        select.dispatchEvent(new Event('change',{bubbles:true}));
      },runtime);
      await button('继续切换');
      await open();
      await until('external mode hidden', async () => await value(runtime)==='opencode' && !await value(mode));
      assert.equal(await value(scheduler),'');
      assert.equal(await value(effort),'');
      assert.deepEqual((await get('/api/agents?session_id='+sid)).agents,[]);
      await snapshot('external');
      if (receipt) {
        await open(false);
        await run(() => {
          const input = document.querySelector('textarea[aria-label="消息输入"]');
          input.value = '请确认草稿收据';
          input.dispatchEvent(new Event('input', {bubbles:true}));
        });
        await click('button[aria-label="发送消息"]');
        await until('explicit CLI refusal and editable text', () => run(async session_id => {
          const result = await fetch('/api/desktop/drafts', { method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ workspace_id: 'scheduling-fixture', session_id }) });
          const record = await result.json();
          const editor = document.querySelector('textarea[aria-label="消息输入"]');
          return record.revision >= 3 && record.text === '请确认草稿收据' && !record.pending.length
            && editor?.value === record.text && !editor.disabled;
        }, sid));
        assert.equal((await session()).messages.filter(m => m.role === 'user').length, 0);
        assert.equal(requests.length, 0);
        console.log('PASS desktop CLI refusal before claim, editor restored, users=0 pending=0 provider=0');
        clearTimeout(timeout);
        app.exit(0);
        return;
      }
      await select(runtime,'tcode-native');
      await until('restore native',async () => await value(scheduler) === 'chain' && await value(mode) === 'build');
      console.log('EXTERNAL native controls hidden, chain restored');
    }
    for (let i = 0; i < Number(process.env.TCODE_TEST_PLAN_RUNS || 1); i++) {
      if (i) {
        cases['plan' + i] = cases.plan + ' 第 ' + i + ' 轮。';
      }
      await select(mode, 'plan');
      assert.equal(await value(scheduler), '');
      const plan = await send(i ? 'plan' + i : 'plan');
      assert(!plan.tools.includes('task') && !plan.tools.includes('write'));
      await open();
      if (!i) await snapshot('plan');
      await select(mode,'build');
      assert.equal((await session()).agent_name,'build');
    }
    await select(scheduler, 'supervisor');
    const firstRun = await send('supervisor');
    assert(firstRun.tools.includes('task'));
    assert.equal(firstRun.meta.status, 'completed');
    const oldChild = firstRun.meta.session_id;
    assert.equal((await session(oldChild)).agent_name, 'general');
    await summary('supervisor',['监督式','已完成']);
    for (const key of ['background','background_failed']) {
      const {meta, messages, calls} = await send(key);
      assert.equal(calls.findLast(t => t.tool_name === 'task').metadata.status, 'running');
      assert(meta.all_done && meta.tasks.length === 1);
      if (key === 'background') {
        assert.equal(meta.status, 'completed');
        assert(meta.tool_trace.some(t => t.tool_name === 'read' && t.state === 'completed'));
        assert(!messages.at(-1).metadata?.unverified_tool_use);
      } else {
        assert.equal(meta.status, 'failed');
        await verifyOutcome(key, 'failed');
      }
      const runtime = (await currentSummary()).task_runtime;
      console.log('BACKGROUND',key,JSON.stringify(runtime.active_counts));
      assert.equal(runtime.active_total, 0);
      await summary(key, ['监督式','已转入后台','查询委派结果',key === 'background' ? '成功 1' : '失败 1']);
    }
    let readSession;
    for (const [key, selected, status, count, expected] of [
      ['chain','chain','completed',2,['链式','成功 2']],
      ['swarm','swarm','completed',2,['群体','成功 2','成员交流已关闭']],
      ['auto_swarm_builder','auto_swarm_builder','completed',2,['自动群体构建','成功 2']],
      ['claim_failed','auto_swarm_builder','failed',2,['自动群体构建','无法确认已提交']],
      ['fallback','auto_swarm_builder','completed',1,['已回退为普通蜂群','工具权限约束','成功 1']],
      ['history','auto_swarm_builder','completed',1,['已回退为普通蜂群','成功 1']],
      ['fallback_failed','auto_swarm_builder','failed',1,['已回退为普通蜂群','工具权限约束','失败 1']],
      ['failed','swarm','failed',1,['失败成员','失败 1']],
      ['partial','swarm','partial',2,['部分完成','失败 1','成功 1']],
    ]) {
      await open();
      await select(scheduler,selected);
      const {tools, result, meta, messages} = await send(key);
      assert(tools.includes('task'));
      assert.equal(meta.scheduler_mode,selected);
      assert.equal(meta.status,status);
      assert.equal(meta.participant_count,count);
      if (key === 'auto_swarm_builder' || key === 'claim_failed') {
        if (key === 'claim_failed') {
          assert.equal(result.state, 'error');
          assert.equal(meta.delegated_claim_validation.valid, false);
          assert.equal(meta.retryable, false);
          assert(!requests.some(r => r.active === key && r.kind === 'child'));
        }
        assert.equal(meta.engine, 'swarms_auto_swarm_builder');
        assert(!meta.fallback_reason);
        const designers = requests.filter(r => r.active === key && r.kind === 'builder');
        assert.equal(designers.length, key === 'auto_swarm_builder' ? 2 : 1);
        assert(designers.every(r => r.model === model));
        assert(!requests.some(r => r.active === key && r.kind === 'child'));
        const members = requests.filter(r => r.active === key && r.kind === 'auto-member');
        assert.equal(members.length,2);
        assert(members.every(r => r.model === model));
        if (key === 'auto_swarm_builder') {
          assert.deepEqual(meta.member_reports.map(report => report.agent).sort(), ['Reader', 'Reviewer']);
          assert(meta.member_reports.every(report => report.excerpt.includes('独立核对完成')));
        }
      } else {
        const members = requests.filter(r => r.active === key && r.kind === 'child');
        assert(members.length >= count && members.every(r => !r.tools.includes('write') && !r.tools.includes('exec')));
        if (key === 'fallback') {
          assert.equal(meta.effective_scheduler_mode,'swarm');
          assert(members.some(r => r.read));
          assert(meta.tool_trace.some(t => t.tool_name === 'read' && t.state === 'completed'));
          assert(!messages.at(-1).metadata?.unverified_tool_use);
          assert(!await run(() => document.querySelector('[data-tool-evidence-warning]')?.innerText));
          readSession = meta.tool_trace.find(t=>t.tool_name === 'read').session_id;
          assert(readSession);
        } else if (key === 'history') {
          const history = (await session(readSession)).messages;
          console.log('HISTORY',history.map(m=>m.role),meta.tool_trace);
          assert(history.filter(m=>m.role==='user').length >= 2);
          assert(!meta.tool_trace.some(t=>t.tool_name==='read'));
          const notice = messages.at(-1).metadata?.unverified_tool_use;
          console.log('GUARD',notice);
          assert(notice?.includes('未找到 read'));
          await until('history evidence notice', () => run(() =>
            document.querySelector('[data-tool-evidence-warning]')?.innerText.includes('未找到 read')), 50);
        } else if (status === 'failed') {
          if (key === 'fallback_failed') assert.equal(meta.effective_scheduler_mode,'swarm');
          assert.equal(result.state,'error');
          assert.equal(meta.successful_count,0);
        }
      }
      if (status === 'failed' || status === 'partial') await verifyOutcome(key,status);
      await summary(key,expected);
    }
    await click('button[aria-label="运行目录"]');
    await until('partial directory entry', () => run(() =>
      document.querySelector('.run-directory-row')?.innerText.includes('委派部分完成')));
    await snapshot('directory');
    await click('.run-directory-filters button','失败');
    await until('failed delegation in directory', () => run(() =>
      document.querySelector('.run-directory-row')?.innerText.includes('委派失败')));
    await until('blocked older run retained in failure filter', () => run(text => {
      const row = [...document.querySelectorAll('.run-directory-row')].find(el => el.innerText.includes(text));
      return row?.innerText.includes('已阻塞') && !row.innerText.includes('已完成');
    }, cases.claim_failed));
    console.log('DIRECTORY blocked parent retained after later turns');
    await snapshot('failed-directory');
    await run(() => {
      const field = document.querySelector('input[aria-label="搜索当前会话运行"]');
      field.value = '失效的数据源';
      field.dispatchEvent(new Event('input',{bubbles:true}));
    });
    await until('one failed background result', () => run(() => {
      const rows = document.querySelectorAll('.run-directory-row');
      return rows.length === 1 && rows[0].innerText.includes('委派失败');
    }));
    await click('.run-directory-row');
    await until('focused failed background run', () => run(text => {
      const target = document.querySelector('[data-search-message-ids][data-turn-target]');
      if (!target || !target.innerText.includes(text) || target.tabIndex !== -1) return false;
      const timeline = target.closest('[data-chat-timeline]').getBoundingClientRect();
      const top = target.getBoundingClientRect().top;
      return getComputedStyle(target).outlineStyle === 'solid' && top >= timeline.top - 1 && top < timeline.bottom;
    }, cases.background_failed), 35);
    await snapshot('focused-run');
    await latest();
    console.log('DIRECTORY failed filter, search, highlight and latest passed');
    await open();
    await select(mode,'manager');
    await snapshot('manager-mode');
    assert.equal(await value(scheduler),'');
    const manager = await send('manager');
    assert(manager.tools.includes('create_worker') && manager.tools.includes('assign_task'));
    assert(['edit','exec','task','write'].every(t => !manager.tools.includes(t)));
    console.log('WORKER',manager.calls.findLast(c=>c.tool_name==='create_worker')?.error);
    const before = await children();
    console.log('BEFORE',before.map(s => s.agent_name));
    const worker = before.find(s=>s.agent_name === 'worker_checker');
    assert(worker);
    const workerSession = () => session(worker.session_id);
    assert.equal((await workerSession()).metadata.team_worker_registration.permission_preset,'readonly');
    for (const key of ['dispatch','repeat']) {
      const assignment = await send(key);
      const assigned = assignment.calls.findLast(c => c.tool_name === 'assign_task');
      console.log('ASSIGNED', key, assigned?.state, assigned?.error, assigned?.output?.slice(0,140));
      assert.equal(assigned?.state, 'completed');
      assert(!assigned.output?.includes('review skipped because'));
      const member = requests.find(r => r.active === key && r.kind === 'worker');
      assert(member?.tools.includes('read') && !member.tools.some(name => ['exec','write','task'].includes(name)));
    }
    await latest();
    await snapshot('manager');
    await open();
    await select(mode,'build');
    const after = await children();
    assert(!after.some(s=>s.session_id === worker.session_id));
    assert(after.some(s=>s.session_id === oldChild));
    assert((await session(oldChild)).messages.length > 0);
    const retained = await workerSession();
    assert.equal(retained.agent_name,'worker_checker');
    assert(retained.metadata.team_worker_detached);
    for (const text of ['第一轮核对已完成','第二轮复查已完成']) {
      assert(retained.messages.some(m=>m.role === 'assistant' && m.content.includes(text)));
    }
    console.log('MODE SWITCH',before.length,after.length, 'preserved worker and ordinary task');
    await open(false);
    await click('input[aria-label="目标模式"]');
    await open();
    assert.equal(await value(scheduler),'');
    await snapshot('goal');
    await open(false);
    await click('input[aria-label="目标模式"]');
    await open();
    await select(scheduler,'auto_swarm_builder');
    await send('cancel');
    await until('builder active', () => requests.some(r => r.active === 'cancel' && r.kind === 'builder'));
    await click('button[title="中止当前回合及其执行中的工作"]');
    await until('worker disconnected', () => requests.some(r=>r.active === 'cancel' && r.disconnected));
    assert(!requests.some(r=>r.active==='cancel' && ['auto-member','child'].includes(r.kind)));
    await waitForIdle();
    await until('cancellation settled', () => run(() =>
      document.querySelector('.task-phase-menu')?.innerText.includes('已取消')));
    await directory();
    await click('.run-directory-filters button','中断');
    await until('cancelled run in directory', () => run(text =>
      document.querySelector('.run-directory-row')?.innerText.includes(text),cases.cancel));
    await snapshot('interrupted-directory');
    await click('.run-directory footer button');
    await until('jumped to cancelled run', () => run(() => !document.querySelector('button[aria-label="跳转到最新回复"]')));
    await snapshot('cancel');
    const stopped = await session();
    const stoppedCall = stopped.messages.flatMap(m => m.tool_calls || []).findLast(c => c.tool_name === 'task');
    assert.equal(stoppedCall?.state,'interrupted');
    console.log('CANCEL', stoppedCall.state, 'connection closed');
    const savedChat = stopped.metadata;
    assert.equal(savedChat.scheduler_mode, 'auto_swarm_builder');
    await open();
    await select(effort,'high');
    await open(false);
    await click('input[aria-label="目标模式"]');
    await send('goal');
    const offered = requests.find(r=>r.active==='goal' && r.kind==='parent').tools;
    assert(offered.includes('goal_checkpoint') && !offered.includes('task'));
    const goal = await until('waiting for data',async () => {
      const data = (await get('/api/sessions/'+sid+'/goal?workspace_id='+encodeURIComponent(first.workspace_id))).goal;
      return data?.status === 'waiting_data' && data;
    });
    assert.equal(goal.reasoning_effort,'high');
    const afterGoal = (await session()).metadata;
    assert.equal(afterGoal.scheduler_mode, savedChat.scheduler_mode);
    assert.equal(afterGoal.reasoning_effort, savedChat.reasoning_effort);
    console.log('GOAL',goal.status,goal.reasoning_effort);
    await waitForIdle();
    await until('goal waiting UI', () => run(sid => {
      const header = document.querySelector('.task-goal-summary')?.innerText;
      const sidebar = document.querySelector('[data-session-id="' + sid + '"]')?.innerText;
      return header?.includes('等待实验数据') && sidebar?.includes('等待实验数据')
        && !document.querySelector('.chat-running-dock');
    },sid), 150);
    await latest();
    await snapshot('goal-wait');
    console.log('DESKTOP PASS');
    clearTimeout(timeout);
    app.exit(0);
  } catch (error) {
    console.error(error.stack);
    if (sid) console.log('STORED', (await session()).agent_name, (await currentSummary())?.chat_running);
    console.log('DISPLAY', await run(() => document.body.innerText.slice(-1650)));
    console.log('CONTROLS', await run(() => [...document.querySelectorAll('select')].filter(el=>el.getClientRects().length)
      .map(el=>[el.getAttribute('aria-label'),el.value,el.disabled,[...el.options].map(o=>o.value)])));
    await snapshot('failure');
    clearTimeout(timeout);
    app.exit(1);
  } finally {
    provider.closeAllConnections();
    provider.close();
  }
}));

provider.listen(0,'127.0.0.1', () => {
  process.argv.push('--test-instance');
  require('../main.cjs');
});
