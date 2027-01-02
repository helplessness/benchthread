// Run after building web/dist via npm --prefix desktop run test:electron -- chat-images-e2e.cjs.
// Uses the real window, isolated storage, upload and chat APIs. Only the
// provider and the final system clipboard write are replaced.
const { app } = require('./test-electron.cjs');
const { clipboard } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const fixtures = require('../test-instance.cjs');
const { once } = require('node:events');
const create = fixtures.createTestInstance;
let inputImages = 0, copied, downloadPath;
const capture = image => { copied = image.getSize(); };
clipboard.writeImage = capture;
assert.equal(clipboard.writeImage, capture);

const provider = http.createServer(async (req, res) => {
  if (req.url !== '/v1/chat/completions') return res.writeHead(404).end();
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = JSON.parse(Buffer.concat(chunks).toString());
  for (const msg of body.messages) {
    if (msg.role !== 'user' || !Array.isArray(msg.content)) continue;
    inputImages = Math.max(inputImages, msg.content.filter(item =>
      item.type === 'image_url' && item.image_url?.url?.startsWith('data:image/')).length);
  }
  const message = {role:'assistant', content:'已经收到这两张图。'};
  const base = {id:'test-chat-images', model:'offline', created:1};
  if (body.stream) {
    res.writeHead(200, {'Content-Type':'text/event-stream'});
    for (const [delta, finish_reason] of [[message,null],[{},'stop']]) {
      res.write('data: ' + JSON.stringify({...base, object:'chat.completion.chunk',
        choices:[{delta, finish_reason, index:0}]}) + '\n\n');
    }
    res.end('data: [DONE]\n\n');
  } else {
    res.writeHead(200, {'Content-Type':'application/json'});
    res.end(JSON.stringify({...base, object:'chat.completion', choices:[{message, finish_reason:'stop', index:0}]}));
  }
});

fixtures.createTestInstance = (...args) => {
  const profile = create(...args);
  downloadPath = path.join(profile.root, 'downloaded-sketch.png');
  profile.environment.TCODE_DESKTOP_PAUSE_REMOTE_SERVICES = '1';
  const config = profile.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(config, {recursive:true});
  fs.writeFileSync(path.join(config, 'tcode.json'), JSON.stringify({
    model:'fixture/offline', embeddings:{enabled:false},
    provider:{fixture:{npm:'@ai-sdk/openai-compatible',
      options:{baseURL:'http://127.0.0.1:' + provider.address().port + '/v1',apiKey:'fixture-only'},
      models:{offline:{name:'离线验收模型',supports_images:true}}}},
  }), {flag:'wx'});
  return profile;
};

async function exercise(step) {
  const el = selector => document.querySelector(selector);
  const wait = async (fn, name) => {
    for (let i = 0; i < 200; i++) {
      const result = fn();
      if (result) return result;
      await new Promise(r => setTimeout(r, 65));
    }
    throw Error('Timeout: ' + (name || String(fn)) + ' ' + document.body.innerText.slice(-500));
  };
  const get = selector => wait(() => el(selector),selector);
  const click = async label => (await wait(() => [...document.querySelectorAll('button')].find(item =>
    item.getClientRects().length && !item.disabled && item.textContent.trim() === label),label)).click();
  const fill = (el, value) => {
    el.value = value;
    el.dispatchEvent(new Event('input', {bubbles:true}));
  };
  const check = (ok, label) => { if (!ok) throw Error(label); };
  const thumb = '.composer-images img';
  const input = '[data-composer] textarea[aria-label="消息输入"]';
  if (step === 'start') {
    await click('新建任务');
    fill(await get('#new-task-workdir'), 'chat-pictures');
    await click('添加并创建任务');
    await wait(() => el('.studio-breadcrumb')?.textContent.trim() === 'chat-pictures');
    fill(await get(input), '比较一下这两张图。');
    (await get('button[aria-label="添加附件"]')).click();
    const picker = await get('[aria-label="上传附件"] input[type=file]:not([webkitdirectory])');
    const canvas = document.createElement('canvas');
    canvas.width = 640; canvas.height = 360;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#e4f2ed'; ctx.fillRect(0,0,640,360);
    ctx.fillStyle = '#187654'; ctx.fillRect(60,100,120,200); ctx.fillRect(260,40,120,260); ctx.fillRect(460,175,120,125);
    const blob = await new Promise(resolve => canvas.toBlob(resolve));
    const dt = new DataTransfer();
    dt.items.add(new File([blob], '柱状图 (1).png', {type:'image/png'}));
    picker.files = dt.files;
    picker.dispatchEvent(new Event('change',{bubbles:true}));
    await wait(() => el(thumb)?.naturalWidth === 640, 'uploaded 640px image');
    check(!el('[aria-label="上传附件"]'), 'upload area stayed open');
    (await get('[aria-label="绘制草图"]')).click();
    fill(await get('[aria-label="线宽"]'), '14');
    (await get('.sketch-color:nth-last-child(4)')).click();
    const board = (await get('.sketch-board canvas')).getBoundingClientRect();
    return {x:Math.round(board.x+board.width/4),y:Math.round(board.y+board.height/2)};
  }
  if (step === 'draw') {
    (await get('.sketch-done:enabled')).click();
    await wait(() => document.querySelectorAll(thumb)[1]?.naturalWidth === 1440, 'sketch thumbnail');
    const thumbs = [...document.querySelectorAll(thumb)];
    check(thumbs.every(t => t.width === 80 && t.height === 80), 'thumbnails not 80px');
    const boxes = thumbs.map(i => i.getBoundingClientRect());
    check(boxes[0].top === boxes[1].top && boxes[0].right <= boxes[1].left, 'not aligned');
    check(boxes[0].bottom <= el(input).getBoundingClientRect().top, 'overlapping the question');
    thumbs[0].dispatchEvent(new MouseEvent('dblclick', {bubbles:true}));
    await wait(() => el('dialog.image-viewer[open] img')?.naturalWidth === 640);
    el('.image-next').click();
    await wait(() => el('dialog.image-viewer img')?.naturalWidth === 1440);
    (await get('button[aria-label="复制图片"]:enabled')).click();
    const feedback = await get('.image-viewer-notice');
    check(feedback.textContent.includes('已复制'), feedback.textContent);
    check(el('.image-viewer-actions a').href.includes('/api/files/download?'), 'wrong download');
    el('.image-viewer-actions a').click();
    el('[aria-label="关闭图片预览"]').click();
    check(el(input).value === '比较一下这两张图。', 'lost question');
    return;
  }
  if (step === 'send') {
    (await get('[data-composer] button[type=submit]:enabled')).click();
  }
  await wait(() => el('[data-chat-timeline]')?.textContent.includes('已经收到这两张图。')
    && !el('.chat-running-dock'),'finished assistant answer');
  await wait(() => {
    const composer = el('.studio-chat-body [data-composer]');
    const timeline = el('[data-chat-timeline]');
    return composer && timeline && composer.offsetHeight > 0
      && parseFloat(getComputedStyle(timeline).paddingBottom) >= composer.offsetHeight
      && !composer.closest('.studio-chat-body').style.getPropertyValue('--chat-running-dock-height');
  }, 'timeline clearance follows the composer after sending and restoring images');
  const root = await get('.main-chat-row--user .user-message-item');
  const images = await wait(() => {
    const items = [...root.querySelectorAll('.sent-images img')];
    return items.length === 2 && items.every(i => i.naturalWidth) && items;
  },'two sent images');
  check(!root.querySelector('.user-message-expand') && !root.innerText.includes('File:'), 'extra attachment boilerplate or fold');
  check(root.innerText.includes('比较一下这两张图。'), 'missing question');
  const boxes = images.map(i => i.getBoundingClientRect());
  check(boxes[0].right <= boxes[1].left && boxes[0].top === boxes[1].top, 'not side by side');
  check(boxes[0].bottom <= root.querySelector('.user-message-text').getBoundingClientRect().top, 'text overlaps images');
  return images.map(i => i.naturalWidth);
}

let started = false;
const timer = setTimeout(() => { console.error('Desktop image test timed out'); app.exit(1); }, 65000);
app.on('browser-window-created', (_, win) => win.webContents.on('did-finish-load', async () => {
  const contents = win.webContents;
  if (started || !contents.getURL().endsWith('/desktop.html')) return;
  started = true;
  const run = step => contents.executeJavaScript(`(${exercise})('${step}')`);
  let layoutLoops = 0;
  contents.on('console-message', details => {
    if (details.message.includes('ResizeObserver loop')) layoutLoops++;
    if (details.level === 'error') console.error(details.message.slice(0,300));
  });
  const capturePage = async name => {
    const dir = process.env.TCODE_IMAGE_TEST_CAPTURES;
    if (!dir) return;
    await contents.executeJavaScript(`(async () => {
      await document.fonts.ready;
      await Promise.all(document.getAnimations().filter(a => a.effect.getComputedTiming().endTime < 1200)
        .map(a => a.finished.catch(() => {})));
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))));
    })()`);
    fs.writeFileSync(path.join(dir, name + '.png'), (await contents.capturePage()).resize({width:1440}).toPNG());
  };
  try {
    const {x,y} = await run('start');
    contents.sendInputEvent({type:'mouseDown',x,y,button:'left',clickCount:1});
    for (const [dx,dy] of [[90,-85],[180,70],[300,-70],[400,10]]) {
      contents.sendInputEvent({type:'mouseMove',x:x+dx,y:y+dy,modifiers:['leftButtonDown']});
      await contents.executeJavaScript('new Promise(r => requestAnimationFrame(() => r(true)))');
    }
    contents.sendInputEvent({type:'mouseUp',x:x+400,y:y+10,button:'left',clickCount:1});
    const downloaded = new Promise(resolve => contents.session.prependOnceListener('will-download', (_, item) => {
      item.setSavePath(downloadPath);
      item.once('done', (_, state) => resolve(state));
    }));
    await run('draw');
    assert.deepEqual(copied, {width:1440, height:900});
    assert.equal(await downloaded, 'completed');
    assert.deepEqual(require('electron').nativeImage.createFromPath(downloadPath).getSize(), copied);
    await capturePage('desktop-draft');
    console.log('PASS: real upload and sketch, 80px thumbnails, switching, full-resolution clipboard payload and download');
    assert.deepEqual(await run('send'), [640,1440]);
    assert.equal(inputImages, 2);
    console.log('PASS: two images in the provider request and sent message');
    const ready = once(contents,'did-finish-load');
    contents.reload();
    await ready;
    assert.deepEqual(await run('restored'), [640,1440]);
    await capturePage('desktop-restored');
    assert.equal(layoutLoops, 0, 'changing the composer or running dock caused a resize loop');
    console.log('PASS: both images still visible after reload, timeline clearance settled without resize loops');
  } catch (error) {
    await capturePage('desktop-error').catch(()=>{});
    console.error(error);
    process.exitCode = 1;
  } finally {
    clearTimeout(timer);
    provider.close();
    app.quit();
  }
}));
provider.listen(0,'127.0.0.1',() => {
  process.argv.push('--test-instance');
  require('../main.cjs');
});
