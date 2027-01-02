// Exercise the ordinary desktop renderer, local backend, WebSocket and SQLite.
// The loopback provider deliberately uses a small declared context window.
const { app } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const fixtures = require('../test-instance.cjs');

const goal = '请保留标题和目录，只回复文字。';
const bodyText = '这是供压缩验证的早期对话资料。'.repeat(1250);
const draft = '这是压缩时要保留的草稿。';
const summary = '早期章节已经核对，保留目录。';
const followUp = '再确认一次，直接回复。';
const done = '已经核对目录和标题。';
const handoffs = [];
let summaries = 0;
const provider = http.createServer(async (req, res) => {
  if (req.url !== '/v1/chat/completions') return res.writeHead(404).end();
  let raw = '';
  for await (const part of req) raw += part;
  const data = JSON.parse(raw), content = data.messages.map(m => m.content).join('\n');
  const compact = content.includes('Previous conversation context:');
  if (compact) {
    summaries++;
    await new Promise(resolve => setTimeout(resolve, 650));
  } else if (data.stream) {
    handoffs.push(content);
    if (content.includes(followUp)) await new Promise(resolve => setTimeout(resolve, 950));
  }
  const message = { role: 'assistant', content: compact ? summary :
    data.stream ? (content.includes(followUp) ? done : bodyText) : '继续核对' };
  const envelope = { id: 'chatcmpl-fixture', created: Math.floor(Date.now()/1000), model: 'offline' };
  if (data.stream) {
    res.writeHead(200, {'Content-Type': 'text/event-stream'});
    for (const [delta, finish_reason] of [[message, null], [{}, 'stop']]) {
      res.write('data: ' + JSON.stringify({...envelope, object:'chat.completion.chunk',
        choices:[{ index:0, delta, finish_reason }]}) + '\n\n');
    }
    res.end('data: [DONE]\n\n');
  } else {
    res.writeHead(200, {'Content-Type': 'application/json'});
    res.end(JSON.stringify({...envelope, object:'chat.completion',
      choices:[{index:0, message, finish_reason:'stop'}]}));
  }
});

const createInstance = fixtures.createTestInstance;
fixtures.createTestInstance = (...args) => {
  const fixture = createInstance(...args);
  const root = fixture.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(root, {recursive:true});
  fs.writeFileSync(path.join(root, 'tcode.json'), JSON.stringify({
    model:'fixture/offline', provider:{fixture:{npm:'@ai-sdk/openai-compatible',
      options:{baseURL:'http://127.0.0.1:' + provider.address().port + '/v1', apiKey:'fixture'},
      models:{offline:{name:'离线上下文测试', context_window:24000}}}}, embeddings:{enabled:false},
  }));
  return fixture;
};

const timeout = setTimeout(() => { console.error('Desktop compaction test timed out'); app.exit(1); }, 85000);
let started = false;
app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
  const wc = win.webContents;
  if (started || !wc.getURL().endsWith('/desktop.html')) return;
  started = true;
  const run = (fn, ...args) => wc.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
  const wait = async (label, check, ...args) => {
    for (let i = 0; i < 180; i++) {
      const value = await run(check, ...args);
      if (value) return value;
      await new Promise(resolve => setTimeout(resolve, 80));
    }
    throw Error('Timeout: ' + label + '\n' + await run(() => document.body.innerText.slice(-600)));
  };
  const click = label => wait(label, name => {
    const item = [...document.querySelectorAll('button')].find(b => b.getClientRects().length
      && !b.disabled && (b.textContent.trim() === name || b.ariaLabel === name));
    item?.click();
    return !!item;
  }, label);
  const input = '[data-composer] textarea[aria-label="消息输入"]';
  const fill = (selector, value) => wait('input', (s, value) => {
    const item = document.querySelector(s);
    if (!item || item.disabled) return false;
    item.focus(); item.value = value; item.dispatchEvent(new Event('input',{bubbles:true}));
    return true;
  }, selector, value);
  try {
    await click('新建任务');
    await fill('#new-task-workdir','compaction-test');
    await click('添加');
    await click('创建任务');
    await wait('workspace', () => document.querySelector('.studio-breadcrumb')?.textContent.trim() === 'compaction-test'
      && !document.querySelector('#new-task-workdir'));
    await fill(input, goal);
    await click('发送消息');
    await wait('first reply', () => document.querySelector('[data-chat-timeline]')?.innerText.includes('早期对话资料')
      && !!document.querySelector('[data-composer][data-running=false]'));
    await wait('estimate', () => !!document.querySelector('.context-meter[data-pressure=true]'));
    await run(() => document.querySelector('.context-meter').click());
    await wait('model window', () => document.querySelector('.context-popover')?.innerText.includes('24,000'));
    assert.ok(await run(() => document.querySelector('.context-popover').innerText.includes('下次请求前会检查能否压缩')));
    await click('关闭上下文详情');
    await fill(input, followUp);
    await click('发送消息');
    await wait('progress', () => document.querySelector('.context-progress')?.innerText.includes('自动继续'));
    await wait('open fresh receipt', () => {
      const row = document.querySelector('details.context-receipt:not([open]) summary');
      row?.click();
      return !!row;
    });
    await wait('continuation', text => document.querySelector('[data-chat-timeline]')?.innerText.includes(text)
      && !!document.querySelector('.context-receipt')
      && !!document.querySelector('[data-composer][data-running=false]'), done);
    assert.equal(summaries, 1);
    assert.ok(await run(() => !!document.querySelector('details.context-receipt[open]')));
    assert.ok(handoffs[handoffs.length-1].includes(goal));
    assert.ok(handoffs[handoffs.length-1].includes(summary));
    assert.ok(!handoffs[handoffs.length-1].includes(bodyText));
    const loaded = new Promise(resolve => wc.once('did-finish-load',resolve));
    wc.reload();
    await loaded;
    await wait('restored receipt', () => document.querySelectorAll('details.context-receipt:not([open])').length === 1);
    assert.ok(await run((text, first) => {
      const history = document.querySelector('[data-chat-timeline]').innerText;
      return history.includes(text) && history.includes(first) && !history.includes('[SESSION SUMMARY]');
    },bodyText,goal));
    await fill(input, draft);
    await wait('idle composer', () => !!document.querySelector('[data-composer] button[type=submit]:enabled'));
    await run(() => document.querySelector('.context-meter').click());
    await click('立即压缩');
    await wait('no savings', () => document.querySelector('.context-notice')?.innerText.includes('没有可进一步压缩'));
    assert.equal(await run(s => document.querySelector(s).value,input), draft);
    await run(() => document.querySelector('.context-notice button').click());
    await fill(input, '/compact');
    await wait('enabled slash command', () => document.body.innerText.includes('压缩上下文，保留完整聊天记录'));
    wc.focus();
    wc.sendInputEvent({type: 'keyDown', keyCode:'Enter'});
    wc.sendInputEvent({type: 'keyUp', keyCode:'Enter'});
    await wait('slash result', () => document.querySelector('.context-notice')?.innerText.includes('没有可进一步压缩'));
    assert.equal(await run(s => document.querySelector(s).value,input), '');
    assert.equal(await run(() => document.querySelector('[data-chat-timeline]').innerText.includes('/compact')), false);
    assert.equal(summaries, 1);
    console.log('PASS desktop context window, progress, continuation, retained transcript, reload, draft and /compact');
  } catch (error) {
    console.error(error);
    process.exitCode = 1;
  } finally {
    clearTimeout(timeout); provider.close(); app.quit();
  }
}));
provider.listen(0, '127.0.0.1', () => {
  process.argv.push('--test-instance');
  require('../main.cjs');
});
