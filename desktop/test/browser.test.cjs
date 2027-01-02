const test = require('node:test');
const assert = require('node:assert/strict');
const net = require('node:net');
const { EventEmitter } = require('node:events');
const { DesktopBrowser, publicAddress, allowedURL, prioritizeLink, awaitSearchScript } = require('../browser.cjs');
const {prepareLink, assetBudget, noteTransport, awaitNavigation, scriptBodyBudget} = require('../browser-loading.cjs');

test('only a large, uncached 200 script in the same public main document qualifies', () => {
  const {page,contents,read} = departingPage();
  page.loadingDocument = true;
  page.scriptRequests = new Set([10]);
  const response = {...read,id:10,resourceType:'script',statusCode:200,fromCache:false,
    responseHeaders:{'Content-Length':['262144']}};
  assert.equal(scriptBodyBudget(page,response),20000);
  for (const [size,ms] of [[655360,20000],[655361,21000],[879931,27000],[1048576,32000],[9999999999,32000]]) {
    assert.equal(scriptBodyBudget(page,{...response,responseHeaders:{'content-length':[String(size)]}}),ms);
  }
  for (const change of [{id:2},{method:'POST'},{resourceType:'xhr'},{statusCode:304},{fromCache:true},
      {frame:null},{frame:{url:contents.getURL()}},{url:'https://static.example.net/script.js'},
      {responseHeaders:null},{responseHeaders:{'content-length':['262143']}},
      {responseHeaders:{'Content-Length':['300000','5']}},{responseHeaders:{'content-length':['1e9']}}])
    assert(!scriptBodyBudget(page,{...response,...change}));
  for (const change of [{profile:'private'},{manual:true},{closed:true},{takenOver:true},
    {loadingDocument:false},{awaitingCommit:true},{navigationError:'blocked'},{httpStatus:401}])
    assert(!scriptBodyBudget({...page,...change},response));
});

test('search body extension waits for exactly one confirmed script and requires real readiness', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  for (const state of ['ready','timeout','small','otherId','several','takeover','changed','failed','slow','stalled']) {
    const contents = Object.assign(new EventEmitter(), {getURL:()=>'https://example.org/search?q=lime'});
    const bodyMs = ({slow:27000,stalled:32000})[state] ?? 20000;
    const page = {contents,documentNumber:2,documentId:'current',httpStatus:200,loadingDocument:true,
      scriptRequests:new Set(state==='several'?[1,2]:[1]),
      largeScripts:new Map(state==='small'?[]:[[state==='otherId'?2:1,bodyMs]])};
    const args = {action:'click', screenshot_mode:'never', guard:{kind:'submit',url:'https://example.org/',
      input:'r1-e0',text:'lime',expected_link:'Lime'}};
    const waiting = awaitSearchScript(page,args,1);
    t.mock.timers.tick(8000);
    await Promise.resolve();
    const extra = !['small','otherId','several'].includes(state);
    assert.equal(contents.listenerCount('dom-ready'),Number(extra),state);
    if (extra) {
      t.mock.timers.tick(bodyMs-1);
      assert.equal(contents.listenerCount('dom-ready'),1,state);
      if (state === 'timeout' || state === 'stalled') t.mock.timers.tick(1);
      else {
        if (state === 'takeover') page.takenOver = true;
        if (state === 'changed') page.documentId = 'other';
        if (state === 'failed') page.httpStatus = 503;
        page.loadingDocument = false;
        contents.emit('dom-ready');
      }
    }
    assert.equal(await waiting,state==='ready'||state==='slow',state);
    assert.equal(contents.eventNames().length,0);
  }
});

test('search timeout recovery is bounded and bound to a committed public query and document', async () => {
  for (const exit of ['done','timeout','takeover','redirect','wrongQuery','loading','account','noScript','login','error']) {
    const url = 'https://example.org/results?q=orange';
    const contents = Object.assign(new EventEmitter(), {getURL:()=>url});
    const page = {contents, documentNumber:2, documentId:'second', httpStatus:200, loadingDocument:true,
      scriptRequests:new Set([1])};
    const args = {action:'click', guard:{kind:'submit',url:'https://example.org/',input:'r1-e0',text:'orange',
      expected_link:'Orange'},screenshot_mode:'never'};
    if (exit === 'wrongQuery') args.guard.text = 'apple';
    if (exit === 'account') page.profile = 'private';
    if (exit === 'loading') page.awaitingCommit = true;
    if (exit === 'noScript') page.scriptRequests.clear();
    if (exit === 'login') contents.getURL = () => 'https://example.org/login?q=orange';
    if (exit === 'error') page.httpStatus = 503;
    const waiting = awaitSearchScript(page,args,1,15);
    if (exit === 'takeover') page.takenOver = true;
    if (exit === 'redirect') page.documentId = 'third';
    if (exit !== 'timeout') {
      page.loadingDocument = false;
      contents.emit('dom-ready');
    }
    assert.equal(await waiting, exit === 'done', exit);
    assert.equal(contents.eventNames().length,0);
  }
});

test('a completed transfer at the search deadline can drain dom-ready once, without assuming success', async () => {
  for (const exit of ['done','pending','replaced','takenOver','closed','stalled']) {
    const contents = Object.assign(new EventEmitter(), {getURL:()=>'https://example.org/results?q=lime'});
    const page = {contents, documentNumber:2, documentId:'current', httpStatus:200,
      loadingDocument:true, scriptRequests:new Set([1])};
    const args = {action:'click', screenshot_mode:'never', guard:{kind:'submit',url:'https://example.org/',
      input:'r1-e0',text:'lime',expected_link:'Lime'}};
    const waiting = awaitSearchScript(page,args,1,10);
    if (exit !== 'pending') page.scriptRequests.clear();
    const notify = setTimeout(() => {
      if (exit === 'stalled') return;
      if (exit === 'replaced') page.documentId = 'replacement';
      if (exit === 'takenOver' || exit === 'closed') page[exit] = true;
      page.loadingDocument = false;
      contents.emit('dom-ready');
    }, 30);
    try {
      assert.equal(await waiting, exit === 'done', exit);
      assert.equal(contents.eventNames().length, 0, exit);
    } finally { clearTimeout(notify); }
  }
});

function departingPage() {
  const source = 'https://example.org/search?q=tools';
  const contents = Object.assign(new EventEmitter(), {getURL:()=>source, mainFrame:{url:source}});
  const page = {contents, httpStatus:200, documentId:'old', dataRequests:new Set([1,2])};
  const args = {action:'click', guard:{kind:'link', url:source}, screenshot_mode:'never'};
  const read = {method:'GET', resourceType:'xhr', url:'https://example.org/item', frame:contents.mainFrame, referrer:source};
  const start = (extra = {}) => {
    page.awaitingCommit = true;
    contents.emit('did-start-navigation', {isMainFrame:true, isSameDocument:false, url:read.url, ...extra});
  };
  return {page, contents, args, read, start};
}

test('only an exact result can hold outgoing reads before the next click', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  for (const reason of ['match','clock','navigation','ambiguous','other','truncated','pending','private','stale','loading']) {
    const {page, contents, args, read} = departingPage();
    page.revision = 3;
    const href = 'https://example.org/article';
    const el = {tag:'a',text:'A guide',href};
    const state = {url:args.guard.url, page_revision:3, restricted:false, elements:[el]};
    args.guard.expected_link = 'a    Guide';
    if (reason === 'ambiguous') state.ambiguous_links = ['a guide'];
    if (reason === 'other') state.elements.push({...el,href:href+'2'});
    if (reason === 'truncated') el.href_truncated = true;
    if (reason === 'pending') state.target_pending = true;
    if (reason === 'private') page.profile = 'private';
    if (reason === 'stale') state.page_revision = 1;
    if (reason === 'loading') page.loadingDocument = true;
    prepareLink(page, args, state);
    if (!['match','clock','navigation'].includes(reason)) {
      assert(!page.preparedLink,reason);
      continue;
    }
    const gate = page.preparedLink;
    assert.equal(gate.href,href);
    assert.equal(gate.defer({...read, method:'POST'}),undefined);
    assert.equal(gate.defer({...read, frame:null}),undefined);
    const held = gate.defer(read);
    assert(held instanceof Promise);
    assert.equal(gate.count,1);
    page.revision++;
    assert(!gate.defer(read));
    t.mock.timers.tick(649);
    assert.equal(page.preparedLink,gate);
    if (reason === 'clock') t.mock.timers.tick(1);
    else if (reason === 'navigation') contents.emit('did-start-navigation',{isMainFrame:true});
    else gate.release();
    await held;
    assert.equal(page.preparedLink,null);
    assert.deepEqual(contents.eventNames(),[]);
  }
});

test('only concurrent reads on a verified page can bridge a slow handoff, for at most 1.5 s', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  for (const state of ['burst','one','revision','page','url','navigation','takeover','closed','error']) {
    const {page, contents, args, read} = departingPage();
    page.revision = 3;
    args.guard.expected_link = 'Guide';
    prepareLink(page,args,{url:args.guard.url,page_revision:3,restricted:false,
      elements:[{tag:'a',text:'Guide',href:'https://example.org/article'}]});
    const gate = page.preparedLink;
    const held = gate.defer({...read,id:1});
    if (state !== 'one') assert.equal(gate.defer({...read,id:2}),held);
    if (state === 'revision') page.revision++;
    if (state === 'page') page.documentId = 'replacement';
    if (state === 'url') contents.getURL = () => 'https://example.org/other';
    if (state === 'takeover') page.takenOver = true;
    if (state === 'closed') page.closed = true;
    if (state === 'error') page.navigationError = 'blocked';
    t.mock.timers.tick(650);
    if (state === 'navigation') {
      assert.equal(page.preparedLink,gate);
      contents.emit('did-start-navigation',{isMainFrame:true});
    } else if (state === 'burst') {
      t.mock.timers.tick(849);
      assert.equal(page.preparedLink,gate);
      t.mock.timers.tick(1);
    }
    assert.equal(page.preparedLink,null,state);
    await held;
    assert.deepEqual(contents.eventNames(),[]);
  }
});

test('only a checked isolated HTTPS open warms a single origin before renderer creation', async () => {
  const origin = 'https://93.184.216.34';
  const url = origin + '/doc?q=test#anchor';
  const args = {session:'public', parallel_public:true, action:'open', url,
    screenshot_mode:'never', guard:{kind:'open',url,expected_scroll:400}};
  const run = async (values, options = {}) => {
    const trace = [];
    const browser = new DesktopBrowser({
      session:{fromPartition(){return {
        setPermissionRequestHandler(){},setPermissionCheckHandler(){},on(){},
        webRequest:{onBeforeRequest(){}},
        preconnect(hint) {
          trace.push(hint);
          if (options.fail) throw new Error('socket warming unavailable');
        },
      }}},
      BrowserWindow:class { constructor() { trace.push('renderer'); throw new Error('stop at renderer'); }},
    });
    const request = {owner:'user',call_id:'c',args:{...args,...values},...options.request};
    const pending = browser.execute(request,undefined,options.signal);
    if (options.signal?.aborted) assert.equal((await pending).error,'browser_session_closed');
    else await assert.rejects(pending,options.reject || /stop at renderer/);
    return trace;
  };
  for (const fail of [true,false])
    assert.deepEqual(await run({}, {fail}), [{url:origin,numSockets:1}, 'renderer']);
  for (const change of [{channel:'channel'}, {action:'navigate'}, {parallel_public:false},
    {screenshot_mode:'auto'}, {guard:undefined}, {guard:{...args.guard,url:origin}}])
    assert.deepEqual(await run(change), ['renderer']);
  for (const url of ['http://93.184.216.34/',origin+'/login'])
    assert.deepEqual(await run({url,guard:{...args.guard,url}}), ['renderer']);
  assert.deepEqual(await run({},{request:{call_id:''}}), ['renderer']);
  assert.deepEqual(await run({},{signal:{aborted:true}}), []);
  for (const url of ['https://127.0.0.1/docs','https://user@93.184.216.34/'])
    assert.deepEqual(await run({url,guard:{...args.guard,url}},{reject:/browser_url_blocked/}), []);
});

test('a parallel cold open reserves room for a font and drains images at DOM ready', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const {page, args, read} = departingPage();
  Object.assign(page,{parallelPublic:true,loadingDocument:true});
  args.action='open'; args.url=args.guard.url;
  Object.assign(args.guard,{kind:'open',expected_scroll:480});
  const pool=assetBudget(page,args);
  pool.commit();
  const fetch = (id, resourceType='image') => pool.defer({...read,id,resourceType,url:read.url+'?n='+id});
  const order=[];
  assert(!fetch(1));
  const a=fetch(2).then(()=>order.push(2));
  const b=fetch(3).then(()=>order.push(3));
  assert(!fetch(4,'font'));
  assert(!fetch(5,'script'));
  assert(!fetch(6,'stylesheet'));
  assert(!fetch(7,'xhr'));
  assert.equal(pool.startupWaits,2);
  pool.ready();
  pool.finish(4);
  await Promise.resolve();
  assert.deepEqual(order,[]);
  page.loadingDocument=false;
  pool.ready();
  await Promise.all([a,b]);
  assert.deepEqual(order,[2,3]);
  const pending=fetch(8);
  assert(pending instanceof Promise);
  pool.finish(1);
  await pending;
  assert.equal(pool.startupWaits,2);
  pool.release();
});

test('parallel visual limits never strand a request on replacement, timeout or a multiplexed page', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  for (const reason of ['replace','timeout','multiplexed','nonparallel','already-ready']) {
    const {page,args,read}=departingPage();
    page.parallelPublic=reason!=='nonparallel';
    page.loadingDocument=reason!=='already-ready';
    args.action='open'; args.url=args.guard.url;
    Object.assign(args.guard,{kind:'open',expected_scroll:480});
    const pool=assetBudget(page,args);
    pool.commit();
    const send=id=>pool.defer({...read,id,resourceType:'image',url:read.url+'?n='+id});
    assert(!send(1));
    const next=send(2);
    if (reason==='nonparallel'||reason==='already-ready') {
      assert(!next && !send(3));
      assert.equal(pool.startupWaits,0);
      pool.release();
      continue;
    }
    assert(next instanceof Promise);
    if (reason==='replace') {
      page.documentId='next';
      pool.finish(1);
      pool.release();
    } else if (reason==='multiplexed') noteTransport(page,{multiplexed:true});
    else t.mock.timers.tick(700);
    await next;
    assert.equal(page.assets,null);
  }
});

test('a visual burst is bounded to the same temporary document and frees slots on completion', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const {page,args,read} = departingPage();
  assert(!assetBudget(page,args));
  args.guard.expected_scroll = 500;
  for (const change of [{channel:'x'},{public_read_fallback:true},{screenshot_mode:'auto'},{action:'scroll'}])
    assert(!assetBudget(page,{...args,...change}));
  for (const change of [{profile:'private'},{manual:true},{takenOver:true},{closed:true}])
    assert(!assetBudget({...page,...change},args));
  const pool = assetBudget(page,args);
  const image = {...read,resourceType:'image'};
  pool.commit();
  for (const id of [1,2,3]) assert(!pool.defer({...image,id,url:image.url+'?id='+id}));
  for (const change of [{method:'POST'},{frame:null},{url:'https://example.net/pic'},
    {resourceType:'script'},{resourceType:'stylesheet'},{resourceType:'xhr'},{resourceType:'mainFrame'}])
    assert(!pool.defer({...image,id:4,...change}));
  const next = pool.defer({...image,id:4});
  const last = pool.defer({...image,resourceType:'font',id:5,url:image.url+'?font'});
  assert(next instanceof Promise && last instanceof Promise);
  assert.equal(pool.count,2);
  pool.finish(1);
  await next;
  page.awaitingCommit = true;
  pool.finish(2);
  assert(!pool.defer({...image,id:6}));
  page.awaitingCommit = false;
  page.documentId = 'new';
  assert(!pool.defer({...image,id:7}));
  t.mock.timers.tick(699);
  assert.equal(page.assets,pool);
  t.mock.timers.tick(1);
  assert.equal(page.assets,null);
  await last;
});

test('a font can pass a backlog of images but never starve the oldest one or increase concurrency', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const {page,args,read} = departingPage();
  args.guard.expected_scroll = 500;
  const pool = assetBudget(page,args);
  pool.commit();
  const send = (id,resourceType = 'image') => pool.defer({...read,resourceType,id,url:read.url+'?id='+id});
  for (const id of [1,2,3]) assert(!send(id));
  const starts = [];
  const pending = [4,5,6,7,8].map(id => send(id,[6,7].includes(id) ? 'font' : 'image').then(()=>starts.push(id)));
  await Promise.resolve();
  assert.deepEqual(starts,[]);
  for (const id of [1,2,3]) {
    pool.finish(id);
    await Promise.resolve();
    assert.equal(starts.length,id);
  }
  assert.deepEqual(starts,[6,4,7]);
  assert.equal(pool.fontPromotions,2);
  t.mock.timers.tick(700);
  await Promise.all(pending);
  assert.deepEqual(starts,[6,4,7,5,8]);
  assert.equal(page.assets,null);
});

test('multiplexed transport frees the visual queue only for the current guarded source',async()=>{
  const {page,args,read} = departingPage();
  args.guard.expected_scroll = 240;
  const pool = assetBudget(page,args);
  pool.commit();
  const image = i => ({...read,id:i,resourceType:'image',url:read.url+'?id='+i});
  for (let i=0;i<3;i++) assert(!pool.defer(image(i)));
  const pending = pool.defer(image(3));
  assert(pending instanceof Promise);
  noteTransport(page,{multiplexed:false});
  assert.equal(page.assets,pool);
  noteTransport(page,{multiplexed:true});
  assert.equal(page.assets,null);
  await pending;
  assert(!assetBudget(page,args));
  assert(assetBudget(page,{...args,guard:{...args.guard,url:'https://other.example.org/'}}));
  page.documentId = 'replacement';
  assert(assetBudget(page,args));
  noteTransport(page,{multiplexed:true});
  noteTransport(page,{multiplexed:false});
  assert(assetBudget(page,args));
});

test('cross-page visual scheduling does not delay a repeated URL or store it in plain text',async()=>{
  const {page,args,read} = departingPage();
  args.guard.expected_scroll = 240;
  const request = id=>({...read,resourceType:'image',url:read.url+'?id='+id,id});
  const first = assetBudget(page,args);
  first.commit();
  for (let i=1;i<=3;i++) assert(!first.defer(request(i)));
  const held = first.defer(request(4));
  assert(held instanceof Promise);
  first.release();
  await held;
  page.documentId = 'another';
  const next = assetBudget(page,args);
  next.commit();
  try {
    for (let i=5;i<=7;i++) assert(!next.defer(request(i)));
    assert(!next.defer({...request(4),id:8}));
    assert(next.defer(request(9)) instanceof Promise);
    assert.equal(next.count,1);
    assert.equal(page.scheduledAssets.size,8);
    for (const key of page.scheduledAssets) assert.match(key,/^[a-f0-9]{64}$/);
    for(let i=10;i<=300;i++) next.defer(request(i));
    assert.equal(page.scheduledAssets.size,256);
    assert.equal(next.count,128);
  } finally {next.release();}
});

test('queued images can yield only to the confirmed outgoing navigation and always drain',async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  for (const exit of ['success','timeout','failed','unknown','finished']) {
    const {page,args,read,contents,start} = departingPage();
    args.guard.expected_scroll = 400;
    args.guard.href = read.url;
    const assets = assetBudget(page,args);
    assets.commit();
    const image = {...read,resourceType:'image'};
    for (let id=1;id<=3;id++) assets.defer({...image,id,url:image.url+'?id='+id});
    t.mock.timers.tick(1200); // an isolated preload must not exhaust the queue budget
    const held = assets.defer({...image,id:4});
    const priority = prioritizeLink(page,args);
    contents.isLoadingMainFrame = () => true;
    start();
    page.mainRead = {url:read.url,allowed:exit!=='unknown',finished:exit==='finished'};
    t.mock.timers.tick(700);
    if (!['unknown','finished'].includes(exit)) {
      assert.equal(page.assets,assets);
      if (exit==='success') contents.emit('dom-ready');
      else if (exit==='failed') contents.emit('did-fail-load');
      else {
        t.mock.timers.tick(2299);
        assert.equal(page.assets,assets);
        t.mock.timers.tick(1);
      }
    }
    assert.equal(page.assets,null);
    await held;
    priority.release();
    assert.equal(contents.eventNames().length,0);
  }
});

test('passive navigation wait accepts only the original live GET and a matching committed document', async () => {
  for (const exit of ['done','back','forward','script','timeout','idle','redirect','replacement','blocked',
      'post','login','foreign','mismatch','wrongAction','channel','closed','profile','manual','takenOver',
      'failed','busy','finished','stale','second','untrusted','detached','wrongTitlePage']) {
    const {page, contents, args} = departingPage();
    const url = exit === 'login' ? 'https://example.org/login' :
      exit === 'foreign' ? 'https://example.net/doc' : 'https://example.org/detail';
    const effect = {linkURL:url};
    args.guard.href = url;
    if (exit === 'back' || exit === 'forward') {
      args.action = exit;
      args.guard = {kind:'history',url:args.guard.url,visit:{url}};
      effect.destination = url;
    }
    Object.assign(page,{documentNumber:5, awaitingCommit:true, loadingDocument:true,
      mainRead:{id:4,url,sequence:10,allowed:true}});
    contents.isLoadingMainFrame = () => exit !== 'idle';
    if (exit === 'post') page.mainRead = null;
    if (exit === 'blocked') page.mainRead.allowed = false;
    if (exit === 'stale') page.mainRead.sequence++;
    if (exit === 'mismatch') args.guard.href += '2';
    if (exit === 'channel') args.channel = 'private';
    if (exit === 'wrongAction') args.action = 'press';
    if (exit === 'untrusted') args.screenshot_mode = 'auto';
    if (exit === 'finished') page.mainRead.finished = true;
    function commit() {
      page.documentNumber++;
      page.documentId = 'next';
      page.awaitingCommit = false;
      contents.getURL = () => url;
      contents.emit('did-navigate');
    }
    if (exit === 'script' || exit === 'busy') {
      commit();
      page.mainRead.finished = true;
      page.scriptRequests = new Set(exit === 'script' ? [3] : []);
    }
    const waiting = awaitNavigation(page,args,effect,{number:5,sequence:9},exit==='timeout'?5:100);
    if (['takenOver','closed','profile','manual'].includes(exit)) page[exit] = true;
    if (exit === 'detached') contents.isDestroyed = () => true;
    if (exit === 'replacement') page.mainRead = {...page.mainRead};
    if (exit === 'redirect') page.mainRead = null;
    if (exit !== 'timeout') {
      if (page.awaitingCommit) commit();
      if (exit === 'failed') page.httpStatus = 500;
      if (exit === 'second') page.documentNumber++;
      if (exit === 'wrongTitlePage') contents.getURL = () => url + '-other';
      page.loadingDocument = false;
      contents.emit('dom-ready');
    }
    assert.equal(await waiting,['done','back','forward','script'].includes(exit),exit);
    assert.equal(contents.eventNames().length,0);
  }
});

test('fragment navigation accepts a network URL with or without the fragment but not a different target', async () => {
  for (const mode of ['full','stripped','other','same-document','wrong-location','query','redirect']) {
    const {page,contents,args,start} = departingPage();
    const source = args.guard.url;
    const base = mode === 'same-document' ? source : 'https://example.org/article?view=full';
    const dest = base+'#guide';
    args.guard.href = dest;
    const read = {id:1,allowed:true,sequence:2,url:mode === 'stripped' ? base : mode === 'other' ? base+'#other' :
      mode === 'query' ? 'https://example.org/article?view=short#guide' : dest};
    const priority = prioritizeLink(page,args);
    contents.isLoadingMainFrame = () => true;
    start({url:dest});
    Object.assign(page,{documentNumber:3,loadingDocument:true,mainRead:read});
    assert.equal(priority.waitingForDestination(),!['other','query','same-document'].includes(mode),mode);
    Object.assign(page,{documentNumber:4,documentId:'new',awaitingCommit:false,scriptRequests:new Set([2])});
    read.finished = true;
    contents.getURL = () => mode === 'wrong-location' ? base+'#wrong' : dest;
    const result = awaitNavigation(page,args,{linkURL:dest},{number:3,sequence:1},200);
    if (mode === 'redirect') page.mainRead = null;
    page.loadingDocument = false;
    contents.emit('dom-ready');
    assert.equal(await result,['full','stripped'].includes(mode),mode);
    priority.release();
    assert.deepEqual(contents.eventNames(),[]);
  }
});

test('only concurrent reads from the outgoing public main frame can yield to a link', async () => {
  const {page, args, read, start, contents} = departingPage();
  for (const arg of [{action:'press'}, {guard:{kind:'submit', url:args.guard.url}}, {screenshot_mode:'auto'},
      {channel:'x'}, {public_read_fallback:true}])
    assert.equal(prioritizeLink(page,{...args,...arg}), undefined);
  for (const change of [{profile:'account'}, {manual:true}, {takenOver:true}, {httpStatus:403}, {loadingDocument:true}])
    assert.equal(prioritizeLink({...page,...change},args), undefined);
  const p = prioritizeLink(page,args);
  try {
    assert(!p.defer(read));
    start();
    for (const change of [{method:'POST'}, {resourceType:'mainFrame'}, {resourceType:'script'}, {frame:null},
        {frame:{url:read.referrer}}, {referrer:''}, {url:'https://elsewhere.example.org/item'}])
      assert(!p.defer({...read,...change}));
    page.dataRequests.clear();
    assert(!p.defer(read));
    page.dataRequests = new Set([1,2]);
    const first = p.defer(read);
    assert(first instanceof Promise);
    assert.equal(p.defer(read), first);
    assert.equal(p.count,2);
    page.documentId = 'new';
    assert(!p.defer(read));
    contents.emit('dom-ready');
    await first;
    assert.equal(contents.eventNames().length,0);
    assert.equal(page.linkPriority,null);
  } finally { p.release(); }
});

test('slow navigation protects a burst of reads only while waiting for the same main frame', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  for (const state of ['slow','loaded','cancel','one','mainIdle','changed','url','destroyed','manual','takenOver','closed','profile','committed']) {
    const {page,args,contents,read,start} = departingPage();
    const priority = prioritizeLink(page,args);
    start();
    contents.isLoadingMainFrame = () => state !== 'mainIdle';
    const held = priority.defer(read);
    if (state !== 'one') assert.equal(priority.defer(read), held);
    t.mock.timers.tick(2999);
    assert.equal(page.linkPriority,priority);
    if (['closed','manual','takenOver','profile'].includes(state)) page[state] = true;
    if (state === 'url') contents.getURL = () => 'https://example.org/different';
    if (state === 'changed') page.documentId = 'replaced';
    if (state === 'destroyed') contents.isDestroyed = () => true;
    if (state === 'committed') page.awaitingCommit = false;
    t.mock.timers.tick(1);
    if (['slow','loaded','cancel'].includes(state)) {
      assert.equal(page.linkPriority,priority,state);
      if (state === 'loaded') contents.emit('dom-ready');
      else if (state === 'cancel') priority.release();
      else {
        t.mock.timers.tick(4999);
        assert.equal(page.linkPriority,priority);
        t.mock.timers.tick(1);
      }
    }
    assert.equal(page.linkPriority,null,state);
    assert.equal(contents.eventNames().length,0,state);
    await held;
  }
});

test('redirection, failed load, closure and cancellation release pending reads', async () => {
  for (const event of ['redirect','did-stop-loading','did-fail-load','destroyed','cancel']) {
    const {page, args, read, start, contents} = departingPage();
    const p = prioritizeLink(page,args);
    start();
    const pending = p.defer(read);
    if (event === 'redirect') start({url:'https://another.example/'});
    else if (event === 'cancel') p.release();
    else contents.emit(event);
    assert.equal(page.linkPriority,null);
    assert.equal(contents.eventNames().length,0);
    await pending;
  }
  for (const change of [{url:'https://another.example/'},{url:'https://example.org/login'},{isSameDocument:true}]) {
    const {page,args,start} = departingPage();
    prioritizeLink(page,args);
    start(change);
    assert.equal(page.linkPriority,null);
  }
});

test('a large backlog stays paused only for a live authorized navigation to the exact destination', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  for (const reason of ['live','committed','changed','finished','blocked','unknown','untracked','takeover','small']) {
    const {page,args,read,start,contents} = departingPage();
    args.guard.href = read.url;
    const p = prioritizeLink(page,args);
    start();
    contents.isLoadingMainFrame = () => true;
    if (reason !== 'untracked') page.mainRead = {allowed:reason!=='blocked', url:read.url,finished:reason==='finished'};
    const reads = Array.from({length:reason==='small'?7:14},()=>p.defer(read));
    t.mock.timers.tick(3000);
    if (reason === 'changed') page.mainRead.url += 'other';
    if (reason === 'unknown') page.mainRead = null;
    if (reason === 'takeover') page.takenOver = true;
    t.mock.timers.tick(5000);
    if (reason === 'live' || reason === 'committed') {
      assert.equal(page.linkPriority,p);
      if (reason === 'committed') contents.emit('dom-ready');
      else {
        t.mock.timers.tick(7999);
        assert.equal(page.linkPriority,p);
        t.mock.timers.tick(1);
      }
    }
    assert.equal(page.linkPriority,null,reason);
    await Promise.all(reads);
    assert.deepEqual(contents.eventNames(),[]);
  }
});

test('login prompt waits for explicit return and verifies the original URL in the same page', async () => {
  const browser = new DesktopBrowser({});
  const key = require('node:crypto').createHash('sha256').update('owner:login-test').digest('hex');
  const page = { session: 'login-test', results:new Map(), tail:Promise.resolve(), window:{isDestroyed:()=>false} };
  browser.pages.set(key, page);
  const visits = [];
  const url = 'https://example.com/protected';
  browser.action = async (actualPage, args, verify) => {
    assert.equal(actualPage, page);
    visits.push([args.url, verify]);
    return verify ? {url, text:'protected content'} :
      {login_required:true, login_page:'https://example.com/login', error:'browser_login_required'};
  };
  try {
    let prompted;
    const prompt = new Promise(resolve => { prompted = resolve; });
    const run = browser.execute({owner:'owner', call_id:'request', args:{session:page.session, action:'open', url}}, prompted);
    assert.deepEqual(await prompt, {login_wait:true, site:'example.com'});
    await browser.control(page.session, 'takeover');
    await browser.control(page.session, 'release');
    assert.equal(visits.length, 1);
    assert.deepEqual(await browser.execute({owner:'owner', call_id:'other', args:{session:page.session, action:'observe'}}), {error:'browser_login_pending'});
    await browser.control(page.session, 'takeover');
    await browser.control(page.session, 'return_login');
    assert.equal((await run).text, 'protected content');
    assert.deepEqual(visits, [[url, undefined], [url, url]]);
    let secondPrompt;
    const second = new Promise(resolve => { secondPrompt = resolve; });
    const cancelled = browser.execute({owner:'owner', call_id:'cancelled', args:{session:page.session, action:'open', url}}, secondPrompt);
    await second;
    await browser.control(page.session, 'cancel_login');
    assert.deepEqual(await cancelled, {error:'browser_login_cancelled'});
    assert.throws(() => browser.control(page.session, 'return_login'), /browser_login_not_pending/);
    assert.equal(visits.length, 3);
  } finally { require('node:fs').rmSync(browser.root, {recursive:true, force:true}); }
});

test('browser menu anchors to its toolbar button at renderer zoom', async () => {
  let popup;
  const browser = new DesktopBrowser({ Menu: { buildFromTemplate: () => ({ popup(options) { popup = options; options.callback(); } }) } });
  const host = { webContents: { getZoomFactor: () => 1.25 }, getContentBounds: () => ({ width: 800, height: 600 }) };
  browser.pages.set('menu', { session: 'menu', closed: false, takenOver: true, view: {}, history: [], downloads: [], contents: {
    getURL: () => 'about:blank', getTitle: () => '', isLoading: () => false, getZoomFactor: () => 1,
    navigationHistory: { canGoBack: () => false, canGoForward: () => false },
  } });
  try {
    await browser.panel('menu', host, { action: 'menu', bounds: { x: 400, y: 120 } });
    assert.equal(popup.x, 500);
    assert.equal(popup.y, 150);
    await browser.panel('menu', host, { action: 'menu', bounds: { x: 1000, y: -10 } });
    assert.equal(popup.x, 800);
    assert.equal(popup.y, 0);
  } finally { browser.pages.clear(); require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('desktop browser denies local, metadata, non-web and encoded IP destinations', async () => {
  for (const url of ['file:///etc/passwd', 'http://localhost', 'http://127.1', 'http://2130706433', 'http://[::1]', 'http://169.254.169.254', 'https://user:secret@example.com']) {
    await assert.rejects(allowedURL(url));
  }
  for (const ip of ['10.1.2.3', '172.16.1.1', '192.168.1.2', '100.64.1.2', '::ffff:127.0.0.1', '2001:db8::1', '2001:2::1', '3fff::1']) assert.equal(publicAddress(ip), false);
  assert.equal(publicAddress('8.8.8.8'), true);
  assert.equal(publicAddress('2606:4700:4700::1111'), true);
});

test('a page can share pending resource lookups but never a settled answer or URL authorization', async t => {
  const pending = new Map();
  const waiters = [];
  t.mock.method(require('node:dns').promises, 'lookup', () => new Promise(resolve => waiters.push(resolve)));
  const resource = url => allowedURL(url, undefined, pending);
  const first = resource('https://example.org/style.css');
  const second = resource('https://example.org/script.js');
  const separate = allowedURL('https://example.org/', undefined, new Map());
  assert.equal(waiters.length, 2);
  await assert.rejects(resource('https://user@example.org/script.js'), /browser_url_blocked/);
  waiters[0]([{address:'8.8.8.8'}]);
  waiters[1]([{address:'127.0.0.1'}]);
  await assert.rejects(separate, /browser_url_blocked/);
  assert.deepEqual(await Promise.all([first, second]), ['https://example.org/style.css', 'https://example.org/script.js']);
  assert.equal(pending.size, 0);
  const later = resource('https://example.org/style.css');
  assert.equal(waiters.length, 3);
  waiters[2]([{address:'8.8.8.8'}, {address:'127.0.0.1'}]);
  await assert.rejects(later, /browser_url_blocked/);
  assert.equal(pending.size, 0);
});

test('a failed shared resource lookup is discarded without passing the request through', async t => {
  const pending = new Map();
  const dns = t.mock.method(require('node:dns').promises, 'lookup', async () => { throw new Error('lookup_failed'); });
  const check = () => allowedURL('https://example.org/', undefined, pending);
  const calls = [check(), check()];
  await Promise.all(calls.map(call => assert.rejects(call, /lookup_failed/)));
  assert.equal(dns.mock.callCount(), 1);
  assert.equal(pending.size, 0);
  await assert.rejects(check(), /lookup_failed/);
  assert.equal(dns.mock.callCount(), 2);
});

test('manual Bing can delegate a synthetic DNS answer only to an existing proxy without direct fallback', async t => {
  let addresses = ['28.0.0.87', '2001:2::34'];
  t.mock.method(require('node:dns').promises, 'lookup', async () => addresses.map(address => ({ address })));
  const home = 'https://www.bing.com/';
  let route = 'PROXY 127.0.0.1:7897';
  const manual = { resolveProxy: async () => route };
  assert.equal(await allowedURL(home, manual), home);
  await assert.rejects(allowedURL(home), /browser_url_blocked/);
  addresses = ['198.18.0.2', '2001:2::2'];
  assert.equal(await allowedURL('https://r.bing.com/a.css', manual), 'https://r.bing.com/a.css');
  for (const url of ['https://www.bing.com.example.org/', 'https://example.com/', 'http://www.bing.com/', 'https://www.bing.com:8080/',
    'https://user@www.bing.com/', 'https://198.18.0.1', 'https://[2001:2::1]']) {
    await assert.rejects(allowedURL(url, manual), /browser_url_blocked/);
  }
  for (route of ['DIRECT', 'PROXY 127.0.0.1:7897; DIRECT', 'PROXY remote.example:7777', '']) {
    await assert.rejects(allowedURL(home, manual), /browser_url_blocked/);
  }
  route = 'PROXY 127.0.0.1:7897';
  for (const address of ['127.0.0.1', '169.254.169.254', '10.0.0.1', '::1', '2001:db8::1']) {
    addresses = ['198.18.0.1', address];
    await assert.rejects(allowedURL(home, manual), /browser_url_blocked/);
  }
});

test('manual navigation errors persist across polling, stay with their tab and retry the requested page', async () => {
  const browser = new DesktopBrowser({});
  const url = 'https://www.bing.com/';
  let current = 'about:blank';
  const contents = { getURL: () => current, getTitle: () => current, isLoading: () => false, getZoomFactor: () => 1,
    navigationHistory: { canGoBack: () => false, canGoForward: () => false } };
  for (const session of ['first', 'second']) browser.pages.set(session, {
    session, contents, manual: true, view: {}, takenOver: true, history: [], downloads: [], navigationError: '',
  });
  let fail = true;
  browser.navigate = async (_wc, target) => {
    assert.equal(target, url);
    if (fail) throw new Error('browser_url_blocked');
    current = target;
  };
  const call = (action, session = 'first') => browser.panel(session, {}, { action, url: action === 'navigate' ? url : undefined });
  try {
    const state = await call('navigate');
    assert.equal(state.url, '');
    assert.equal(state.title, '');
    assert.equal(state.loading, false);
    assert.equal((await call('state')).error, 'browser_url_blocked');
    assert.equal((await call('state')).failedURL, url);
    assert.equal((await call('state', 'second')).error, '');
    fail = false;
    assert.equal((await call('reload')).url, url);
    assert.equal((await call('state')).error, '');
    assert.equal((await call('state')).failedURL, '');
  } finally { browser.pages.clear(); require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('target blank links request a new browser sidebar', () => {
  const browser = new DesktopBrowser({});
  const sent = [];
  const page = { host: { isDestroyed: () => false, webContents: { send: (...args) => sent.push(args) } } };
  try {
    assert.deepEqual(browser.openInNewPage(page, 'https://www.baidu.com/link?url=result'), { action: 'deny' });
    assert.deepEqual(sent, [['desktop:browser-new-tab', 'https://www.baidu.com/link?url=result']]);
  } finally { require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('private browser socket accepts one fresh proof, rejects bad and replayed proofs', {timeout: 5000}, async () => {
  const crypto = require('node:crypto');
  const browser = new DesktopBrowser({});
  let executed = 0, captured;
  browser.execute = async () => { executed++; return {accepted:true}; };
  await browser.start();
  async function invoke(build) {
    const socket = net.connect(browser.socket);
    const lines = require('node:readline').createInterface({input:socket})[Symbol.asyncIterator]();
    try {
      const {value:nonce} = await lines.next();
      socket.write(JSON.stringify(build(nonce)) + '\n');
      return JSON.parse((await lines.next()).value);
    } finally { socket.destroy(); }
  }
  try {
    assert.equal((await invoke(() => ({token:'wrong'}))).error, 'unauthorized');
    assert.equal(executed, 0);
    const allowed = await invoke(nonce => {
      const body = JSON.stringify({request_id:'f'.repeat(32), args:{action:'open'}});
      const proof = crypto.createHmac('sha256', Buffer.from(browser.secret, 'hex')).update(nonce+':'+body).digest('hex');
      captured = {body, proof};
      return captured;
    });
    assert.equal(allowed.accepted, true);
    assert.equal((await invoke(() => captured)).error, 'unauthorized');
    assert.equal(executed, 1);
  } finally { await browser.stop(); }
});

test('browser session cannot be selected across owners or replay an input', async () => {
  const browser = new DesktopBrowser({});
  const page = { closed: false, window: { isDestroyed: () => false }, results: new Map(), tail: Promise.resolve() };
  const crypto = require('node:crypto');
  const key = crypto.createHash('sha256').update('owner:session').digest('hex');
  browser.pages.set(key, page);
  let inputs = 0; browser.action = async () => { inputs++; return { text: 'result' }; };
  const request = { owner: 'owner', call_id: 'call', args: { session: 'session', action: 'fill' } };
  try {
    assert.deepEqual(await browser.execute(request), { text: 'result' });
    assert.deepEqual(await browser.execute(request), { text: 'result' });
    assert.equal(inputs, 1);
    await assert.rejects(browser.execute({ ...request, owner: 'other' }), /browser_session_missing/);
    await assert.rejects(browser.execute({ ...request, args: { ...request.args, session: '../escape' } }), /invalid_browser_scope/);
  } finally { browser.pages.clear(); require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('parallel public cleanup protects a user takeover even while it is queued', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => require('node:fs').rmSync(browser.root, {recursive:true,force:true}));
  const hash = session => require('node:crypto').createHash('sha256').update('owner:'+session).digest('hex');
  let start,release;
  const entered = new Promise(done => {start = done;});
  const finish = new Promise(done => {release = done;});
  const actions = [];
  browser.action = async (_page,args) => {
    actions.push(args.action); start(); await finish; return {};
  };
  const page = {session:'first', parallelPublic:true, closed:false, takenOver:false,
    window:{isDestroyed:()=>false,destroy:()=>assert.fail('destroyed user page')}, results:new Map(),tail:Promise.resolve()};
  const other = {...page,session:'second',results:new Map()};
  browser.pages.set(hash('first'), page);
  browser.pages.set(hash('second'), other);
  const close = () => browser.execute({owner:'owner',call_id:'cleanup',args:{
    action:'close',session:'first',close_parallel:true}});
  const abort = new AbortController();
  const action = browser.execute({owner:'owner',call_id:'first',args:{
    action:'scroll',delta_y:23,session:'first',parallel_public:true}}, undefined, abort.signal);
  await entered;
  const queued = close();
  const take = browser.control('first','takeover');
  abort.abort();
  release();
  await action;
  assert.equal((await queued).error,'browser_human_control_active');
  assert.equal((await take).control_mode,'human');
  assert.equal((await close()).error,'browser_human_control_active');
  assert.deepEqual(actions,['scroll']);
  assert.equal(browser.pages.size,2);
  assert.equal(other.takenOver,false);
});

test('parallel session abort removes only the owned hidden page and blocks a late input', async t => {
  const browser = new DesktopBrowser({});
  t.after(() => require('node:fs').rmSync(browser.root, {recursive:true,force:true}));
  const hash = session => require('node:crypto').createHash('sha256').update('scope:'+session).digest('hex');
  let destroyed = 0;
  const page = {session:'one',parallelPublic:true,closed:false,window:{
    isDestroyed:()=>false,destroy:()=>{destroyed++;}},results:new Map(),tail:Promise.resolve()};
  const other = {...page,session:'two',parallelPublic:false};
  browser.pages.set(hash('one'), page);
  browser.pages.set(hash('two'), other);
  browser.action = async () => assert.fail('unexpected input');
  const cancel = new AbortController();
  const request = {owner:'scope',call_id:'call',args:{action:'scroll',session:'one',parallel_public:true}};
  const next = browser.execute(request, undefined, cancel.signal);
  cancel.abort();
  assert.equal((await next).error,'browser_session_closed');
  assert.equal(destroyed,1);
  assert.equal(browser.pages.size,1);
  const close = session => browser.execute({owner:'scope',call_id:'close',args:{session,action:'close',close_parallel:true}});
  assert.equal((await close('one')).closed,true);
  assert.equal((await close('two')).error,'browser_human_control_active');
  assert.equal(other.closed,false);
});

test('desktop browser serializes sidebar takeover and accepts input only while controlled', async () => {
  const browser = new DesktopBrowser({});
  const calls = [];
  browser.action = async () => ({});
  const window = {
    isDestroyed: () => false,
    webContents: {
      sendInputEvent: event => calls.push(event.type),
      insertText: text => calls.push(`text:${text}`),
    },
  };
  let finishAction;
  const activeAction = new Promise(resolve => { finishAction = resolve; });
  const page = { session: 'session-1', closed: false, takenOver: false, revision: 1, context: {}, tail: activeAction, window };
  browser.pages.set('page', page);
  try {
    const takeover = browser.control('session-1', 'takeover');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(page.takenOver, false);
    finishAction();
    assert.deepEqual(await takeover, { success: true, control_mode: 'human' });
    assert.equal(page.takenOver, true);
    assert.deepEqual(await browser.input('session-1', { action: 'click', x: 12, y: 24 }), { success: true });
    assert.deepEqual(await browser.input('session-1', { action: 'text', text: 'python' }), { success: true });
    assert.deepEqual(await browser.control('session-1', 'release'), { success: true, control_mode: 'agent' });
    assert.equal(page.takenOver, false);
    await assert.rejects(browser.input('session-1', { action: 'key', key: 'Enter' }), /browser_human_control_required/);
    assert.equal(page.revision, 2);
    assert.equal(page.context, null);
    assert.deepEqual(calls, ['mouseDown', 'mouseUp', 'text:python']);
  } finally {
    browser.pages.clear(); require('node:fs').rmSync(browser.root, { recursive: true, force: true });
  }
});

test('native panel converts renderer zoom, clamps bounds and skips unchanged native updates', async () => {
  const browser = new DesktopBrowser({});
  let bounds = { x: 0, y: 0, width: 1, height: 1 };
  let boundsReads = 0, resizes = 0, visibilityWrites = 0, visible = false;
  const host = { isDestroyed: () => false, webContents: { getZoomFactor: () => 1.25 }, getContentSize: () => [800, 600], contentView: { addChildView() {}, removeChildView() {} } };
  const page = { session: 'test', closed: false, takenOver: true, host, fitWidth: false, history: [], downloads: [], contents: { getURL: () => '', getTitle: () => '', isLoading: () => false, getZoomFactor: () => 1, navigationHistory: { canGoBack: () => false, canGoForward: () => false } }, view: {
    getBounds() { boundsReads++; return bounds; },
    setBounds(next) { bounds = next; resizes++; },
    getVisible: () => visible,
    setVisible(value) { visible = value; visibilityWrites++; },
  } };
  browser.pages.set('test', page);
  try {
    const command = { action: 'attach', bounds: { x: 40, y: 80, width: 800, height: 600 } };
    const attached = await browser.panel('test', host, command);
    assert.equal(attached.attached, true);
    assert.deepEqual(bounds, { x: 50, y: 100, width: 750, height: 500 });
    await browser.panel('test', host, command);
    assert.equal(resizes, 1);
    assert.equal(boundsReads, 2);
    assert.equal(visibilityWrites, 1);
    assert.equal(visible, true);
    await assert.rejects(browser.panel('test', host, { action: 'zoom', factor: Infinity }), /invalid_browser_zoom/);
    page.takenOver = false;
    await browser.panel('test', host, { action: 'state' });
    const detached = await browser.panel('test', host, { action: 'detach' });
    assert.equal(detached.attached, false);
    await assert.rejects(browser.panel('test', host, command), /browser_human_control_required/);
  } finally { browser.pages.clear(); require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('agent browser action waits for human release before continuing', async () => {
  const browser = new DesktopBrowser({});
  let navigated = false;
  const page = { session: 'session-1', closed: false, takenOver: true, revision: 0, context: {},
    agentControl: null, resumeAgent: null, contents: { isLoading: () => false, getURL: () => 'https://example.com', getTitle: () => 'Example' },
    window: { isDestroyed: () => false } };
  page.agentControl = new Promise(resolve => { page.resumeAgent = resolve; });
  browser.navigate = async () => { navigated = true; };
  browser.evaluate = async () => ({ headings: [], text: '', elements: [] });
  browser.command = async () => ({ data: '' });
  browser.pages.set('page', page);
  try {
    const action = browser.action(page, { action: 'navigate', url: 'https://example.com' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(navigated, false);
    await browser.control('session-1', 'release');
    await action;
    assert.equal(navigated, true);
  } finally { browser.pages.clear(); require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('versioned refs work without a duplicate revision argument but stale refs still fail', async () => {
  const browser = new DesktopBrowser({});
  const page = { revision: 7, takenOver: false, contents: {} };
  browser.evaluate = async () => { throw new Error('reached_target_validation'); };
  try {
    await assert.rejects(browser.action(page, { action: 'click', ref: 'r7-e12' }), /reached_target_validation/);
    await assert.rejects(browser.action(page, { action: 'click', ref: 'r6-e12' }), /stale_ref/);
    await assert.rejects(browser.action(page, { action: 'click', ref: 'r7-e12', page_revision: 6 }), /stale_ref/);
    await assert.rejects(browser.action(page, { action: 'click', ref: 'e12' }), /stale_ref/);
  } finally { require('node:fs').rmSync(browser.root, { recursive: true, force: true }); }
});

test('hidden browser delivers Enter only to the validated renderer, without native window focus', async () => {
  const browser = new DesktopBrowser({});
  const page = {
    revision: 2, takenOver: false,
    contents: {
      isLoading: () => false, getURL: () => 'https://example.com/', getTitle: () => 'Search',
      sendInputEvent: () => assert.fail('Enter must not require a focused window'),
    },
  };
  const delivered = [];
  let risk = '';
  browser.evaluate = async (_page, expression) => {
    assert.equal(_page, page);
    if (expression.includes('human_review_required')) return risk ? {error:risk} : {};
    if (expression.includes('globalThis.tcodeRefs=new Map')) return { headings: [], text: 'Search', elements: [] };
    assert.match(expression, /el\.focus\(\)/);
    return undefined;
  };
  browser.command = async (target, method, payload) => {
    assert.equal(target, page);
    if (method === 'Page.captureScreenshot') return {data: ''};
    assert.equal(method, 'Input.dispatchKeyEvent');
    delivered.push(payload);
    return {};
  };
  try {
    risk = 'human_review_required';
    await assert.rejects(browser.action(page, {action:'press', ref:'r2-e0', key:'Enter'}), /human_review_required/);
    risk = '';
    await assert.rejects(browser.action(page, {action:'press', ref:'r1-e0', key:'Return'}), /stale_ref/);
    assert.equal(delivered.length, 0);
    for (const key of ['Enter', 'Return']) {
      await browser.action(page, {action:'press', ref:'r' + page.revision + '-e0', key});
      assert.deepEqual(delivered.splice(0), [
        {type:'keyDown', key:'Enter', code:'Enter', windowsVirtualKeyCode:13, text:'\r'},
        {type:'keyUp', key:'Enter', code:'Enter', windowsVirtualKeyCode:13},
      ]);
    }
  } finally { require('node:fs').rmSync(browser.root, {recursive:true, force:true}); }
});
