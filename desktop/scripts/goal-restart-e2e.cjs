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
  const composer = 'textarea[placeholder^="下达新指令"]';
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
    const submit = 'form:has(' + composer + ') button[type="submit"]:enabled';
    await select('ready to send', submit);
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
    if (phase === 'before' || phase === 'settings') {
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
        document.querySelector('.studio-breadcrumb')?.title === 'restart-fixture' && !document.querySelector('#new-task-workdir')));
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
      await select('goal details', details);
      await click('暂停目标');
      const goal = await until('paused on disk', async () => {
        const value = await getGoal(scope);
        return value?.status === 'paused' && value;
      });
      scope.goal = goal.id;
      scope.rounds = goal.rounds_used;
      assert.equal((await completions(scope)).length, 0, 'result arrived before desktop exit');
      fs.writeFileSync(statePath, JSON.stringify(scope));
      console.log('PASS: refresh preserves the same review, one approval submitted once, paused before result');
    } else {
      const scope = JSON.parse(fs.readFileSync(statePath, 'utf8'));
      const event = await until('original result recovered', async () =>
        (await completions(scope)).find(e => e.identifier === scope.identifier && e.status === 'completed'));
      assert.equal((await completions(scope)).filter(e => e.identifier === scope.identifier).length, 1);
      assert.equal((await getGoal(scope)).id, scope.goal);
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
