// The desktop renderer, WebSocket, session storage, and prediction API are real.
// Only the model provider is replaced by a loopback fixture.
const { app } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const fixtures = require('../test-instance.cjs');

app.commandLine.appendSwitch('use-mock-keychain');
const reply = '我可以先列出本次改动的验收场景。';
const arithmetic = '7 × 8 等于几？请只回复数字。';
const suggestion = '先列出验收场景，暂时不要修改文件。';
const reloadPrompt = '请列出页面重新加载后的验证步骤。';
const recoveredReply = '页面重新加载后，先确认会话仍然存在。';
const recoveredSuggestion = '再检查重新加载前的回复是否已保存。';
const sidePrompt = '邮件标题不能再写成日报，应该改为周报。这样改更合适吗？';
const sideReply = '现在的报告覆盖整周，标题用周报更准确。';
const sideSuggestion = '把这个问题告诉主线程';
const followUp = '如何核对这次调整是否生效？';
const mainPrompt = '写一行邮件标题，暂定为日报。';
const relaySummary = '报告覆盖整周，用户要求把标题改为周报。';
const corrected = '本周工作周报';
let mainRequested, releaseMain;
const mainStarted = new Promise(resolve => { mainRequested = resolve; });
const mainHeld = new Promise(resolve => { releaseMain = resolve; });
const relayCalls = [];
const predictionCalls = [];
const inlineAnswers = [];
let sideAnswers = 0;
let signalReloadTurnStarted, releaseReloadTurn;
const reloadTurnStarted = new Promise(resolve => { signalReloadTurnStarted = resolve; });
const reloadTurnReleased = new Promise(resolve => { releaseReloadTurn = resolve; });
let fixture;
const provider = http.createServer(async (request, response) => {
  if (request.url !== '/v1/chat/completions') {
    response.writeHead(404).end();
    return;
  }
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const body = JSON.parse(Buffer.concat(chunks).toString());
  const prediction = body.messages.some(message => message.role === 'system' && message.content.includes('聊天输入框的预测器'));
  if (prediction) predictionCalls.push(body);
  const instruction = body.messages.find(m => ['system', 'user'].includes(m.role)
    && String(m.content).includes('[客户端格式提示') && String(m.content).includes('<tcode-next>'));
  const inline = Boolean(instruction);
  if (instruction?.role === 'user') assert.equal(instruction, body.messages.at(-2));
  assert(!body.messages.some(m => m.role === 'assistant' && String(m.content).includes('<tcode-next>')),
    'a suggestion must not be replayed in model-visible assistant history');
  const userIncludes = text => body.messages.some(message => message.role === 'user' && String(message.content).includes(text));
  const isSideTurn = userIncludes(sidePrompt);
  const isMainTurn = !isSideTurn && userIncludes(mainPrompt);
  const isReloadTurn = !isMainTurn && !isSideTurn && userIncludes(reloadPrompt);
  const isArithmetic = String(body.messages.findLast(message => message.role === 'user')?.content).includes(arithmetic);
  const relayed = userIncludes(relaySummary);
  const canRelay = body.tools?.some(tool => tool.function?.name === 'relay_to_main');
  if (canRelay) relayCalls.push({isSideTurn, requested:userIncludes(sideSuggestion)});
  if (isMainTurn && body.stream && !prediction && !relayed) {
    mainRequested();
    await mainHeld;
    if (response.destroyed) return;
  }
  if (isReloadTurn && body.stream && !prediction) {
    signalReloadTurnStarted();
    await reloadTurnReleased;
  }
  // A model occasionally prints a tool request in plain text. It must
  // neither reach the user/predictor nor trigger an actual tool.
  const malformed = isSideTurn && body.stream && !prediction && !canRelay && ++sideAnswers === 1;
  const answer = isArithmetic ? '56' : malformed ? '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="relay_to_main">'
      : isSideTurn ? sideReply : isMainTurn ? (relayed ? corrected : '旧标题日报') : isReloadTurn ? recoveredReply : reply;
  const invoke = canRelay && isSideTurn && userIncludes(sideSuggestion);
  const hint = inline && !malformed && !invoke && !isMainTurn
    ? (isSideTurn ? sideSuggestion : isReloadTurn ? recoveredSuggestion : suggestion) : '';
  if (hint) {
    inlineAnswers.push(isSideTurn ? 'side' : isReloadTurn ? 'reload' : 'primary');
    if (isSideTurn) assert(instruction.content.includes('这是侧聊'));
  }
  const tail = hint ? '\n<tcode-next>' + hint + '</tcode-next>' : '';
  const content = answer + tail;
  const message = invoke ? {role:'assistant', tool_calls:[{
    id:'relay_one', type:'function', function:{name:'relay_to_main',
      arguments:JSON.stringify({summary:relaySummary})},
  }]} : {role:'assistant', content};
  const finish = invoke ? 'tool_calls' : 'stop';
  const envelope = { id: 'fixture-completion', created: 1, model: 'offline' };
  if (body.stream) {
    response.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const first = invoke ? {...message, tool_calls:[{...message.tool_calls[0], index:0}]} : message;
    const parts = tail ? [{...first, content:answer + tail.slice(0,3)}, {content:tail.slice(3,9)}, {content:tail.slice(9)}] : [first];
    for (const [delta, finish_reason] of [...parts.map(part => [part, null]), [{}, finish]]) {
      response.write(`data: ${JSON.stringify({
        ...envelope, object: 'chat.completion.chunk', choices: [{ index: 0, delta, finish_reason }],
      })}\n\n`);
    }
    response.end('data: [DONE]\n\n');
  } else {
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({
      ...envelope, object: 'chat.completion',
      choices: [{ index: 0, message, finish_reason: finish }],
    }));
  }
});

const createFixture = fixtures.createTestInstance;
fixtures.createTestInstance = (...args) => {
  fixture = createFixture(...args);
  fixture.environment.TCODE_EXPOSE_OUTCOME_VALIDATION = '1';
  const configRoot = fixture.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(configRoot, { recursive: true });
  fs.writeFileSync(path.join(configRoot, 'tcode.json'), JSON.stringify({
    model: 'fixture/offline',
    provider: { fixture: { npm: '@ai-sdk/openai-compatible', options: {
      baseURL: `http://127.0.0.1:${provider.address().port}/v1`, apiKey: 'fixture-only',
    }, models: { offline: { name: '离线验收模型' } } } },
    embeddings: { enabled: false },
  }));
  return fixture;
};

let started = false;
const timer = setTimeout(() => { console.error('Desktop prediction test timed out'); app.exit(1); }, 70_000);
app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
  if (started || !win.webContents.getURL().endsWith('/desktop.html')) return;
  started = true;
  const run = (fn, ...args) => win.webContents.executeJavaScript(`(${fn})(...${JSON.stringify(args)})`);
  try {
    const conversation = run(async (expectedReply, expectedSuggestion, promptAfterReload, shortPrompt) => {
      async function wait(label, check) {
        for (let i = 0; i < 160; i++) {
          const value = check();
          if (value) return value;
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        throw Error(`${label}; prediction requests: ${JSON.stringify(requests)}\n${document.body.innerText.slice(-1200)}`);
      }
      const requests = [];
      let startedPredictions = 0;
      const fetchRequest = window.fetch.bind(window);
      window.fetch = async (resource, init) => {
        if (String(resource).endsWith('/composer-prediction')) startedPredictions++;
        const response = await fetchRequest(resource, init);
        if (String(resource).endsWith('/composer-prediction')) {
          requests.push({ status: response.status, body: await response.clone().json() });
        }
        return response;
      };
      const click = async (label, root = document) => {
        const button = await wait(label, () => [...root.querySelectorAll('button')].find(item =>
          item.getClientRects().length && !item.disabled && item.textContent.trim() === label));
        button.click();
      };
      await click('新建任务');
      const workdir = await wait('workspace name', () => document.querySelector('#new-task-workdir'));
      workdir.value = 'composer-prediction';
      workdir.dispatchEvent(new Event('input', { bubbles: true }));
      await click('添加并创建任务');
      await wait('active workspace', () => document.querySelector('.studio-breadcrumb')?.textContent?.trim() === 'composer-prediction' && !workdir.isConnected);
      const input = await wait('composer', () => document.querySelector('[data-composer] textarea[aria-label="消息输入"]'));
      const type = text => {
        input.focus();
        input.value = text;
        input.dispatchEvent(new Event('input', { bubbles: true }));
      };
      const key = key => input.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));
      type(shortPrompt);
      (await wait('submit arithmetic', () => input.form.querySelector('button[type="submit"]:enabled'))).click();
      await wait('short answer', () => [...document.querySelectorAll('[data-message-result-body]')]
        .some(row => row.innerText.split('\n').some(line => line.trim() === '56')));
      const sessions = await (await fetch('/api/sessions')).json();
      const sessionId = sessions.sessions.find(session => session.workspace_id === 'composer-prediction').session_id;
      const readSession = async () => (await fetch(`/api/sessions/${sessionId}`)).json();
      let last;
      for (let i = 0; i < 80; i++) {
        last = (await readSession()).messages.at(-1);
        if (last?.metadata?.native_chat_request_id) break;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      if (!last?.metadata?.skip_composer_prediction || last?.content !== '56') {
        throw Error('short answer lacks the closed-turn marker');
      }
      await new Promise(resolve => setTimeout(resolve, 650));
      if (startedPredictions || input.getAttribute('aria-describedby')) {
        throw Error('simple arithmetic started a prediction');
      }
      type('只分析此次改动，暂时不要修改文件。');
      const send = await wait('send enabled', () => input.form.querySelector('button[type="submit"]:enabled'));
      send.click();
      await wait('reply in the chat', () => document.querySelector('[data-chat-timeline]')?.textContent.includes(expectedReply));
      await wait('prediction in the composer', () => input.placeholder === expectedSuggestion);
      if (input.closest('.composer-input-card').textContent.includes('正在生成建议…')) {
        throw Error('prediction progress remained after the suggestion arrived');
      }
      type('我先写自己的消息');
      if (input.placeholder === expectedSuggestion) throw Error('prediction should be hidden while typing');
      type('');
      await wait('same suggestion after clearing a draft', () => input.placeholder === expectedSuggestion);
      if (input.value || key('Tab') || input.value !== expectedSuggestion) throw Error('Tab did not turn the suggestion into a draft');
      type('');
      await wait('same suggestion after removing the accepted draft', () => input.placeholder === expectedSuggestion);
      const session = await readSession();
      const final = session.messages.at(-1);
      if (final.content !== expectedReply || final.metadata?.composer_suggestion !== expectedSuggestion
          || !final.metadata?.skip_composer_prediction || startedPredictions) {
        throw Error('expected a clean assistant reply and one separate hint in its metadata');
      }
      if (session.messages.some(message => message.role === 'user' && message.content === expectedSuggestion)) {
        throw Error('Tab sent the suggestion instead of staging it');
      }

      await click('新建任务');
      const dialog = await wait('second conversation dialog', () => document.querySelector('#new-task-heading')?.closest('[role="dialog"]'));
      await click('创建任务', dialog);
      await wait('second active conversation', () => {
        const active = document.querySelector('[data-session-id][aria-current="true"]');
        return !dialog.isConnected && active && active.dataset.sessionId !== sessionId;
      });
      if (input.placeholder === expectedSuggestion) throw Error('suggestion leaked to another conversation');
      const previous = await wait('previous conversation', () => document.querySelector(`[data-session-id="${CSS.escape(sessionId)}"]`));
      previous.click();
      await wait('same suggestion after reactivating the original conversation', () => input.placeholder === expectedSuggestion);

      type(promptAfterReload);
      await wait('send the second turn', () => input.form.querySelector('button[type="submit"]:enabled')).then(button => button.click());
      return requests;
    }, reply, suggestion, reloadPrompt, arithmetic);
    assert.deepEqual(await conversation, []);
    assert.equal(predictionCalls.length, 0);
    assert.equal(inlineAnswers.filter(x => x === 'primary').length, 1);
    console.log('PASS: simple chat skipped the hint, the open reply supplied it without a prediction request');

    await reloadTurnStarted;
    const reload = async () => {
      const loaded = new Promise(resolve => win.webContents.once('did-finish-load', resolve));
      win.webContents.reload();
      await loaded;
    };
    await reload();
    releaseReloadTurn();
    const expectRestoredSuggestion = () => run(async (expectedReply, expectedSuggestion) => {
      for (let i = 0; i < 240; i++) {
        const input = document.querySelector('[data-composer] textarea[aria-label="消息输入"]');
        if (input?.placeholder === expectedSuggestion && document.querySelector('[data-chat-timeline]')?.textContent.includes(expectedReply)) {
          if (input.value) throw Error('restored suggestion overwrote the draft');
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      throw Error(`prediction did not recover after reload\n${document.body.innerText.slice(-1200)}`);
    }, recoveredReply, recoveredSuggestion);
    await expectRestoredSuggestion();
    await reload();
    await expectRestoredSuggestion();
    assert.equal(predictionCalls.length, 0);
    assert.equal(inlineAnswers.filter(x => x === 'reload').length, 1);

    await run(async prompt => {
      const wait = async check => {
        for (let i = 0; i < 180; i++) {
          const result = check();
          if (result) return result;
          await new Promise(resolve => setTimeout(resolve, 60));
        }
        throw Error('side chat did not become ready: ' + document.body.innerText.slice(-1200));
      };
      const open = await wait(() => document.querySelector('button.side-chat-trigger'));
      open.click();
      const input = await wait(() => {
        const field = document.querySelector('[data-testid="side-chat-panel"] textarea[aria-label="侧聊问题"]');
        return field && !field.disabled && field;
      });
      const card = input.closest('.composer-input-card');
      if (!card || !card.querySelector('.composer-upload-toggle') ||
          !card.querySelector('.composer-config-row .composer-model-slot') || card.querySelector('.composer-goal-slot')) {
        throw Error('side chat must share attachment and model controls without goal mode');
      }
      input.value = prompt;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      const send = await wait(() => card.querySelector('button[type="submit"][aria-label="发送消息"]:enabled'));
      send.click();
    }, sidePrompt);
    await run(async (expectedReply, expectedSuggestion, mainSuggestion) => {
      const panel = document.querySelector('[data-testid="side-chat-panel"]');
      const input = panel.querySelector('textarea[aria-label="侧聊问题"]');
      for (let i = 0; i < 180 && input.placeholder !== expectedSuggestion; i++) {
        await new Promise(resolve => setTimeout(resolve, 60));
      }
      if (input.placeholder !== expectedSuggestion) throw Error('side chat did not display its own suggestion');
      if (panel.innerText.includes('DSML') || panel.innerText.includes('tcode-next')) throw Error('internal markup in the side chat');
      if (!panel.querySelector('.main-chat-row--user .message-enter')
          || !panel.querySelector('.main-chat-row--agent [data-message-result-body]')?.textContent.includes(expectedReply)) {
        throw Error('side chat did not render the shared user and assistant bubbles');
      }
      const edit = panel.querySelector('[aria-label="编辑消息"]');
      const branch = panel.querySelector('[aria-label="从此回答分支到新聊天"]');
      if (!edit || !branch?.parentElement.textContent.includes('不复制临时文件')) {
        throw Error('side chat must expose its own edit and branch actions');
      }
      edit.click();
      const editor = panel.querySelector('.user-message-editor');
      if (!editor?.textContent.includes('从这里重新运行侧聊') || document.querySelectorAll('.user-message-editor').length !== 1) {
        throw Error('side edit not confined to side chat');
      }
      editor.querySelector('textarea').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      if (document.querySelector('.user-message-editor')) throw Error('side edit was not dismissed');
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
      if (input.value !== expectedSuggestion || panel.textContent.includes('正在回复…')) {
        throw Error('side chat Tab did not fill the draft without sending it');
      }
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      if (input.placeholder !== expectedSuggestion) throw Error('side chat lost the suggestion after clearing the draft');
      const main = document.querySelector('textarea[aria-label="消息输入"]');
      if (main.value || main.placeholder !== mainSuggestion) throw Error('side chat altered the main composer');
    }, sideReply, sideSuggestion, recoveredSuggestion);
    assert.equal(predictionCalls.length, 0);
    assert.equal(sideAnswers, 2, 'text-only tool proposals must be regenerated exactly once');
    assert.deepEqual(inlineAnswers, ['primary', 'reload', 'side']);
    assert.deepEqual(relayCalls, []);
    const unconfirmedDrafts = () => run(() => [...document.querySelectorAll('[data-local-drafts] summary')]
      .filter(row => row.textContent.includes('发送待核实')).map(row => row.textContent));
    const beforeMain = await unconfirmedDrafts();
    const mainId = await run(prompt => {
      const input = document.querySelector('textarea[aria-label="消息输入"]');
      input.value = prompt;
      input.dispatchEvent(new Event('input', { bubbles:true }));
      input.form.requestSubmit();
      return document.querySelector('[data-session-id][aria-current="true"]').dataset.sessionId;
    }, mainPrompt);
    await mainStarted;
    assert.deepEqual(await unconfirmedDrafts(), beforeMain,
      'a live main request should not add a draft that needs manual reconciliation');
    const turnLog = () => fs.readFileSync(path.join(fixture.root, 'runtime/.tcode/session_events', mainId + '.jsonl'), 'utf8')
      .trim().split('\n').map(line => JSON.parse(line)).filter(event => event.event_type === 'turn.state');
    const turn = turnLog().at(-1).payload.turn_id;
    await run(async (id, text) => {
      const side = document.querySelector('[data-testid="side-chat-panel"]');
      const input = side.querySelector('textarea[aria-label="侧聊问题"]');
      const key = key => input.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles:true, cancelable:true }));
      const queue = async () => (await (await fetch('/api/chat/guidance/' + id)).json()).items;
      if (input.placeholder !== text || key('Tab') || input.value !== text || (await queue()).length) {
        throw Error('a prediction must remain only a draft until sent');
      }
      key('Enter');
      for (let i = 0; i < 160; i++) {
        if (side.querySelector('[data-side-drafts] details')) throw Error('manual reconciliation during a live side request');
        if (side.innerText.includes('已转达主线程') && (await queue()).length) return;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      throw Error('side chat did not submit a relay during the held main call');
    }, mainId, sideSuggestion);
    // The default native policy handles a steer at a safe point. Let the old
    // answer return and verify that it cannot finish the turn uncorrected.
    releaseMain();
    await run(async (id, expected, summary) => {
      const side = document.querySelector('[data-testid="side-chat-panel"]');
      for (let i = 0; i < 240; i++) {
        const main = document.querySelector('[data-chat-timeline]');
        if ([...main.querySelectorAll('[data-message-result-body]')].at(-1)?.innerText.includes(expected)
          && main.innerText.includes(summary)
          && main.querySelectorAll('.side-relay-source button').length === 1
          && side.innerText.includes('主线程已在本轮接入') && !side.querySelector('[data-side-drafts] details')) {
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      const queue = (await (await fetch('/api/chat/guidance/' + id)).json()).items;
      const main = document.querySelector('[data-chat-timeline]');
      throw Error('missing in-turn adjustment ' + JSON.stringify({queue,
        answer:[...main.querySelectorAll('[data-message-result-body]')].at(-1)?.innerText,
        hasSummary:main.innerText.includes(summary), links:main.querySelectorAll('.side-relay-source button').length,
        pending:side.querySelector('[data-side-drafts] details')?.innerText, side:side.innerText.slice(-120),
      }));
    }, mainId, corrected, relaySummary);
    await run(async suggestion => {
      const input = document.querySelector('textarea[aria-label="侧聊问题"]');
      for (let i = 0; i < 80 && input.placeholder !== suggestion; i++) {
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      if (input.placeholder !== suggestion) throw Error('missing a follow-up question after relaying');
      input.dispatchEvent(new KeyboardEvent('keydown', { key:'Escape', bubbles:true, cancelable:true }));
      if (input.value || input.placeholder === suggestion || !input.isConnected) {
        throw Error('Esc must dismiss just the side suggestion');
      }
    }, followUp);
    const accepted = await run(async id => (await (await fetch('/api/chat/guidance/' + id)).json()).items, mainId);
    assert.deepEqual(accepted.map(g => [g.runtime_id, g.mode, g.status, g.source, g.target_turn_id]),
      [['tcode-native', 'steer', 'applied', 'side_chat', turn]]);
    assert.deepEqual(relayCalls, [{isSideTurn:true, requested:true}]);
    assert.equal(predictionCalls.length, 0);
    assert.equal(turnLog().at(-1).payload.turn_id, turn);
    console.log('PASS: only an explicit side message changed the held main response, with no queued or extra turn');
    console.log('PASS: the main and side chat share rendering and prediction interactions, with isolated drafts and model context');
  } catch (error) {
    console.error(error, `model prediction requests: ${predictionCalls.length}, fixture: ${fixture?.root}`);
    process.exitCode = 1;
  } finally {
    clearTimeout(timer);
    releaseReloadTurn();
    releaseMain();
    provider.close();
    app.quit();
  }
}));

provider.listen(0, '127.0.0.1', () => {
  process.argv.push('--test-instance');
  require('../main.cjs');
});
