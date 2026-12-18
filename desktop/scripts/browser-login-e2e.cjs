// Real Electron renderer with deterministic HTTPS responses; no live credentials.
const assert = require('node:assert/strict');
const {app, BrowserWindow, WebContentsView, session, background} = require('./test-electron.cjs');
const {DesktopBrowser} = require('../browser.cjs');
app.commandLine.appendSwitch('disable-background-networking');
app.on('window-all-closed', () => {}); // Keep the fixture alive between isolated phases.

app.whenReady().then(async () => {
  const browser = new DesktopBrowser({BrowserWindow, WebContentsView, session, background});
  const deadline = setTimeout(() => app.exit(1), 25000);
  // IP literal avoids DNS; all requests in this renderer are intercepted below.
  const origin = 'https://93.184.216.34';
  const original = browser.create.bind(browser);
  let content = 'Access denied';
  let visits = 0;
  const pendingAssets = [];
  const intercepted = new WeakSet();
  browser.create = async (...args) => {
    const page = await original(...args);
    const partition = page.contents.session;
    if (intercepted.has(partition)) return page;
    intercepted.add(partition);
    partition.protocol.handle('https', async request => {
      if (request.url === 'https://www.bing.com/search?q=fixture') {
        const wrapped = Buffer.from(origin + '/organic').toString('base64url');
        return new Response(`<ul id="b_results"><li class="b_ad"><h2><a href="${origin}/ad">Advert</a></h2></li>
          <li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1${wrapped}">Official documentation</a></h2></li></ul>`,
          {headers:{'content-type':'text/html'}});
      }
      if (request.url === 'https://duckduckgo.com/?q=fixture') return new Response(
        '<p>Verify that you are human</p>', {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/rendered') return new Response(
        '<main></main><script>document.querySelector("main").textContent="Rendered public content"</script>',
        {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/challenge') return new Response(
        '<p>Verify that you are human</p>', {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/subscription') return new Response(
        '<aside data-paywall>Subscribe to continue</aside>', {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/sign-required') return new Response(
        '<form><input type=password></form>', {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/http-denial') return new Response(
        'Denied', {status:403, headers:{'content-type':'text/html'}});
      if (request.url === origin + '/login') return new Response('<input type="password">', {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/blank') return new Response('<html></html>', {headers:{'content-type':'text/html'}});
      if (request.url === origin + '/slow.png') return new Promise(resolve => pendingAssets.push(resolve));
      if (request.url !== origin + '/protected') return new Response('', {status:404});
      visits++;
      if (!(await partition.cookies.get({url:origin, name:'test-access'})).length) {
        return Response.redirect(origin + '/login');
      }
      return new Response(`<main><h1>${content}</h1></main><img src="/slow.png">`, {headers:{'content-type':'text/html'}});
    });
    return page;
  };
  try {
    const dns = require('node:dns').promises;
    const realLookup = dns.lookup;
    dns.lookup = (host, ...args) => ['www.bing.com','duckduckgo.com'].includes(host)
      ? Promise.resolve([{address:'93.184.216.34', family:4}]) : realLookup(host, ...args);
    try {
      for (const [engine, url] of [['bing','https://www.bing.com/search?q=fixture'],
                                   ['duckduckgo','https://duckduckgo.com/?q=fixture']]) {
        const result = await browser.execute({owner:'fixture',call_id:engine,args:{
          session:engine, action:'open', url, public_read_fallback:true, public_search_engine:engine,
        }}, () => { throw new Error('search fallback must not ask for login'); });
        if (engine === 'bing') assert.deepEqual(result.public_search_results,
          [{url:origin+'/organic',title:'Official documentation'}]);
        else assert.deepEqual(result, {error:'browser_public_access_restricted'});
        assert.equal(browser.pages.size, 0);
      }
    } finally { dns.lookup = realLookup; }
    for (const name of ['rendered', 'challenge', 'subscription', 'sign-required', 'http-denial']) {
      let prompts = 0;
      const result = await browser.execute({owner:'fixture',call_id:name,args:{
        session:name, action:'open', url:origin + '/' + name, public_read_fallback:true,
      }}, () => { prompts++; });
      assert.equal(prompts, 0);
      assert.equal(browser.pages.size, 0, 'temporary renderer must be disposed');
      if (name === 'rendered') assert.equal(result.text, 'Rendered public content');
      else assert.deepEqual(result, {error:'browser_public_access_restricted'});
    }
    for (const [call, pageText] of [['bad', 'Access denied'], ['good', 'Protected fixture item']]) {
      content = pageText;
      let prompted;
      const login = new Promise(resolve => { prompted = resolve; });
      const run = browser.execute({owner:'fixture',call_id:call,args:{
        session:call, action:'open', url:origin + '/protected',
        verify_selector:'main h1', verify_text:'Protected fixture item',
      }}, prompted);
      const first = await Promise.race([login,run]);
      assert.equal(first.login_wait, true, JSON.stringify(first));
      const page = [...browser.pages.values()].find(item => item.session === call);
      await browser.control(call, 'takeover');
      await page.contents.session.cookies.set({url:origin, name:'test-access', value:'fixture'});
      if (call === 'good') {
        await browser.navigate(page.contents, origin + '/protected', {documentReady:true});
        assert.equal(page.contents.isLoading(), true);
      }
      const beforeReturn = visits;
      await browser.control(call, 'return_login');
      const result = await run;
      if (call === 'bad') assert.deepEqual(result, {error:'browser_login_unverified'});
      else {
        assert.equal(result.text, 'Protected fixture item');
        assert.equal(result.login_verified, true);
        assert.equal(visits, beforeReturn, 'return must verify the already-open page without reloading');
      }
    }
    const blank = await browser.execute({owner:'fixture', call_id:'blank', args:{session:'blank',action:'open',url:origin + '/blank'}});
    assert.deepEqual(blank, {error:'browser_document_empty'});
    await browser.reset();
    const profile = 'a'.repeat(64);
    const account = await browser.create('account:' + profile, {session:'account-' + profile}, profile);
    const partition = account.contents.session;
    await partition.cookies.set({url:origin, name:'test-access', value:'fixture'});
    await browser.action(account, {action:'close'});
    const task = await browser.create('task', {session:'task'}, profile);
    const other = await browser.create('other', {session:'other'}, 'b'.repeat(64));
    assert.equal((await task.contents.session.cookies.get({url:origin,name:'test-access'})).length, 1);
    assert.equal((await other.contents.session.cookies.get({url:origin,name:'test-access'})).length, 0);
    assert.deepEqual(await browser.manageAccount({account:'logout',profile}), {ok:true,state:'local_session_cleared'});
    assert.equal((await partition.cookies.get({url:origin,name:'test-access'})).length, 0);
    assert.equal(task.closed, true);
    assert.equal(other.closed, false);

    let signalPrompt;
    const prompt = new Promise(resolve => { signalPrompt = resolve; });
    const read = browser.execute({owner:'fixture',call_id:'channel-read',profile,args:{
      session:'channel',action:'open',url:origin+'/protected',channel_read:{selector:'main h1', limit:1},
    }}, signalPrompt);
    assert.equal((await Promise.race([prompt,read])).login_wait, true);
    const channel = [...browser.pages.values()].find(page => page.session === 'channel');
    await browser.control('channel','takeover');
    await channel.contents.session.cookies.set({url:origin, name:'test-access', value:'fixture'});
    assert.deepEqual(await browser.control('channel','status'), {success:true,control_mode:'human',waiting_login:true});
    await browser.control('channel','return_login');
    const evidence = await read;
    assert.deepEqual(evidence.items,[{url:origin+'/protected',title:'Protected fixture item'}]);
    assert.equal(evidence.login_verified,true);
    assert.throws(() => browser.control('channel','return_login'), /browser_login_not_pending/);
    console.log('PASS: Electron verifies structured same-session return, rejects duplicate return, isolates profiles and clears only the selected one');
  } catch (error) { console.error(error); process.exitCode = 1; }
  finally {
    clearTimeout(deadline);
    for (const resolve of pendingAssets) resolve(new Response('', {status:404}));
    await browser.stop();
    app.exit(process.exitCode || 0);
  }
});
