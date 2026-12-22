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
const suggestion = '先列出验收场景，暂时不要修改文件。';
const reloadPrompt = '请列出页面重新加载后的验证步骤。';
const recoveredReply = '页面重新加载后，先确认会话仍然存在。';
const recoveredSuggestion = '再检查重新加载前的回复是否已保存。';
const sidePrompt = '在侧聊中单独讨论邮件标题，先只列方向。';
const sideReply = '侧聊里可以先比较正式和轻松两种标题。';
const sideSuggestion = '先给我三个语气轻松的邮件标题。';
const predictionCalls = [];
let releaseInitialPrediction;
const initialPredictionReleased = new Promise(resolve => { releaseInitialPrediction = resolve; });
let releaseSidePrediction;
const sidePredictionReleased = new Promise(resolve => { releaseSidePrediction = resolve; });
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
  const userIncludes = text => body.messages.some(message => message.role === 'user' && String(message.content).includes(text));
  const isSideTurn = userIncludes(sidePrompt);
  const isReloadTurn = !isSideTurn && userIncludes(reloadPrompt);
  if (prediction && isSideTurn) await sidePredictionReleased;
  if (prediction && !isSideTurn && !isReloadTurn) await initialPredictionReleased;
  if (isReloadTurn && body.stream && !prediction) {
    signalReloadTurnStarted();
    await reloadTurnReleased;
  }
  const content = prediction
    ? JSON.stringify({ suggestion: isSideTurn ? sideSuggestion : isReloadTurn ? recoveredSuggestion : suggestion })
    : isSideTurn ? sideReply : isReloadTurn ? recoveredReply : reply;
  const envelope = { id: 'fixture-completion', created: 1, model: 'offline' };
  if (body.stream) {
    response.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const finish = isReloadTurn ? 'partial_output_budget' : 'stop';
    for (const [delta, finish_reason] of [[{ role: 'assistant', content }, null], [{}, finish]]) {
      response.write(`data: ${JSON.stringify({
        ...envelope, object: 'chat.completion.chunk', choices: [{ index: 0, delta, finish_reason }],
      })}\n\n`);
    }
    response.end('data: [DONE]\n\n');
  } else {
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({
      ...envelope, object: 'chat.completion',
      choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason: 'stop' }],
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
    const conversation = run(async (expectedReply, expectedSuggestion, promptAfterReload) => {
      async function wait(label, check) {
        for (let i = 0; i < 160; i++) {
          const value = check();
          if (value) return value;
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        throw Error(`${label}; prediction requests: ${JSON.stringify(requests)}\n${document.body.innerText.slice(-1200)}`);
      }
      const requests = [];
      const fetchRequest = window.fetch.bind(window);
      window.fetch = async (resource, init) => {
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
      await click('添加');
      await click('创建任务');
      await wait('active workspace', () => document.querySelector('.studio-breadcrumb')?.textContent?.trim() === 'composer-prediction' && !workdir.isConnected);
      const input = await wait('composer', () => document.querySelector('[data-composer] textarea[aria-label="消息输入"]'));
      const type = text => {
        input.focus();
        input.value = text;
        input.dispatchEvent(new Event('input', { bubbles: true }));
      };
      const key = key => input.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));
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
      const sessions = await (await fetch('/api/sessions')).json();
      const sessionId = sessions.sessions.find(session => session.workspace_id === 'composer-prediction').session_id;
      const session = await (await fetch(`/api/sessions/${sessionId}`)).json();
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
    }, reply, suggestion, reloadPrompt);
    const progress = run(async () => {
      const label = '正在生成建议…';
      const indicator = input => [...input.closest('.composer-input-card').querySelectorAll('span[aria-hidden="true"]')]
        .some(span => span.textContent === label && span.getClientRects().length);
      for (let i = 0; i < 240; i++) {
        const input = document.querySelector('[data-composer] textarea[aria-label="消息输入"]');
        if (input && indicator(input)) {
          if (document.getElementById(input.getAttribute('aria-describedby'))?.textContent !== label) {
            throw Error('prediction progress was not announced');
          }
          input.value = '提前编辑草稿';
          input.dispatchEvent(new Event('input', { bubbles: true }));
          if (indicator(input)) throw Error('prediction progress did not hide while typing');
          input.value = '';
          input.dispatchEvent(new Event('input', { bubbles: true }));
          if (!indicator(input)) throw Error('prediction progress did not return after clearing the input');
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      throw Error('the composer did not show prediction progress while the model response was held');
    }).then(() => releaseInitialPrediction());
    const [result] = await Promise.all([conversation, progress]);
    assert.deepEqual(result, [{ status: 200, body: { suggestion } }]);
    assert.equal(predictionCalls.length, 1);
    assert(!predictionCalls[0].tools?.length);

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
    assert.equal(predictionCalls.length, 2);

    await run(async prompt => {
      const wait = async check => {
        for (let i = 0; i < 180; i++) {
          const result = check();
          if (result) return result;
          await new Promise(resolve => setTimeout(resolve, 60));
        }
        throw Error('side chat did not become ready');
      };
      const open = await wait(() => document.querySelector('button.side-chat-trigger'));
      open.click();
      const input = await wait(() => {
        const field = document.querySelector('[data-testid="side-chat-panel"] textarea[aria-label="侧聊问题"]');
        return field && !field.disabled && field;
      });
      const card = input.closest('.composer-input-card');
      if (!card || !card.querySelector('.composer-upload-toggle') || card.querySelector('.composer-config-row, .composer-goal-slot')) {
        throw Error('side chat does not use the simplified shared composer');
      }
      input.value = prompt;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.form.requestSubmit();
      await wait(() => card.textContent.includes('正在生成建议…'));
    }, sidePrompt);
    releaseSidePrediction();
    await run(async (expectedReply, expectedSuggestion, mainSuggestion) => {
      const panel = document.querySelector('[data-testid="side-chat-panel"]');
      const input = panel.querySelector('textarea[aria-label="侧聊问题"]');
      for (let i = 0; i < 180 && input.placeholder !== expectedSuggestion; i++) {
        await new Promise(resolve => setTimeout(resolve, 60));
      }
      if (input.placeholder !== expectedSuggestion) throw Error('side chat did not display its own suggestion');
      if (!panel.querySelector('.main-chat-row--user .message-enter')
          || !panel.querySelector('.main-chat-row--agent [data-message-result-body]')?.textContent.includes(expectedReply)) {
        throw Error('side chat did not render the shared user and assistant bubbles');
      }
      if (panel.querySelector('[aria-label="编辑消息"], [aria-label="从此回答分支到新聊天"]')) {
        throw Error('a side chat bubble exposed actions against the main chat');
      }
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
    assert.equal(predictionCalls.length, 3);
    const sideContext = JSON.parse(predictionCalls[2].messages.find(message => message.role === 'user').content);
    assert.deepEqual(sideContext, [{ role: 'user', content: sidePrompt }, { role: 'assistant', content: sideReply }]);
    console.log('PASS: the main and side chat share rendering and prediction interactions, with isolated drafts and model context');
  } catch (error) {
    console.error(error, `model prediction requests: ${predictionCalls.length}, fixture: ${fixture?.root}`);
    process.exitCode = 1;
  } finally {
    clearTimeout(timer);
    releaseInitialPrediction();
    releaseSidePrediction();
    releaseReloadTurn();
    provider.close();
    app.quit();
  }
}));

provider.listen(0, '127.0.0.1', () => {
  process.argv.push('--test-instance');
  require('../main.cjs');
});
