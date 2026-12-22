// Run with Electron from this source checkout. No user profile or compute is used.
const { app } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

const uri = 'skill://desktop-fixture-skill/SKILL.md';
const marker = require('node:crypto').randomUUID();
const markdown = '# Isolated desktop skill marker\n\n' + marker;
const answer = '测试技能正文已读取';
let modelSawBody = false, resourceReads = 0;
const fixture = http.createServer(async (req, res) => {
  if (req.method !== 'POST') { res.writeHead(405).end(); return; }
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const request = JSON.parse(Buffer.concat(chunks).toString());
  if (req.url === '/v1/chat/completions') {
    const sawBody = request.messages.some(m => m.role === 'tool' && JSON.stringify(m.content).includes(marker));
    modelSawBody ||= sawBody;
    const call = !sawBody && !request.messages.some(m => m.role === 'tool') &&
      request.tools?.some(t => t.function?.name === 'skill');
    const tool = {id:'call_fixture_skill', type:'function', function:{name:'skill',
      arguments:JSON.stringify({name:'desktop-fixture-skill'})}};
    const message = call ? {role:'assistant',content:null,tool_calls:[tool]} :
      {role:'assistant',content:sawBody ? answer : '未读取技能正文'};
    const common = {id:'chatcmpl-skill-fixture',created:1,model:'desktop-fixture'};
    const finish = call ? 'tool_calls' : 'stop';
    if (request.stream) {
      res.writeHead(200, {'Content-Type':'text/event-stream'});
      const delta = call ? {role:'assistant',tool_calls:[{...tool,index:0}]} : message;
      for (const [part,reason] of [[delta,null],[{},finish]])
        res.write('data: '+JSON.stringify({...common,object:'chat.completion.chunk',choices:[{index:0,delta:part,finish_reason:reason}]})+'\n\n');
      res.end('data: [DONE]\n\n');
    } else {
      res.writeHead(200, {'Content-Type':'application/json'}).end(JSON.stringify({
        ...common,object:'chat.completion',choices:[{index:0,message,finish_reason:finish}],
      }));
    }
    return;
  }
  const { id, method, params } = request;
  if (id == null) { res.writeHead(202).end(); return; }
  const results = {
    initialize: { protocolVersion: params?.protocolVersion || '2025-06-18',
      capabilities: { resources: {} }, serverInfo: { name: 'skill-fixture', version: '1' } },
    'tools/list': { tools: [] },
    'resources/list': { resources: [{ uri, name: 'desktop-fixture-skill', mimeType: 'text/markdown' }] },
    'resources/templates/list': { resourceTemplates: [] },
    'resources/read': { contents: [{ uri, mimeType: 'text/markdown', text: markdown }] },
    ping: {},
  };
  const result = results[method];
  if (method === 'tools/call') unexpectedToolCall = true;
  if (method === 'resources/read' && params?.uri === uri) resourceReads++;
  res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({
    jsonrpc: '2.0', id, ...(result ? { result } : { error: { code: -32601, message: 'Unsupported' } }),
  }));
});
let unexpectedToolCall = false;
const timeout = setTimeout(() => { console.error('Desktop skill validation timed out'); app.exit(1); }, 45000);
fixture.listen(0, '127.0.0.1', () => {
  const instances = require('../test-instance.cjs');
  const create = instances.createTestInstance;
  instances.createTestInstance = (...args) => {
    const f = create(...args);
    const root = f.environment.TCODE_DESKTOP_FIXTURE_DIR;
    fs.mkdirSync(root, { recursive: true });
    fs.writeFileSync(path.join(root, 'tcode.json'), JSON.stringify({
      model:'fixture/desktop-fixture', provider:{fixture:{npm:'@ai-sdk/openai-compatible',
        options:{baseURL:`http://127.0.0.1:${fixture.address().port}/v1`,apiKey:'local-fixture'},
        models:{'desktop-fixture':{name:'离线验收模型'}}}},
      agent:{build:{permission:{'*':'deny',skill:'allow'}}},
    }));
    fs.writeFileSync(path.join(root, 'desktop-mcp.json'), JSON.stringify({
      $desktop: { managed_job_protocol: true },
      'skill-fixture': { url: `http://127.0.0.1:${fixture.address().port}/mcp`, invocation_mode: 'async' },
    }));
    return f;
  };
  let started = false;
  app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
    const wc = win.webContents;
    if (started || !wc.getURL().includes('/desktop.html')) return;
    started = true;
    try {
      let skill;
      for (let i = 0; i < 30; i++) {
        const catalog = await wc.executeJavaScript("fetch('/api/skills').then(r => r.json())");
        // A hidden window can load before gateway discovery finishes. The
        // direct resource with the same name can already be in the catalog.
        skill = catalog.skills?.find(s => s.name === 'desktop-fixture-skill');
        if (skill?.source === 'mcp:job-protocol-mcp') break;
        await new Promise(resolve => setTimeout(resolve, 300));
      }
      assert(skill, 'Missing forwarded skill in desktop catalog');
      assert.equal(skill.source, 'mcp:job-protocol-mcp');
      const run = (fn, ...args) => wc.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
      const wait = async (label, fn) => {
        for (let i = 0; i < 100; i++) {
          if (await fn()) return;
          await new Promise(resolve => setTimeout(resolve, 150));
        }
        throw Error('Timed out: '+label);
      };
      const button = label => wait(label, () => run(text => {
        const b = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === text && !b.disabled && b.getClientRects().length);
        b?.click(); return !!b;
      }, label));
      const type = (selector, value) => run((s,v) => {
        const el = document.querySelector(s);
        el.focus(); el.value = v; el.dispatchEvent(new Event('input',{bubbles:true}));
      }, selector,value);
      await button('新建任务');
      await wait('workspace input', () => run(() => !!document.querySelector('#new-task-workdir')));
      await type('#new-task-workdir','skill-e2e');
      await button('添加');
      await button('创建任务');
      await wait('new session', () => run(() => document.querySelector('.studio-breadcrumb')?.textContent?.trim() === 'skill-e2e'));
      const input = '[data-composer] textarea[placeholder]';
      await type(input,'请加载 desktop-fixture-skill，只读取技能正文，不执行计算。');
      await wait('send', () => run(s => {
        const b = document.querySelector(s)?.closest('form')?.querySelector('button[type=submit]:enabled');
        b?.click(); return !!b;
      },input));
      await wait('skill answer', () => run(text => [...document.querySelectorAll('[data-message-result-body]')]
        .some(el => el.innerText.includes(text)),answer));
      assert(modelSawBody && resourceReads > 0);
      assert(!unexpectedToolCall);
      console.log('PASS: Agent tool result included the exact downstream Markdown marker via the built-in Job Protocol');
    } catch (error) { console.error(error); process.exitCode = 1; }
    finally { clearTimeout(timeout); fixture.close(); app.quit(); }
  }));
  process.argv.push('--test-instance');
  require('../main.cjs');
});
