// Invoked twice by test_goal_desktop_restart.py. Each invocation runs the real desktop.
const { app } = require('electron');
// This fixture uses only an environment credential, never the operator's macOS Keychain.
app.commandLine.appendSwitch('use-mock-keychain');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const fixtures = require('../test-instance.cjs');
const [phase, profile] = process.argv.slice(2);
const fixture = JSON.parse(fs.readFileSync(path.join(profile, 'fixture.json'), 'utf8'));
let articleVisits = 0;
if (phase === 'paper_browser') {
  const { DesktopBrowser } = require('../browser.cjs');
  const create = DesktopBrowser.prototype.create;
  DesktopBrowser.prototype.create = async function(...args) {
    const page = await create.apply(this, args);
    if (args[1]?.public_read_fallback) {
      await page.contents.session.protocol.handle('https', request => {
        assert.equal(request.url, fixture.paperPage);
        articleVisits += 1;
        return new Response(`<article><h1>Requested archive register</h1><main></main></article>
          <script>document.querySelector('main').textContent=${JSON.stringify(fixture.paperExcerpt)}</script>`,
        { headers: { 'content-type': 'text/html' } });
      });
    }
    return page;
  };
}
assert.equal(fs.statSync(path.join(profile, 'test-instance.json')).isFile(), true);
fixtures.createTestInstance = () => ({ root: profile, environment: fixture.environment });
const statePath = path.join(profile, 'restart-checkpoint.json');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let started = false;
const timer = setTimeout(() => { console.error('Desktop did not complete phase:', phase); app.quit(); process.exitCode = 1; }, 110000);

app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
  if (started || !win.webContents.getURL().includes('/desktop.html')) return;
  started = true;
  const run = (fn, ...args) => win.webContents.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
  const until = async (name, check) => {
    for (let attempt = 0; attempt < 240; attempt++) {
      const value = await check();
      if (value) return value;
      await sleep(125);
    }
    const text = await run(() => document.body.innerText.slice(-2600));
    throw Error('Timed out: ' + name + '\n' + text);
  };
  const api = route => run(async endpoint => {
    const r = await fetch(endpoint);
    if (!r.ok) throw Error(endpoint + ': HTTP ' + r.status);
    return r.json();
  }, route);
  const ui = text => run(value => document.body.innerText.includes(value), text);
  const bodyHas = (text, label) => run((result, marker) =>
    [...document.querySelectorAll('[data-message-result-body]')].some(node =>
      node.innerText.includes(result) && node.innerText.includes(marker)), text, label);
  const button = (label, click = false, root = 'body') => run((text, trigger, selector) => {
    const buttons = document.querySelector(selector)?.querySelectorAll('button') || [];
    const item = [...buttons].find(b => b.textContent.trim() === text && !b.disabled && b.getClientRects().length);
    if (item && trigger) item.click();
    return Boolean(item);
  }, label, click, root);
  const click = async (label, root) => {
    await until(label, () => button(label, false, root));
    assert(await button(label, true, root), label);
  };
  const select = async (name, selector) => {
    await until(name, () => run(s => !!document.querySelector(s) && !document.querySelector(s).disabled, selector));
    await run(s => document.querySelector(s).click(), selector);
  };
  const composer = '[data-composer] textarea[aria-label="消息输入"]';
  const typeDraft = async message => {
    await until('composer', () => run(s => !!document.querySelector(s) && !document.querySelector(s).disabled, composer));
    await run((s, value) => {
      const input = document.querySelector(s);
      input.focus();
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }, composer, message);
  };
  const send = async message => {
    await typeDraft(message);
    await until('ready to send', () => run(selector => {
      const submit = document.querySelector(selector)?.form?.querySelector('button[type="submit"]:enabled');
      submit?.click();
      return Boolean(submit);
    }, composer));
  };
  const reviews = async () => (await api('/api/human-review/queue')).reviews;
  const reload = async () => {
    const loaded = new Promise(resolve => win.webContents.once('did-finish-load', resolve));
    win.webContents.reload();
    await loaded;
  };
  const details = '[aria-label="查看目标状态"]';
  const toggle = 'input[aria-label="目标模式"]';
  const getGoal = async scope => (await api('/api/sessions/' + scope.sid + '/goal?workspace_id=' + encodeURIComponent(scope.workspace))).goal;
  const completions = async scope => (await api('/api/async-completions?session_id=' + scope.sid)).events;
  try {
    await until('desktop', () => button('新建任务'));
    if (['before', 'settings', 'stream', 'stage', 'paper_browser'].includes(phase)) {
      await click('新建任务');
      await until('workspace dialog', () => run(() => !!document.querySelector('#new-task-workdir')));
      await run(() => {
        const input = document.querySelector('#new-task-workdir');
        input.value = 'restart-fixture';
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      await click('添加', '[role="dialog"]');
      await click('创建任务', '[role="dialog"]');
      // A model catalog is already visible on the welcome screen. Do not type into its separate draft.
      await until('active fixture workspace', () => run(() =>
        document.querySelector('.studio-breadcrumb')?.textContent?.trim() === 'restart-fixture' && !document.querySelector('#new-task-workdir')));
    }
    if (phase === 'paper_browser') {
      await select('enable goal mode', toggle);
      await until('goal armed', () => run(s => document.querySelector(s)?.checked, toggle));
      await send(fixture.paperGoal);
      const scope = await until('workspace session', async () => {
        const session = (await api('/api/sessions')).sessions.find(s => s.workspace_id === 'restart-fixture');
        return session && { sid: session.session_id, workspace: session.workspace_id };
      });
      const goal = await until('browser evidence verified in same goal', async () => {
        const value = await getGoal(scope);
        return value?.status === 'completed' && value;
      });
      assert.equal(goal.rounds_used, 2);
      assert.equal(articleVisits, 1);
      await until('paper stage result rendered', () => bodyHas(fixture.paperStage, '阶段结果'));
      await until('verified original rendered as final result', () => bodyHas(fixture.paperFinal, '最终结果'));
      console.log('PASS: automatic browser fallback rendered only the pinned article and completed the original goal');
      return;
    }
    if (phase === 'stage') {
      await select('enable goal mode', toggle);
      await until('goal armed', () => run(s => document.querySelector(s)?.checked, toggle));
      await send(fixture.stageObjective);
      const scope = await until('workspace session', async () => {
        const session = (await api('/api/sessions')).sessions.find(s => s.workspace_id === 'restart-fixture');
        return session && { sid: session.session_id, workspace: session.workspace_id };
      });
      await until('second round starts without a new user message', async () => {
        const value = await getGoal(scope);
        return value?.rounds_used === 2 && value.status === 'running';
      });
      await until('stage result displayed during the second round', () => bodyHas(fixture.stageReply, '阶段结果'));
      assert.equal(await run(() => document.querySelectorAll('.goal-completion').length), 0);
      assert.equal(await bodyHas(fixture.stageReply, '最终结果'), false);
      assert.equal(await ui(fixture.stageFinal), false);
      assert((await fetch(fixture.releaseModel, { method: 'POST' })).ok);
      await until('final result displayed after continuation', () => bodyHas(fixture.stageFinal, '最终结果'));
      await until('goal completed', async () => (await getGoal(scope))?.status === 'completed');
      const receipt = () => run(final => {
        const labels = document.querySelectorAll('.goal-completion');
        const label = labels[0];
        if (labels.length !== 1 || !label.closest('[data-message-id]').innerText.includes(final)) return '';
        return label.innerText;
      }, fixture.stageFinal);
      const completed = await until('completion on the final goal reply', receipt);
      assert.match(completed, /目标模式已完成/);
      assert.match(completed, /总用时.*\d+.*[时分秒]/);
      assert(await bodyHas(fixture.stageReply, '阶段结果'));
      await send(fixture.ordinary);
      await until('ordinary chat restored', () => bodyHas(fixture.ordinaryReply, '最终结果'));
      assert.equal(await receipt(), completed);
      await reload();
      await until('ordinary response restored on reload', () => bodyHas(fixture.ordinaryReply, '最终结果'));
      assert.equal(await until('goal duration restored on reload', receipt), completed);
      console.log('PASS: stage shown while next round runs, final shown after completion, normal chat unchanged');
      return;
    }
    if (phase === 'stream') {
      await run(marker => {
        const OriginalSocket = window.WebSocket;
        const originalFetch = window.fetch.bind(window);
        window.fixtureStreamTrace = { heartbeat: false, cut: false, recovered: false, chatConnections: 0 };
        window.fetch = async (...args) => {
          const result = await originalFetch(...args);
          if (window.fixtureStreamTrace.cut && result.ok &&
              /\/api\/sessions\/[a-f0-9-]+(?:\?|$)/.test(result.url)) {
            const snapshot = await result.clone().json();
            window.fixtureStreamTrace.recovered ||= snapshot.messages?.some(message =>
              message.role === 'assistant' && message.content === marker);
          }
          return result;
        };
        window.WebSocket = class extends OriginalSocket {
          constructor(url, protocols) {
            super(url, protocols);
            if (!String(url).includes('/ws/chat?')) return;
            window.fixtureStreamTrace.chatConnections += 1;
            let cutThisSocket = false;
            this.addEventListener('message', event => {
              if (cutThisSocket) {
                event.stopImmediatePropagation();
                return;
              }
              let raw;
              try { raw = JSON.parse(event.data); } catch { return; }
              const data = raw.metadata?.tcode?.legacy || raw;
              if (data.type === 'stream_heartbeat') window.fixtureStreamTrace.heartbeat = true;
              if (data.done === true && data.role === 'assistant' && String(data.content).includes(marker)) {
                // Drop the live terminal packet, forcing the app to read the
                // committed snapshot after a genuine socket close.
                event.stopImmediatePropagation();
                cutThisSocket = true;
                window.fixtureStreamTrace.cut = true;
                this.close(4000, 'fixture reconnect');
              }
            });
          }
        };
      }, fixture.slowReply);
      await send(fixture.slowPrompt);
      await until('visible model wait after a real stream heartbeat', () => run(() =>
        window.fixtureStreamTrace.heartbeat && document.body.innerText.includes('等待主模型响应')));
      const response = await fetch(fixture.releaseModel, { method: 'POST' });
      assert(response.ok);
      await until('terminal chat socket dropped', () => run(() => window.fixtureStreamTrace.cut));
      await until('resync fetch recovered the committed answer', () => run(() => window.fixtureStreamTrace.recovered));
      await until('original answer restored from durable chat', () => run(text =>
        [...document.querySelectorAll('[data-message-result-body]')].some(node => node.innerText.includes(text)),
      fixture.slowReply));
      const sessions = await api('/api/sessions');
      const sid = sessions.sessions.find(session => session.workspace_id === 'restart-fixture')?.session_id;
      assert(sid);
      const snapshot = await api('/api/sessions/' + sid + '?workspace_id=restart-fixture');
      assert.equal(snapshot.messages.filter(message => message.role === 'user' && message.content === fixture.slowPrompt).length, 1);
      assert.equal(snapshot.messages.filter(message => message.role === 'assistant' && message.content === fixture.slowReply).length, 1);
      await send(fixture.ordinary);
      await until('normal chat uses a new connection', () => ui(fixture.ordinaryReply));
      assert.equal(await run(() => window.fixtureStreamTrace.chatConnections), 2,
        'only the two explicit sends may open a chat stream');
      console.log('PASS: model wait heartbeat, durable snapshot after socket cutoff, normal chat on new transport');
      return;
    }
    if (phase === 'settings') {
      const command = async label => {
        await select('open search', '.studio-command-trigger');
        await until('visible command palette', () => run(() => !!document.querySelector('.command-palette')));
        await until(label, () => run(text => {
          const option = [...document.querySelectorAll('[data-result-index]')].find(b => b.querySelector('b')?.textContent === text);
          if (option) option.click();
          return !!option;
        }, label));
      };
      const draft = () => run(s => document.querySelector(s).value, composer);
      await typeDraft('保留这段尚未发送的草稿');
      await command('起草实验分支请求');
      await click('取消', 'dialog.feedback-dialog');
      assert.equal(await draft(), '保留这段尚未发送的草稿');
      await command('起草实验分支请求');
      await click('追加到草稿', 'dialog.feedback-dialog');
      await until('preserved and appended', async () => (await draft()).startsWith('保留这段尚未发送的草稿\n请从当前任务'));
      await typeDraft('');
      await command('起草任务计划请求');
      await until('empty draft prefilled', async () => (await draft()).startsWith('请先为当前任务制定计划'));
      await command('设置：模型与执行');
      await select('expand model providers', '.settings-provider-details > summary');
      await click('编辑服务', '.model-service-card');
      await run(() => {
        const sel = document.querySelector('select[aria-label="本次测试模型"]');
        sel.value = 'fixture-secondary'; sel.dispatchEvent(new Event('change', {bubbles:true}));
      });
      await click('测试连接', '.model-service-form');
      await until('named non-stream probe receipt', () => ui('fixture-secondary · Restart fixture：文本响应正常；流式和工具调用未验证'));
      await click('取消', '.model-service-form');
      await select('close settings', '[aria-label="关闭设置窗口"]');
      console.log('PASS: shortcut cancellation and append protected draft; only selected model was probed');
      return;
    }
    if (phase === 'before') {
      await select('enable goal mode', toggle);
      await until('goal armed', () => run(s => document.querySelector(s)?.checked === true, toggle));
      await send(fixture.objective);
      const pending = await until('pending review', async () => (await reviews()).find(r => r.status === 'pending_review'));
      assert.equal(pending.tool_args.text, fixture.input);
      assert((await fetch(fixture.probe).then(r => r.json())).submitted === 0, 'tool ran before review');
      const scope = { sid: pending.review_data.session_id, workspace: 'restart-fixture' };
      assert(scope.sid, 'review must carry original session ownership');
      assert((await getGoal(scope))?.id, 'review session must belong to the test workspace');
      await until('review card', () => button('查看并审核', false, '[aria-label="计算审核申请"]'));
      await reload();
      await select('reopen original session', '[data-session-id="' + scope.sid + '"]');
      await until('same persisted review', () => button('查看并审核', false, '[aria-label="计算审核申请"]'));
      const restored = (await reviews()).filter(r => r.status === 'pending_review');
      assert.deepEqual(restored.map(r => r.id), [pending.id]);
      assert.deepEqual(restored[0].tool_args, pending.tool_args);
      await click('查看并审核', '[aria-label="计算审核申请"]');
      await click('批准本次计算');
      await until('submitted once and receipt persisted', async () => {
        const issue = (await api('/api/symphony/local-issues?workspace_id=' + encodeURIComponent(scope.workspace))).issues
          .find(i => i.workspace?.job_id);
        return issue && (await fetch(fixture.probe).then(r => r.json())).submitted === 1 && issue;
      }).then(issue => {
        scope.identifier = issue.identifier;
        scope.job = issue.workspace.job_id;
      });
      if (fixture.dataRestart) {
        const {tenant_id,user_id,workspace_id} = await api('/api/sessions/' + scope.sid + '?workspace_id=' + scope.workspace);
        scope.owner = {tenant_id,user_id,workspace_id};
        assert(tenant_id && user_id && workspace_id === scope.workspace);
        await until('remote work active', async () => (await getGoal(scope)).status === 'waiting_external');
        await select('open from header', 'button.task-goal-summary[aria-label*="等待已有计算"]');
        await click('等待实验数据');
        await run(() => {
          const input = document.querySelector('dialog .goal-entry textarea');
          input.value = '等待第二批重复读数';
          input.dispatchEvent(new Event('input', {bubbles:true}));
        });
        await click('确认等待');
        await until('data hold', () => ui('等待第二批重复读数'));
      } else if (!fixture.autoRestart) {
        await select('goal details', details);
        await click('暂停目标');
      }
      const goal = await until('persisted goal before shutdown', async () => {
        const value = await getGoal(scope);
        if (fixture.autoRestart) return value?.status === 'waiting_external' && value.mcp_wait_started_at && !value.pending_preparation_job && value;
        if (fixture.dataRestart) return value?.status === 'waiting_data' && value.data_wait_started_at && value;
        return value?.status === 'paused' && value;
      });
      scope.deadline = goal.deadline;
      scope.goal = goal.id;
      scope.rounds = goal.rounds_used;
      assert.equal((await completions(scope)).length, 0, 'result arrived before desktop exit');
      fs.writeFileSync(statePath, JSON.stringify(scope));
      console.log('PASS: refresh preserves the same review, one approval submitted once', goal.status);
    } else {
      const scope = JSON.parse(fs.readFileSync(statePath, 'utf8'));
      const event = await until('original result recovered', async () =>
        (await completions(scope)).find(e => e.identifier === scope.identifier && e.status === 'completed'));
      assert.equal((await completions(scope)).filter(e => e.identifier === scope.identifier).length, 1);
      assert.equal((await getGoal(scope)).id, scope.goal);
      if (fixture.dataRestart) {
        const probe = () => fetch(fixture.probe).then(r => r.json());
        assert.equal((await getGoal(scope)).status, 'waiting_data');
        const qs = '?workspace_id=' + encodeURIComponent(scope.workspace);
        const project = '/api/research/projects/' + scope.project;
        const post = (route,body) => run(async (url,payload) => {
          const response = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
          if (!response.ok) throw Error(url + ' ' + response.status + ' ' + await response.text());
          return response.json();
        }, route + qs,body);
        await post('/api/sessions/'+scope.sid+'/research', {research_id:scope.project});
        const {hypothesis:{hypothesis_id}} = await post(project+'/hypotheses',{statement:'校准后漂移量降低'});
        await post('/api/research/hypotheses/'+hypothesis_id+'/status', {status:'approved'});
        const {experiment} = await post(project+'/experiments',{hypothesis_id,title:'仪器复测'});
        await select('reopen original session', '[data-session-id="' + scope.sid + '"]');
        await until('receipt is a job result', () => ui('异步作业回执'));
        await click('查看目标进度');
        await until('verified receipt on hold', () => ui('1 / 1 份回执已核验'));
        assert.equal(await button('继续此任务'), false);
        await click('返回', 'dialog[open]');
        await select('ordinary chat while waiting for data',toggle);
        assert.equal(await run(s => document.querySelector(s).checked,toggle),false);
        assert.equal((await getGoal(scope)).status,'waiting_data');
        await select('return to target guidance',toggle);
        await select('data hold details',details);
        await click('关联已有实验');
        await until('owned experiment offered', () => ui('仪器复测'));
        await run(id => {
          const select = document.querySelector('dialog[open] .goal-entry select');
          select.value = id;
          select.dispatchEvent(new Event('change',{bubbles:true}));
        },experiment.experiment_id);
        await click('确认关联');
        await until('experiment linked', () => button('保存实验快照'));
        assert.equal((await getGoal(scope)).experiment.experiment_id, experiment.experiment_id);
        const fill = (name,value) => run((prefix,text) => {
          const label = [...document.querySelectorAll('dialog .goal-entry label')].find(node => node.textContent.trim().startsWith(prefix));
          const field = label?.querySelector('input,select') || document.querySelector('dialog .goal-entry [aria-label="' + prefix + '"]');
          if (!field) throw Error('Missing batch field ' + prefix);
          field.value = text;
          field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input', {bubbles:true}));
        },name,value);
        await click('记录批次');
        await fill('批次名称','校准前');
        assert.equal(await button('继续目标'), false, 'do not discard an unsaved draft by resuming');
        await click('返回', 'dialog[open]');
        await click('继续填写');
        assert.equal(await run(() => document.querySelector('dialog[open] .goal-entry input').value), '校准前');
        await fill('指标','漂移量');
        await fill('单位','mm');
        await fill('实验条件','室温');
        await fill('最少重复次数','3');
        await fill('均值阈值','0.10');
        await click('导入 CSV / TSV');
        await run(() => {
          const table = new File(['drift\n0.12\n0.13\n0.14\n'],'drift.csv',{type:'text/csv'});
          const transfer = new DataTransfer();
          transfer.items.add(table);
          const input = document.querySelector('dialog .goal-entry input[type="file"]');
          input.files = transfer.files;
          input.dispatchEvent(new Event('change', {bubbles:true}));
        });
        await fill('读数列名','drift');
        await click('预览并核对');
        await until('negative result is retained', () => ui('均值未达标'));
        assert.equal((await getGoal(scope)).batches?.length || 0, 0);
        await click('仅保存记录');
        await until('saved first batch', () => button('记录批次'));
        const saved = await getGoal(scope);
        assert.equal(saved.status,'waiting_data');
        assert.equal(saved.batches[0].values.length,3);
        assert.equal(saved.batches[0].sha256.length,64);
        assert.equal(saved.rounds_used,scope.rounds);
        await run(() => document.querySelector('dialog .goal-disclose').click());
        await until('recorded original file', () => button('下载原表'));
        await until('revision entry', () => button('更正这批数据'));
        await click('记录批次');
        await fill('批次名称','校准后');
        await fill('对照基线',saved.batches[0].id);
        await fill('实验条件','不同条件');
        await fill('原始读数','0.09, 0.10, 0.11');
        await click('预览并核对');
        await until('mismatch visible', () => ui('条件不同'));
        assert.equal(await button('保存并继续分析'),false);
        assert.equal((await probe()).resumed,0);
        await click('返回修改');
        await fill('实验条件','室温');
        await click('预览并核对');
        await until('threshold met', () => ui('均值达标'));
        await click('保存并继续分析');
        await until('analysis with original receipt and both batches', () => ui(fixture.resumedReply));
        await until('unverified analysis stays a stage', () => bodyHas(fixture.resumedReply,'阶段结果'));
        assert.equal(await button('接受当前结果并完成'), false);
        const resumed = await getGoal(scope);
        assert.equal(resumed.batches.length,2);
        assert.equal(resumed.batches[1].delta,-0.03);
        assert.equal(resumed.rounds_used,scope.rounds+1);
        assert.equal(resumed.data_wait_started_at,undefined);
        assert.equal((await probe()).submitted,1);
        await select('results and archive',details);
        await select('open baseline from comparison', 'dialog[open] .goal-baseline');
        await until('citation history shown', () => ui('轮答复或进展明确引用'));
        assert(await button('下载原表'));
        await select('collapse baseline','dialog[open] [data-batch-number="1"]');
        await click('保存实验快照');
        await run(() => {
          const note = document.querySelector('dialog[open] .goal-entry textarea');
          note.value='保留两批读数和未达标的基线';
          note.dispatchEvent(new Event('input',{bubbles:true}));
        });
        await click('确认保存快照');
        await until('record persisted',()=>ui('快照已保存'));
        const stored = (await api(project+'/experiments'+qs)).experiments.find(item => item.experiment_id === experiment.experiment_id);
        assert.equal(stored.goal_records.length, 1);
        const [record] = stored.goal_records;
        assert.equal(record.note,'保留两批读数和未达标的基线');
        assert.equal(record.jobs[0].identifier, scope.identifier);
        assert.equal(record.jobs[0].validated, true);
        assert.equal(record.batches[0].meets_threshold, false);
        assert.equal(record.batches[1].delta,-0.03);
        assert.deepEqual(record.batch_usage.at(-1).provided,[1,2]);
        assert.deepEqual(record.batch_usage.at(-1).cited,[1,2]);
        const csv = await run(async path => (await fetch(path)).text(),
          '/api/sessions/'+scope.sid+'/goal/'+scope.goal+'/batches/'+record.batches[0].id+'/original'+qs);
        assert(csv.includes('drift') && csv.includes('0.13'));
        assert.equal((await probe()).submitted,1);
        console.log('PASS: original MCP receipt on hold across restart, checked baseline, explicit resume, linked experiment snapshot and original CSV');
        return;
      }
      if (fixture.autoRestart) {
        await until('automatic model request with the original result', async () =>
          (await fetch(fixture.probe).then(r => r.json())).resumed > 0);
        const resumed = await getGoal(scope);
        assert.equal(resumed.rounds_used, scope.rounds + 1);
        assert.equal(resumed.mcp_wait_started_at, undefined);
        assert(resumed.deadline > scope.deadline);
        await select('reopen original session', '[data-session-id="' + scope.sid + '"]');
        await until('automatic response', () => ui(fixture.resumedReply));
        await until('failed acceptance is not a final result', () => bodyHas(fixture.resumedReply,'阶段结果'));
        assert.equal(await button('接受当前结果并完成'), false);
        await until('job receipt routes to goal', () => button('查看目标进度'));
        assert.equal((await getGoal(scope)).rounds_used, scope.rounds + 1);
        console.log('PASS: automatic result processing after real restart without user input');
        return;
      }
      const goal = await getGoal(scope);
      assert.equal(goal.status, 'paused');
      assert.equal(goal.rounds_used, scope.rounds);
      const probe = () => fetch(fixture.probe).then(r => r.json());
      assert.equal((await probe()).resumed, 0);
      const issue = (await api('/api/symphony/local-issues?workspace_id=' + encodeURIComponent(scope.workspace))).issues
        .find(i => i.identifier === event.identifier);
      assert.equal(issue.workspace.job_id, scope.job);
      assert.equal((await reviews()).filter(r => r.status === 'pending_review').length, 0);
      await select('reopen original session', '[data-session-id="' + scope.sid + '"]');
      await select('restored goal', details);
      await click('查看原任务结果');
      const jobDialog = '[aria-label="异步任务详情"]';
      await until('opened original job only', () => run((s, id) => document.querySelector(s)?.textContent.includes(id), jobDialog, scope.identifier));
      await click('关闭', jobDialog);
      assert.equal((await getGoal(scope)).status, 'paused');
      await send(fixture.guidance);
      await until('paused guidance acknowledged', () => ui('目标指导已保存，进入下一轮时读取'));
      assert.equal((await getGoal(scope)).status, 'paused');
      await select('restored goal', details);
      await click('继续目标');
      await until('original request, guidance and result in resumed model request', async () => (await probe()).resumed > 0);
      await until('resumed response', () => ui(fixture.resumedReply));
      assert.equal((await getGoal(scope)).rounds_used, scope.rounds + 1);
      await select('turn off goal mode', toggle);
      if (await button('暂停并聊天')) await click('暂停并聊天');
      await until('ordinary mode', () => run(s => document.querySelector(s)?.checked === false, toggle));
      await send(fixture.ordinary);
      await until('ordinary reply', () => ui(fixture.ordinaryReply));
      assert.equal((await probe()).submitted, 1);
      assert.equal((await completions(scope)).filter(e => e.identifier === scope.identifier).length, 1);
      console.log('PASS: real restart restored original job; stayed paused; explicitly resumed; ordinary chat works');
    }
  } catch (error) {
    console.error(error);
    process.exitCode = 1;
  } finally {
    clearTimeout(timer);
    app.quit();
  }
}));
process.argv.push('--test-instance');
require('../main.cjs');
