// From the repository root after building web/dist:
// node desktop/scripts/launch-test.cjs --fixture workspace-batch-e2e.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { app } = require('./test-electron.cjs');
const instances = require('../test-instance.cjs');
const create = instances.createTestInstance;
let fixture;
instances.createTestInstance = (temp, env) => {
  fixture = create(temp, env);
  assert.equal(JSON.parse(fs.readFileSync(path.join(fixture.root, 'test-instance.json'))).isolated, true);
  fixture.environment.TCODE_DESKTOP_PAUSE_REMOTE_SERVICES = '1';
  return fixture;
};

async function exercise(action, changed = false) {
  const wait = async fn => {
    for (let i = 0; i < 200; i++) {
      const value = fn();
      if (value) return value;
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw Error('Not ready: ' + fn);
  };
  const button = (label, root = document) => [...root.querySelectorAll('button')]
    .find(el => el.offsetWidth && el.textContent.trim() === label);
  const input = (el, value) => {
    el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
  };
  (await wait(() => button('新建任务'))).click();
  const panel = await wait(() => document.querySelector('.task-create-panel'));
  button('批量管理', panel).click();
  const dialog = await wait(() => document.querySelector('.feedback-dialog[open]'));
  const select = dialog.querySelector('select');
  select.value = action;
  select.dispatchEvent(new Event('change', { bubbles: true }));
  const search = dialog.querySelector('input[type=search]');
  const boxes = () => dialog.querySelectorAll('input[type=checkbox]');
  input(search, 'batch-a');
  boxes()[0].click();
  input(search, 'batch-');
  if (!button('下一步', dialog).disabled || boxes().length !== 3) throw Error('Unexpected selection: ' + dialog.innerText);
  boxes()[0].click();
  button('下一步', dialog).click();
  button('返回', dialog).click();
  button('下一步', dialog).click();
  const name = { trash: '移入回收站', restore: '恢复', purge: '永久删除', cleanup: '清理残留' }[action];
  const submit = button('确认' + name + '（2）', dialog);
  if (action === 'purge' || action === 'cleanup') {
    const field = dialog.querySelector('input');
    input(field, name + ' 1');
    if (!submit.disabled) throw Error('Wrong count accepted');
    input(field, name + ' 2');
  }
  if (submit.disabled) throw Error('Cannot submit: ' + dialog.innerText);
  submit.click();
  await wait(() => button('完成', dialog));
  if (changed) {
    if (!dialog.innerText.includes('已完成 0 个') || !dialog.innerText.includes('未确认完成 2 个') ||
        !dialog.innerText.includes('工作区目录已变化')) throw Error(dialog.innerText);
  } else if (!dialog.innerText.includes('已完成 2 个')) throw Error(dialog.innerText);
  button('完成', dialog).click();
  button('关闭', panel).click();
}

const timeout = setTimeout(() => app.exit(1), 90000);
app.once('browser-window-created', (_, win) => {
  win.webContents.on('did-finish-load', async () => {
    if (!win.webContents.getURL().endsWith('/desktop.html')) return;
    const run = js => win.webContents.executeJavaScript(js);
    try {
      assert.equal(app.getPath('userData'), fixture.root);
      const dirs = await run(`Promise.all(['batch-a','batch-b','keep'].map(async name => {
        const response = await fetch('/api/workdirs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) });
        if (!response.ok) throw Error(await response.text());
        return (await response.json()).workdir.path;
      }))`);
      for (const dir of dirs) assert(fs.realpathSync(dir).startsWith(fs.realpathSync(path.join(fixture.root, 'runtime')) + path.sep));
      // A residue must belong to the exact generation reviewed for deletion.
      const targets = dirs.slice(0, 2);
      const saved = targets.map((_, index) => path.join(fixture.root, 'retired-' + index));
      for (const action of ['trash', 'restore', 'trash', 'purge', 'cleanup']) {
        if (action === 'purge') targets.forEach((dir, i) => fs.cpSync(dir, saved[i], {recursive: true}));
        if (action === 'cleanup') saved.forEach((dir, i) => fs.renameSync(dir, targets[i]));
        await run('(' + exercise.toString() + ')(' + JSON.stringify(action) + ')');
        assert(fs.existsSync(dirs[2]));
        for (const dir of dirs.slice(0, 2)) assert.equal(fs.existsSync(dir), action === 'trash' || action === 'restore');
        const count = await run("fetch('/api/workdirs/deleted').then(r => r.json()).then(data => data.workdirs.length)");
        assert.equal(count, action === 'trash' ? 2 : 0);
        console.log('PASS:', action);
      }
      // A new directory with the same name must survive the same confirmation.
      for (const dir of targets) {
        fs.mkdirSync(dir);
        fs.writeFileSync(path.join(dir, 'keep.txt'), 'unrelated', {flag: 'wx'});
      }
      await run('(' + exercise.toString() + ')("cleanup", true)');
      for (const dir of targets) assert.equal(fs.readFileSync(path.join(dir, 'keep.txt'), 'utf8'), 'unrelated');
      assert(fs.existsSync(dirs[2]));
      console.log('PASS: replacement directories protected');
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
