// Controlled UI coverage of the production bundle. The TLS/socket tests live in tests/p1a.
const assert = require('node:assert/strict');
const { readFileSync, mkdirSync } = require('node:fs');
const { join, resolve } = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const dist = resolve(process.env.PHONE_BUILD || join(__dirname, '../../dist'));
const output = process.env.PHONE_EVIDENCE;
const quick = process.argv.includes('--quick');
const origin = quick ? 'https://mobile-fixture.trycloudflare.com' : 'https://phone.example.test';
const socketOrigin = origin.replace(/^https:/, 'wss:');
const invite = 'a'.repeat(43);

(async () => {
  if (output) mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_EXECUTABLE,
    args: ['--use-mock-keychain', '--password-store=basic', '--disable-background-networking'] });
  try {
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 }, locale: 'zh-CN', isMobile: true, hasTouch: true,
      deviceScaleFactor: 2, colorScheme: 'light', reducedMotion: 'reduce', serviceWorkers: 'block',
    });
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    const counts = {}, errors = [];
    let approved = false, active = false, reachable = true, socket, archive = false, removed = false;
    let delayed, missing, verified = false, notifyArrival;
    const firstSend = new Promise(resolve => { notifyArrival = resolve; });
    const at = new Date(2026,11,29,9,24).valueOf()/1000;
    const items = ['请核对三组样本的记录数，完成后告诉我有没有缺失。','我会核对三张清单并检查重复项。已提交两项统计任务。','先告诉我第一组的结果。','第一组共 128 条记录，已全部核对，没有缺失。\n\n第二组仍在运行，你可以在「任务」中查看进度。'];
    const view = {
      title:'样本清单核对', workspace:'ws-0123456789abcdef01234567', workspace_name:'数据核查',
      device:'mobile-1', session:'existing-session', channel:quick ? 'quick' : 'lan',
      expires:at+10*86400, revision:1, older:true, active:false, incomplete:false,
      messages:items.map((text,i)=>({text,id:'msg'+i,role:i%2?'assistant':'user',time:at+i*60})),
      tasks:[
        {identifier:'RUN-220', server:'实验室工具', tool:'第二组 · 检查重复项',status:'running',updated_at:at+180},
        {identifier:'RUN-219', server:'实验室工具', tool:'第一组 · 数量核对',status:'completed',delivery_status:'stored',updated_at:at+120},
      ],
    };
    page.on('pageerror', error => errors.push(error.message));
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url()), path = url.pathname;
      if (url.origin !== origin || url.search || req.url().includes(invite)) {
        errors.push('unexpected URL ' + path);
        return route.abort();
      }
      if (path === '/' || /^\/assets\/[\w.-]+\.(css|js)$/.test(path)) {
        return route.fulfill({body:readFileSync(join(dist, path==='/'?'phone.html':path.slice(1))),
          headers: {'Content-Security-Policy':`default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self' ${socketOrigin}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`},
          contentType: path==='/'?'text/html; charset=utf-8':path.endsWith('.css')?'text/css':'text/javascript'});
      }
      assert.equal(req.method(),'POST');
      assert.equal(req.headers()['x-tcode-mobile'],'1');
      const action = path.split('/').at(-1);
      counts[action]=(counts[action]||0)+1;
      const respond = (json,status=200) => route.fulfill({json,status});
      const body = req.postDataJSON();
      if (!reachable) return route.abort('internetdisconnected');
      if (action === 'pair') {
        assert.equal(body.invite,invite);
        return respond({request:'only-in-memory', code:'018258', expires:Date.now()/1000+90});
      }
      if (action === 'poll') return respond({approved});
      if (action === 'activate' && approved) { active=true; return respond({active}); }
      if (!active) return respond({detail:'请重新扫码'},401);
      if (action === 'view' && body.before) {
        const history = archive ? Array.from({ length: 18 }, (_, i) => ({
          id: 'line' + i, text: '档案记录 ' + i, role: 'assistant', time: at - 1200 + 60 * i,
        })) : [{ id:'earlier', text:'已按项目整理了清单。', role:'assistant', time:at-60 }];
        return respond({ ...view, older:false, messages: history.filter(row => !removed || row.id !== 'line8') });
      }
      if (action === 'view') return respond(view);
      if (action === 'send' && view.access === 'chat') {
        assert.equal(body.device, view.device);
        assert.match(body.request, /^[a-f0-9]{32}$/);
        assert.equal(body.revision, String(view.revision));
        if (counts.send === 1) {
          await new Promise(resolve => { delayed = resolve; notifyArrival(); });
          return respond({ request:body.request, action:'send', status:'accepted' });
        }
        missing = body.request;
        return respond({ detail:'未确认' },503);
      }
      if (action === 'receipt' && missing) {
        assert.equal(body.request,missing);
        return respond({ request:missing, action:'send', status:verified ? 'completed' : 'unknown' });
      }
      if (action === 'ticket') return respond({ticket:'t'.repeat(43)});
      if (action === 'logout') { active=false; return respond({removed:true}); }
      errors.push('unexpected request '+action);return route.abort();
    });
    await page.routeWebSocket(socketOrigin + '/mobile/events', ws => {
      socket = ws;
      ws.send(JSON.stringify({type:'view',view}));
    });
    const snap = async name => {
      await page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
      const size = await page.evaluate(()=>[document.documentElement.scrollWidth,innerWidth,
        ...Array.from(document.querySelectorAll('.mobile-tabs button'), el=>el.getBoundingClientRect().height)]);
      assert.ok(size[0]<=size[1] && size.slice(2).every(h=>h>=44),name+' '+size.join(' '));
      if(output) await page.screenshot({path:join(output,name+'.png'),scale:'css'});
    };
    const tap = name => page.getByRole('button',{name,exact:true}).tap();
    await page.goto(origin+'/#invite='+invite);
    await page.getByText('请求连接',{exact:true}).waitFor();
    assert.equal((await page.locator('body').innerText()).includes('Cloudflare'), quick);
    assert.equal(page.url(),origin+'/');
    assert.equal(counts.pair,undefined);
    await snap('01-pair');
    await tap('请求连接');
    await page.getByText('018258',{exact:true}).waitFor();
    await snap('02-confirm');
    approved=true;
    await page.locator('.pm-conversation:visible').waitFor();
    const heading = await page.locator('.pm-title').innerText();
    assert.ok(heading.includes('数据核查') && !heading.includes('ws-'));
    assert.equal(heading.includes('远程'), quick);
    await snap('03-conversation');
    assert.equal(await page.locator('textarea').count(),0);
    await tap('查看更早的消息');
    await page.getByText('已按项目整理了清单。').waitFor();
    await tap('任务');
    await snap('04-tasks');
    await tap('进行中');
    assert.equal(await page.locator('.pm-job').count(),1);
    await page.locator('.pm-job').first().tap();
    await page.getByText('RUN-220',{exact:true}).waitFor();
    await snap('05-detail');
    await page.goBack();
    await page.locator('.pm-job').first().waitFor();
    await tap('通知');
    assert.equal(await page.locator('.pm-job').count(),1);
    await page.locator('.pm-job').tap();
    await page.getByText('RUN-219',{exact:true}).waitFor();
    await tap('返回列表');
    await page.locator('.pm-job').first().waitFor();
    await tap('我的');
    await page.getByText(quick ? '远程已连接' : '局域网在线',{exact:true}).waitFor();
    await snap('06-device');
    await tap('会话');
    await tap('会话列表');
    await snap('07-drawer');
    await tap('关闭');
    await page.locator('.pm-drawer').waitFor({state:'detached'});
    await page.setViewportSize({width:844,height:390});
    await snap('08-landscape');
    await page.setViewportSize({width:320,height:568});
    await snap('09-compact');
    assert.ok(socket);
    reachable=false;
    await socket.close({code:1012,reason:'host-suspended'});
    await page.locator('.pm-offline').waitFor();
    assert.ok(!(await page.locator('.pm-conversation').isVisible()));
    await page.getByText(/电脑已暂停访问/).waitFor();
    await snap('10-offline');
    reachable=true;
    await tap('立即重试');
    await page.locator('.pm-conversation:visible').waitFor();
    await page.reload();
    await page.locator('.pm-conversation:visible').waitFor();
    await page.goto(origin+'/#invite='+invite);
    await page.locator('.pm-conversation:visible').waitFor();
    assert.equal(counts.pair,1);
    assert.equal(counts.activate,1);
    assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
    archive=true;
    await tap('查看更早的消息');
    const row = page.locator('[data-phone-message="line8"]');
    await row.waitFor();
    const settle = () => page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
    await settle();
    await row.evaluate(el => el.scrollIntoView({ block: 'start' }));
    await settle();
    const y = (await row.boundingBox()).y;
    view.revision++;
    view.messages.push({id:'latest', time:at+300, text:'电脑上刚刚添加的消息。',role:'assistant'});
    socket.send(JSON.stringify({type:'view',view}));
    await page.getByText('电脑上刚刚添加的消息。').waitFor({state:'attached'});
    await row.waitFor();
    await settle();
    const anchorDelta = Math.abs((await row.boundingBox()).y - y);
    assert.ok(anchorDelta < 2);
    await snap('11-history');
    removed = true;
    view.revision++;
    socket.send(JSON.stringify({type:'view',view}));
    await row.waitFor({state:'detached'});
    await page.getByText('原位置已变化，可重新查看更早的消息。').waitFor({state:'attached'});
    assert.equal(await row.count(), 0);
    await tap('新消息');
    await settle();
    assert.ok((await page.locator('[data-phone-message="latest"]').boundingBox()).y < 520);
    await snap('12-latest');
    await tap('我的');
    await tap('断开并移除这台手机');
    await tap('确认移除');
    await page.getByText(/已移除这台手机/).waitFor();
    assert.equal(counts.logout,1);
    // A fresh grant. A late acknowledgement cannot erase newer input, and a
    // reload can check a missing receipt without resubmitting the message.
    active=true;
    view.access='chat';
    view.device='second';
    view.older=false;
    await page.goto(origin+'/');
    const input = page.getByRole('textbox',{name:'消息内容'});
    await input.fill('草稿甲');
    await input.dispatchEvent('keydown',{key:'Enter', ctrlKey:true, isComposing:true});
    await settle();
    assert.equal(counts.send,undefined);
    await tap('发送消息');
    await firstSend;
    assert.equal(typeof delayed,'function');
    assert.ok(await page.getByRole('button',{name:'发送消息'}).isDisabled());
    await input.fill('还没发送的草稿乙');
    delayed();
    await page.waitForFunction(() => !document.querySelector('.pm-send').disabled);
    assert.equal(await input.inputValue(),'还没发送的草稿乙');
    await tap('发送消息');
    await page.getByText('核对发送状态',{exact:true}).waitFor();
    assert.equal(counts.send,2);
    assert.deepEqual(await page.evaluate(() => JSON.parse(sessionStorage.getItem('phone.pending.second'))),
      {id:missing,kind:'send'});
    assert.ok(await page.getByRole('button',{name:'发送消息'}).isDisabled());
    await snap('13-check-delivery');
    verified=true;
    await page.reload();
    await input.waitFor();
    await page.waitForFunction(() => sessionStorage.getItem('phone.pending.second') === null);
    assert.equal(counts.send,2);
    assert.ok(counts.receipt >= 1);
    assert.equal(await input.inputValue(),'');
    await page.waitForFunction(() => document.querySelector('.pm-title'));
    socket.send(JSON.stringify({ type:'view', view:{...view, channel:quick ? 'lan' : 'quick'} }));
    await page.getByText(/设备授权已变化/).waitFor();
    assert.equal(await input.count(),0);
    assert.deepEqual(errors,[]);
    console.log('Phone UI controlled checks passed',JSON.stringify({ channel:view.channel, ...counts, anchorDelta, removed }));
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
