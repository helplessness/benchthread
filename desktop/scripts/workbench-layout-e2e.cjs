// After npm --prefix web run build, run from desktop with
// node scripts/launch-test.cjs --fixture workbench-layout-e2e.cjs
// Native pointer events, real local backend and a disposable desktop profile.
const { app, nativeTheme, createTestWindow } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { once } = require('node:events');
const { setTimeout: delay } = require('node:timers/promises');
const instances = require('../test-instance.cjs');
const createInstance = instances.createTestInstance;
const populated = process.argv.includes('--populated-sidebars');
const webAccount = process.argv.includes('--web-sidebars')
  ? {email:'sidebar-review@example.invalid',password:require('node:crypto').randomUUID(),userId:'sidebar-test'}
  : undefined;
let profile, started = false;
instances.createTestInstance = (tmp, env) => {
  profile = createInstance(tmp, env, webAccount);
  profile.environment.TCODE_DESKTOP_PAUSE_REMOTE_SERVICES = '1';
  if (populated) {
    assert.ok(!webAccount, 'The data fixture requires a disposable Desktop profile');
    const data = require('./sidebar-data.cjs');
    data.configure(profile);
    console.log(data.seed(profile));
  }
  return profile;
};

async function exercise(win, webURL) {
  const wc = win.webContents;
  const capture = async name => {
    if (!process.env.TCODE_LAYOUT_SCREENSHOTS) return;
    await delay(220);
    const image = await wc.capturePage();
    fs.writeFileSync(path.join(process.env.TCODE_LAYOUT_SCREENSHOTS, name + '.png'), image.resize({width:win.getContentSize()[0]}).toPNG());
  };
  const run = (fn, ...args) => wc.executeJavaScript('(' + fn + ')(...' + JSON.stringify(args) + ')');
  async function until(fn, label) {
    for (let i=0; i<100; i++) {
      const result = await fn();
      if (result) return result;
      await delay(60);
    }
    throw Error('Timed out: ' + label);
  }
  const box = (selector, text = '') => run((selector, text) => {
    const el = [...document.querySelectorAll(selector)].find(node =>
      node.checkVisibility() && node.getClientRects().length && node.textContent.includes(text));
    if (!el) return;
    const r = el.getBoundingClientRect();
    const x = Math.round(r.left + r.width / 2), y = Math.round(r.top + r.height / 2);
    return { x, y, left:r.left, right:r.right, width:r.width, height:r.height, hit:el.contains(document.elementFromPoint(x, y)),
      inside:r.left >= -1 && r.top >= -1 && r.right <= innerWidth + 1 && r.bottom <= innerHeight + 1 };
  }, selector, text);
  const visible = (selector, text) => until(() => box(selector,text), selector + ' ' + (text || ''));
  const send = (type,x,y,drag=false) => wc.sendInputEvent({
    type, x, y, button:'left', clickCount:1, modifiers:drag ? ['leftButtonDown'] : [],
  });
  const hover = async (selector,text) => {
    const target = await until(async () => {
      const candidate = await box(selector,text);
      return candidate?.hit && candidate;
    }, 'pointer target ' + selector + ' ' + (text || ''));
    send('mouseMove',target.x,target.y);
    await delay(55);
    return target;
  };
  const click = async (selector,text) => {
    const {x,y} = await hover(selector,text);
    send('mouseDown',x,y); send('mouseUp',x,y);
    await delay(90);
  };
  const drag = async (selector, toX, toY, expectedDrop) => {
    const {x,y} = await hover(selector);
    toX ??= x;
    toY ??= y;
    send('mouseDown',x,y);
    for(let i=1;i<=12;i++) {
      send('mouseMove',Math.round(x+(toX-x)*i/12),Math.round(y+(toY-y)*i/12),true);
      await delay(22);
    }
    await delay(115);
    if (expectedDrop) {
      const hint = await run(sel => getComputedStyle(document.querySelector(sel),'::after').content, selector);
      assert.ok(hint.includes(expectedDrop), 'Missing drag cue: ' + hint);
      await capture(expectedDrop.includes('展开')?'drag-expand':'drag-split');
    }
    send('mouseUp',toX,toY);
    await delay(800);
  };
  const pane = '.studio-context', divider = '.studio-divider-inspector';
  const full = '.studio-shell[data-merged=true]', split = '.studio-shell[data-merged=false]';
  const restoredSplit = expected => until(async () => {
    const current = await box(split + ':not(.studio-layout-motion) ' + pane);
    return current && Math.abs(current.width - expected) < 2;
  }, 'restore split width ' + expected + 'px after layout settles');
  const active = '.companion-tab[data-active=true]';
  const width = () => run(()=>innerWidth);
  const testResearchAlignment = async () => {
    await click('.studio-rail [aria-label="研究库"]');
    await visible('.studio-nav-group[data-group="研究库"]', '本体知识');
    const rows = await run(() => [...document.querySelectorAll('.studio-nav-group[data-group="研究库"] .studio-feature-row')].map(row => {
      const button = row.querySelector('button');
      const label = document.createRange();
      label.selectNodeContents([...button.childNodes].find(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim()));
      return [button.querySelector('svg'), label, row.querySelector('.studio-pin')].map(el => el.getBoundingClientRect().left);
    }));
    assert.equal(rows.length, 5);
    for (const row of rows) assert.ok(row.every((x,i) => Math.abs(x - rows[0][i]) < 1), 'Research columns drifted: ' + JSON.stringify(rows));
    await capture((await width()) < 1100 ? 'research-narrow' : 'research');
    console.log('PASS research icons, labels and pins', await width(), rows[0]);
    await click('.studio-rail [aria-label="任务"]');
  };
  const control = '.computer-use-trigger';
  const testControl = async () => {
    const state = () => run(()=>document.querySelector('.computer-use-trigger').dataset.control);
    const before = await state();
    assert.ok((await visible(control,'电脑控制')).inside);
    await click(control);
    assert.ok((await visible('#computer-use-controls')).inside, 'Computer panel clipped');
    await capture((await width())<1100?'computer-narrow':'computer');
    await click(control);
    await until(async()=>!(await box('#computer-use-controls')), 'computer menu closed');
    assert.equal(await state(),before);
  };

  assert.equal(profile.root, app.getPath('userData'));
  if (webURL) {
    await win.loadURL(webURL);
    await visible('.studio-shell');
    await visible('.session-row-title');
    await click('.session-row-title');
    await visible('[data-composer] textarea');
    return require('./workbench-sidebars.cjs')({win,wc,run,until,box,visible,click,capture,web:true});
  }
  if (webAccount) {
    const status = await run(async account => (await fetch('/api/auth/login',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(account),
    })).status, {email:webAccount.email,password:webAccount.password});
    assert.equal(status,200);
  } else {
    await visible('.studio-shell');
    await delay(500);
  }
  if (populated) {
    await click('.session-row-title', '核对工作台');
    await visible('.smart-result-open');
    return require('./workbench-sidebars.cjs')({win,wc,run,until,box,visible,click,capture,populated});
  }
  const workspace = await run(async moreRows => {
    const api = async (url, body) => {
      const response = await fetch('/api/' + url, body && {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if(!response.ok) throw Error(url + ' ' + response.status);
      return response.json();
    };
    const list = await api('workdirs');
    const name = list.workspace_id || 'default';
    const workspace = list.workdirs.find(item=>item.name===name) || (await api('workdirs',{name})).workdir;
    for (let i=0; i<(moreRows?12:1); i++) {
      const session = await api('sessions/bootstrap',{agent_name:'build',workdir_name:workspace.name});
      if (moreRows) {
        const updated = await fetch('/api/sessions/'+session.session_id,{method:'PATCH',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({title:i%2?'整理项目资料和引用来源 · '+i:'检查长标题与操作菜单在窄屏时的显示位置 · '+i})});
        if (!updated.ok) throw Error('test session title: '+updated.status);
      }
    }
    return workspace.path;
  },Boolean(webAccount));
  assert.ok(fs.realpathSync(workspace).startsWith(fs.realpathSync(profile.root) + path.sep));
  fs.writeFileSync(path.join(workspace, '测量记录.csv'), '日期,均值,最小值,最大值\n2026-01-01,3.6,3.1,4.8\n2026-01-02,5.5,4.3,6.8\n2026-01-03,4.2,2.8,5.5\n2026-01-04,6.8,5.2,7.1\n', {flag:'wx'});
  fs.writeFileSync(path.join(workspace, '记录说明.md'), '# 记录说明\n\n本地预览测试。', {flag:'wx'});
  if (webAccount) {
    // Same temporary server and cookies, but load the actual Web entry with no Desktop bridge.
    const browser = createTestWindow({width:1280,height:800,webPreferences:{session:wc.session,sandbox:true,contextIsolation:true}});
    try {
      return await exercise(browser,new URL('/',wc.getURL()).href);
    } catch (error) {
      if (process.env.TCODE_LAYOUT_SCREENSHOTS) fs.writeFileSync(path.join(process.env.TCODE_LAYOUT_SCREENSHOTS,'failed-web.png'),(await browser.webContents.capturePage()).toPNG());
      throw error;
    }
  }
  const loaded = once(wc,'did-finish-load');
  wc.reload();
  await loaded;
  await visible('.session-row-title');
  await click('.session-row-title');
  await visible('[data-composer] textarea');
  await delay(550);
  await capture('launch');
  if (process.argv.includes('--sidebars')) {
    return require('./workbench-sidebars.cjs')({win,wc,run,until,box,visible,click,capture});
  }
  const checkLaunch = async selector => {
    await click(selector);
    await visible('.task-create-panel','新建任务');
    await click('.task-create-panel button','取消');
    await until(async () => !(await box('.task-create-panel')), 'new task cancelled');
  };
  await checkLaunch('.studio-new-task');
  await click('.studio-nav-toggle');
  await checkLaunch('.studio-rail-new');
  await visible('.studio-explorer');
  await testResearchAlignment();
  for (const [trigger, label] of [
    ['.studio-focus-button','专注模式'], ['.desktop-services summary','远程服务'],
    ['.computer-use-trigger','电脑控制'], ['.studio-right-toggle','右侧面板'],
    ['.studio-layout-menu:not(.desktop-services)>summary','布局与面板'],
    ['.session-workspace-toggle','任务'],
  ]) {
    await hover(trigger);
    assert.ok((await visible('.workbench-hint', label)).inside, 'clipped hint for ' + label);
  }
  // Losing focus in the composer must not dismiss a sidebar pointer hint.
  await run(()=>document.querySelector('[data-composer] textarea').focus({preventScroll:true}));
  await hover('.studio-focus-button');
  await visible('.workbench-hint','专注模式');
  await hover('.session-workspace-toggle');
  await visible('.workbench-hint','任务');
  assert.ok(await run(()=>document.activeElement.matches('[data-composer] textarea')),'composer still focused before blur');
  await run(()=>document.activeElement.blur());
  await delay(120);
  assert.ok((await box('.workbench-hint','任务'))?.inside, 'composer blur must not hide a pointer hint');
  console.log('PASS topbar and workspace icon hints');
  await testControl();
  await click('.desktop-services summary');
  assert.ok((await visible('.desktop-services[open]>div')).inside);
  await click('.desktop-services summary');
  await click('.studio-layout-menu:not(.desktop-services)>summary');
  assert.ok((await visible('.studio-layout-menu:not(.desktop-services)[open]>div')).inside);
  await capture('layout-menu');
  if (!await box('.studio-tabs')) await click('.studio-layout-menu label','工作标签');
  await click('.studio-layout-menu:not(.desktop-services)>summary');
  await visible('.studio-tabs');
  await click('.studio-chat-info>summary');
  await visible('.studio-chat-info-popover','工作区');
  await click('.studio-chat-info>summary');
  await click('.studio-account-menu>summary');
  await hover('.studio-account-popup button','账号设置');
  await capture('account');
  await click('.studio-account-menu>summary');
  await click('.session-trigger');
  await visible('dialog[open]');
  wc.sendInputEvent({type:'keyDown',keyCode:'Escape'});
  wc.sendInputEvent({type:'keyUp',keyCode:'Escape'});
  await until(async()=>!(await box('dialog[open]')), 'close session switcher');
  console.log('PASS top menus and unchanged computer control');

  await click('.studio-feature-row [aria-label="文件"]');
  await visible(active,'文件');
  await visible(pane,'测量记录.csv');
  await until(() => run(() => {
    const bottom = selector => document.querySelector(selector).getBoundingClientRect().bottom;
    return Math.abs(bottom('.studio-tabs') - bottom('.companion-tabs')) < 1;
  }), 'work and side tabs share a baseline after the opening animation');
  await click('.studio-feature-row [aria-label="任务改动"]');
  await visible(active,'任务改动');
  await hover('.studio-inspector-toggle');
  await visible('.studio-open-tabs-picker','文件');
  await capture('tabs');
  await click('.studio-open-tabs-picker button','文件');
  await visible(active,'文件');
  await visible('.studio-feature-row [aria-current="page"]','文件');
  await click('.companion-tab-close[aria-label="关闭任务改动标签"]');
  await click('[aria-label="重开标签：任务改动"]');
  await visible(active,'任务改动');
  await click('.companion-tab>button','文件');
  await click('[aria-label="打开新标签"]');
  await visible('#companion-new-menu','新建侧边聊天');
  await click('[aria-label="打开新标签"]');
  console.log('PASS hover picker, switch, close, reopen and add menu');

  const total = await width();
  const oldNav = await visible('.studio-explorer');
  await drag('.studio-divider-tree',Math.round(oldNav.right+46));
  assert.ok((await visible('.studio-explorer')).width>oldNav.width+35);
  await drag('.studio-divider-tree', Math.round(oldNav.right));
  const oldSplit = (await visible('.studio-sidebar-split')).y;
  await drag('.studio-sidebar-split',undefined,oldSplit+30);
  assert.ok((await visible('.studio-sidebar-split')).y > oldSplit+20);
  console.log('PASS navigation width and session divider');
  await drag(divider,total-404);
  const original = (await visible(pane)).width;
  assert.ok(Math.abs(original-404)<3, 'Free resize ' + original);
  const nav = (await visible('.studio-explorer')).right;
  await drag(divider,Math.round(nav+60),undefined,'展开为完整界面');
  await visible(full);
  assert.ok(Math.abs((await visible(pane)).width - (total-nav)) < 2);
  await visible(active,'文件');
  await capture('expanded');
  await click('.companion-tab>button','主界面');
  await visible(full + '[data-merged-main=true]');
  await visible('[data-composer] textarea');
  await click('[aria-label="恢复独立分栏"]');
  await restoredSplit(original);
  await capture('restored');
  await click('[aria-label="展开为完整界面"]');
  await visible(full);
  await delay(800);
  await visible(active,'文件');
  await drag(divider,total-440,undefined,'恢复分栏');
  await visible(split);
  assert.ok(Math.abs((await visible(pane)).width-440)<8);
  console.log('PASS native drag, full tab, main, restore', original, 'px and drag back');

  // The last native move can be coalesced. Release must win in both directions.
  const fastDrag = async destination => {
    const {x, y} = await hover(divider);
    send('mouseDown', x, y);
    send('mouseMove', Math.round((x + destination) / 2), y, true);
    send('mouseUp', destination, y);
    await delay(800);
  };
  await fastDrag(Math.round(nav + 40));
  await visible(full);
  await fastDrag(total - 440);
  await visible(split);
  assert.ok(Math.abs((await visible(pane)).width-440)<8);
  console.log('PASS fast release expands and restores split at pointer-up position');

  for (const file of ['测量记录.csv','记录说明.md']) {
    await click('[aria-label="预览文件 '+file+'"]');
    await click('.file-browser-preview button','详细查看');
    await visible(active,file);
    if (file==='测量记录.csv') {
      await click('.file-preview-panel .csv-views button','趋势');
      await visible('.file-preview-panel .csv-trend');
      await hover('.studio-inspector-toggle');
      await click('.studio-open-tabs-picker button','文件');
      await click('.file-preview-back');
    }
  }
  await hover('.studio-inspector-toggle');
  await visible('.studio-open-tabs-picker button','记录说明.md');
  await click('.studio-open-tabs-picker button','测量记录.csv');
  await visible('.file-preview-panel .csv-trend');
  await visible(active,'测量记录.csv');
  await click('.file-preview-panel .csv-scroll th:nth-child(2) button');
  await visible('.file-preview-panel .csv-scroll [aria-sort="ascending"]');
  await click('.file-preview-panel .csv-views button','日历');
  await click('.file-preview-panel .csv-calendar button','3');
  await visible('.file-preview-panel .csv-reading','2026-01-03');
  await hover('.file-preview-panel .csv-calendar button','4');
  await visible('.file-preview-panel .csv-reading','2026-01-04');
  await visible('.file-preview-panel .csv-calendar button[aria-pressed=true]','3');
  await hover('.file-preview-panel .csv-views button','趋势');
  await visible('.file-preview-panel .csv-reading','2026-01-03');
  await click('.file-preview-panel .csv-views button','区间');
  await capture('data');
  console.log('PASS two real previews, remembered chart, calendar, ranges');

  await click('.studio-focus-button');
  await visible('.studio-shell[data-focus=true]');
  assert.equal(await box(pane), undefined);
  await click('.studio-focus-button');
  await visible(pane);
  await click('.studio-nav-toggle');
  assert.equal(await box('.studio-explorer'),undefined);
  await click('.studio-nav-toggle');
  await visible('.studio-explorer');
  await click('.studio-profile [aria-label="深色模式"]');
  await visible('.studio-shell[data-tone=dark]');
  await until(() => nativeTheme.themeSource === 'dark', 'native dark title bar');
  const checkTopColors = () => run(() => {
    const colors = sel => getComputedStyle(document.querySelector(sel));
    const tabs = colors('.studio-tabs');
    const button = colors('.studio-new-task');
    return tabs.backgroundColor === colors('.studio-work').backgroundColor
      && tabs.backgroundColor !== 'rgba(0, 0, 0, 0)'
      && button.backgroundColor !== colors('.studio-explorer').backgroundColor
      && button.backgroundColor !== 'rgba(0, 0, 0, 0)'
      && button.backgroundColor !== button.color;
  });
  await until(checkTopColors, 'dark work tabs and primary task button');
  await capture('night');
  const checkPanel = async (trigger, panel, name) => {
    await click(trigger);
    assert.ok((await visible(panel)).inside);
    await until(() => run(sel => {
      const style = getComputedStyle(document.querySelector(sel));
      const rgb = value => value.match(/[\d.]+/g).slice(0,3).map(Number);
      return style.colorScheme === 'dark' && style.backgroundColor.startsWith('rgb(')
        && Math.max(...rgb(style.backgroundColor)) < 80 && Math.min(...rgb(style.color)) > 165;
    }, panel), 'dark panel and legible foreground: ' + name);
    await capture(name + '-night');
    if (panel.startsWith('.goal-mode-overlay')) await click(panel + ' .research-dialog-header button', '返回');
    else await click(trigger);
    await until(async () => !(await box(panel)), 'closed panel: ' + name);
  };
  const controlBefore = await run(() => document.querySelector('.computer-use-trigger').dataset.control);
  await checkPanel(control, '#computer-use-controls', 'computer');
  assert.equal(await run(() => document.querySelector('.computer-use-trigger').dataset.control), controlBefore);
  await checkPanel('.desktop-services summary', '.desktop-services[open]>div', 'services');
  if (await box('.composer-goal-slot:not([open])>summary')) await click('.composer-goal-slot>summary');
  await checkPanel('[aria-label="目标模式设置"]', '.goal-mode-overlay .research-dialog[open]', 'goal');
  console.log('PASS dark remote services, computer control and goal portal');
  await click('.studio-profile [aria-label="设置"]');
  await visible('.tcode-settings-window .settings-nav');
  await capture('settings-night');
  await click('[aria-label="关闭设置窗口"]');
  await click('.studio-profile [aria-label="深色模式"]');
  await visible('.studio-shell[data-tone=light]');
  await until(() => nativeTheme.themeSource === 'light', 'native light title bar');
  await until(checkTopColors, 'light work tabs and primary task button');
  const saved = (await visible(pane)).width;
  await click('.studio-feature-row [aria-label="文件"]');
  await click('[aria-label="展开为完整界面"]');
  await visible(full);
  const reloaded = once(wc,'did-finish-load');
  wc.reload();
  await reloaded;
  await visible(full);
  await visible(active,'文件');
  await click('[aria-label="恢复独立分栏"]');
  await restoredSplit(saved);
  console.log('PASS restored split after reload', saved, 'px');
  win.setSize(980,730);
  await delay(430);
  await capture('narrow');
  await testResearchAlignment();
  await testControl();
  const left = (await visible('.studio-explorer')).right;
  const compactWidth = await width();
  await drag(divider, Math.round(compactWidth - (compactWidth - left) * .72));
  await visible(split);
  const composer = await visible('[data-composer]');
  assert.ok((await visible(pane)).left >= composer.right - 1, 'Right pane covered the composer');
  await capture('narrow-split');
  await drag(divider,Math.round(left+55),undefined,'展开为完整界面');
  await visible(full);
  await click('[aria-label="恢复独立分栏"]');
  await delay(810);
  assert.ok((await visible(pane)).left >= (await visible('[data-composer]')).right - 1);
  console.log('PASS focus, navigation, theme and compact window');

  // Exercise the real tab events and IPC without accessing external sites.
  const { DesktopBrowser } = require('../browser.cjs');
  const navigate = DesktopBrowser.prototype.navigate;
  const destinations = [];
  let contents;
  DesktopBrowser.prototype.navigate = async (wc, url) => {
    destinations.push(url);
    contents = wc;
    await wc.executeJavaScript(`document.body.innerHTML='<input id="query" value="preserved">';document.body.style.background='#e3e6eb'`);
  };
  try {
    await click('.studio-rail [aria-label="浏览器"]');
    const attached = () => win.contentView.children.some(view => view.webContents === contents);
    await until(() => destinations.length && attached(), 'manual browser homepage');
    // A hidden host can finish navigation before the compositor submits the
    // first page frame. Wait for one before testing the actual detach preview.
    await until(async () => {
      try { return !(await contents.capturePage(undefined, { stayHidden: true })).isEmpty(); }
      catch (error) {
        if (error.message !== 'UnknownVizError') throw error;
        return false; // Chromium has not created the first compositor surface yet.
      }
    }, 'manual browser first frame');
    await hover('.desktop-browser-address [aria-label="刷新"]');
    assert.ok((await visible('.workbench-hint','刷新')).inside);
    const menuOverBrowser = async (trigger, panel, lastAction, label) => {
      await click(trigger);
      await visible(panel);
      await until(() => !attached(), 'native page detached for ' + label);
      await until(() => run(() => document.querySelector('.desktop-browser-cover')?.naturalWidth > 0), 'last frame behind ' + label);
      assert.ok((await visible(lastAction)).hit, 'menu action hidden under browser: ' + label);
      await capture('browser-' + label);
      await click(trigger);
      await until(attached, 'reattached browser after ' + label);
      await until(async () => !await box('.desktop-browser-cover'), 'removed cover after ' + label);
      assert.equal(await contents.executeJavaScript('document.querySelector("#query").value'), 'preserved');
    };
    await menuOverBrowser('.desktop-services summary','.desktop-services[open]>div','.desktop-services[open]>div>button','services');
    await menuOverBrowser(control,'#computer-use-controls','#computer-use-controls .computer-use-switch','computer');
    await menuOverBrowser('.studio-layout-menu:not(.desktop-services)>summary','.studio-layout-menu:not(.desktop-services)[open]>div','.studio-layout-menu:not(.desktop-services)[open]>div button','layout');
    await click('.run-directory-trigger');
    await visible('.run-directory[open]');
    await until(() => !attached(), 'native page detached for modal');
    await click('.run-directory-close');
    await until(attached, 'reattached browser after modal');
    console.log('PASS native browser below menus and dialogs without losing the current page');
    const link = 'https://example.org/article?q=1#section';
    wc.send('desktop:browser-new-tab', link);
    await until(() => destinations.length >= 2, 'explicit new tab URL');
    assert.deepEqual(destinations, ['https://www.bing.com/', link]);
    console.log('PASS Bing homepage and direct new tab links');
  } finally { DesktopBrowser.prototype.navigate = navigate; }
}

const timeout = setTimeout(()=>{ console.error('Desktop layout test timed out'); process.exitCode=1; app.quit(); },populated ? 150000 : 85000);
app.on('browser-window-created',(_,win)=>{
  const wc = win.webContents;
  wc.on('did-finish-load',async()=>{
    if (started || !wc.getURL().endsWith('/desktop.html')) return;
    started=true;
    try { await exercise(win); }
    catch (error) {
      process.exitCode=1;
      console.error(error);
      if (process.env.TCODE_LAYOUT_SCREENSHOTS) {
        try { fs.writeFileSync(path.join(process.env.TCODE_LAYOUT_SCREENSHOTS,'failed.png'),(await wc.capturePage()).resize({width:win.getContentSize()[0]}).toPNG()); }
        catch (failure) { console.warn('Could not capture failure:', failure.message); }
      }
    } finally { clearTimeout(timeout); app.quit(); }
  });
});
delete process.env.TCODE_DESKTOP_TEST_LOGIN_CONFIG;
process.argv.push('--test-instance');
require('../main.cjs');
