// Real Chromium, temporary partition. All HTTPS responses, including the
// delayed script and fetch, are supplied in memory by this test process.
const {app, BrowserWindow, WebContentsView, session} = require('electron');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {DesktopBrowser} = require('../browser.cjs');

if (process.platform === 'darwin') app.setActivationPolicy('prohibited');
const root = fs.mkdtempSync(path.join(os.tmpdir(),'tcode-ready-'));
app.setPath('userData', root);
app.on('window-all-closed', () => {});
let shown = false;
app.on('browser-window-created', (_, window) => {
  window.setFocusable(false);
  for (const event of ['show','focus']) window.on(event, () => { shown = true; });
});

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
// A literal address avoids host DNS (including proxy-generated addresses).
// Chromium's HTTPS handler below serves every request in memory.
const origin = 'https://93.184.216.34';
let searches = 0;
let articles = 0;
let guides = 0;
let chapters = 0;
let images = 0, pending = 0, peak = 0;
async function respond(request) {
  const url = new URL(request.url);
  assert.equal(url.origin, origin);
  const reply = (body, type) => new Response(body, {headers:{'content-type':type, 'cache-control':'no-store'}});
  if (url.pathname === '/gallery') {
    const items = Array.from({length:9},(_,i) => '<img width="20" height="20" src="/tile?i='+i+'">');
    return reply('<!doctype html><title>Gallery</title><body style="height:3100px">' +
      '<h1>Gallery</h1>'+items.join(''), 'text/html');
  }
  if (url.pathname === '/tile') {
    images++;
    peak = Math.max(peak,++pending);
    await pause(100);
    pending--;
    return reply('<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>','image/svg+xml');
  }
  if (url.pathname === '/manual')
    return reply('<!doctype html><title>Manual</title><body style="height:3400px"><h1>Manual</h1>' +
      '<a href="/guide">Guide</a><script defer src="/widgets.js"></script>', 'text/html');
  if (url.pathname === '/widgets.js') {
    await pause(2200);
    return reply('document.body.dataset.hydrated = "1"', 'text/javascript');
  }
  if (url.pathname === '/guide') {
    guides++;
    return reply('<title>Guide</title><h1>Details</h1><body style="height:3400px">Details', 'text/html');
  }
  if (url.pathname === '/shift')
    return reply('<!doctype html><title>Guide</title><body style="height:4000px"><h1>Guide</h1>' +
      '<script>window.scrollTo(0,861)</script>', 'text/html');
  if (url.pathname === '/landing')
    return reply('<!doctype html><title>Landing</title><body style="height:5000px"><h1>Landing</h1>' +
      '<script>window.scrollTo(0,550)</script>', 'text/html');
  if (url.pathname === '/index')
    return reply('<title>Index</title><h1>Index</h1><a href="/chapter#section">Chapter</a>', 'text/html');
  if (url.pathname === '/chapter') {
    chapters++;
    return reply('<!doctype html><title>Chapter</title><script src="/render.js"></script>' +
      '<body style="height:3600px"><h1 id="section">Chapter</h1>', 'text/html');
  }
  if (url.pathname === '/render.js') {
    await pause(740);
    return reply('document.title="Rendered chapter"', 'text/javascript');
  }
  if (url.pathname === '/form')
    return reply('<title>Library</title><form method="get" action="/results">' +
      '<input type="search" name="q" value="orange"><button>Search</button></form>', 'text/html');
  if (url.pathname === '/results') {
    assert.equal(url.searchParams.get('q'), 'orange');
    searches++;
    return reply('<title>Results</title><h1>Results</h1><script defer src="/index.js"></script>', 'text/html');
  }
  if (url.pathname === '/index.js') {
    await pause(1100);
    return reply('const link=document.createElement("a");link.href="/fruit";link.innerText="Orange";' +
      'document.body.append(link);link.onclick=()=>setTimeout(()=>{' +
      'for(let n=0;n<10;n++)fetch("/summary?item="+n).catch(()=>{})},40);', 'text/javascript');
  }
  if (url.pathname === '/summary') {
    await pause(800);
    return reply('Preview', 'text/plain');
  }
  if (url.pathname === '/fruit') {
    articles++;
    await pause(400);
    return reply('<title>Fruit</title><h1>Orange</h1><script src="/fruit.js"></script>','text/html');
  }
  if (url.pathname === '/fruit.js') return reply('document.title="Fruit loaded"', 'text/javascript');
  if (url.pathname === '/late.js') {
    await pause(1100);
    return reply('document.body.dataset.complete = "1";', 'text/javascript');
  }
  if (url.pathname === '/data') {
    await pause(1600);
    return reply('Details', 'text/plain');
  }
  const hydrate = '<script>fetch("/data").then(r=>r.text()).then(s=>{const a=document.createElement("a");' +
    'a.href="/result";a.innerText=s;document.body.append(a)})</script>';
  const extra = url.pathname === '/late-link' ? hydrate : '<script defer src="/late.js"></script>';
  return reply('<!doctype html><title>Demo</title><body style="height:2400px"><h1>Ready</h1>' +
    '<nav><a href="/help">Help</a></nav>' + (url.pathname === '/blocked' ? '<input type=password>' : '') +
    extra + '</body>', 'text/html');
}

// Hidden Chromium may throttle scroll events. Trigger the layout change
// immediately after the first native scroll in this disposable document.
async function resetAfterScroll(browser, page) {
  await browser.evaluate(page, `(() => {
    const scroll = window.scrollBy;
    window.scrollBy = function(...args) {
      window.scrollBy = scroll;
      scroll.apply(window, args);
      queueMicrotask(() => {
        document.body.dataset.intermediate = String(scrollY);
        document.body.style.height = '4659px';
        window.scrollTo(0,860);
      });
    };
  })()`);
}

async function delayedChapter(browser, page, owner, session) {
  const url = origin+'/index', href = origin+'/chapter#section';
  const start = await browser.execute({owner,call_id:'contents',args:{session,action:'open',url,
    screenshot_mode:'never',guard:{kind:'open',url,expected_link:'Chapter'}}});
  const chapter = start.elements.find(el => el.text === 'Chapter' && el.href === href);
  assert(chapter);
  await browser.evaluate(page,'for(let i=0;i<12;i++)fetch("/summary?late="+i).catch(()=>{});void 0');
  // The parent may take more than one scheduling window to send the next step.
  await pause(760);
  assert.equal(page.preparedLink?.href,href);
  assert(page.preparedLink.count >= 2);
  const click = {owner,call_id:'chapter',args:{session,action:'click',ref:chapter.ref,
    screenshot_mode:'never',page_revision:start.page_revision,
    guard:{kind:'link',url,href,expected_scroll:300}}};
  const original = browser.waitForDocument;
  try {
    browser.waitForDocument = (p,goal) => original.call(browser,p,goal,200);
    const result = await browser.execute(click);
    assert(result._browser_timing.link_recovery_ms > 0);
    assert.equal(result.url,href);
    assert.equal(result.h1,'Chapter');
    assert.equal(result.title,'Rendered chapter');
    assert.equal(result.http_status,200);
    assert.equal(await browser.execute(click),result);
    assert.equal(chapters,1);
    return result._browser_timing.prepared_reads;
  } finally { browser.waitForDocument = original; }
}

async function lateHistoryReset(browser, page, open, owner, session) {
  const landing = await open('/landing');
  const other = await open('/shift');
  const back = await browser.action(page,{action:'back',screenshot_mode:'never',
    guard:{kind:'history',source_index:other.history_index,url:other.url,expected_scroll:640,
      visit:{index:landing.history_index,url:landing.url,title:landing.title,h1:landing.h1}},
    page_revision:other.page_revision});
  assert.equal(back.history_matched,true);
  assert.equal(back.viewport.y,550);
  assert.equal(page.scrollLanding.y,550);
  await browser.evaluate(page,'(() => { const fn = window.scrollBy; window.moves = 0; '+
    'window.scrollBy = (...args) => { window.moves++; fn.apply(window,args); }; })()');
  const down = await browser.action(page,{action:'scroll',delta_y:640,screenshot_mode:'never',
    guard:{kind:'scroll',url:back.url,expected_scroll:-330},page_revision:back.page_revision});
  assert.equal(down.viewport.y,1190);
  const up = {owner,call_id:'late',args:{session,action:'scroll',delta_y:-330,screenshot_mode:'auto',
    guard:{kind:'scroll',url:back.url},page_revision:down.page_revision}};
  let captures = 0;
  const command = browser.command;
  // Simulate Chromium reapplying the history offset after the first frame
  // was captured. The old frame and observation must both be discarded.
  browser.command = async function (p,method,...args) {
    const result = await command.call(this,p,method,...args);
    if (method === 'Page.captureScreenshot' && ++captures === 1) {
      assert.equal(await browser.evaluate(page,'scrollY'),860);
      await browser.evaluate(page,'document.body.style.height="4400px";window.scrollTo(0,550)');
    }
    return result;
  };
  try {
    const final = await browser.execute(up);
    assert.equal(final.error,undefined);
    assert.equal(final._browser_timing.scroll_restored,true);
    assert.equal(final.scroll.matched,true);
    assert.equal(final.viewport.y,860);
    assert.equal(await browser.evaluate(page,'scrollY'),860);
    assert.ok(final.screenshot);
    assert.equal(await browser.execute(up),final);
    assert.equal(captures,2);
    assert.equal(await browser.evaluate(page,'window.moves'),2);
    assert.equal(page.scrollLanding,null);
    return captures;
  } finally { browser.command = command; }
}

async function check(browser) {
  const owner = 'fixture', session = 'ready';
  const page = await browser.create(crypto.createHash('sha256').update(owner + ':' + session).digest('hex'), {session});
  const wc = page.contents;
  await wc.session.protocol.handle('https', respond);
  const open = (pathname, hints, options = {}) => {
    const url = origin + pathname;
    return browser.action(page, {action:'open', url, screenshot_mode:'never',
      ...(hints && {guard:{kind:'open',url,...hints}}), ...options});
  };
  const first = await open('/early', {expected_scroll:300});
  assert.equal(first._browser_timing.early_read, true);
  assert.equal(first.h1,'Ready');
  const scrolled = await browser.action(page, {action:'scroll', delta_y:300,
    page_revision:first.page_revision, guard:{kind:'scroll',url:first.url}, screenshot_mode:'never'});
  assert.equal(scrolled.scroll.matched,true);
  const literal = await open('/literal', null, {wait_for_text:'Ready'});
  assert.equal(literal.wait_text_matched,true);
  assert.equal(literal._browser_timing.early_read,true);
  const blocked = await open('/blocked',{expected_scroll:200});
  assert.equal(blocked.restricted, true);
  assert(!blocked._browser_timing.early_read);
  const form = await open('/regular', {expected_search:true});
  assert(!form._browser_timing.early_read);
  const gallery = await browser.execute({owner,call_id:'gallery',args:{session,action:'open',
    url:origin+'/gallery',guard:{kind:'open',url:origin+'/gallery',expected_scroll:350},screenshot_mode:'never'}});
  assert(gallery._browser_timing.queued_assets > 0);
  const decoded = () => browser.evaluate(page, 'document.images.length===9 && Array.from(document.images).every(x=>x.complete&&x.naturalWidth===20)');
  for (let i=0; i<60 && (pending || images<9 || !await decoded()); i++) await pause(25);
  assert.equal(images,9);
  assert.equal(peak,3);
  assert(await decoded());
  const manual = await open('/manual', {expected_scroll:760});
  const section = await browser.action(page,{action:'scroll',delta_y:760, page_revision:manual.page_revision,
    guard:{kind:'scroll',url:manual.url,expected_link:'Guide'},screenshot_mode:'never'});
  assert(section.scroll.matched && section._browser_timing.early_read && page.loadingDocument);
  const guide = section.elements.find(el => el.text === 'Guide' && el.href === origin + '/guide');
  assert(guide);
  const go = {owner,call_id:'guide',args:{session, action:'click',ref:guide.ref, page_revision:section.page_revision,
    guard:{kind:'link',url:section.url,href:guide.href,expected_scroll:320},screenshot_mode:'never'}};
  await browser.evaluate(page, 'document.body.style.height="3260px";void 0');
  const detail = await browser.execute(go);
  assert.equal(detail.url, guide.href);
  assert.equal(detail.h1, 'Details');
  assert.equal(detail._browser_timing.early_link,true);
  assert.equal(detail._browser_timing.link_rechecked,true);
  assert.equal(await browser.execute(go),detail);
  assert.equal(guides,1);
  const dynamic = await open('/late-link',{expected_link:'Details'});
  assert(dynamic.elements.some(el => el.text === 'Details' && el.href === origin + '/result'));
  const start = await open('/form',{expected_search:true});
  const input = start.elements.find(el => el.kind === 'search');
  const submit = start.elements.find(el => el.kind === 'submit');
  assert(input && submit);
  const original = browser.waitForDocument;
  let search;
  try {
    // Shorten only the initial deadline. A script must actually be in flight.
    browser.waitForDocument = (page, goal) => original.call(browser, page, goal, 400);
    search = await browser.execute({owner,call_id:'search',args:{session,action:'click', ref:submit.ref,
      page_revision:start.page_revision, screenshot_mode:'never',
      guard:{kind:'submit', url:start.url, input:input.ref, text:'orange', expected_link:'Orange'}}});
  } finally { browser.waitForDocument = original; }
  assert(search._browser_timing.search_recovery_ms > 0);
  const orange = search.elements.find(el => el.text === 'Orange' && el.href === origin + '/fruit');
  assert(orange);
  assert.equal(searches,1);
  assert.equal(page.preparedLink.href,orange.href);
  await browser.evaluate(page, 'for(let i=0;i<5;i++)fetch("/summary?more="+i).catch(()=>{});void 0');
  for (let i=0; i<30 && !page.preparedLink?.count; i++) await pause(10);
  const visit = {owner, call_id:'visit', args:{session, action:'click', ref:orange.ref,
    page_revision:search.page_revision, guard:{kind:'link',url:search.url,href:orange.href}, screenshot_mode:'never'}};
  let article;
  try {
    browser.waitForDocument = (p, goal) => original.call(browser, p, goal, 150);
    article = await browser.execute(visit);
  } finally { browser.waitForDocument = original; }
  assert.equal(article.title, 'Fruit loaded');
  assert.equal(article.h1, 'Orange');
  assert(article._browser_timing.link_recovery_ms > 0);
  assert(article._browser_timing.prepared_reads > 0);
  assert(article._browser_timing.deferred_reads > 0);
  assert.equal(await browser.execute(visit),article);
  assert.equal(articles,1);
  assert.equal(page.linkPriority,null);
  const shifted = await open('/shift');
  assert.equal(shifted.viewport.y,861);
  await resetAfterScroll(browser, page);
  const restored = await browser.action(page, {action:'scroll', delta_y:-320, screenshot_mode:'never',
    guard:{kind:'scroll',url:shifted.url},page_revision:shifted.page_revision});
  assert.equal(await browser.evaluate(page, 'document.body.dataset.intermediate'), '541');
  assert.equal(restored._browser_timing.scroll_restored,true);
  assert.equal(restored.scroll.actual,-320);
  assert.equal(restored.viewport.y,541);
  const chapterReads = await delayedChapter(browser,page,owner,session);
  const captures = await lateHistoryReset(browser,page,open,owner,session);
  assert(!shown && !page.window.isVisible() && !page.window.isFocused());
  console.log(JSON.stringify({captures,chapters,chapterReads,scroll_ready_ms:Math.round(first._browser_timing.host_ms),
    text_ready_ms:Math.round(literal._browser_timing.host_ms),
    restricted_ms:Math.round(blocked._browser_timing.host_ms),
    delayed_data_ms:Math.round(dynamic._browser_timing.host_ms),
    search_recovery_ms:Math.round(search._browser_timing.search_recovery_ms), searches, articles,
    link_recovery_ms:Math.round(article._browser_timing.link_recovery_ms),
    prepared_reads:article._browser_timing.prepared_reads, images, peak, queued_assets:gallery._browser_timing.queued_assets,
    deferred_reads:article._browser_timing.deferred_reads, restored_y:restored.viewport.y, shown,
    early_scroll_ms:Math.round(section._browser_timing.host_ms), early_link:detail._browser_timing.early_link,
    link_rechecked:detail._browser_timing.link_rechecked, guides}));
}
const timer = setTimeout(() => app.exit(1), 30000);
app.whenReady().then(async () => {
  const browser = new DesktopBrowser({BrowserWindow, WebContentsView, session, background:true});
  let rc = 0;
  try { await browser.start(); await check(browser); }
  catch (error) { console.error(error); rc = 1; }
  finally {
    clearTimeout(timer);
    await browser.stop();
    fs.rmSync(root, {recursive:true, force:true});
    app.exit(rc);
  }
});
