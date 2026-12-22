// Hidden offline UI fixture. Uses no real credentials, connections or chat data.
const { app, createTestWindow } = require('./test-electron.cjs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const assert = require('node:assert/strict');
app.whenReady().then(async () => {
  const win = createTestWindow({width:1100,height:1000});
  win.webContents.on('console-message',d=>{if(d.level==='error')console.error(d.message);});
  try {
    const web=path.resolve(__dirname,'../../web');
    const {build}=await import(pathToFileURL(path.join(web,'node_modules/vite/dist/node/index.js')));
    const {default:solid}=await import(pathToFileURL(path.join(web,'node_modules/vite-plugin-solid/dist/esm/index.mjs')));
    const entry=path.join(web,'src/feishu-style-fixture.tsx');
    const code=`import {render} from 'solid-js/web';import FeishuSettings from './components/FeishuSettings';import './index.css';import './paper-theme.css';import './studio.css';import './interface.css';document.documentElement.className='studio-theme';render(()=><FeishuSettings workspaceId="ws1"/>,document.body);`;
    const result=await build({configFile:false,root:web,logLevel:'error',plugins:[solid(),{name:'fixture',resolveId(id){if(id===entry)return entry;},load(id){if(id===entry)return code;}}],build:{write:false,minify:false,lib:{entry,name:'FeishuFixture',formats:['iife']}}});
    const output=Array.isArray(result)?result.flatMap(item=>item.output):result.output;
    const js=output.filter(item=>item.type==='chunk').map(item=>item.code).join('\n');
    const css=output.filter(item=>item.type==='asset'&&item.fileName.endsWith('.css')).map(item=>item.source).join('\n');
    const mock=`for(const name of ['localStorage','sessionStorage'])Object.defineProperty(window,name,{value:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}});
      window.fixture={configured:false,app_id:'',secret_configured:false,workspace_id:'ws1',chats:[],bound:false,sender_id:'',enabled:false,status:'stopped',last_event_at:0,error:'',permissions:[{scope:'im:message:readonly',purpose:'读取消息'},{scope:'im:message:send_as_bot',purpose:'以应用身份发送消息'}]};window.rejectSave=true;window.actions=[];
      const timers=new Map();let seq=0;
      window.setInterval=(fn,ms)=>{timers.set(++seq,{fn,ms});return seq;};
      window.clearInterval=id=>timers.delete(id);
      window.poll=()=>[...timers.values()].forEach(t=>t.fn());
      window.messages=[];window.startTime=Date.now()/1000;window.scanned=false;
      window.fetch=async(url,options={})=>{const method=options.method||'GET';window.actions.push(method+' '+url);let data=window.fixture,ok=true;
      if(url==='/api/workdirs')data={workdirs:[{name:'研究空间',workspace_id:'ws1'}]};
      else if(url==='/api/feishu/diagnostics')data={messages:window.messages,history_retrying:window.historyRetrying};
      else if(url==='/api/feishu/check')data={started_at:window.startTime,checks:[{name:'飞书鉴权',status:'ok',detail:'已核对机器人身份。'}]};
      else if(url==='/api/feishu/registrations'){window.selectedApp=JSON.parse(options.body||'{}').app_id;data={id:'mockScan',url:'https://open.feishu.cn/page/launcher?user_code=TEST-ONLY',expected_app:window.selectedApp,expires_at:Date.now()/1000+600,interval:0.02};}
      else if(url==='/api/feishu/registrations/mockScan/poll')data={app_id:window.scanned?'cli_fixture':'',interval:0.02};
      else if(url==='/api/feishu/registrations/mockScan'&&method==='DELETE')data={cancelled:true};
      else if(url==='/api/feishu'&&method==='PUT'){if(window.rejectSave){window.rejectSave=false;ok=false;data={detail:'测试鉴权失败'};}else{const input=JSON.parse(options.body);window.saved=input;window.fixture={...window.fixture,configured:true,secret_configured:true,app_id:input.app_id,workspace_id:input.workspace_id,chats:input.chats};data=window.fixture;}}
      else if(url==='/api/feishu/start'){window.fixture={...window.fixture,enabled:true,status:'listening'};data=window.fixture;}
      else if(url==='/api/feishu/binding-code')data={command:'/bind fixture-only',expires_at:Date.now()/1000+600};
      else if(url!=='/api/feishu')throw new Error('Unexpected fixture endpoint '+url);
      return {ok,json:async()=>data};};`;
    await win.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(`<style>${css}</style><body><script>${mock}${js.replace(/<\/script/gi,'<\\/script')}</script></body>`)}`);
    const run=code=>win.webContents.executeJavaScript(code).catch(e=>{throw new Error('Fixture failed: '+code,{cause:e});});
    const settle=()=>run(`new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true))))`);
    await settle();
    assert.equal(await run(`document.querySelector('select').value`),'ws1','initial workspace after asynchronous load');
    await run(`window.button=text=>[...document.querySelectorAll('button')].find(b=>b.textContent.trim()===text);window.fill=(label,value)=>{const e=[...document.querySelectorAll('label')].find(l=>l.textContent.trim()===label).querySelector('input');e.value=value;e.dispatchEvent(new Event('input',{bubbles:true}));};undefined`);
    const checkPrimaryHover = async label => {
      const button = `window.button(${JSON.stringify(label)})`;
      const {x, y, color} = await run(`(() => {
        const el = ${button};
        el.scrollIntoView({block:'center', behavior:'instant'});
        const rect = el.getBoundingClientRect();
        return {x:Math.round(rect.x + rect.width/2), y:Math.round(rect.y + rect.height/2), color:getComputedStyle(el).color};
      })()`);
      win.webContents.sendInputEvent({type:'mouseMove', x, y});
      await settle();
      // A halfway color in the button transition can hide a same-color regression.
      const [hovered, fg, bg] = await run(`(async () => {
        const el = ${button};
        await Promise.all(el.getAnimations().map(a => a.finished));
        const style = getComputedStyle(el);
        return [el.matches(':hover:not(:disabled)'), style.color, style.backgroundColor];
      })()`);
      assert(hovered, label + ' did not receive the pointer');
      assert.notEqual(fg, bg, label + ' hover hides the button label');
      assert.equal(fg, color, label + ' hover changed the primary label color');
      win.webContents.sendInputEvent({type:'mouseMove', x:1, y:1});
      await settle();
    };
    await checkPrimaryHover('扫码接入飞书');
    await checkPrimaryHover('保存并验证鉴权');
    assert(await run(`window.button('启动／重新连接').disabled`));
    await run(`window.button('扫码接入飞书').click()`);await settle();
    assert(await run(`document.querySelector('.feishu-scan img').src.startsWith('data:image/svg+xml')`));
    assert(await run(`window.button('保存并验证鉴权').disabled`));
    await run(`window.button('取消扫码').click()`);await settle();
    assert(await run(`window.actions.includes('DELETE /api/feishu/registrations/mockScan')`));
    await run(`window.fill('App ID','cli_fixture');window.fill('App Secret','fixture-only');document.querySelector('select').value='ws1';document.querySelector('select').dispatchEvent(new Event('change',{bubbles:true}));document.querySelector('form').requestSubmit()`);await settle();
    assert(await run(`document.querySelector('[role="alert"]').textContent.includes('测试鉴权失败')`));
    assert.equal(await run(`document.querySelector('input[type=password]').value`),'fixture-only');
    await run(`document.querySelector('form').requestSubmit()`);await settle();
    assert.equal(await run(`document.querySelector('input[type=password]').value`),'');
    await checkPrimaryHover('启动／重新连接');
    await run(`document.querySelector('.feishu-permission-details summary').click();document.querySelector('.feishu-event-guide summary').click();window.button('启动／重新连接').click()`);await settle();
    assert(await run(`document.querySelector('.feishu-permission-details').open&&document.querySelector('.feishu-event-guide').open`));
    await run(`document.querySelector('.feishu-permission-details summary').click()`);
    assert(await run(`!document.querySelector('.feishu-permission-details').open`));
    await run(`document.querySelector('.feishu-permission-details summary').click()`);
    assert(await run(`document.querySelector('.feishu-connection-status').textContent.includes('监听已启动，等待消息验证')`));
    await checkPrimaryHover('生成／刷新绑定码');
    await run(`window.button('生成／刷新绑定码').click()`);await settle();
    assert.equal(await run(`document.querySelector('.feishu-binding-code input').value`),'/bind fixture-only');
    for(const width of [1100,600,375]) { win.setSize(width,1000);await settle();assert(await run(`document.documentElement.scrollWidth<=innerWidth`),`${width}px overflow`); }
    win.setSize(1100,1000);await settle();
    await run(`window.fixture={...window.fixture,bound:true,sender_id:'ou_fixture',status:'receiving'};window.poll();undefined`);await settle();
    assert(await run(`document.querySelector('.feishu-bound-identity').textContent.includes('ou_fixture')`));
    assert.equal(await run(`document.querySelector('.feishu-binding-code')`),null);
    await checkPrimaryHover('开始自检');
    await run(`window.button('开始自检').click();window.messages=[{id:1,received_at:window.startTime-100,kind:'ping',stage:'command',source:'live',channel:'p2p',delivery:'sent'}]`);await settle();
    await run(`window.poll()`);await settle();
    assert(await run(`document.querySelector('.feishu-checks').textContent.includes('/ping')`));
    await checkPrimaryHover('重新自检');
    console.log('PASS: Feishu primary button labels stay visible on hover');
    await run(`window.messages=[{id:2,received_at:window.startTime+1,kind:'ping',stage:'command',source:'backfill',channel:'p2p',delivery:'sent'}];window.poll()`);await settle();
    assert(await run(`document.querySelector('.feishu-checks').textContent.includes('实时订阅仍待验证')`));
    await run(`window.historyRetrying=true;window.poll()`);await settle();
    assert(await run(`document.querySelector('.feishu-diagnostics').textContent.includes('历史消息补收失败')`));
    await run(`window.historyRetrying=false;window.poll()`);await settle();
    assert(await run(`!document.querySelector('.feishu-diagnostics').textContent.includes('历史消息补收失败')`));
    await run(`window.messages=[{id:2,received_at:window.startTime+1,kind:'ping',stage:'command',source:'live',channel:'p2p',delivery:'sent'},
      {id:3,received_at:window.startTime,kind:'task',stage:'completed',source:'backfill',channel:'p2p',delivery:'retrying',attempts:2,session_number:3},
      {id:4,received_at:window.startTime,kind:'task',stage:'ignored',source:'live',channel:'group',reason:'not_mentioned'}];window.poll()`);await settle();
    assert(await run(`document.querySelector('.feishu-checks').textContent.includes('已实时收到私聊')`));
    await run(`document.querySelectorAll('.feishu-receipt-summary')[1].click()`);await settle();
    assert(await run(`document.querySelector('.feishu-trace').textContent.includes('累计发送失败 2 次')`));
    await run(`document.querySelectorAll('.feishu-receipt-summary')[2].click()`);await settle();
    assert(await run(`document.querySelector('.feishu-trace').textContent.includes('@ 机器人')`));
    await run(`window.scanned=true;window.button('扫码接入飞书').click()`);await settle();await settle();
    assert(await run(`document.querySelector('.feishu-scan').textContent.includes('授权成功')`));
    assert(await run(`!document.querySelector('input[type=password]')`));
    assert.equal(await run(`window.selectedApp`),'cli_fixture');
    await run(`document.querySelector('form').requestSubmit()`);await settle();
    assert(await run(`window.saved.registration_id==='mockScan'&&!('app_secret' in window.saved)&&window.fixture.bound`));
    for(const width of [1100,600,375]) { win.setSize(width,1000);await settle();assert(await run(`document.documentElement.scrollWidth<=innerWidth`),`${width}px diagnostics overflow`); }
    await run(`window.button('删除配置').click()`);await settle();
    assert(await run(`document.querySelector('dialog[open]').textContent.includes('删除飞书接入配置？')`));
    await run(`window.button('取消').click()`);await settle();
    assert(await run(`!window.actions.includes('DELETE /api/feishu')`));
    console.log('PASS: QR authorization/cancel, credentials retry, status, binding, ping, recovery, ignored reasons, delete cancel and 375/600/1100px fit');
  } catch(error) {console.error(error);process.exitCode=1;} finally {win.destroy();app.exit(process.exitCode||0);}
});
