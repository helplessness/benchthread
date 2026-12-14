// Run after building web/dist. This starts the source app, local server and
// database under a fresh profile. No real credentials, providers or jobs.
const { app } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { execFileSync } = require('node:child_process');
const { once } = require('node:events');
const instances = require('../test-instance.cjs');
const create = instances.createTestInstance;
const root = path.resolve(__dirname, '../..');
const titles = ['核对仪器清单', '复核测量方法', '校准后漂移量降低了吗？'];
let profile, started = false, calls = 0;
const offline = http.createServer((_, res) => { calls++; res.writeHead(503); res.end(); });
instances.createTestInstance = (tmp, env) => {
  profile = create(tmp, env);
  const config = profile.environment.TCODE_CONFIG_ROOT;
  fs.mkdirSync(config, { recursive: true });
  fs.writeFileSync(path.join(config, 'tcode.json'), JSON.stringify({
    model: 'fixture/offline', embeddings: {enabled:false}, provider: {fixture: {
      npm: '@ai-sdk/openai-compatible', models: {offline:{name:'离线验收模型'}},
      options: {baseURL:'http://127.0.0.1:' + offline.address().port + '/v1', apiKey:'offline'},
    }},
  }), {flag:'wx'});
  Object.assign(profile.environment, {
    TCODE_DESKTOP_PAUSE_REMOTE_SERVICES:'1', TCODE_EVIDENCE_BACKGROUND_INDEX:'0', TCODE_EVIDENCE_SEMANTIC_SEARCH:'0',
    TCODE_RESEARCH_ENABLED:'1', TCODE_RESEARCH_ATTRIBUTION_ENABLED:'1', TCODE_RESEARCH_TOPICS_ENABLED:'1',
    TCODE_RESEARCH_EPISODES_ENABLED:'1', TCODE_RESEARCH_KNOWLEDGE_LINKS_ENABLED:'1',
    TCODE_RESEARCH_STORE_ROOT:path.join(profile.root, 'research'),
  });
  return profile;
};

async function setup(workspace, researchId, titles) {
  const api = async (url, method='GET', body) => {
    const response = await fetch(url, {method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    if (!response.ok) throw Error(url + ' ' + response.status + ' ' + (await response.text()).slice(0,300));
    return response.json();
  };
  if (!workspace) {
    const workdirs = await api('/api/workdirs');
    const name = workdirs.workspace_id || 'default';
    return workdirs.workdirs.find(item => item.name === name) || (await api('/api/workdirs', 'POST', {name})).workdir;
  }
  const sessions = [];
  for (const title of titles) {
    const item = await api('/api/sessions/bootstrap', 'POST', {agent_name:'build', workdir_name:workspace});
    const endpoint = '/api/sessions/' + item.session_id;
    await api(endpoint, 'PATCH', {title});
    if (sessions.length) await api(endpoint + '/research', 'POST', {research_id:researchId});
    sessions.push(item.session_id);
  }
  return sessions;
}

async function exercise(step, sessions, titles, project) {
  const wait = async (fn, name, attempts = 80) => {
    for (let i = 0; i < attempts; i++) {
      const result = fn();
      if (result) return result;
      await new Promise(resolve => setTimeout(resolve, 55));
    }
    throw Error('等待超时 ' + (name || fn.toString()));
  };
  const find = (selector, text = '') => [...document.querySelectorAll(selector)].find(el =>
    el.getClientRects().length && el.textContent.includes(text));
  const get = (selector, text = '') => wait(() => find(selector, text), selector + ' ' + text);
  const click = async (selector, text) => (await get(selector, text)).click();
  const button = text => click('dialog[open] button', text);
  const keepDraft = async title => {
    const dialog = 'dialog[open][data-tone=warning]';
    await get(dialog, title);
    await click(dialog + ' button', '取消');
    await wait(() => !find(dialog), '继续编辑');
  };
  const fill = (el, value, type = 'input') => {
    el.value = value;
    el.dispatchEvent(new Event(type, {bubbles:true}));
  };
  const check = (condition, message) => { if (!condition) throw Error(message); };
  const composer = () => get('textarea[placeholder^="输入消息"]');
  const session = async index => {
    await click('.session-row-title', titles[index]);
    await get('.studio-chat-header h1', titles[index]);
  };
  const tab = text => click('.studio-tabs button', text);
  if (step === 'switch') {
    await session(0);
    check(!find('.studio-tabs'), '普通会话不应出现研究标签');
    fill(await composer(), '普通草稿');
    await session(2);
    fill(await composer(), '核对环境温度');
    await tab('证据');
    await click('.session-related');
    await get('.switch-row');
    check(document.querySelectorAll('.switch-row').length === 2, '同课题筛选出错');
    await click('.switch-open', titles[1]);
    await get('.studio-chat-header h1', titles[1]);
    fill(await composer(), '核对单位');
    await tab('结论');
    await session(0);
    check((await composer()).value === '普通草稿', '普通草稿丢失');
    await session(2);
    await get('.studio-tabs [aria-current=page]', '证据');
    check((await composer()).value === '核对环境温度', '研究草稿丢失');
    await click('.session-trigger');
    await click('[aria-label="接续 ' + titles[1] + '"]');
    await button('只打开');
    await get('.studio-tabs [aria-current=page]', '结论');
    check((await composer()).value === '核对单位', '打开动作改变草稿');
    await click('.session-trigger');
    await click('[aria-label="接续 ' + titles[1] + '"]');
    await button('追加到草稿');
    await get('.studio-tabs [aria-current=page]', '当前任务');
    check((await composer()).value.startsWith('核对单位\n\n请接续'), '未正常追加');
  }
  if (step === 'transfer') {
    await session(0);
    window.dispatchEvent(new CustomEvent('tcode-preview-library-file', {detail:{path:'交接记录.txt'}}));
    await click('.excerpt-trigger');
    const field = await get('.excerpt-source');
    const text = '已更换探头。', start = field.value.indexOf(text);
    field.setSelectionRange(start, start + text.length);
    field.dispatchEvent(new Event('select', {bubbles:true}));
    fill(await get('.excerpt-dialog select'), sessions[2], 'change');
    fill(await get('.excerpt-dialog textarea:not([readonly])'), '检查更换时间');
    await button('取消');
    await keepDraft('放弃这段批注');
    check(find('.excerpt-dialog textarea:not([readonly])')?.value === '检查更换时间', '取消关闭后批注丢失');
    await button('添加到目标草稿');
    await click('.composer-excerpt summary');
    const preview = (await get('.composer-excerpt')).innerText;
    check(preview.includes(text) && !preview.includes('未选中的记录'), '选区错误');
    check((await composer()).value === '核对环境温度', '转交覆盖草稿');
  }
  if (step === 'stale') {
    const field = await composer();
    const send = await wait(() => field.closest('form')?.querySelector('button[type="submit"]:enabled'), '模型与权限确认');
    send.click();
    await get('[role=status]', '文件版本已变化');
    check(field.value === '核对环境温度' && find('.composer-excerpt'), '版本冲突后草稿丢失');
    await click('.composer-excerpt button');
    await tab('结论');
  }
  if (step === 'batch') {
    await tab('证据');
    await click('.experiment-records summary', '目标与数据快照');
    await click('.experiment-records details details summary', '2 批');
    await click('.goal-disclose', '校准后');
    await click('.goal-batch-detail button', '带到其他会话');
    await get('dialog[open]', '均值 0.8');
    const destination = await get('.excerpt-dialog select');
    fill(destination, sessions[0], 'change');
    // A rename in another window replaces all session summaries on the next
    // sidebar poll. The displayed option must still match the draft below it.
    const updated = titles[0] + '（核对中）';
    const rename = await fetch('/api/sessions/' + sessions[0], {
      method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify({title:updated}),
    });
    check(rename.ok, '重命名目标会话失败');
    await wait(() => destination.textContent.includes(updated), '刷新目标会话列表', 280);
    check(destination.value === sessions[0] && destination.selectedOptions[0].textContent.includes(updated),
      '刷新后显示的目标会话与草稿不一致');
    await button('添加到目标草稿');
    await get('.studio-chat-header h1', titles[0]);
    await click('.composer-excerpt summary');
    const preview = (await get('.composer-excerpt')).innerText;
    check(preview.includes('实测') && preview.includes('0.7，0.9') && !preview.includes('不要转交整条记录'), '批次范围错误');
    check((await composer()).value === '普通草稿', '批次转交覆盖普通草稿');
  }
  if (step === 'batchConflict') {
    const field = await composer();
    (await wait(() => field.closest('form')?.querySelector('button[type="submit"]:enabled'))).click();
    await get('[role=status]', '批次或比较基线已更正');
    check(field.value === '普通草稿' && find('.composer-excerpt'), '更正后丢失原草稿');
    await click('.composer-excerpt button');
    await session(2);
  }
  if (step === 'review' || step === 'correct') {
    const revised = step === 'correct';
    if (revised) {
      await tab('证据');
      await tab('结论');
      await click('.review-entry button', '对照当前版本');
    } else {
      await click('.finding-reviews button', '核对原句与证据');
      fill(await get('.finding-editor select'), 'evidence:log', 'change');
    }
    await get('.review-source', revised ? '温度也变了' : '复测时更换了探头');
    fill(await get('.finding-editor textarea'), '校准是唯一原因。');
    const choices = document.querySelectorAll('.review-fields select');
    fill(choices[0], revised ? 'context_only' : 'contradicts', 'change');
    fill(choices[1], revised ? 'revise' : 'defer', 'change');
    fill(await get('.finding-editor textarea[placeholder]'), revised ? '温度未控制。' : '另有探头因素。');
    if (!revised) {
      const source = await get('.finding-editor select');
      fill(source, '', 'change');
      await keepDraft('切换关联材料');
      check(source.value === 'evidence:log' && choices[0].value === 'contradicts', '取消切换后复核来源或判断改变');
      await button('关闭');
      await keepDraft('放弃未保存的复核');
      check(find('.finding-editor textarea[placeholder]')?.value === '另有探头因素。', '取消关闭后复核理由丢失');
    }
    if (revised) {
      const updated = titles[1] + '（补充条件）';
      const rename = await fetch('/api/sessions/' + sessions[1], {
        method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify({title:updated}),
      });
      check(rename.ok, '更新关联会话失败');
      await wait(() => find('.session-row-title', updated), '复核期间刷新会话列表', 280);
      check(find('.finding-editor textarea[placeholder]')?.value === '温度未控制。', '列表刷新关闭了复核窗口或覆盖输入');
    }
    await button('保存复核记录');
    await get('.review-entry', revised ? '温度未控制。' : '另有探头因素。');
    if (revised) {
      await click('.review-entry details summary');
      await get('.review-prior', '另有探头因素。');
      const response = await (await fetch('/api/research/projects/' + project + '/finding-reviews')).json();
      check(response.reviews.length === 2, '旧复核丢失');
      check(find('.review-statement', '读数下降。校准是唯一原因。'), '正式结论被改写');
    }
  }
  if (step === 'binding') {
    await session(0);
    const menu = async action => {
      const target = await get('.session-row-title', titles[0]);
      const {x, y} = target.getBoundingClientRect();
      target.dispatchEvent(new MouseEvent('contextmenu', {bubbles:true, cancelable:true, clientX:x, clientY:y}));
      await click('.session-context-menu button:enabled', action);
      await click('.feedback-dialog[open] .feedback-primary');
    };
    await menu('关联到课题');
    await tab('证据');
    await menu('解除课题关联');
    await wait(() => !find('.studio-tabs'));
    check((await composer()).value === '普通草稿', '解除关联不应丢失草稿');
    await menu('关联到课题');
    await get('.studio-tabs [aria-current=page]', '当前任务');
    await menu('解除课题关联');
    await wait(() => !find('.studio-tabs'));
    await session(2);
  }
  if (step === 'create') {
    await click('.session-trigger');
    await button('新建研究会话');
    await button('新建并关联');
    await wait(() => !find('dialog[open]'));
    await click('.session-related');
    await wait(() => document.querySelectorAll('.switch-row').length === 3);
    const records = (await (await fetch('/api/sessions')).json()).sessions;
    check(records.filter(item => item.research_id === project).length === 3, '新会话课题错误');
    check(records.every(item => !item.message_count), '出现自动发送');
  }
}

const timeout = setTimeout(() => {
  console.error('Desktop session workspace test timed out');
  process.exitCode = 1; app.quit();
}, 100000);
app.on('browser-window-created', (_, win) => {
  const wc = win.webContents;
  wc.on('did-finish-load', async () => {
    if (started || !wc.getURL().endsWith('/desktop.html')) return;
    started = true;
    // Exercise the visible-window session poll without taking focus or input.
    win.setOpacity(0);
    win.setIgnoreMouseEvents(true);
    win.showInactive();
    wc.setBackgroundThrottling(false);
    const run = (fn, ...args) => wc.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
    try {
      assert.equal(profile.root, app.getPath('userData'));
      const work = await run(setup);
      const dir = fs.realpathSync(work.path);
      assert(dir.startsWith(fs.realpathSync(profile.root) + path.sep));
      const seed = (...args) => execFileSync(process.env.TCODE_DESKTOP_PYTHON || path.join(root,'.desktop-venv/bin/python'),
        ['-B', '-m', 'scripts.tests.seed_session_workspace', profile.root, dir, ...args],
        {cwd:root, env:profile.environment, timeout:18000}).toString().trim().split('\n').at(-1);
      const project = seed();
      const ids = await run(setup, work.name, project, titles);
      const loaded = once(wc, 'did-finish-load');
      wc.reload();
      await loaded;
      for (const step of ['switch', 'transfer', 'stale', 'review', 'batch', 'batchConflict', 'correct', 'binding', 'create']) {
        if (step === 'stale') fs.appendFileSync(path.join(dir, '交接记录.txt'), '修改版本\n');
        if (step === 'batchConflict') assert.equal(seed('--correct'), project);
        await run(exercise, step, ids, titles, project);
        console.log('PASS', step);
      }
      assert.equal(calls, 0);
      console.log('PASS no model requests');
    } catch (error) {
      process.exitCode = 1;
      console.error(error, await run(() => document.body.innerText.slice(-780)));
    } finally {
      clearTimeout(timeout);
      offline.close();
      app.quit();
    }
  });
});

offline.listen(0, '127.0.0.1', () => {
  delete process.env.TCODE_DESKTOP_TEST_LOGIN_CONFIG;
  process.argv.push('--test-instance');
  require('../main.cjs');
});
