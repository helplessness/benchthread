// Use the isolated fixture documented in docs/wiki/reader-sources.md.
const { app, createTestWindow } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const base = process.env.TCODE_WIKI_FIXTURE_UI || 'http://127.0.0.1:5198';
const url = base + '/tests/acceptance/wiki-entity-links.html';
const captures = process.env.TCODE_WIKI_CAPTURE_DIR;
const run = (window, code) => window.webContents.executeJavaScript(`(async () => {
  const $ = s => document.querySelector(s);
  const check = (pass, message) => { if (!pass) throw Error(message); };
  async function visible(selector, text = '') {
    for (let i = 0; i < 100; i++) {
      const found = [...document.querySelectorAll(selector)].find(el => el.getClientRects().length && el.textContent.includes(text));
      if (found) return found;
      await new Promise(r => setTimeout(r, 50));
    }
    throw Error('Missing: ' + selector + ' ' + text);
  }
  const click = async (selector,text) => (await visible(selector,text)).click();
  const size = el => parseFloat(getComputedStyle(el).fontSize);
  const pane = () => $('.wiki-source-pane');
  ${code}
})()`);

async function capture(window, name) {
  if (!captures) return;
  await new Promise(resolve => setTimeout(resolve, 450));
  const image = await window.webContents.capturePage();
  fs.writeFileSync(path.join(captures, name + '.png'), image.toPNG());
}

async function drag(window, offset) {
  await new Promise(resolve => setTimeout(resolve, 300));
  const {x, y, before, side} = await run(window, `
    const box = (await visible('.wk-resizer')).getBoundingClientRect();
    return {x:Math.round(box.left+box.width/2), y:Math.round(box.top+box.height/2),
      before:pane().offsetWidth, side:pane().dataset.side};
  `);
  const send = (type, delta) => window.webContents.sendInputEvent({
    type, button:'left', x:x+delta*(side === 'right' ? -1 : 1), y, clickCount:1,
  });
  send('mouseMove', 0);
  await new Promise(resolve => setTimeout(resolve, 50));
  send('mouseDown', 0);
  await new Promise(resolve => setTimeout(resolve, 50));
  send('mouseMove', offset);
  await new Promise(resolve => setTimeout(resolve, 50));
  send('mouseUp', offset);
  await new Promise(resolve => setTimeout(resolve, 120));
  const after = await run(window, 'return pane().offsetWidth');
  assert.equal(after, before + offset, 'Source width after pointer drag');
  return after;
}

app.whenReady().then(async () => {
  const window = createTestWindow({
    width:1100, height:780, webPreferences:{partition:'wiki-source-test', backgroundThrottling:false},
  });
  setTimeout(() => app.exit(1), 45000);
  try {
    await window.loadURL(url + '?desktop');
    await run(window, `
      await click('.wk-result','预览示例');
      const row = await visible('#wiki-article-measurements tbody tr', 'Alpha');
      check(!row.textContent.includes('0123456789ab') && !row.textContent.includes('not-for-readers'), 'Internal ID visible');
      check(row.textContent.includes('第 2 页 · 表 1'), 'Location not formatted');
      check(row.textContent.split('示例条件').length === 2, 'Duplicated condition');
      const original = size($('.wiki-article-lead'));
      const data = size(row.closest('table'));
      await click('.wk-mast .wk-trigger','字号');
      await click('.wk-font-choice','特大');
      check(size($('.wiki-article-lead'))>original && size(row.closest('table'))>data, 'Text size unchanged');
      await click('#wiki-article-measurements button','查看原文证据');
      await visible('.wk-cited-row','Alpha');
      check($('.wk-excerpt strong').textContent==='表 1', 'Missing Markdown emphasis');
      check(document.querySelectorAll('.wk-excerpt li').length===2 && document.querySelectorAll('.wk-excerpt tbody tr').length===2, 'List/table lost');
      check(!$('.wk-excerpt :is(input,img,script,iframe)'), 'Untrusted content activated');
      check(document.querySelectorAll('.wk-cited-row').length===1, 'Ambiguous excerpt highlighted');
      check(size($('.wk-excerpt'))>=18, 'Source did not use reading size: ' + size($('.wk-excerpt')));
      window.beforeWidth = $('.wiki-reading-page').clientWidth;
    `);
    const first = await drag(window, 100);
    await capture(window, 'evidence');
    await run(window, `
      const bar = $('.wk-resizer');
      bar.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true}));
      check(pane().offsetWidth === ${first}+16, 'Keyboard resize failed');
      window.previousWidth = pane().offsetWidth;
      await click('.wk-source-record button','打开原文 PDF');
      await visible('.wiki-pdf-preview-page','已高亮原文');
      const frame = await visible('.wiki-pdf-preview iframe');
      check(frame.src.startsWith('blob:') && frame.src.includes('page=2'), 'Missing highlighted preview');
      check(pane().offsetWidth===window.previousWidth, 'PDF reset width');
      check((await fetch(frame.src)).ok, 'PDF preview blob not available');
    `);
    const second = await drag(window, 70);
    await capture(window, 'pdf');
    await run(window, `
      await click('.wiki-pdf-preview button','查看原件');
      check($('.wiki-pdf-preview iframe').src.includes('/paper-library/paper-example/pdf?'), 'Original PDF unavailable');
      await click('.wk-source-header button','关闭预览');
      await visible('.wk-cited-row','Alpha');
      check(pane().offsetWidth===${second}, 'Evidence reset width');
      check($('.wiki-reading-page').clientWidth===window.beforeWidth, 'Wiki was squeezed');
      const bar = $('.wk-resizer');
      bar.dispatchEvent(new MouseEvent('dblclick',{bubbles:true}));
      check(pane().offsetWidth===${first}-100,'Double-click did not restore automatic width');
      bar.dispatchEvent(new KeyboardEvent('keydown',{key:'End',bubbles:true}));
      check(pane().offsetWidth===innerWidth-48,'Max width outside desktop');
      bar.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
      check(pane().offsetWidth===${first}-100,'Enter did not restore automatic width');
    `);
    // Older servers, unsupported PDFs or a broken highlight endpoint must never block the original.
    const requests = window.webContents.session.webRequest;
    requests.onBeforeRequest((details, callback) => callback({cancel:details.url.includes('/pdf/highlight?')}));
    const savedWidth = await run(window, `
      await click('.wk-source-record button','打开原文 PDF');
      await visible('.wiki-pdf-preview-page','仅定位到页');
      const frame = await visible('.wiki-pdf-preview iframe');
      check(frame.src.includes('/paper-library/paper-example/pdf?') && frame.src.includes('page=2'),'Page fallback unavailable');
      await click('.wk-source-header button','关闭预览');
      const bar = $('.wk-resizer');
      for (let i=0;i<2;i++) bar.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',shiftKey:true,bubbles:true}));
      bar.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true}));
      const adjustedWidth = pane().offsetWidth;
      check(adjustedWidth===${first}-100+144,'Keyboard width shortcuts');
      await click('.wk-source-header button','关闭证据');
      await click('.wk-trigger[aria-label="更多操作"]');
      await click('.wk-pop button','打开证据库');
      await click('.we-row .we-toggle','Reading notes');
      await visible('.we-excerpt .wk-excerpt-table');
      check(!$('.we-excerpt :is(input,img,script,iframe)'), 'Unsafe detail markup');
      await click('.we-detail button','查看完整来源');
      await visible('.wk-source-record .wk-excerpt-table');
      return adjustedWidth;
    `);

    requests.onBeforeRequest(null);
    await window.loadURL(url);
    await run(window, `
      await click('.wk-result', '预览示例');
      check(size(await visible('.wiki-article-lead'))>=20, 'Reading preference not retained');
      await click('#wiki-article-measurements button','查看原文证据');
      await visible('.wk-cited-row','Alpha');
      check(pane().offsetWidth===${savedWidth}, 'Width preference not retained');
      const select = $('.wk-source-header select');
      select.value='less';
      select.dispatchEvent(new Event('change',{bubbles:true}));
      check(pane().offsetWidth===${savedWidth}-80,'Alternative to drag failed');
      document.documentElement.dataset.reduceMotion='true';
    `);
    for (const [width,height] of [[375,790],[780,375]]) {
      window.setContentSize(width,height);
      await new Promise(resolve => setTimeout(resolve, 200));
      await run(window, `
        check(pane().offsetWidth<=innerWidth && pane().getBoundingClientRect().left>=0, 'Drawer outside viewport');
        for (const selector of ['.wiki-evidence-panel','.wk-mast','.wk-reading-tools','.wk-source-header']) {
          const el = $(selector);
          check(el.scrollWidth<=el.clientWidth+1,'Overflow: '+selector+' '+el.scrollWidth+' in '+el.clientWidth);
        }
      `);
      await capture(window, 'evidence-'+width);
    }
    await run(window, `
      document.documentElement.classList.remove('studio-theme');
      await click('.wk-source-record button','打开原文 PDF');
      await visible('.wiki-pdf-preview-page','已高亮原文');
      check($('.wiki-pdf-preview iframe').clientHeight>150,'PDF collapsed');
    `);
    await run(window, `
      await click('.wk-source-header button','关闭预览');
      await click('.wk-source-header button','关闭证据');
      await click('.wk-trigger[aria-label="更多操作"]');
      await click('.wk-pop button','打开证据库');
      await click('.we-row .we-toggle','Reading notes');
      await visible('.we-excerpt .wk-excerpt-table');
    `);
    for (const [width,height] of [[780,375],[375,790]]) {
      window.setContentSize(width,height);
      await new Promise(resolve => setTimeout(resolve,200));
      await run(window, `
        document.documentElement.classList.toggle('studio-theme',innerWidth===375);
        for (const selector of ['.we-center','.we-row','.we-filters','.we-detail','.we-modes']) {
          const el = await visible(selector);
          check(el.scrollWidth<=el.clientWidth+1,'Evidence center overflow: '+selector+' '+el.scrollWidth+' in '+el.clientWidth);
        }
      `);
      await capture(window,'center-'+width);
    }
    console.log('PASS: Wiki sources and center, pointer + keyboard resize, font preferences, Markdown, measurement labels, highlighted PDF and original, narrow and landscape.');
    app.exit(0);
  } catch (error) {
    await capture(window,'failure');
    console.error(error);
    app.exit(1);
  }
});
