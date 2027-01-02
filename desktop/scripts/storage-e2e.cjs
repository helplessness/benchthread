// node desktop/scripts/launch-test.cjs --fixture storage-e2e.cjs --start-hidden
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { app } = require('./test-electron.cjs');
const instances = require('../test-instance.cjs');
const create = instances.createTestInstance;
let fixture;
instances.createTestInstance = (temp, env) => {
  fixture = create(temp, env);
  fixture.environment.TCODE_DESKTOP_PAUSE_REMOTE_SERVICES = '1';
  return fixture;
};

async function exercise() {
  const wait = async fn => {
    for (let i = 0; i < 150; i++) {
      const value = fn();
      if (value) return value;
      await new Promise(resolve => setTimeout(resolve, 80));
    }
    throw Error('Timeout: ' + fn);
  };
  const button = (root, text) => [...document.querySelectorAll(root + ' button')]
    .find(b => b.getClientRects().length && b.textContent.trim() === text);
  const click = async (root, text) => (await wait(() => button(root, text))).click();
  const dialog = 'dialog.feedback-dialog[open]';
  const page = '.space-page';
  (await wait(() => document.querySelector('.studio-profile [aria-label="设置"]'))).click();
  await click('.settings-nav', '存储空间');
  await wait(() => button(page, '永久删除'));
  const content = () => document.querySelector(page).innerText;
  if (!content().includes('keep-space') || !content().includes('drop-space')) throw Error(content());
  await wait(() => content().includes('本机已统计用量') && content().includes('共享历史数据库'));
  if (document.querySelector('.space-total').textContent.includes('NaN')) throw Error('invalid total');
  await click(page, '查看旧会话');
  await wait(() => content().includes('没有符合条件'));
  const change = (label, value) => {
    const select = document.querySelector('select[aria-label="' + label + '"]');
    select.value = value;
    select.dispatchEvent(new Event('change', {bubbles:true}));
  };
  change('上次更新时间', '0');
  const check = () => document.querySelector('.space-chats input[type=checkbox]');
  await wait(check);
  if (!content().includes('old archive') || check().checked || check().disabled) throw Error(content());
  check().click();
  change('会话范围', 'all');
  if (!button(page, '删除所选项').disabled) throw Error('selection carried into another filter');
  change('会话范围', 'archived');
  const boxes = () => [...document.querySelectorAll('.space-chats input[type=checkbox]')];
  if (boxes().length !== 3) throw Error(content());
  boxes().forEach(box => box.click());
  if (!content().includes('已选 3 个会话')) throw Error(content());
  await click(page, '删除所选项');
  await click(dialog, '取消');
  await wait(() => !button(page, '删除所选项').disabled);
  // Another tab edited one of the reviewed chats before confirmation.
  const selection = await fetch('/api/workdirs/storage', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'review_chats'})}).then(r=>r.json());
  const changed = selection.chats.find(c => c.title === 'old archive 2');
  const rename = await fetch('/api/sessions/' + changed.session_id, {method:'PATCH', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({title:'updated elsewhere'})});
  if (!rename.ok) throw Error(await rename.text());
  await click(page, '删除所选项');
  await click(dialog, '确认永久删除');
  await wait(() => content().includes('已删除 2 个会话') && content().includes('跳过 1 个'));
  if (!content().includes('updated elsewhere') || boxes().length !== 1 || check().checked) throw Error(content());
  await wait(() => !button(page, '清理 1 个').disabled);
  await click(page, '清理 1 个');
  await click(dialog, '确认清理');
  await wait(() => content().includes('已清理 1 个会话的残留。记录占用减少约'));
  await click(page, '清空日志');
  await click(dialog, '取消');
  await wait(() => button(page, '清空日志') && !button(page, '清空日志').disabled);
  if ((await window.tcodeDesktop.storage('summary')).logs < 100000) throw Error('cancel truncated logs');
  await click(page, '清空日志');
  await click(dialog, '确认清理');
  await wait(() => document.querySelector('.space-page section [role="status"]')?.innerText.includes('占用减少'));
  if ((await window.tcodeDesktop.storage('summary')).logs >= 100000) throw Error('logs not truncated');
  if (!button(page, '清除缓存').disabled) {
    await click(page, '清除缓存');
    await click(dialog, '确认清理');
    await wait(() => content().includes('占用减少') || content().includes('已完成清理'));
    if ((await window.tcodeDesktop.storage('summary')).cache < 0) throw Error('invalid cache measurement');
  }
  await click(page, '永久删除');
  const input = await wait(() => document.querySelector(dialog + ' input'));
  const fill = value => { input.value = value; input.dispatchEvent(new Event('input', {bubbles:true})); };
  fill('wrong');
  if (!button(dialog, '确认永久删除').disabled) throw Error('wrong name accepted');
  fill('drop-space');
  await click(dialog, '确认永久删除');
  await wait(() => content().includes('没有待清理的工作区'));
  if (!content().includes('keep-space')) throw Error('missing live project');
  return content();
}

const timeout = setTimeout(() => app.exit(1), 75000);
app.once('browser-window-created', (_, win) => {
  win.webContents.on('did-finish-load', async () => {
    if (!win.webContents.getURL().endsWith('/desktop.html')) return;
    const run = js => win.webContents.executeJavaScript(js);
    try {
      assert.equal(app.getPath('userData'), fixture.root);
      await run(`new Promise((resolve, reject) => {
        let tries = 0;
        const check = () => document.querySelector('.studio-profile [aria-label="设置"]')
          ? resolve(true) : ++tries > 120 ? reject(Error('App not ready')) : setTimeout(check, 75);
        check();
      })`);
      const dirs = await run(`Promise.all(['keep-space','drop-space'].map(async name => {
        const response = await fetch('/api/workdirs', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});
        return (await response.json()).workdir.path;
      }))`);
      for (const dir of dirs) {
        assert(fs.realpathSync(dir).startsWith(fs.realpathSync(path.join(fixture.root, 'runtime')) + path.sep));
        fs.writeFileSync(path.join(dir, 'big'), Buffer.alloc(1024 * 1024));
      }
      await run(`(async () => {
        const call = async (url,method,body) => {
          const r = await fetch(url,{method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
          if (!r.ok) throw Error(await r.text());
          return r.json();
        };
        for(let i=0;i<3;i++) {
          const archive = await call('/api/sessions/bootstrap','POST',{agent_name:'build',workdir_name:'keep-space'});
          await call('/api/sessions/' + archive.session_id, 'PATCH', {title:'old archive ' + i});
          await call('/api/sessions/' + archive.session_id + '/archive','POST',{});
        }
        const {session_id} = await call('/api/sessions/bootstrap','POST',{agent_name:'build',workdir_name:'keep-space'});
        const route = '/api/sessions/' + session_id;
        await call(route,'PATCH',{title:'old chat'});
        await call(route,'DELETE');
        for(let i=0;i<100;i++){
          const state = await call(route+'/delete-status','GET');
          if(state.error) throw Error(state.error);
          if(!state.pending) return;
          await new Promise(resolve=>setTimeout(resolve,50));
        }
        throw Error('Delete timed out');
      })()`);
      fs.appendFileSync(path.join(fixture.root, 'logs/backend.log'), Buffer.alloc(150000));
      assert(await run("fetch('/api/workdirs/drop-space',{method:'DELETE'}).then(r=>r.ok)"));
      console.log(await run('(' + exercise.toString() + ')()'));
      assert(!fs.existsSync(dirs[1]) && fs.existsSync(path.join(dirs[0], 'big')));
      console.log('PASS: local storage, multi-select, skip changed chat, cancel, logs, cache and reviewed purge');
    } catch (error) {
      console.error(error, await run('document.body.innerText.slice(-900)'));
      process.exitCode = 1;
    } finally {
      clearTimeout(timeout);
      app.quit();
    }
  });
});
process.argv.push('--test-instance');
require('../main.cjs');
