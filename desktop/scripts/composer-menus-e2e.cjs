// Built desktop UI, fresh local profile; no model, remote job or user files needed.
const { app } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const timeout = setTimeout(() => { console.error('Desktop test timed out'); app.exit(1); }, 60000);
let started = false;
app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
  const wc = win.webContents;
  if (started || !wc.getURL().includes('/desktop.html')) return;
  started = true;
  const run = (fn, ...args) => wc.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
  const wait = async (label, check) => {
    for (let i = 0; i < 100; i++) { if (await check()) return; await delay(80); }
    throw Error('Timed out: ' + label);
  };
  const click = async selector => {
    const pt = await run(s => {
      const el = document.querySelector(s), r = el?.getBoundingClientRect();
      if (!r) return null;
      const x = Math.floor(r.x + r.width/2), y = Math.floor(r.y + r.height/2);
      return el.contains(document.elementFromPoint(x,y)) && {x,y};
    }, selector);
    assert(pt, 'Target is visible: ' + selector);
    for (const type of ['mouseDown','mouseUp']) wc.sendInputEvent({type, ...pt, button:'left', clickCount:1});
    await delay(60);
  };
  const button = label => wait(label, () => run(text => {
    const b = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === text && !b.disabled && b.getClientRects().length);
    b?.click(); return !!b;
  }, label));
  const text = (selector,value) => run((s,v) => {const el=document.querySelector(s);el.focus();el.value=v;el.dispatchEvent(new Event('input',{bubbles:true}));},selector,value);
  const input = '[data-composer] textarea[placeholder]', card = '.composer-input-card';
  const model = '.composer-model-slot .bt-model-toggle', config = 'button[aria-label="高级配置"]';
  const panel = '.composer-execution-popover', result = '[data-file-mention-index="0"]';
  const isOpen = () => run(() => !!document.querySelector('dialog[aria-label="切换模型"][open]'));
  const dismissModel = async () => {
    for (const type of ['keyDown', 'keyUp']) wc.sendInputEvent({ type, keyCode: 'Escape' });
    await wait('model picker closed', async () => !await isOpen());
  };
  const exists = s => run(s => !!document.querySelector(s), s);
  try {
    await wait('desktop', () => exists(input));
    await button('新建任务'); await wait('create task', () => exists('#new-task-workdir'));
    await text('#new-task-workdir','menu-test'); await button('添加并创建任务');
    await wait('fixture workspace', () => run(() => document.querySelector('.studio-breadcrumb')?.textContent?.trim() === 'menu-test' && !document.querySelector('#new-task-workdir')));
    const profile = app.getPath('userData');
    assert(JSON.parse(fs.readFileSync(path.join(profile,'test-instance.json'))).isolated);
    fs.writeFileSync(path.join(await require('../test-instance.cjs').testWorkspace(profile, 'menu-test', wc), 'menu-note.txt'), 'local test', {flag:'wx'});

    await text(input,'保留草稿 @menu-note'); await wait('file result', () => exists(result));
    await click('.studio-chat-header h1'); assert(!await exists(result));
    assert.equal(await run(s => document.querySelector(s).value,input), '保留草稿 @menu-note');
    await text(input,'保留草稿 @menu-note'); await wait('reopen file results', () => exists(result));
    await click(result); assert(!await exists(result));
    assert(await run(() => document.querySelector('[data-composer]').innerText.includes('menu-note.txt')));

    const width = size => run((s,n) => {document.querySelector(s).style.width=n+'px';},card,size);
    await width(360); await wait('compact model button', () => exists(model));
    await click(model); assert(await isOpen());
    await click('dialog[open] .bt-model-switch button[aria-pressed="true"]'); assert(await isOpen());
    await dismissModel();
    await click(config); assert(!await isOpen() && await exists(panel));
    await click(panel+' label span'); assert(await exists(panel));
    await click(model); assert(await isOpen() && !await exists(panel));
    await dismissModel();
    await click('.run-directory-trigger'); assert(!await isOpen());
    assert(await run(() => !!document.querySelector('dialog[open] .run-directory-close')));
    await click('.run-directory-close');
    await width(680); await click(model); assert(await isOpen());
    await dismissModel();
    await click(config); await click('.studio-chat-header h1'); assert(!await exists(panel) && !await isOpen());
    assert(await run(s => !!document.querySelector(s)?.getClientRects().length,model));
    console.log('PASS: file selection and draft, compact model, advanced settings, first-click navigation, persistent wide controls');
  } catch (error) {console.error(error);process.exitCode=1;}
  finally {clearTimeout(timeout);app.quit();}
}));
process.argv.push('--test-instance');
require('../main.cjs');
