const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {script, observe, interact, scrollSample, waitForContent, readableDocument, captureLayout} = require('../browser-page.cjs');
const {DesktopBrowser} = require('../browser.cjs');
const {scrollLanding, scrollPositions} = require('../browser-loading.cjs');

function fixture() {
  const location = new URL('https://docs.example.org/');
  const form = {
    method:'get', action:location.href + 'search', target:'',
    querySelector:() => null, querySelectorAll:() => [], getAttribute:() => null,
  };
  let clicks = 0;
  const control = (tag, attributes) => ({
    tagName:tag, isConnected:true, matches:() => false, closest:() => null, disabled:false,
    getBoundingClientRect:() => ({width:50,height:20,top:10,bottom:30,left:10,right:60}),
    getClientRects:() => [1], getAttribute(name) { return this[name] || ''; },
    checkVisibility:() => true, querySelector:() => null, hasAttribute:() => false,
    focus() { document.activeElement = this; }, click() { clicks++; },
    ...attributes,
  });
  const field = control('INPUT', {form, name:'q', type:'search', value:'term', placeholder:'Search'});
  const button = control('BUTTON', {form, innerText:'Search', type:'submit'});
  const link = control('A', {href:location.href + 'guide', innerText:'Guide'});
  form.elements = [field, button];
  const document = {
    body:{innerText:'Guide'}, scrollingElement:{scrollHeight:2000},
    querySelectorAll:selector => selector === 'h1,h2,h3' ? [] : [field, button, link],
    querySelector:() => null,
  };
  const context = vm.createContext({URL, location, document, scrollY:400, innerHeight:500, innerWidth:700});
  context.window = {scrollBy:args => { context.scrollY += args.top; }};
  const view = (options = 1) => vm.runInContext(script(observe, options), context);
  const send = args => vm.runInContext(script(interact, args), context);
  return {view, send, location, field, button, form, link, document, context, clicks:() => clicks};
}

test('only HTTP/2 and HTTP/3 navigation timings select native stream scheduling', () => {
  const f = fixture();
  for (const protocol of ['h2','h3','http/1.1','',undefined]) {
    f.context.performance = {getEntriesByType:() => [{nextHopProtocol:protocol}]};
    assert.equal(f.view().documentTiming.multiplexed,protocol === 'h2' || protocol === 'h3');
  }
});

test('a parser wakeup rechecks identity and visibility and always removes its listener', async () => {
  for (const outcome of ['interactive','redirect','hidden','timeout','already-complete']) {
    const f = fixture();
    const listeners = new Set();
    Object.assign(f.context, {setTimeout, clearTimeout});
    Object.assign(f.document, {
      title:'Guide', readyState:'loading', contentType:'text/html',
      addEventListener(name, fn) { assert.equal(name,'readystatechange'); listeners.add(fn); },
      removeEventListener(name, fn) { assert.equal(name,'readystatechange'); listeners.delete(fn); },
      querySelector: selector => selector === 'h1' ? f.link : null,
    });
    const reading = vm.runInContext(script(readableDocument, {
      url:f.location.href, scroll:300, waitMs:outcome === 'timeout' ? 10 : 1000,
    }), f.context);
    assert.equal(listeners.size, 1);
    if (outcome !== 'timeout') {
      f.document.readyState = outcome === 'already-complete' ? 'complete' : 'interactive';
      if (outcome === 'redirect') f.location.pathname = '/elsewhere';
      if (outcome === 'hidden') f.link.checkVisibility = () => false;
      for (const fn of listeners) fn();
    }
    const sample = await reading;
    if (outcome === 'interactive') assert.equal(sample.h1,'Guide');
    else assert.equal(sample,null);
    assert.equal(listeners.size, 0);
    assert.equal(f.clicks(), 0);
  }
});

test('an early scroll needs a stable rendered document and rechecks it at dispatch', () => {
  for (const change of ['loading','wrong_url','busy','hidden','title','height','offset','modal','target',
      'resize','resizeWidth','reloading','ok']) {
    const f = fixture();
    const url = f.location.href;
    Object.assign(f.document,{title:'Guide',readyState:'interactive',contentType:'text/html'});
    f.document.querySelector = selector => selector === 'h1' ? f.link : null;
    const read = () => vm.runInContext(script(readableDocument,{url,scroll:320}),f.context);
    const early = read();
    assert.equal(early.h1,'Guide');
    if (change === 'loading') f.document.readyState = 'loading';
    if (change === 'wrong_url') f.location.pathname = '/new';
    if (change === 'hidden') f.link.checkVisibility = () => false;
    if (['loading','wrong_url','hidden'].includes(change)) {
      assert.equal(read(),null);
      continue;
    }
    if (change === 'busy') f.link.innerText = 'Loading…';
    if (change === 'title') f.document.title = 'Different page';
    if (change === 'height') f.document.scrollingElement.scrollHeight++;
    if (change === 'resize') f.context.innerHeight++;
    if (change === 'resizeWidth') f.context.innerWidth++;
    if (change === 'reloading') f.document.readyState = 'loading';
    if (change === 'offset') f.context.scrollY++;
    if (change === 'modal') f.document.querySelector = () => f.field;
    if (change === 'target') f.link.innerText = 'New heading';
    const before = f.context.scrollY;
    const sent = f.send({action:'scroll',guard:{url,kind:'scroll'},early,delta_y:320});
    assert.equal(f.context.scrollY,before + (change === 'ok' ? 320 : 0),change);
    assert.equal(sent.error, change === 'ok' ? undefined : 'stale_ref',change);
    assert.equal(f.clicks(),0);
  }
});

test('one early scroll can recheck bounded reflow without duplicating input', () => {
  for (const change of ['stable','twice','oversize','offset','content','modal']) {
    const f = fixture();
    const url = f.location.href;
    Object.assign(f.document, {title:'Guide', readyState:'interactive', contentType:'text/html'});
    f.document.querySelector = selector => selector === 'h1' ? f.link : null;
    const early = vm.runInContext(script(readableDocument,{url,scroll:320}),f.context);
    const args = {action:'scroll',guard:{url,kind:'scroll'},early,delta_y:320,cursor:true};
    f.document.scrollingElement.scrollHeight += change === 'oversize' ? 800 : 35;
    const before = f.context.scrollY;
    const first = f.send(args);
    assert.equal(first.error, 'stale_ref');
    assert.equal(f.context.scrollY, before);
    if (change === 'oversize') { assert.equal(first.reflow, undefined); continue; }
    assert.equal(first.reflow.remeasured, true);
    if (change === 'twice') f.document.scrollingElement.scrollHeight++;
    if (change === 'offset') f.context.scrollY++;
    if (change === 'content') f.document.title = 'Another page';
    if (change === 'modal') f.document.querySelector = () => f.field;
    const current = f.context.scrollY;
    const second = f.send({...args, early:{...early,...first.reflow}});
    assert.equal(second.reflow, undefined);
    assert.equal(second.pointer?.scroll, change === 'stable' ? true : undefined);
    assert.equal(f.context.scrollY-current, change === 'stable' ? 320 : 0);
  }
});

test('only the same plain public link may follow a provisional scroll, even during hydration', () => {
  for (const change of ['ok','wrongName','duplicate','otherOrigin','fragment','query','same','handler','disabled',
      'replace','lateDuplicate','lateURL','lateLabel','lateHeading','lateLayout','lateOffset','missingBinding','lateDialog',
      'lateResize','lateWidth','lateHidden','lostHeading']) {
    const f = fixture();
    const url = f.location.href;
    const heading = {...f.link, innerText:'Manual'};
    const links = [f.link];
    f.link.matches = selector => change === 'disabled' && selector.includes('[aria-disabled');
    f.link.closest = selector => change === 'handler' && selector.includes('[onclick]') ? f.link : null;
    f.document.querySelector = selector => selector === 'h1' ? heading : null;
    f.document.querySelectorAll = selector => selector.startsWith('a') ? links : [];
    Object.assign(f.document,{title:'Guide',readyState:'interactive',contentType:'text/html'});
    if (change === 'otherOrigin') f.link.href = 'https://other.example.org/guide';
    if (change === 'fragment') f.link.href += '#x';
    if (change === 'same') f.link.href = url;
    if (change === 'query') f.link.href += '?a=b';
    if (change === 'wrongName') f.link.innerText = 'Different';
    const duplicate = () => links.push({...f.link, href:url+'other'});
    if (change === 'duplicate') duplicate();
    const early = vm.runInContext(script(readableDocument,{url,link:'guide'}), f.context);
    if (['wrongName','duplicate','otherOrigin','fragment','query','same','handler'].includes(change)) {
      assert.equal(early,null,change);
      continue;
    }
    assert.equal(early.href,f.link.href);
    const ref = f.view({revision:1,expected:'guide'}).elements[0].ref;
    const guard = {kind:'link',url,href:f.link.href};
    if (change === 'lateDuplicate') duplicate();
    if (change === 'lateURL') f.link.href = url+'other';
    if (change === 'lateLabel') f.link.innerText = 'New';
    if (change === 'lateHeading') heading.innerText = 'Other';
    if (change === 'lateResize') f.context.innerHeight++;
    if (change === 'lateWidth') f.context.innerWidth++;
    if (change === 'lateHidden') heading.checkVisibility = () => false;
    if (change === 'lostHeading') f.document.querySelector = () => null;
    if (change === 'lateOffset') f.context.scrollY++;
    if (change === 'lateLayout') f.document.scrollingElement.scrollHeight++;
    if (change === 'replace') f.link.isConnected = false;
    if (change === 'missingBinding') delete guard.href;
    if (change === 'lateDialog') f.document.querySelector = () => heading;
    const result = f.send({action:'click',ref,guard,early});
    assert.equal(result.error, change === 'ok' ? undefined : 'stale_ref',change);
    assert.equal(f.clicks(),change === 'ok' ? 1 : 0,change);
  }
});

test('only one pre-dispatch recheck can admit a settled height change on a bound link', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  browser.settle = async () => {};
  browser.feedback = async () => ({});
  for (const scenario of ['stable','complete','unchanged','tooFar','takeover','loading','newDocument','moved',
    'replaced','offset','double','renamed','destination','duplicate','modal','busy','ambiguousResult']) {
    const f = fixture();
    const url = f.location.href;
    const heading = {...f.link, innerText:'Manual'};
    const links = [f.link];
    f.document.querySelector = selector => selector === 'h1' ? heading : null;
    f.document.querySelectorAll = selector => selector.startsWith('a') ? links : [];
    Object.assign(f.document,{title:'Guide',readyState:'interactive',contentType:'text/html'});
    const early = vm.runInContext(script(readableDocument,{url,link:'guide'}), f.context);
    Object.assign(early,{revision:1,id:'d',url});
    const ref = f.view({revision:1,expected:'guide'}).elements[0].ref;
    const page = {revision:1, documentId:'d', httpStatus:200, loadingDocument:true, earlyRead:early, navigationSequence:2,
      contents:{getURL:()=>url, getTitle:()=>f.document.title}};
    const args = {action:'click',ref,page_revision:1,screenshot_mode:'never',guard:{kind:'link',url,href:f.link.href}};
    if (scenario !== 'unchanged' && scenario !== 'ambiguousResult')
      f.document.scrollingElement.scrollHeight -= scenario === 'tooFar' ? 501 : 140;
    let checks = 0;
    browser.evaluate = async (p, code, current) => {
      if (!current()) return null;
      checks++;
      const result = vm.runInContext(code, f.context);
      if (scenario === 'ambiguousResult') return null;
      if (!result.reflow) return result;
      assert.equal(f.clicks(),0,scenario);
      if (scenario === 'complete') {
        p.earlyRead = null;
        p.loadingDocument = false;
        f.document.readyState = 'complete';
      }
      if (scenario === 'takeover') p.takenOver = true;
      if (scenario === 'loading') p.navigationSequence++;
      if (scenario === 'newDocument') p.documentId = 'other';
      if (scenario === 'moved') f.link.getBoundingClientRect = () => ({left:11,top:10,width:50,height:20});
      if (scenario === 'replaced') f.link.isConnected = false;
      if (scenario === 'offset') f.context.scrollY++;
      if (scenario === 'double') f.document.scrollingElement.scrollHeight++;
      if (scenario === 'renamed') f.link.innerText = 'Help';
      if (scenario === 'destination') f.link.href += '/changed';
      if (scenario === 'duplicate') links.push({...f.link, href:url+'other'});
      if (scenario === 'modal') f.document.querySelector = () => heading;
      if (scenario === 'busy') f.document.querySelectorAll = s => s.startsWith('a') ? links : [{...heading, innerText:'Loading'}];
      return result;
    };
    if (['stable','complete','unchanged'].includes(scenario)) {
      const { _browser_timing:timing } = await browser.action(page,args);
      assert.equal(timing.early_link,true);
      assert.equal(!!timing.link_rechecked,scenario !== 'unchanged');
      assert.equal(checks,scenario === 'unchanged' ? 1 : 2);
      assert.equal(f.clicks(),1);
    } else {
      await assert.rejects(browser.action(page,args),/stale_ref/,scenario);
      assert.equal(f.clicks(),scenario === 'ambiguousResult' ? 1 : 0,scenario);
      assert(checks <= (['tooFar','ambiguousResult'].includes(scenario) ? 1 : 2));
    }
  }
});

test('capture geometry includes open shadow roots, private text fields and embedded frames without values', () => {
  const f = fixture();
  f.context.visualViewport = {scale:1};
  f.context.getComputedStyle = () => ({webkitTextSecurity:'none'});
  const box = selector => ({
    matches: query => query.includes(selector),
    getBoundingClientRect: () => ({x:30,y:10,width:120,height:25}),
    getAttribute: () => null,
    get value() { throw new Error('a geometry probe must never read field text'); },
  });
  const card = Object.assign(box('input'),{autocomplete:'section-office cc-number'});
  const embedded = box('iframe');
  const shadow = Object.assign(box('span'),{shadowRoot:{querySelectorAll:()=>[card]}});
  f.document.querySelectorAll = () => [shadow,embedded];
  const read = () => vm.runInContext(script(captureLayout,null),f.context);
  assert.equal(read().rects.length,2);
  f.context.visualViewport.scale = 1.25;
  assert.equal(read(), null);
});

test('only the current search field, value and submit target may be used', () => {
  for (const mutation of ['field', 'form', 'button', 'recipient', 'page', 'modal', 'visibility', 'password', 'ok']) {
    const f = fixture();
    assert.deepEqual([...f.view().elements].map(x=>x.kind), ['search','submit',undefined]);
    const guard = {url:f.location.href, kind:'submit', input:'r1-e0', text:'term'};
    if (mutation === 'field') f.field.value = 'another term';
    if (mutation === 'form') f.form.method = 'post';
    if (mutation === 'button') f.button.form = {...f.form};
    if (mutation === 'recipient') f.form.action = 'https://other.example.org/';
    if (mutation === 'page') f.location.hash = 'new';
    if (mutation === 'modal') f.document.querySelector = () => ({});
    if (mutation === 'visibility') f.button.checkVisibility = () => false;
    if (mutation === 'password') f.field.type = 'password';
    const result = f.send({action:'click', ref:'r1-e1', guard});
    assert.equal(f.clicks(), mutation === 'ok' ? 1 : 0, mutation);
    if (mutation !== 'ok') assert.equal(result.error, 'stale_ref', mutation);
  }
});

test('guards refuse a replaced, promoted, changed or non-navigating link', () => {
  for (const condition of ['new tab','sponsored','changed','detached','ok']) {
    const f = fixture();
    f.view();
    if (condition === 'new tab') f.link.target = '_blank';
    if (condition === 'sponsored') f.link.closest = selector => selector.includes('sponsored') ? {} : null;
    if (condition === 'changed') f.link.href += '2';
    if (condition === 'detached') f.link.isConnected = false;
    f.send({action:'click', ref:'r1-e2', guard:{kind:'link', url:f.location.href}});
    assert.equal(f.clicks(), condition === 'ok' ? 1 : 0, condition);
  }
});

test('a focus handler cannot retarget Enter or a pending fill', () => {
  for (const action of ['press','fill']) {
    const f = fixture();
    f.field.focus = () => { f.document.activeElement = f.field; f.form.action += '/changed'; };
    f.view();
    assert.equal(f.send({action, ref:'r1-e0', guard:{url:f.location.href, kind:'search'}}).error, 'stale_ref');
    assert.equal(f.field.value, 'term');
  }
});

test('ambiguous selectors and zero distances never produce an accidental click or default scroll', () => {
  const f = fixture();
  assert.equal(f.send({action:'click', selector:'*'}).error, 'ambiguous_selector');
  assert.equal(f.clicks(), 0);
  assert.equal(f.send({action:'scroll', delta_y:0}).initial, 400);
  assert.equal(f.send({action:'scroll', delta_y:-150}).initial, 250);
  assert.equal(f.send({action:'scroll', delta_x:15}).initial, 250);
  assert.equal(f.send({action:'scroll', delta_y:600}).initial, 850);
});

test('user takeover, active navigation and rate limiting stop guarded actions', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  const url = 'https://docs.example.org/';
  const page = {revision:7, takenOver:true, contents:{getURL:()=>url}};
  const args = {action:'click', ref:'r7-e1', page_revision:7, guard:{url, kind:'link'}};
  browser.evaluate = async () => assert.fail('No action may reach the renderer');
  await assert.rejects(browser.action(page, args), /browser_human_control_active/);
  page.takenOver = false;
  page.loadingDocument = true;
  await assert.rejects(browser.action(page, args), /stale_ref/);
  page.loadingDocument = false;
  page.httpStatus = 429;
  assert.equal((await browser.action(page, {action:'observe'})).error, 'browser_rate_limited');
});

test('stale frames during a redirect cause only one fresh read and no new input', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  const p = {revision:1, httpStatus:200, contents:{getURL:()=> 'https://docs.example.org/'+p.revision, getTitle:()=> 'Title'}};
  let reads = 0, captures = 0;
  browser.evaluate = async () => ({width:100,height:100,rects:[]});
  browser.observePage = async () => ({text:String(++reads), viewport:{y:0}});
  browser.command = async (_page, method) => {
    assert.equal(method, 'Page.captureScreenshot');
    if (++captures === 1) p.revision++;
    return {data:'frame'+captures};
  };
  const result = await browser.feedback(p, {action:'click'}, true, {beforeURL:'https://docs.example.org/1'});
  assert.equal(result.screenshot, 'frame2');
  assert.equal(result.text, '2');
  assert.equal(result.url_changed, true);
  assert.equal(result.page_revision, 2);
  browser.command = async () => { p.revision++; return {data:'stale'}; };
  const unavailable = await browser.feedback(p, {action:'screenshot'}, true);
  assert.equal(unavailable.error, 'browser_observation_timeout');
  assert.equal(reads, 4);
});

test('visible exact result is usable even if the progress heading lingers', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  const state = {headings:['Searching…'], elements:[{in_view:true, tag:'a', text:'Guide', href:'https://docs.example.org/guide'}]};
  let reads = 0;
  browser.evaluate = async () => { assert.equal(++reads, 1); return state; };
  const p = {revision:1, contents:{}};
  assert.equal(await browser.observePage(p, 'click', true, 'guide'), state);
});

test('a new document wakes settle only after DOM readiness and releases listeners', async t => {
  const {EventEmitter} = require('node:events');
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  const wc = new EventEmitter();
  wc.getURL = () => 'https://docs.example.org/';
  const page = {contents:wc, revision:1};
  const result = browser.settle(page, 'click', {beforeURL:wc.getURL()}, 1);
  assert.equal(wc.listenerCount('did-start-navigation'), 1);
  page.loadingDocument = true;
  wc.emit('did-start-navigation');
  await Promise.resolve();
  assert.equal(wc.listenerCount('dom-ready'), 1);
  page.loadingDocument = false;
  wc.emit('dom-ready');
  await result;
  assert.deepEqual(wc.eventNames(), []);
});

test('a stable scroll needs only two host samples, but layout shifts restart the count',async t=>{
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  const page = {revision:4,takenOver:false,contents:{}};
  const effect = {initial:200,expected:200,height:4000};
  const context = {scrollY:200,innerHeight:600,document:{scrollingElement:{scrollHeight:4000},images:[],fonts:{status:'loaded'}}};
  let samples = 0;
  browser.evaluate = async (_,expr)=>{samples++;return vm.runInNewContext(expr,context);};
  await browser.settle(page,'scroll',effect,3);
  assert.equal(samples,2);
  context.document.scrollingElement.scrollHeight++;
  await browser.settle(page,'scroll',effect,3);
  assert.equal(samples,5);
  context.document.images = [{complete:false,getBoundingClientRect:()=>({top:599,bottom:700})}];
  assert(vm.runInNewContext(script(scrollSample,{}),context).pending);
});
test('guarded scroll never corrects a different document after dispatch', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const kind of ['redirect','same-url','during-probe','takeover']) {
    const url = 'https://example.org/start';
    let calls = 0, current = url;
    const page = {revision:2,documentNumber:4,documentId:'d',navigationSequence:1,httpStatus:200,
      contents:{getURL:()=>current}};
    browser.evaluate = async () => {
      calls++;
      if (kind === 'redirect') current = url + '/other';
      if (kind === 'same-url') page.documentNumber++;
      if (kind === 'takeover') page.takenOver = true;
      if (calls === 1) return {guardedURL:url,before:100,delta:300,expected:400,initial:400,height:2000};
      page.navigationSequence++;
      return {y:280,height:2000};
    };
    const args = {action:'scroll',delta_y:300,page_revision:2,screenshot_mode:'never',
      guard:{kind:'scroll',url,final_scroll:true}};
    await assert.rejects(browser.action(page,args), /browser_observation_timeout/);
    assert.equal(calls,kind === 'during-probe' ? 2 : 1,kind);
  }
});

test('guarded scroll samples prove only a ready target and keep the click separate', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const kind of ['link','scroll','position','wrong','login','modal','shift','new-document','takeover']) {
    const f = fixture(), url = f.location.href;
    const page = {revision:4,documentId:'doc',navigationSequence:1,httpStatus:200,contents:{getURL:()=>url}};
    Object.assign(f.document,{readyState:'interactive',images:[],fonts:{status:'loaded'},elementFromPoint:()=>f.field});
    let count = 0;
    browser.evaluate = async (_,expr) => {
      count++;
      const result = vm.runInContext(expr,f.context);
      if (kind === 'new-document') page.documentId = 'other';
      if (kind === 'takeover') page.takenOver = true;
      if (kind === 'shift') f.link.getBoundingClientRect=()=>({left:10,top:11+count,width:20,height:20});
      return result;
    };
    if (kind === 'modal') f.document.querySelector = () => ({});
    if (kind === 'login') page.profile = 'private';
    const guard = {kind:'scroll',url, ...(kind === 'scroll' ? {expected_scroll:100} :
      kind === 'position' ? {final_scroll:true} : {expected_link:kind === 'wrong' ? 'Absent' : 'Guide'})};
    const effect = {guardedURL:url,before:100,delta:300,expected:400,initial:400,height:2000};
    await browser.settle(page,'scroll',effect,3,true,undefined,guard);
    assert.equal(!!effect.scrollTiming.target_verified,['link','scroll','position'].includes(kind),kind);
    assert.equal(f.clicks(),0);
    if (kind === 'link') assert.equal(count,3);
    if (['new-document','takeover'].includes(kind)) assert.equal(count,1);
  }
});

test('scroll samples use the host clock, including when a distant footer changes during font loading', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const kind of ['stable','footer','late-link','link','href','moved','width','large','near-end','modal',
      'spinner','image','reserved','redirect','takeover','navigating','revision','error']) {
    const f = fixture(), url = f.location.href;
    const {document,context,location,field,link} = f;
    const page = {revision:4,documentId:'doc',navigationSequence:1,httpStatus:200,contents:{getURL:()=>url}};
    Object.assign(document,{readyState:'interactive',images:[],fonts:{status:'loading'},elementFromPoint:()=>field});
    let scheduled = 0;
    context.setTimeout = context.requestAnimationFrame = () => { scheduled++; throw new Error('throttled renderer'); };
    if (kind === 'near-end') document.scrollingElement.scrollHeight = 1100;
    if (kind === 'late-link') link.innerText = 'Pending';
    field.getBoundingClientRect = () => ({left:0,top:-400,width:700,height:document.scrollingElement.scrollHeight});
    if (kind === 'error') document.elementFromPoint = () => { throw Error('DOM replaced'); };
    context.scrollY = 100;
    const guard = {url,kind:'scroll',expected_link:'Guide'};
    const effect = f.send({action:'scroll',guard,delta_y:300,scrollGoal:{url,link:'guide'}});
    assert.equal(context.scrollY,400);
    assert.equal(!!effect.initialSample,kind !== 'error');
    document.elementFromPoint = () => field;
    let calls = 0;
    browser.evaluate = async (_,expr) => {
      calls++;
      // Vary the last of the three samples to catch premature confirmation.
      if (calls === 2) {
        if (kind === 'link') link.innerText = 'Other';
        if (kind === 'href') link.href = location.href + 'changed';
        if (kind === 'moved') link.getBoundingClientRect = () => ({left:10,top:11,width:50,height:20});
        if (kind === 'width') context.innerWidth++;
        if (kind === 'modal') document.querySelector = () => ({});
        if (kind === 'spinner') field['aria-busy'] = 'true';
        if (kind === 'image' || kind === 'reserved') document.images = [{...link,complete:false,
          width:kind === 'reserved' ? 50 : 0,height:20}];
        if (kind === 'redirect') location.pathname = '/redirect';
        if (kind === 'takeover') page.takenOver = true;
        if (kind === 'navigating') page.navigationSequence++;
        if (kind === 'revision') page.revision++;
      }
      if (kind === 'late-link') link.innerText = 'Guide';
      if (kind !== 'stable') document.scrollingElement.scrollHeight += kind === 'large' ? 90 : 8;
      if (calls === 3 && !['late-link','error'].includes(kind)) page.closed = true;
      return vm.runInContext(expr,context);
    };
    await browser.settle(page,'scroll',effect,3,true,undefined,guard);
    const m = effect.scrollTiming;
    assert.equal(scheduled,0);
    assert.equal(m.scroll_requests,calls);
    assert.equal(!!m.target_verified,['stable','footer','late-link','error'].includes(kind),kind);
    assert.equal(!!m.viewport_verified,['footer','late-link','error'].includes(kind),kind);
    if (kind === 'stable' || kind === 'footer') {
      assert.equal(m.scroll_seeded,true);
      assert.equal(m.scroll_samples,3);
      assert.equal(m.scroll_requests,2);
      assert.equal(m.saw_pending_fonts,true);
    }
    assert.equal(context.scrollY,400);
    assert.equal(f.clicks(),0);
  }
});

test('scroll anchoring during font loading permits one checked correction and requires fresh landing samples', async t => {
  const browser=new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const fault of ['ok','moved','replaced','modal','spinner','image','height','url','wide','unsteady','visible',
      'takeover','second-shift','history']) {
    const f=fixture(), url=f.location.href;
    Object.assign(f.document,{readyState:'interactive',images:[],fonts:{status:'loading'},elementFromPoint:()=>f.field});
    const page={revision:4,documentId:'doc',navigationSequence:1,httpStatus:200,parallelPublic:fault!=='visible',
      contents:{getURL:()=>url}};
    let reads=0, attempts=0, corrections=0;
    const effect={guardedURL:url,before:100,delta:300,expected:400,initial:400,height:2000};
    if (fault==='history') effect.landing={};
    f.context.scrollY=fault==='wide'?520:428;
    f.context.window.scrollBy=()=>assert.fail('never replay the original scroll');
    f.context.window.scrollTo=({top,behavior})=>{
      corrections++;
      assert.equal(behavior,'instant');
      assert.equal(top,400);
      f.context.scrollY=top;
    };
    browser.evaluate=async(_,expr,current)=>{
      if (expr.startsWith('(function correctScrollOffset')) {
        attempts++;
        if (fault==='moved') f.context.scrollY++;
        if (fault==='replaced') f.link.href+='2';
        if (fault==='modal') f.document.querySelector=()=>({});
        if (fault==='spinner') f.field['aria-busy']='true';
        if (fault==='image') f.document.images=[{...f.field,complete:false}];
        if (fault==='height') f.document.scrollingElement.scrollHeight++;
        if (fault==='url') f.location.pathname='/replacement';
        if (fault==='takeover') page.takenOver=true;
      } else {
        reads++;
        if (fault==='unsteady') f.context.scrollY++;
        if (fault==='second-shift' && corrections) f.context.scrollY=425;
        if (reads>5 && fault!=='ok') page.closed=true;
      }
      return current() ? vm.runInContext(expr,f.context) : null;
    };
    await browser.settle(page,'scroll',effect,3,true,undefined,{kind:'scroll',url,expected_link:'Guide'});
    assert.equal(attempts,['wide','visible','unsteady','history'].includes(fault)?0:1,fault);
    assert.equal(corrections,['ok','second-shift'].includes(fault)?1:0,fault);
    assert.equal(!!effect.scrollTiming.offset_corrected,!!corrections,fault);
    assert.equal(!!effect.scrollTiming.target_verified,fault==='ok',fault);
    if (fault==='ok') {
      assert.equal(effect.scrollTiming.scroll_samples,5);
      const state={viewport:{y:400},scroll:{matched:true}};
      assert.equal(await browser.checkScrollPosition(page,effect,state,4,1),true);
      f.context.scrollY+=2;
      assert.equal(await browser.checkScrollPosition(page,effect,state,4,1),false);
    }
  }
});

test('guarded scroll excludes unknown image size, busy content, off-document and clamped goals', () => {
  const f = fixture();
  Object.assign(f.document,{readyState:'interactive',images:[],fonts:{status:'loading'},elementFromPoint:()=>f.field});
  const probe = x => vm.runInContext(script(scrollSample,{layoutOnly:true,goal:{url:f.location.href,y:400,dy:180,...x}}),f.context);
  assert.ok(probe().target);
  assert.equal(probe({dy:1600}).target,undefined);
  assert.equal(probe({url:'https://other.example.org/'}).target,undefined);
  f.field['aria-busy']='true';
  assert.equal(probe().target,undefined);
  delete f.field['aria-busy'];
  f.document.images=[{...f.field,complete:false}];
  assert.equal(probe().target,undefined);
  assert.equal(probe().images,true);
});

test('a transient form boundary and changed active element revoke guarded submissions without refocusing', () => {
  for (const type of ['ok','menu','focus','replaced','after']) {
    const f = fixture();
    let events = [], focused = 0;
    f.field.focus = () => { focused++; };
    f.document.activeElement = f.field;
    f.document.documentElement = {};
    f.context.MutationObserver = class { observe(){} disconnect(){} takeRecords(){ return events.splice(0); } };
    f.view();
    if (type === 'menu') events.push({type:'childList',addedNodes:[],removedNodes:[{matches:()=>true}]});
    if (type === 'focus') f.document.activeElement = f.button;
    if (type === 'replaced') f.field.form = {...f.form};
    const result = f.send({action:'press',ref:'r1-e0',guard:{url:f.location.href,kind:'search',input:'r1-e0',text:'term'}});
    assert.equal(result.error,['ok','after'].includes(type) ? undefined : 'stale_ref',type);
    assert.equal(focused,0);
    if (type === 'after') {
      assert.equal(f.context.tcodePressReady(),true);
      f.document.activeElement = f.button;
      assert.equal(f.context.tcodePressReady(),false);
    }
  }
});

test('a pending scroll never corrects after the user took control', async t=>{
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  const page = {revision:4,takenOver:false,contents:{}};
  let calls = 0;
  browser.evaluate = async ()=>{calls++; page.takenOver = true; return {y:230};};
  await browser.settle(page,'scroll',{initial:200,expected:200},3);
  assert.equal(calls,1);
});

test('large layout resets require a stable, unchanged, guarded document and an exact initial scroll',async t=>{
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const condition of ['ok','noGuard','input','moved','noReflow','missed','clamped','redirect','loading','modal','tooFar','manual']) {
    const f = fixture();
    const page = {revision:4,contents:{},manual:condition==='manual'};
    const effect = {before:861,delta:-320,expected:541,initial:541,height:4000,guardedURL:f.location.href};
    if (condition === 'noGuard') delete effect.guardedURL;
    if (condition === 'missed') effect.initial = 609;
    if (condition === 'clamped') effect.delta = -500;
    if (condition === 'tooFar') f.context.innerHeight = 200;
    if (condition === 'redirect') f.location.pathname = '/other';
    if (condition === 'modal') f.document.querySelector = () => ({});
    f.document.readyState = condition === 'loading' ? 'interactive' : 'complete';
    f.document.images = [];
    f.document.scrollingElement.scrollHeight = condition === 'noReflow' ? 4000 : 4659;
    f.context.scrollY = condition === 'moved' ? 820 : 860;
    const targets = [];
    f.context.window.scrollTo = args => { targets.push(args.top); f.context.scrollY = args.top; };
    f.context.window.scrollBy = () => assert.fail('never replay the scroll');
    browser.evaluate = async (_,expr,current) => current() ? vm.runInContext(expr,f.context) : null;
    await browser.settle(page,'scroll',effect,3,condition !== 'input');
    assert.deepEqual(targets,condition==='ok' ? [541] : [],condition);
    assert.equal(Boolean(effect.restored),condition==='ok',condition);
  }
});

test('an intermediate scroll can settle on reserved images, but not on unknown sizes or a visual read', () => {
  const image = {complete:false,getClientRects:()=>[1],getAttribute:key=>key==='width'?'200':'100',
    getBoundingClientRect:()=>({top:10,bottom:110,left:0,right:200,width:200,height:100})};
  const context = {scrollY:20,innerWidth:800,innerHeight:600,
    document:{scrollingElement:{scrollHeight:4000},images:[image],fonts:{status:'loaded'}}};
  const probe = layoutOnly=>vm.runInNewContext(script(scrollSample,{layoutOnly}),context);
  assert.equal(probe(false).pending,true);
  assert.equal(probe(true).pending,false);
  assert.equal(probe(true).reserved,true);
  image.getAttribute = ()=>null;
  assert.equal(probe(true).pending,true);
  image.getClientRects = ()=>[];
  assert.equal(probe(false).pending,false);
  context.document.fonts.status = 'loading';
  assert.equal(probe(true).pending,true);
  const box = {top:1,left:10,width:120,height:300};
  context.document.elementFromPoint = () => ({getBoundingClientRect:()=>box});
  const layout = probe(true).layout;
  assert(layout && probe(true).pending);
  assert(!probe(false).layout);
  box.top++;
  assert.notEqual(layout,probe(true).layout);
  image.getClientRects = () => [1];
  assert(!probe(true).layout);
  context.document.images = [];
  context.document.readyState = 'loading';
  assert(!probe(true).layout);
});

test('font settling requires five equal viewport samples at the requested offset on the same page', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  const url = 'https://example.org/';
  for (const kind of ['stable','moved','visual','wrongUrl','noGuard','wrongY']) {
    const page = {revision:4, httpStatus:200, contents:{getURL:()=>kind==='wrongUrl' ? url+'new' : url}};
    const effect = {guardedURL:url,initial:200,expected:200,before:0,delta:200,height:6000};
    if (kind === 'noGuard') delete effect.guardedURL;
    let n = 0;
    browser.evaluate = async () => {
      n++;
      return {y:kind==='wrongY' && n<=7 ? 220 : 200, height:6000, pending:n<=7,
        layout:n<=7 ? (kind==='moved' && n===2 ? 'b' : 'a') : undefined};
    };
    await browser.settle(page,'scroll',effect,3,kind!=='visual');
    assert.equal(n,kind==='stable' ? 5 : kind==='moved' ? 7 : 10,kind);
    assert.equal(!!effect.fontsPending,kind==='stable'||kind==='moved',kind);
  }
});

test('an observation following a DOM mutation is evaluated again, without repeating the click', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  let probes = 0, changes = 0;
  browser.evaluate = async (_, expression) => {
    if (expression.startsWith('(function waitForContent(')) { changes++; return true; }
    probes++;
    return {text:'Test', headings:[changes ? 'Result' : 'Searching…'], elements:[]};
  };
  const result = await browser.observePage({revision:1, contents:{}}, 'click', true);
  assert.equal(result.headings[0], 'Result');
  assert.deepEqual([probes, changes], [2, 1]);
});

test('named links beyond the observation limit are fresh, bounded and rechecked for duplicates', () => {
  const f = fixture();
  const rows = Array.from({length:260}, (_, i) => ({...f.link, innerText:'Navigation '+i}));
  const guide = {...f.link, innerText:'Guide  index', href:f.location.href+'full'};
  const next = {...f.link, innerText:'Detail', href:f.location.href+'detail'};
  rows.push(guide, next);
  f.document.querySelectorAll = sel => sel.startsWith('a') ? rows : [];
  assert.equal(f.view().elements.length, 200);
  const options = {revision:3, expected:'guide index', upcoming:['Detail']};
  const view = f.view(options);
  assert.equal(view.elements.length, 200);
  assert.deepEqual(Array.from(view.elements.slice(0,2), e=>e.text), ['Guide  index', 'Detail']);
  const action = {action:'click', ref:view.elements[0].ref, guard:{kind:'link',url:f.location.href}};
  rows.push({...guide, href:f.location.href+'changed'});
  assert.equal(f.send(action).error, 'stale_ref');
  assert.equal(f.clicks(), 0);
  assert.deepEqual([...f.view(options).ambiguous_links], ['guide index']);
  rows.pop();
  rows.push({...guide});
  assert.equal(f.view(options).ambiguous_links, undefined);
  assert.equal(f.send(action).error, undefined);
  assert.equal(f.clicks(), 1);
});

test('navigation chrome alone cannot satisfy a delayed link, field or history heading', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  for (const kind of ['link','search','history']) {
    const p = {revision:2, httpStatus:200, contents:{getTitle:()=> 'New'}};
    const nav = {tag:'a',text:'Home',href:'https://docs.example.org/home',in_view:true};
    const ready = kind === 'search' ? {kind:'search',in_view:true,tag:'input'} :
      {tag:'a',text:'Full Name',href:'https://docs.example.org/guide'};
    let waits = 0, reads = 0;
    browser.evaluate = async (_, expr) => {
      if (expr.startsWith('(function waitForContent(')) { waits++; return true; }
      reads++;
      return {text:'Header',elements:waits ? [nav,ready] : [nav],h1:waits ? 'Docs' : 'Old'};
    };
    const hints = {expected_search:kind==='search',kind,visit:{title:'New',h1:'Docs'}};
    await browser.observePage(p, 'back', true, kind==='link' ? 'full name' : '', hints);
    assert.deepEqual([reads,waits],[2,1]);
  }
});

test('a provisional scroll rechecks the link twice on the host clock and discards a stale document', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const kind of ['same','changed','height','title','link','offset','redirect','commit','takeover']) {
    const f = fixture(), url = f.location.href;
    const source = {id:'doc',url,revision:2,title:'Guide',h1:'Guide',height:2000,width:700,viewport:500,y:100,scroll:300};
    Object.assign(f.document,{title:'Guide',readyState:'interactive',contentType:'text/html',
      querySelector:selector=>selector==='h1'?f.link:null});
    const page = {revision:3,contents:{getURL:()=>url,getTitle:()=>f.document.title},
      httpStatus:200,documentId:'doc',loadingDocument:true};
    let calls = 0;
    browser.evaluate = async (_,expr) => {
      calls++;
      if (calls === 2) {
        if (kind === 'height') f.document.scrollingElement.scrollHeight++;
        if (kind === 'title') f.document.title = 'Other';
        if (kind === 'link') f.link.href = url+'other';
        if (kind === 'offset') f.context.scrollY++;
        if (kind === 'redirect') f.location.pathname = '/other';
        if (kind === 'commit') page.loadingDocument = false;
        if (kind === 'changed') page.documentId = 'replacement';
        if (kind === 'takeover') page.takenOver = true;
      }
      return vm.runInContext(expr,f.context);
    };
    const waiting = browser.waitForDocument(page,{origin:f.location.origin,source,link:'guide'},110);
    if (kind==='same') {
      await waiting;
      assert.equal(page.earlyRead.href,f.link.href);
      assert.equal(page.earlyRead.revision,4);
    } else {
      if (kind==='commit') await waiting;
      else await assert.rejects(waiting,/browser_navigation_timeout|browser_human_control_active/);
      assert.equal(page.earlyRead,undefined);
    }
    assert.equal(calls,2,kind);
    assert.equal(f.clicks(),0);
  }
});

test('a proved follow-up scroll keeps both checks and independent feedback without another layout delay', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  const settle = browser.settle.bind(browser);
  for (const kind of ['same','loaded','ordinary','lost','replaced','takeover']) {
    const f = fixture(), url = f.location.href;
    Object.assign(f.document,{title:'Guide',readyState:'interactive',contentType:'text/html',
      querySelector:s=>s==='h1'?f.link:null,images:[],elementFromPoint:()=>f.field});
    const earlyRead = {...vm.runInContext(script(readableDocument,{url,scroll:300}),f.context),
      url,id:'doc',revision:2,scroll:300};
    const page = {revision:2,contents:{getURL:()=>url,getTitle:()=>f.document.title},
      httpStatus:200,documentId:'doc',documentNumber:1,navigationSequence:1,
      loadingDocument:true,parallelPublic:kind!=='ordinary',earlyRead};
    const args = {action:'scroll',delta_y:300,page_revision:2,screenshot_mode:'never',
      guard:{kind:'scroll',url,expected_scroll:-120}};
    let samples=0, observations=0, inputs=0, generic=0;
    browser.evaluate = async (p,expr,valid) => {
      if (valid && !valid()) return null;
      if (expr.startsWith('(function interact')) inputs++;
      if (expr.startsWith('(function observe')) observations++;
      const result = vm.runInContext(expr,f.context);
      if (expr.startsWith('(function readableDocument') && ++samples===2 && kind==='loaded') {
        p.loadingDocument=false;
        p.earlyRead=null;
        f.document.readyState='complete';
      }
      return result;
    };
    const wait = DesktopBrowser.prototype.waitForDocument.bind(browser);
    browser.waitForDocument = async (p,goal)=>{
      const proof=await wait(p,goal);
      if (kind==='lost') { p.earlyRead=null; p.loadingDocument=false; }
      if (kind==='replaced') p.navigationSequence++;
      if (kind==='takeover') p.takenOver=true;
      return proof;
    };
    browser.settle = async (...params)=>{ generic++; return settle(...params); };
    if (['takeover','replaced'].includes(kind)) {
      await assert.rejects(browser.action(page,args),/browser_observation_timeout/);
    } else {
      const result=await browser.action(page,args);
      assert.equal(result.scroll?.matched,true,kind);
      assert.equal(result.viewport.y,700);
      assert.equal(observations,1);
      assert.equal(generic,kind==='same'?0:1,kind);
    }
    assert.equal(samples,2);
    assert.equal(inputs,1);
    assert.equal(f.context.scrollY,700);
  }
});

function scrollTailFixture(browser, pending = true) {
  const f = fixture(), url = f.location.href;
  const wc = new (require('node:events').EventEmitter)();
  wc.getURL = () => f.location.href;
  wc.getTitle = () => f.document.title;
  Object.assign(f.document,{title:'Guide',readyState:'interactive',contentType:'text/html',
    querySelector:s=>s==='h1'?f.link:null,images:[],elementFromPoint:()=>f.field});
  const initial = vm.runInContext(script(readableDocument,{url,scroll:300}),f.context);
  const page = {revision:2,contents:wc,httpStatus:200,documentId:'doc',documentNumber:1,navigationSequence:1,
    loadingDocument:pending,parallelPublic:true,earlyRead:pending && {...initial,url,id:'doc',revision:2,scroll:300}};
  const events = [], inputs = [];
  const run = (delta, hints, revision = page.revision) => browser.action(page,{action:'scroll',delta_y:delta,
    page_revision:revision,screenshot_mode:'never',guard:{kind:'scroll',url,...hints}});
  f.context.window.scrollBy = ({top}) => { inputs.push(top); f.context.scrollY += top; };
  const load = () => {
    page.loadingDocument = false;
    page.earlyRead = null;
    f.document.readyState = 'complete';
    wc.emit('dom-ready');
  };
  browser.evaluate = async (_,expr,valid) => {
    if (valid && !valid()) return null;
    const kind = /^\(function (\w+)/.exec(expr)?.[1];
    events.push(kind);
    f.beforeRead?.(kind);
    return vm.runInContext(expr,f.context);
  };
  return Object.assign(f,{page,events,inputs,run,load});
}

test('scroll-only tail rechecks both landings, invalidates refs and never grants a third action', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const mode of ['interactive','fonts','reserved','loaded']) {
    const f = scrollTailFixture(browser,mode!=='loaded');
    if (mode==='fonts') f.document.fonts = {status:'loading'};
    if (mode==='reserved') f.document.images = [{...f.link,complete:false,width:50,height:20}];
    assert.ok(f.view(2).elements.length);
    const first = await f.run(300,{scroll_only:true,expected_scroll:-120});
    assert.equal(first.viewport.y,700);
    assert.equal(first._browser_timing.scroll_samples,['fonts','reserved'].includes(mode)?3:2);
    if (mode!=='loaded') assert.equal(f.page.earlyRead.scroll,-120);
    assert.equal(f.context.tcodeRefs.size,0);
    await assert.rejects(f.run(-120,{final_scroll:true},2),/stale_ref/);
    const last = await f.run(-120,{final_scroll:true},first.page_revision);
    for (const row of [first,last]) {
      assert.equal(row.scroll.matched,true);
      assert.equal(row._browser_timing.scroll_rechecked,true);
      assert.equal(!!row._browser_timing.continued_scroll,mode!=='loaded');
      assert.equal(row.elements_truncated,true);
      assert.equal(row.elements.length,0);
      assert.equal(row.h1,'Guide');
      assert.equal(row.text,'Guide');
      assert.equal(row.restricted,false);
    }
    assert.equal(last.viewport.y,580);
    assert.equal(last.page_revision,6);
    assert.equal(f.events.filter(k=>k==='observe').length,2);
    assert.ok(!f.events.includes('readableDocument'));
    if (mode==='loaded') {
      assert.deepEqual(f.events,['interact','observe','interact','observe']);
      for (const row of [first,last]) {
        assert.equal(row._browser_timing.settled_inline,true);
        assert.equal(row._browser_timing.scroll_samples,2);
        assert.equal(row._browser_timing.scroll_requests,0);
      }
    }
    if (mode!=='loaded') {
      assert.equal(last._browser_timing.early_position,true);
      assert.equal(f.page.earlyRead.scroll,undefined);
      assert.equal(f.page.earlyRead.position,true);
      assert.equal(f.page.loadingDocument,true);
      assert.equal(last._browser_timing.scroll_samples,3);
      // A new command cannot inherit the terminal receipt as a scroll.
      const wait = browser.waitForDocument;
      browser.waitForDocument = async (_,goal) => { assert.equal(goal,undefined); throw Error('must load'); };
      await assert.rejects(f.run(100,{final_scroll:true}),/must load/);
      browser.waitForDocument = wait;
    }
    assert.deepEqual(f.inputs,[300,-120]);
    assert.equal(f.page.contents.eventNames().length,0);
  }
});

test('scroll-only sampling stops on change without replaying input or carrying a stale receipt', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const mode of ['loaded','size','rect','hidden','image','busy','modal','title','observe','takeover','replaced']) {
    const f = scrollTailFixture(browser);
    let changed = false;
    f.beforeRead = kind => {
      if (changed || kind !== (mode==='observe'?'observe':'scrollSample')) return;
      changed = true;
      if (mode==='loaded') return f.load();
      if (mode==='size') f.context.innerWidth++;
      if (mode==='rect' || mode==='observe') f.document.elementFromPoint = () => null;
      if (mode==='hidden') f.link.checkVisibility = () => false;
      if (mode==='image') f.document.images = [{...f.link,complete:false}];
      if (mode==='busy') f.field['aria-busy'] = 'true';
      if (mode==='modal') f.document.querySelector = () => f.link;
      if (mode==='title') f.document.title = 'Different';
      if (mode==='takeover') f.page.takenOver = true;
      if (mode==='replaced') f.page.navigationSequence++;
      setImmediate(() => {
        f.document.images = [];
        f.document.elementFromPoint = () => f.field;
        delete f.field['aria-busy'];
        f.document.querySelector = s=>s==='h1'?f.link:null;
        f.load();
      });
    };
    const run = f.run(300,{scroll_only:true,expected_scroll:-120});
    if (['takeover','replaced'].includes(mode)) {
      await assert.rejects(run,/browser_human_control_active|browser_observation_timeout/);
    } else {
      const result = await run;
      assert.equal(result._browser_timing.early_read,undefined,mode);
      assert.equal(result.viewport.y,700);
      assert.equal(result.scroll.matched,true);
      assert.equal(f.page.earlyRead,null);
    }
    assert.equal(changed,true);
    assert.deepEqual(f.inputs,[300]);
    assert.equal(f.page.contents.eventNames().length,0);
  }
});

test('scroll-only combined read rejects a late font, moved viewport or changed document without sending input', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const mode of ['font','shift','moved','replaced','takeover','failure']) {
    const f = scrollTailFixture(browser,false);
    let seen=0;
    f.context.window.scrollTo = () => assert.fail('a confirmation read must not correct the page');
    f.beforeRead = kind => {
      if (kind!=='observe' || ++seen!==1) return;
      if (mode==='font') f.document.fonts = {status:'loading'};
      if (mode==='shift') f.document.scrollingElement.scrollHeight++;
      if (mode==='moved') f.context.scrollY+=14;
      if (mode==='replaced') f.page.documentId='other';
      if (mode==='takeover') f.page.takeoverPending=true;
      if (mode==='failure') throw Error('browser_dom_action_failed');
    };
    const task = f.run(300,{scroll_only:true,expected_scroll:-120});
    if (mode==='takeover') await assert.rejects(task,/browser_human_control_active/);
    else {
      const result=await task;
      if (mode==='replaced') assert.equal(result.error,'browser_observation_timeout');
      else {
        assert.equal(result._browser_timing.settled_inline,undefined);
        assert.equal(seen,2,mode);
        assert.equal(result.scroll.matched,mode!=='moved');
        assert.equal(result.viewport.y,mode==='moved'?714:700);
        assert.ok(f.events.includes('scrollSample'));
      }
    }
    assert.deepEqual(f.inputs,[300]);
  }
});

test('scroll-only takeover requests stop sampling before the takeover itself can leave the queue', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const at of ['scrollSample','observe']) {
    const f = scrollTailFixture(browser);
    f.beforeRead = kind => { if (kind===at) f.page.takeoverPending = true; };
    const wait = DesktopBrowser.prototype.waitForDocument.bind(browser);
    browser.waitForDocument = (page,goal) => wait(page,goal,200);
    await assert.rejects(f.run(300,{scroll_only:true,expected_scroll:-120}),/browser_human_control_active/);
    assert.deepEqual(f.inputs,[300]);
    assert.equal(f.events.at(-1),at);
    assert.equal(f.page.contents.eventNames().length,0);
    assert.equal(f.page.loadingDocument,true);
  }
});

test('scroll-only final hint by itself cannot skip a deferred document load', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  const f = scrollTailFixture(browser);
  const wait = browser.waitForDocument.bind(browser);
  browser.waitForDocument = (page,goal) => {
    assert.equal(goal,undefined);
    setImmediate(f.load);
    return wait(page,goal,200);
  };
  const row = await f.run(300,{final_scroll:true});
  assert.equal(row._browser_timing.early_position,undefined);
  assert.equal(row._browser_timing.early_read,undefined);
  assert.equal(row.viewport.y,700);
  assert.equal(f.page.loadingDocument,false);
  assert.deepEqual(f.inputs,[300]);
});

test('scroll-only hints never trim required controls or an unverified observation', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const mode of ['ordinary','upcoming','unplanned','moved','link','history']) {
    const f = scrollTailFixture(browser,false);
    if (mode==='ordinary') f.page.parallelPublic = false;
    if (mode==='moved') f.beforeRead = kind => { if (kind==='observe') f.context.scrollY += 12; };
    const hints = mode==='link'?{expected_link:'Guide'}:mode==='history'?{next_history:true}:{expected_scroll:-120};
    if (mode!=='unplanned') hints.scroll_only = true;
    if (mode==='upcoming') hints.upcoming_links = ['Guide'];
    const row = await f.run(300,hints);
    assert.ok(row.elements.some(e=>e.text==='Guide'),mode);
    assert.equal(row._browser_timing.scroll_rechecked,undefined,mode);
    assert.equal(row.scroll.matched,mode!=='moved');
    assert.deepEqual(f.inputs,[300]);
  }
});

test('a provisional read ignores parser churn until interactive, including cancellation', async () => {
  for (const outcome of ['parsed','left','redirect','timeout','complete']) {
    const f = fixture(), events = new Map();
    let observed = 0, detached = 0;
    const hooks = {addEventListener:(k,v)=>events.set(k,v),
      removeEventListener:(k,v)=>{ if (events.get(k) === v) events.delete(k); }};
    Object.assign(f.context,{...hooks, performance, setTimeout, clearTimeout,
      MutationObserver:class {observe(){observed++} disconnect(){detached++}}});
    Object.assign(f.document,{...hooks,title:'Guide',readyState:'loading',contentType:'text/html',
      querySelector:s=>s==='h1'?f.link:null});
    const pending = vm.runInContext(script(readableDocument,{
      url:f.location.href,scroll:300,waitMs:outcome==='timeout'?15:300,stableMs:20,
    }),f.context);
    assert.equal(observed,0);
    assert.equal(events.has('load'),false);
    if (outcome==='left') events.get('pagehide')();
    else if (outcome!=='timeout') {
      if (outcome==='redirect') f.location.pathname='/new';
      f.document.readyState=outcome==='complete'?'complete':'interactive';
      events.get('readystatechange')();
    }
    const read = await pending;
    assert.equal(read?.h1,outcome==='parsed'?'Guide':undefined);
    assert.equal(observed,outcome==='parsed'?1:0);
    assert.equal(detached,observed);
    assert.equal(events.size,0);
  }
});

test('async readback leaves all three pre-history scroll checks runnable', {timeout:3000}, async t => {
  const {McpDriverAdapter} = require('../computer.cjs');
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  const f = fixture(), url = f.location.href;
  Object.assign(f.document,{title:'Guide',readyState:'interactive',images:[],fonts:{status:'loaded'},
    elementFromPoint:()=>f.field,querySelector:s=>s==='h1'?f.link:null});
  f.context.scrollY = 380;
  const page = {revision:4,documentId:'doc',parallelPublic:true,navigationSequence:1,
    httpStatus:200,contents:{getURL:()=>url}};
  let release, entered, samples = 0, finished = false;
  const started = new Promise(resolve=>{entered=resolve;});
  const blocked = new Promise(resolve=>{release=resolve;});
  const adapter = new McpDriverAdapter({
    async navigationSurface(pid,window_id) {
      return {pid,window_id,on_current_space:true,is_on_screen:true,is_minimized:false,
        title:'Book',bounds:{x:0,y:0,width:300,height:200}};
    },
    async navigation() { entered(); await blocked; finished = true; return {state:'stale'}; },
  });
  adapter.driver = {};
  const reading = adapter.navigationFeedback({session:'s',pid:7,window_id:11}, {controls:[]});
  await started;
  browser.evaluate = async (_,expr)=>{
    assert.equal(finished,false);
    samples++;
    return vm.runInContext(expr,f.context);
  };
  try {
    const effect = {guardedURL:url,before:0,delta:380,expected:380,initial:380,height:2000};
    await browser.settle(page,'scroll',effect,3,true,undefined,{kind:'scroll',url,next_history:true});
    assert.equal(effect.scrollTiming.target_verified,true);
    assert.equal(samples,3);
    assert.equal(f.context.scrollY,380);
    assert.equal(f.clicks(),0);
  } finally {
    release();
    assert.equal(await reading,undefined);
  }
});

test('async readback uses the independent observation as the third pre-history sample only when stable', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const fault of ['ready','new-heading','resized','busy','fonts','reserved','upcoming','replaced','takeover']) {
    const f = scrollTailFixture(browser,false);
    f.context.setTimeout = (_,ms) => assert.equal(ms,120000,'only reference cleanup uses a renderer timer');
    f.context.window.scrollTo = () => assert.fail('a confirmation read cannot replay or correct an input');
    let seen = 0;
    f.beforeRead = kind => {
      if (kind==='scrollSample' && fault==='fonts') f.document.fonts = {status:'loading'};
      if (kind==='scrollSample' && fault==='reserved')
        f.document.images = [{...f.link,complete:false,width:50,height:20}];
      if (kind!=='observe' || ++seen!==1) return;
      if (fault==='new-heading') f.link.innerText = 'Updated';
      if (fault==='resized') f.document.scrollingElement.scrollHeight+=10;
      if (fault==='busy') {
        f.document.querySelector = s=>s==='h1'?f.link:{};
        setImmediate(()=>{ f.document.querySelector = s=>s==='h1'?f.link:null; });
      }
      if (fault==='replaced') f.page.documentId = 'other';
      if (fault==='takeover') f.page.takeoverPending = true;
    };
    const result = f.run(380,{next_history:true,...(fault==='upcoming'?{upcoming_links:['Guide']}:{})});
    if (fault==='replaced') {
      assert.equal((await result).error,'browser_observation_timeout');
    } else if (fault==='takeover') {
      await assert.rejects(result,/browser_human_control_active/);
    } else {
      const r = await result, m = r._browser_timing;
      assert.equal(r.viewport.y,780);
      assert.equal(r.scroll.matched,true);
      assert.equal(m.target_verified,true,fault);
      assert.equal(m.scroll_requests,f.events.filter(k=>k==='scrollSample').length,fault);
      if (fault==='ready') {
        assert.deepEqual(f.events,['interact','scrollSample','observe']);
        assert.equal(m.scroll_samples,3);
        assert.equal(m.scroll_requests,1);
        assert.equal(m.scroll_rechecked,true);
        assert.equal(m.settled_inline,true);
      } else {
        assert.equal(m.settled_inline,undefined,fault);
        assert.ok(m.scroll_requests>=2,fault);
        if (['new-heading','resized','busy'].includes(fault)) assert.equal(seen,2,fault);
      }
    }
    assert.deepEqual(f.inputs,[380]);
    assert.equal(f.clicks(),0);
  }
});

test('scroll before history requires three stable samples and never performs a history action', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const kind of ['ready','new-heading','modal','spinner','conflict','ordinary','replaced']) {
    const f = fixture(), url = f.location.href;
    const page = {revision:4,documentId:'doc',parallelPublic:kind!=='ordinary',navigationSequence:1,
      httpStatus:200,contents:{getURL:()=>url}};
    Object.assign(f.document,{title:'Guide',readyState:'interactive',images:[],fonts:{status:'loaded'},
      elementFromPoint:()=>f.field,querySelector:s=>s==='h1'?f.link:kind==='modal'?{}:null});
    if (kind==='spinner') f.link.innerText='Loading…';
    let count = 0;
    browser.evaluate = async (_,expr)=>{
      count++;
      if (count===2 && kind==='new-heading') f.link.innerText='Next';
      if (count===2 && kind==='replaced') page.documentId='different';
      return vm.runInContext(expr,f.context);
    };
    const guard = {kind:'scroll',url,next_history:true,...(kind==='conflict'?{expected_scroll:200}:{})};
    const effect = {guardedURL:url,before:100,delta:300,expected:400,initial:400,height:2000};
    await browser.settle(page,'scroll',effect,3,true,undefined,guard);
    assert.equal(!!effect.scrollTiming.target_verified,['ready','new-heading'].includes(kind),kind);
    if (kind==='ready') assert.equal(count,3);
    if (kind==='new-heading') assert.equal(count,4);
    assert.equal(f.clicks(),0);
    assert.equal(f.context.scrollY,400);
  }
});

test('a provisional read survives hydration only after stable geometry in its own document', async () => {
  for (const outcome of ['reflow','redirect','pagehide','restricted','timeout']) {
    const f = fixture();
    let changed, resize, left = 0;
    const events = new Map();
    const hooks = {
      addEventListener:(k,v)=>events.set(k,v),
      removeEventListener:(k,v)=>{ if (events.get(k) === v) events.delete(k); },
    };
    let blocked = false;
    Object.assign(f.context,{...hooks, performance, setTimeout, clearTimeout,
      MutationObserver:class {constructor(cb){ changed=cb; } observe(){} disconnect(){ left++; }},
      ResizeObserver:class {constructor(cb){ resize=cb; } observe(){} disconnect(){ left++; }}});
    Object.assign(f.document,{...hooks,documentElement:{}, title:'Guide',
      readyState:'interactive',contentType:'text/html',querySelector:s=>s==='h1'?f.link:blocked?{}:null});
    const pending = vm.runInContext(script(readableDocument,{
      url:f.location.href,scroll:300,waitMs:outcome==='timeout'?8:190,stableMs:40,
    }),f.context);
    if (outcome === 'pagehide') events.get('pagehide')();
    else if (outcome === 'redirect') f.location.pathname = '/new';
    else if (outcome === 'restricted') blocked = true;
    else if (outcome === 'reflow') f.document.scrollingElement.scrollHeight = 2200;
    resize(); changed(); changed();
    const answer = await pending;
    if (outcome === 'reflow') assert.equal(answer.height,2200);
    else assert.equal(answer,null);
    assert.equal(left,2);
    assert.equal(events.size,0);
    assert.equal(f.clicks(),0);
  }
});

test('open components wake on visible highlighted titles without exposing extra controls', async () => {
  const f = fixture();
  const literal = 'Class.method()';
  let wake, detached = false;
  const roots = new Set();
  const shadow = {mode:'open',querySelector:()=>null,textContent:''};
  const host = {...f.link,shadowRoot:shadow};
  const title = {...f.link,innerText:literal,childNodes:[]};
  const mark = {...f.link,tagName:'MARK',innerText:'Class.method',parentElement:title};
  title.childNodes = [{nodeType:8},mark,{nodeType:3,nodeValue:'()'}];
  f.document.createTreeWalker = (root, kind) => {
    const list = kind === 1 && root === f.document.body ? [host] :
      kind === 4 && root === shadow ? [{parentElement:mark,nodeValue:mark.innerText}] : [];
    return {nextNode:()=>list.shift()};
  };
  Object.assign(f.context, {NodeFilter:{SHOW_TEXT:4,SHOW_ELEMENT:1}, setTimeout,clearTimeout,
    MutationObserver:class {
      constructor(cb) { wake=cb; }
      observe(root) { roots.add(root); }
      disconnect() { detached = true; }
    }});
  const pending = vm.runInContext(script(waitForContent,{literal,timeout:600}), f.context);
  assert.ok(roots.has(shadow));
  shadow.textContent = literal;
  wake();
  await pending;
  assert.equal(detached,true);
  const read = () => f.view({revision:2,literal});
  assert.equal(read().wait_text_matched,true);
  assert.ok(!read().elements.some(e=>e.text===literal));
  mark.checkVisibility = () => false;
  assert.equal(read().wait_text_matched,false);
  mark.checkVisibility = () => true;
  shadow.mode = 'closed';
  assert.equal(read().wait_text_matched,false);
  shadow.mode = 'open';
  shadow.querySelector = () => ({});
  assert.equal(read().wait_text_matched,false);
  assert.equal(f.clicks(),0);
});

test('a delayed literal must be rendered and does not execute selector syntax', async () => {
  const f = fixture();
  const literal = 'Hello [a] "world"!';
  let hidden = true, disconnects = 0, changed;
  const el = {...f.link, innerText:literal, checkVisibility:()=>!hidden};
  f.document.body.innerText = literal;
  f.document.createTreeWalker = () => {
    let visited = false;
    return {nextNode() {
      if (visited) return null;
      visited = true;
      return {parentElement:el,nodeValue:literal};
    }};
  };
  Object.assign(f.context, {NodeFilter:{SHOW_TEXT:4}, setTimeout,clearTimeout,
    MutationObserver:class {
      constructor(cb) { changed=cb; }
      observe() {}
      disconnect() { disconnects++; }
    }});
  assert.equal(f.view({revision:1,literal}).wait_text_matched, false);
  const pending = vm.runInContext(script(waitForContent, {literal,timeout:800}), f.context);
  assert.equal(disconnects,0);
  hidden = false;
  changed(); changed();
  await pending;
  assert.equal(disconnects,1);
  assert.equal(f.view({revision:2,literal}).wait_text_matched,true);
  hidden = true;
  await vm.runInContext(script(waitForContent, {literal,timeout:10}), f.context);
  assert.equal(disconnects,2);
  assert.equal(f.view({revision:3,literal}).wait_text_matched,false);
});

test('explicit text timeout reports missing evidence, never repeats the interaction', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  const url = 'https://docs.example.org/';
  const p = {revision:1,httpStatus:200,contents:{getURL:()=>url,getTitle:()=> 'Title'}};
  let sends = 0;
  browser.evaluate = async () => { sends++; return {beforeURL:url}; };
  browser.settle = async () => {};
  browser.observePage = async () => ({wait_text_matched:false,text:'Pending',viewport:{y:0}});
  const args = {action:'click',selector:'#start',screenshot_mode:'never',wait_for_text:'Complete'};
  const result = await browser.action(p,args);
  assert.equal(result.wait_text_matched,false);
  assert.match(result.wait_warning,/不要重复/);
  for (const bad of [{wait_for_text:' '},{wait_for_text:'X'.repeat(161)},{action:'fill'},{channel_read:{}},
    {public_read_fallback:true},{guard:{kind:'link'}}]) {
    assert.equal((await browser.action(p,{...args,...bad})).error,'invalid_browser_wait_target');
  }
  assert.equal(sends,1);
});

test('history offsets follow a verified public link and an adjacent return only', () => {
  const a='https://docs.example.org/one', b='https://docs.example.org/two';
  const page={parallelPublic:true,revision:3,documentId:'doc1',httpStatus:200};
  const pos={url:a,title:'One',h1:'One',page_revision:3,viewport:{y:400,height:500},
    history_index:0,scroll:{matched:true}};
  const scroll={guard:{kind:'scroll',url:a},screenshot_mode:'never'};
  for (const flag of [{manual:true},{profile:'private'},{takenOver:true},{parallelPublic:false},{revision:4}])
    assert.equal(scrollPositions({...page,...flag},scroll,pos),undefined);
  for (const flag of [{scroll:{matched:false}},{restricted:true},{url:b}])
    assert.equal(scrollPositions(page,scroll,{...pos,...flag}),undefined);
  const prior=scrollPositions(page,scroll,pos);
  const clicked={...pos,url:b,title:'Two',h1:'Two',history_index:1,url_changed:true,page_revision:4};
  const second={...page,documentId:'doc2',revision:4};
  const link={guard:{kind:'link',url:a,href:b},screenshot_mode:'never'};
  assert(!scrollPositions(second,link,{...clicked,history_index:2},prior));
  assert(!scrollPositions(second,link,{...clicked,url:b+'/redirect'},prior));
  assert(!scrollPositions(second,link,clicked,{...prior,here:{...prior.here,until:0}}));
  const pair=scrollPositions(second,link,clicked,prior);
  assert.equal(pair.other.y,400);
  const again=scrollPositions(second,{...scroll,guard:{kind:'scroll',url:b}},
    {...clicked,viewport:{y:300,height:500}},pair);
  assert.equal(again.other.url,a);
  assert.equal(again.here.y,300);
  const returned=scrollPositions(page,{...scroll,guard:{kind:'history',url:b}},{...pos,history_matched:true},again);
  assert.equal(returned.other.url,b);
});

test('history position waits for native restoration and never repeats navigation or manual scrolling', async t => {
  const browser = new DesktopBrowser({});
  t.after(()=>fs.rmSync(browser.root,{recursive:true,force:true}));
  for (const mode of ['ok','zero','font','already','native','manual','wrong-heading','far','switch','expired','retry','takeover']) {
    const f=fixture(), url=f.location.href;
    const saved={url,index:0,y:400,h1:'Guide',title:'Guide',viewport:500,until:performance.now()+8000};
    const page={parallelPublic:true,httpStatus:200,documentId:'doc',revision:4,
      contents:{getURL:()=>url,getTitle:()=>saved.title,navigationHistory:{getActiveIndex:()=>0}}};
    Object.assign(f.document,{readyState:'complete',images:[],title:saved.title,querySelector:s=>s==='h1'?f.link:null});
    f.context.scrollY=['zero','font'].includes(mode)?0:mode==='far'?620:mode==='already'?400:428;
    if (mode==='font')
      Object.assign(f.document,{readyState:'interactive',fonts:{status:'loading'},elementFromPoint:()=>f.field});
    f.context.history={scrollRestoration:mode==='manual'?'manual':'auto'};
    if (mode==='wrong-heading') f.link.innerText='Changed';
    if (mode==='expired') saved.until=0;
    const state={h1:saved.h1,viewport:{y:f.context.scrollY,height:500}};
    let moves=0, reads=0;
    f.context.window.scrollTo=({top})=>{moves++; f.context.scrollY=top;};
    browser.evaluate=async(_,expr,current)=>{
      if (++reads===2) {
        if (mode==='native') f.context.scrollY=400;
        if (mode==='switch') page.documentId='replaced';
        if (mode==='takeover') page.takenOver=true;
      }
      return current()?vm.runInContext(expr,f.context):null;
    };
    const result=await browser.checkHistoryPosition(page,saved,state,mode==='retry'?0:1);
    assert.equal(result,['ok','zero','font'].includes(mode)?'restored':mode==='native'?'observe':mode==='already',mode);
    assert.equal(moves,['ok','zero','font'].includes(mode)?1:0,mode);
    assert.equal(f.clicks(),0);
  }
});

test('history feedback discards the zero-position read and rejects a second reset without replay', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true, force:true}));
  for (const resetsAgain of [false, true]) {
    const f = fixture(), url = f.location.href;
    const saved = {url, index:0, y:760, h1:'Guide', title:'Guide', viewport:850, until:performance.now()+8000};
    const page = {parallelPublic:true, httpStatus:200, documentId:'doc', revision:5, contents:{
      getURL:() => url, getTitle:() => saved.title, navigationHistory:{getActiveIndex:() => 0},
    }};
    Object.assign(f.document, {readyState:'interactive', images:[], fonts:{status:'loading'}, title:saved.title,
      querySelector:s => s==='h1' ? f.link : null, elementFromPoint:() => f.field});
    Object.assign(f.context, {scrollY:0, innerHeight:850, history:{scrollRestoration:'auto'}});
    let moves = 0, reads = 0;
    f.context.window.scrollTo = ({top}) => { moves++; f.context.scrollY = top; };
    browser.evaluate = async (_, expr, current) => current() ? vm.runInContext(expr, f.context) : null;
    browser.observePage = async () => {
      if (++reads === 2 && resetsAgain) f.context.scrollY = 0;
      return {h1:saved.h1, viewport:{y:f.context.scrollY, height:saved.viewport}, text:'read '+reads};
    };
    const args = {action:'back', screenshot_mode:'never', guard:{kind:'history', visit:saved}};
    const effect = {beforeURL:f.link.href, destination:url, index:0, savedPosition:saved};
    const result = await browser.feedback(page,args,true,effect);
    assert.equal(reads,2);
    assert.equal(moves,1);
    assert.equal(f.clicks(),0);
    if (resetsAgain) assert.equal(result.error,'browser_observation_timeout');
    else {
      assert.equal(result.history_matched,true);
      assert.equal(result.text,'read 2');
      assert.equal(result.viewport.y,760);
    }
  }
});

test('only consecutive verified steps can carry a history landing across scrolls', () => {
  const page = {documentId:'d', revision:5, httpStatus:200};
  const state = {history_matched:true, page_revision:5, url:'https://docs.example.org/',
    history_index:1, title:'Docs', h1:'Guide', viewport:{height:850,y:550,max_y:4150}};
  const args = {guard:{kind:'history'}};
  const landing = scrollLanding(page,args,state);
  assert.equal(landing.y,550);
  assert.equal(landing.height,5000);
  for (const change of [{history_matched:false},{restricted:true},{error:'timeout'},
    {page_revision:6},{url:'https://docs.example.org/login'}])
    assert.equal(scrollLanding(page,args,{...state,...change}),null);
  for (const change of [{manual:true},{takenOver:true},{closed:true},{profile:'persistent'},
    {loadingDocument:true},{navigationError:'blocked'},{httpStatus:403}])
    assert.equal(scrollLanding({...page,...change},args,state),null);
  page.revision++;
  const scrolled = {...state,page_revision:6,viewport:{...state.viewport,y:1190},scroll:{matched:true}};
  const scroll = {action:'scroll',guard:{kind:'scroll'}};
  const carried = scrollLanding(page,scroll,scrolled,{landing});
  assert.deepEqual(carried,{...landing,last:1190,revision:6});
  for (const change of [{title:'New'},{h1:'New'},{history_index:2},{scroll:{matched:false}},
    {viewport:{...scrolled.viewport,max_y:4550}}])
    assert.equal(scrollLanding(page,scroll,{...scrolled,...change},{landing}),null);
  assert.equal(scrollLanding(page,scroll,scrolled,{landing,restored:true}),null);
  assert.equal(scrollLanding(page,scroll,scrolled,{landing:{...landing,until:0}}),null);
});

test('post-capture recheck corrects one exact history reset and rejects unrelated movement', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  const f = fixture(), url = f.location.href;
  const landing = {url,title:'Page',h1:'Guide',index:2,id:'d',height:5000,viewport:850,
    y:550,last:1190,until:performance.now()+8000};
  const effect = {landing,guardedURL:url,delta:-330,before:1190,initial:860,expected:860};
  const state = {viewport:{height:850,y:860},history_index:2,h1:'Guide',scroll:{matched:true}};
  const page = {revision:7,documentId:'d',httpStatus:200,contents:{getURL:()=>url,
    getTitle:()=>f.document.title,navigationHistory:{getActiveIndex:()=>2}}};
  Object.assign(f.document,{title:'Page',readyState:'complete',images:[],
    querySelector:selector=>selector==='h1'?f.link:null});
  Object.assign(f.context,{scrollY:550,innerHeight:850});
  f.document.scrollingElement.scrollHeight = 4400;
  let moves = 0;
  f.context.window.scrollTo = ({top}) => { f.context.scrollY = top; moves++; };
  browser.evaluate = async (_,expr,current) => current() ? vm.runInContext(expr,f.context) : null;
  const check = (changes={},p=page,s=state) => browser.checkScrollPosition(p,{...effect,...changes},s,7,1);
  for (const change of [{revision:8},{documentId:'other'},{manual:true},{takenOver:true},
    {loadingDocument:true},{profile:'personal'}]) assert.equal(await check({},{...page,...change}),false);
  for (const change of [{adjusted:true},{restored:true},{landing:null},{initial:870},
    {delta:-500},{landing:{...landing,height:4400}},{landing:{...landing,until:0}}])
    assert.equal(await check(change),false);
  f.context.scrollY = 551.5;
  assert.equal(await check(),false);
  f.context.scrollY = 862;
  assert.equal(await check({},page,{...state,viewport:{height:850,y:861}}),false);
  f.context.scrollY = 550;
  f.document.fonts = {status:'loading'};
  assert.equal(await check(),false);
  f.document.fonts.status = 'loaded';
  f.document.readyState = 'interactive';
  assert.equal(await check(),false);
  f.document.readyState = 'complete';
  f.link.innerText = 'Different';
  assert.equal(await check(),false);
  f.link.innerText = 'Guide';
  assert.equal(moves,0);
  assert.equal(await browser.checkScrollPosition(page,effect,state,7,1),'restored');
  assert.equal(f.context.scrollY,860);
  assert.equal(await browser.checkScrollPosition(page,effect,state,7,0),true);
  f.context.scrollY = 550;
  assert.equal(await browser.checkScrollPosition(page,effect,state,7,0),false);
  assert.equal(moves,1);
});

test('guarded history only moves to the exact adjacent entry and verifies the restored page', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  const base = 'https://docs.example.org/', urls = [base,base+'guide',base+'item'];
  for (const scenario of ['back','forward','wrong-url','wrong-index','stale','cross-origin','wrong-title','pending','taken']) {
    let current = 1, moves = 0;
    const action = scenario === 'forward' ? 'forward' : 'back';
    const dest = action === 'back' ? 0 : 2;
    const visit = {url:urls[dest],index:dest,title:'Docs',h1:'Home'};
    const history = {getActiveIndex:()=>current, length:()=>urls.length,
      getEntryAtIndex:i=>({url:i===dest && scenario==='cross-origin' ? 'https://else.example/' : urls[i]}),
      canGoBack:()=>false, goToIndex:i=>{ moves++; current=i; }};
    const p = {revision:5,httpStatus:200,contents:{navigationHistory:history,getURL:()=>urls[current],
      getTitle:()=>scenario==='wrong-title'?'Unexpected':'Docs'}};
    const args = {action,page_revision:5,screenshot_mode:'never',
      guard:{kind:'history',source_index:1,url:urls[1],visit}};
    if (scenario==='wrong-url') visit.url = base+'other';
    if (scenario==='cross-origin') visit.url = 'https://else.example/';
    if (scenario==='wrong-index') visit.index = 2;
    if (scenario==='stale') p.revision++;
    if (scenario==='pending') p.loadingDocument = true;
    if (scenario==='taken') p.takenOver = true;
    browser.observePage = async () => ({viewport:{y:0},h1:'Home'});
    if (['back','forward','wrong-title'].includes(scenario)) {
      const result = await browser.action(p,args);
      assert.equal(result.history_matched, scenario!=='wrong-title');
      assert.deepEqual([result.history_index,moves],[dest,1]);
    } else {
      await assert.rejects(browser.action(p,args),/stale_ref|browser_human_control_active/);
      assert.equal(moves,0);
    }
  }
});

test('verified history transit ignores a lingering spinner and does not reuse a real control', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  const p = {revision:1,httpStatus:200,contents:{getTitle:()=> 'Results'}};
  const state = {pending_content:true, text:'Searching…',h1:'Search',elements:[]};
  const hints = {kind:'history',next_history:true,visit:{title:'Results',h1:'Search'}};
  let reads = 0;
  browser.evaluate = async () => { assert.equal(++reads,1); return state; };
  assert.equal(await browser.observePage(p,'back',true,null,hints),state);
});

test('a pushState URL alone cannot attest to changed content, and a fragment keeps the document', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  const f = fixture();
  const url = f.location.href;
  const options = {revision:4,previousContent:'Guide'};
  assert.equal(f.view(options).route_pending,true);
  f.document.body.innerText = 'Updated';
  assert.equal(f.view(options).route_pending,false);
  const args = {action:'click',guard:{kind:'link'},screenshot_mode:'never'};
  const effect = {beforeURL:url,previousContent:'Guide',previousDocument:1};
  const page = {documentNumber:1,httpStatus:200,revision:2,contents:{getURL:()=>url+'next',getTitle:()=> 'Title'}};
  const hints = [];
  browser.observePage = async (_p,_op,_i,_target,opts) => {
    hints.push(opts.previousContent);
    return {viewport:{y:0},route_pending:!!opts.previousContent};
  };
  assert.equal((await browser.feedback(page,args,true,effect)).error,'browser_observation_timeout');
  page.contents.getURL = () => url+'#section';
  assert.equal((await browser.feedback(page,args,true,effect)).url_changed,true);
  page.contents.getURL = () => url+'other';
  page.documentNumber++;
  assert.equal((await browser.feedback(page,args,true,effect)).url_changed,true);
  assert.deepEqual(hints,['Guide',undefined,undefined]);
});

test('a click waits for enough scrollable height without issuing scroll input', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => fs.rmSync(browser.root, {recursive:true,force:true}));
  const p = {revision:2,httpStatus:200,contents:{}};
  let waits = 0;
  browser.evaluate = async (_,expr) => {
    if (expr.startsWith('(function waitForContent(')) {
      assert.match(expr,/"scroll":600/);
      waits++;
      return true;
    }
    return {viewport:{y:0,max_y:waits ? 1600 : 120},text:'Header',elements:[]};
  };
  const timing = {};
  const state = await browser.observePage(p,'click',true,null,{expected_scroll:600},timing);
  assert.equal(waits,1);
  assert.ok(timing.target_wait_ms>0);
  assert.deepEqual(state.viewport,{y:0,max_y:1600});
});
