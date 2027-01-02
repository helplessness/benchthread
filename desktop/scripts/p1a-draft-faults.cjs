// Run with launch-test.cjs --fixture p1a-draft-faults.cjs. All requests
// terminate on loopback. Only this renderer experiences the injected faults.
const { app } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { randomUUID } = require('node:crypto');
const { setTimeout: wait } = require('node:timers/promises');
const instances = require('../test-instance.cjs');
const instance = instances.createTestInstance(app.getPath('temp'), process.env);
instances.createTestInstance = () => instance;
const counts = { chat: 0, messages: 0, upload: 0, prediction: 0 };
const provider = http.createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  if (!req.url.endsWith('/chat/completions')) { res.writeHead(404); res.end(); return; }
  const data = JSON.parse(Buffer.concat(chunks).toString());
  const message = { role: 'assistant', content: '消息已在隔离实例落盘' };
  const meta = { id: 'fault-' + randomUUID(), model: 'fixture', created: 1 };
  if (data.stream) {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    for (const delta of [message, {}]) {
      res.write('data: ' + JSON.stringify({ ...meta, object: 'chat.completion.chunk',
        choices: [{index:0, delta, finish_reason: delta.content ? null : 'stop'}] }) + '\n\n');
    }
    res.end('data: [DONE]\n\n');
  } else {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ...meta, choices: [{ index:0, message, finish_reason:'stop' }] }));
  }
});
let started = false;
app.commandLine.appendSwitch('host-resolver-rules', 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1');
app.commandLine.appendSwitch('disable-background-networking');

function controls() {
  const base = window.fetch.bind(window), Socket = window.WebSocket;
  const probe = window.faults = { mode:'none', writes:[], blocked:0, sends:0, drops:0, frames:0 };
  window.fetch = async (url, opts) => {
    if (url === '/api/desktop/drafts' && opts?.body) {
      const value = JSON.parse(opts.body);
      if (value.action) probe.writes.push(value.action);
      if ((probe.mode === 'save' && value.action === 'save')
          || (probe.mode === 'clear' && value.action === 'confirm')) {
        probe.blocked++;
        return Response.json({detail:'injected'}, { status:403 });
      }
      if (probe.mode === 'late' && value.action === 'confirm') {
        await new Promise(resolve => { probe.release = resolve; });
      }
      if (probe.mode === 'after' && value.action === 'confirm') {
        const reply = await base(url, opts);
        if (!reply.ok) return reply;
        probe.drops++;
        throw Error('lost after confirmation commit');
      }
    }
    return base(url, opts);
  };
  window.WebSocket = new Proxy(Socket, { construct(target, args) {
    if (new URL(args[0]).pathname !== '/ws/chat') return Reflect.construct(target, args);
    const mode = probe.mode;
    if (mode === 'connect') { probe.blocked++; throw Error('offline before connect'); }
    const ws = Reflect.construct(target, args), send = ws.send.bind(ws);
    ws.send = payload => {
      probe.sends++;
      const message = JSON.parse(payload);
      probe.lastPrediction = message.composer_prediction ?? null;
      if (mode === 'reject') return send(JSON.stringify({ ...message, desktop_draft:'wrong' }));
      return send(payload);
    };
    if (mode === 'drop') ws.addEventListener('message', event => {
      probe.frames++;
      event.stopImmediatePropagation();
    });
    return ws;
  } });
  const field = () => document.querySelector('[data-composer] textarea[aria-label=消息输入]');
  Object.assign(probe, {
    text: () => field()?.value,
    status: () => document.querySelector('[data-draft-status]')?.innerText,
    edit(text) { field().value = text; field().dispatchEvent(new Event('input', {bubbles:true})); },
    canSend: () => field()?.closest('form').querySelector('button[aria-label="发送消息"]:enabled'),
    send(mode) { probe.mode = mode; probe.canSend().click(); },
    button(label) { return [...document.querySelectorAll('button')].find(b => b.textContent.trim() === label); },
    pending() { return [...document.querySelectorAll('[data-local-drafts] summary')].find(s =>
      s.textContent.includes('发送待核实')); },
    predictions(enable) {
      localStorage.setItem('tcode.settings.composerPredictions',enable ? '1' : '0');
      window.dispatchEvent(new CustomEvent('tcode:settings-changed'));
    },
  });
}

const timer = setTimeout(() => { console.error('FAIL timed out'); app.exit(1); }, 155000);
app.on('browser-window-created', (_, win) => {
  const web = win.webContents;
  web.session.webRequest.onBeforeRequest((request, done) => {
    const url = new URL(request.url);
    if (url.pathname === '/ws/chat') counts.chat++;
    if (url.pathname === '/api/files/upload') counts.upload++;
    if (url.pathname.endsWith('/composer-prediction')) counts.prediction++;
    done({cancel: /^(https?|wss?):$/.test(url.protocol) && url.hostname !== '127.0.0.1'});
  });
  web.on('did-finish-load', async () => {
    if (started || !web.getURL().endsWith('/desktop.html')) return;
    started = true;
    const js = expr => web.executeJavaScript(expr);
    const call = (target, data) => js('(' + (async (url, value) => {
      const response = await fetch(url, value ? {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify(value)} : {});
      if (!response.ok) throw Error('API ' + url + ' ' + response.status);
      return response.json();
    }).toString() + ')(' + JSON.stringify(target) + ',' + JSON.stringify(data) + ')');
    const until = async expr => {
      for (let i = 0; i < 140; i++) {
        if (await js('Boolean(' + expr + ')')) return;
        await wait(75);
      }
      throw Error('Timeout: ' + expr);
    };
    const shot = async name => fs.writeFileSync(path.join(instance.root, name + '.png'), (await web.capturePage()).toPNG());
    try {
      await until('document.body.innerText.includes("新建任务")');
      await call('/api/workdirs', {name:'drafts'});
      const text = '相同的文字-' + randomUUID().slice(0,8);
      for (const sid of ['without','with']) {
        const prediction = sid === 'with';
        const expected = counts.chat, prior = counts.prediction;
        const drafts = () => call('/api/desktop/drafts',{workspace_id:'drafts',session_id:sid});
        const history = async () => (await call('/api/sessions/'+sid)).messages.filter(m => m.role === 'user');
        await call('/api/sessions/bootstrap',{session_id:sid,agent_name:'build',workdir_name:'drafts'});
        async function load() {
          const loaded = require('node:events').once(web, 'did-finish-load');
          web.reloadIgnoringCache();
          await loaded;
          assert.equal(await js('typeof window.faults'), 'undefined');
          const tab = 'document.querySelector("[data-session-id='+sid+']")';
          await until(tab);
          await js(tab + '.click()');
          await until('document.querySelector("[data-local-drafts]")');
          await js('('+controls.toString()+')()');
          await js('faults.predictions('+prediction+')');
          await until('faults.status() !== "正在读取本机草稿"');
        }
        const edit = value => js('faults.edit('+JSON.stringify(value)+')');
        async function send(mode) {
          await until('faults.canSend()');
          const sent = await js('faults.sends');
          await js('faults.send('+JSON.stringify(mode)+')');
          if (mode !== 'save' && mode !== 'connect') {
            await until('faults.sends > ' + sent);
            assert.equal(await js('faults.lastPrediction'), prediction ? 'inline' : null);
          }
        }
        async function checkManually() {
          await until('faults.pending()');
          await js('faults.pending().click();faults.button("核对历史").click()');
        }
        await load();
        await js('faults.mode="save"');
        await edit(text);
        await send('save');
        await until('faults.blocked && faults.status().includes("未保存")');
        assert.equal(await js('faults.text()'), text);
        assert.equal((await drafts()).text, '');
        assert.equal(counts.chat, expected);
        assert.equal(await js('faults.sends'),0);
        await shot(sid+'-save-failed');
        await js('faults.mode="none";faults.button("重试保存").click()');
        await until('faults.status()==="已保存到本机"');
        assert.equal((await drafts()).text, text);
        await send('connect');
        await until('faults.status().includes("未发送")');
        assert.equal(await js('faults.text()'), text);
        assert.equal(counts.chat,expected);
        await send('reject');
        await until('faults.sends === 1 && faults.text() && faults.status().includes("未发送")');
        assert.equal((await drafts()).text,text);
        assert.equal((await history()).length,0);
        console.log('PASS save denied -> no send; failed WS connection + live backend rejection -> editable, prediction='+prediction);

        await send('drop');
        await until('faults.frames > 0');
        for (let i=0; i<120 && !(await history()).length; i++) await wait(80);
        assert.equal((await history()).length,1);
        await wait(500);
        const unknown = await drafts();
        assert.equal(unknown.pending.length,1);
        assert.equal(unknown.pending[0].text,text);
        await load();
        assert.equal(counts.chat,expected+2);
        await until('faults.pending()');
        await shot(sid+'-pending');
        await js('faults.mode="late"');
        await checkManually();
        await until('faults.release');
        await edit('另一个修订');
        await edit(text);
        await js('faults.release()');
        await until('!faults.pending() && faults.status()==="已保存到本机"');
        const current = await drafts();
        assert.equal(current.text,text);
        assert.ok(current.revision>unknown.revision);
        assert.equal(current.pending.length,0);
        assert.equal((await history()).length,1);
        console.log('PASS lost all WS frames, reload with pending, late manual ack retained same text, revisions='
          +unknown.revision+' -> '+current.revision+', prediction='+prediction);
        await send('clear');
        await until('faults.blocked && faults.pending()');
        assert.equal((await history()).length,2);
        await load();
        await until('faults.pending()');
        assert.equal(counts.chat,expected+3);
        await checkManually();
        await until('!faults.pending()');
        await edit(text);
        await send('after');
        await until('faults.drops === 1 && faults.writes.includes("decision") && !faults.pending()');
        assert.equal((await history()).length,3);
        await load();
        assert.equal((await drafts()).text,'');
        assert.equal((await drafts()).pending.length,0);
        assert.equal(counts.chat,expected+4);
        assert.equal(counts.upload,0);
        counts.messages += (await history()).length;
        // Hints travel with the original turn. Recovery must not call the old prediction endpoint.
        assert.equal(counts.prediction, prior);
        console.log('PASS pre-clear failure + post-commit response loss; manual lookup, no replay on reload', JSON.stringify(counts));
      }
      console.log('EVIDENCE ' + instance.root);
    } catch (err) {
      console.error('FAIL',err.stack,JSON.stringify(counts));
      await shot('failure');
      console.error(await js('document.body.innerText.slice(-580)'));
      process.exitCode = 1;
      app.once('will-quit',()=>app.exit(1));
    } finally { clearTimeout(timer); provider.close(); app.quit(); }
  });
});
process.argv.push('--test-instance');
provider.listen(0, '127.0.0.1', () => {
  const dir = instance.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(dir,{recursive:true});
  fs.writeFileSync(path.join(dir,'tcode.json'), JSON.stringify({model:'fixture/offline',
    provider:{fixture:{npm:'@ai-sdk/openai-compatible',name:'本机离线测试',options:{
      baseURL:'http://127.0.0.1:'+provider.address().port+'/v1', apiKey:'fixture-only'
    }, models:{offline:{name:'本机离线测试'}}}}}));
  require('../main.cjs');
});
