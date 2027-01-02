// Touch layout and recovery, using the real phone build and deterministic device responses.
// Transport, frame grants, job ownership and service behavior have separate integration tests.
const assert = require('node:assert/strict');
const { readFileSync, mkdirSync } = require('node:fs');
const { join, resolve } = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const build = resolve(process.env.PHONE_BUILD || join(__dirname, '../../dist'));
const out = process.env.PHONE_EVIDENCE;
const origin = 'https://phone.example.test';
const socketOrigin = 'wss://phone.example.test';
const input = '纸飞机比赛 · 参赛编号\n海蓝 17\n橙黄 23\n薄荷绿 41';
const sample = [
  'Solid', '  Test  3D', '',
  '  3  2  0  0  0  0  0  0  0  0999 V2000',
  '   -1.2000    0.1000   -0.2000 C   0  0  0  0  0  0  0  0  0  0  0  0',
  '    0.1000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0',
  '    0.9000    0.8000    0.5000 O   0  0  0  0  0  0  0  0  0  0  0  0',
  '  1  2  1  0  0  0  0', '  2  3  1  0  0  0  0','M  END','$$$$', '',
].join('\n');

(async () => {
  if (out) mkdirSync(out, {recursive:true});
  const browser = await chromium.launch({headless:true, executablePath:process.env.CHROME_EXECUTABLE,
    args:['--use-mock-keychain','--password-store=basic','--disable-background-networking','--use-angle=swiftshader','--enable-unsafe-swiftshader']});
  const context = await browser.newContext({isMobile:true, hasTouch:true, viewport:{width:390,height:844},
    locale:'zh-CN', deviceScaleFactor:2, serviceWorkers:'block', reducedMotion:'reduce'});
  const p = await context.newPage();
  p.setDefaultTimeout(6000);
  const errors = [], counts = {};
  let viewerLoads=0;
  const at = new Date(2026,11,29,9,24).valueOf()/1000;
  const task = {identifier:'LOCAL-402331',server:'本机',tool:'整数求和',status:'running',cancel:'rev1',updated_at:at+180,accepted_at:at+120};
  const first = {title:'纸飞机比赛 · 配色与编号', session:'example', focus:'here', messages:[
    {text:'请记住纸飞机比赛的三组配色和编号，等我回来再继续。',id:'input1',role:'user',time:at},
    {text:'按出场顺序，海蓝是 17，橙黄是 23，薄荷绿是 41。',id:'answer1',role:'assistant',time:at+10},
    {text:'帮我把这三个编号加起来。',id:'input2',role:'user',time:at+100},
    {text:'已提交求和任务，完成后我会提醒你。',id:'answer2',role:'assistant',time:at+120},
  ], tasks:[task]};
  const view = {...first,access:'agent', workspace:'demo',workspace_name:'纸飞机比赛', revision:3, older:false, active:false,
    incomplete:false,device:'test',channel:'lan',expires:at+50000,options:{scope:'workspace',approvals:true,computer:true,screen:true,delete_sessions:true}};
  const sessions = [first,{focus:'next',session:'two',title:'赛程安排',tasks:[],messages:[]}];
  const models = {mode:'ask',items:[{key:'primary',title:'Qwen 35B',service:'Qwen 35B',selected:true},
    {key:'secondary',title:'本机对话模型',service:'备用模型',selected:false}]};
  const list = [{key:'n',name:'参赛编号.txt',folder:false,size:Buffer.byteLength(input)},
    {key:'s',name:'三维样本.sdf',folder:false,size:Buffer.byteLength(sample)}];
  const editor = p.getByRole('textbox',{name:'消息内容'});
  const text = s => p.getByText(s,{exact:true}).first();
  const tap = s => p.getByRole('button',{name:s,exact:true}).first().tap();
  const frame = () => p.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r()))));
  let socket;
  function push() { socket.send(JSON.stringify({type:'view',view})); }
  async function snap(name) {
    await frame();
    const size = await p.evaluate(()=>[document.documentElement.scrollWidth,innerWidth,document.documentElement.scrollHeight,innerHeight]);
    assert.ok(size[0]<=size[1] && size[2]<=size[3]+1, name+' '+size.join(' '));
    if (out) await p.screenshot({path:join(out,name+'.png'),scale:'css'});
  }
  p.on('pageerror', error => errors.push(error.message));
  p.on('console', m => {if(m.type()==='error' && /Content Security Policy/.test(m.text())) errors.push(m.text().slice(0,100));});
  try {
    await context.route('**/*',async route=>{
      const req=route.request(),url=new URL(req.url()),path=url.pathname;
      if(url.origin!==origin || url.search){errors.push('foreign path '+path);return route.abort();}
      // A dropped viewer request must not lose the already verified file.
      if(path==='/molstar.html' && ++viewerLoads===1)
        return route.fulfill({status:503,body:'',contentType:'text/html'});
      if(path==='/' || path==='/molstar.html'|| /^\/(assets|vendor)\/[\w./-]+\.(js|css)$/.test(path)){
        const html = path==='/' || path.endsWith('.html');
        const csp = path==='/molstar.html' ? "default-src 'none'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; font-src 'self' data:; connect-src blob: data:; worker-src 'self' blob:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'" : "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; frame-src 'self'; connect-src 'self' "+socketOrigin+"; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
        return route.fulfill({body:readFileSync(join(build,path==='/'?'phone.html':path.slice(1))),
          headers:{'Content-Security-Policy':csp},contentType:html?'text/html; charset=utf-8':path.endsWith('css')?'text/css':'text/javascript'});
      }
      assert.equal(req.method(),'POST');
      assert.equal(req.headers()['x-tcode-mobile'],'1');
      const action=path.split('/').at(-1);
      counts[action]=(counts[action]||0)+1;
      const body=action==='upload'?{}:req.postDataJSON(), reply=json=>route.fulfill({json});
      switch(action) {
        case 'view':return reply(view);
        case 'ticket':return reply({ticket:'t'.repeat(43)});
        case 'library':return reply({groups:[{key:'project',title:'纸飞机比赛',pinned:true,
          sessions:sessions.map(s=>({key:s.focus,title:s.title,time:at+190,running:false,approval:false,tasks:s.tasks,incomplete:false}))}]});
        case 'models':
          if(body.key) for(const m of models.items)m.selected = m.key===body.key;
          return reply(models);
        case 'review-delete':
          assert.equal(body.key,'fresh');
          return reply({confirmation:'once-'+counts[action],project:'纸飞机比赛',title:'新会话',children:0,disconnect:false});
        case 'delete':
          assert.equal(body.confirmation,'once-2');
          assert.equal(body.key,'fresh');
          assert.equal(body.focus,first.focus);
          assert.equal(sessions.pop().focus,body.key);
          return reply({deleted:body.key,disconnected:false});
        case 'open':case 'new': {
          if(action==='new')sessions.push({focus:'fresh',session:'three',title:'新会话',tasks:[],messages:[]});
          const s=action==='new'?sessions.at(-1):sessions.find(item=>item.focus===body.key);
          assert.equal(body.focus,view.focus);
          Object.assign(view,s);
          return reply({focus:s.focus});
        }
        case 'files':return reply({items:list,next:''});
        case 'file':return route.fulfill({body:body.key==='s'?sample:input,contentType:'application/octet-stream'});
        case 'upload':
          assert.equal(req.headers()['x-tcode-focus'],view.focus);
          assert.equal(req.postDataBuffer().toString(),'note');
          return route.abort('connectionclosed');
        case 'uploaded':
          assert.equal(body.focus,view.focus);
          assert.equal(body.name,'说明.txt');
          assert.equal(body.sha256,require('node:crypto').createHash('sha256').update('note').digest('hex'));
          return reply({key:'up',folder:false,name:'说明.txt',size:4});
        case 'computer':return reply({state:'disabled'});
        case 'approve':assert.equal(body.answer,'once');delete view.approval;push();return reply({decided:true});
        case 'pause':case 'resume':view.paused=action==='pause';push();return reply({paused:view.paused});
        case 'cancel':assert.equal(body.task,task.identifier);assert.equal(body.version,task.cancel);return reply({status:'pending'});
        default:errors.push('unexpected route '+action);return route.abort();
      }
    });
    await p.routeWebSocket(socketOrigin+'/mobile/events',w=>{socket=w;push();});
    await p.goto(origin);
    await text('Qwen 35B').waitFor();
    await snap('01-chat');
    await tap('会话列表');await text('赛程安排').waitFor();await snap('02-project');
    await tap('关闭');
    await tap('切换模型，Qwen 35B');await snap('03-models');await text('备用模型').tap();await text('备用模型').waitFor();
    await tap('添加附件或操作电脑');await snap('04-add');
    await text('电脑操作').tap();
    await p.getByText(/电脑控制已关闭/).waitFor();await snap('04b-computer');await tap('回到对话');
    await tap('添加附件或操作电脑');
    await text('浏览电脑文件').tap();await text('参赛编号.txt').tap();await text(input).waitFor();
    await snap('05-file');await tap('添加到消息');
    await editor.fill('请核对我附上的比赛记录，检查有没有遗漏。');await editor.blur();
    await tap('会话列表');await text('赛程安排').tap();await text('赛程安排').waitFor();
    await p.locator('.pm-title').filter({hasText:'赛程安排'}).waitFor();
    assert.equal(await editor.inputValue(),'');
    await tap('会话列表');await text(first.title).tap();await p.locator('.pm-title').filter({hasText:first.title}).waitFor();
    assert.match(await editor.inputValue(),/核对/);
    await p.getByRole('button',{name:'移除 参赛编号.txt'}).waitFor();
    await tap('添加附件或操作电脑');
    // The Android file picker can return before the page reconnects.
    await context.setOffline(true);await text('正在重新连接').waitFor();
    await p.locator('input[type=file]').setInputFiles({name:'说明.txt',mimeType:'text/plain',buffer:Buffer.from('note')});
    assert.equal(counts.upload,undefined);
    await context.setOffline(false);
    await p.getByRole('button',{name:'移除 说明.txt'}).waitFor();
    assert.equal(counts.uploaded,1);
    await context.setOffline(true);
    await text('正在重新连接').waitFor();
    await context.setOffline(false);
    await p.getByRole('button',{name:'移除 说明.txt'}).waitFor();
    await text('正在重新连接').waitFor({state:'hidden'});
    assert.match(await editor.inputValue(),/核对/);
    assert.equal(counts.upload,1);
    await snap('06-reconnected');
    await tap('移除 说明.txt');await tap('移除 参赛编号.txt');await editor.fill('');await editor.blur();
    view.active=true;view.reply='r';view.can_guide=true;view.control=true;view.steps=['computer_observe'];
    view.approval={key:'ticket-1',tool:'write',task:true,detail:JSON.stringify({filePath:'配色清单.md',content:input},null,2)};
    push();
    await text('有一项操作等你确认').tap();await snap('07-approve');await tap('关闭');
    await tap('通知');await text('需要你的确认').tap();await tap('允许一次');await tap('会话');
    view.waitingWindow=true;push();await text('需要在电脑上批准窗口').tap();
    await p.getByText(/请在电脑上核对申请的窗口/).waitFor();await snap('07b-window');await tap('关闭');
    view.waitingWindow=false;push();
    await tap('暂停');await text('继续').waitFor();await snap('08-paused');await tap('继续');
    view.control=false;
    await p.setViewportSize({width:320,height:514});
    await editor.fill('改为按编号排序');await snap('09-compact');
    await p.setViewportSize({width:798,height:355});await snap('10-landscape');
    await p.setViewportSize({width:390,height:844});await editor.fill('');await editor.blur();
    view.active=false;delete view.reply;delete view.steps;push();
    await tap('任务');await p.locator('.pm-job').first().tap();await tap('取消计算');await snap('11-cancel');
    await tap('保留任务');assert.equal(counts.cancel,undefined);await tap('返回列表');
    Object.assign(task,{status:'completed',version:'once',delivery_status:'stored',summary:'合计 81。海蓝、橙黄和薄荷绿的编号依次为 17、23、41。'});
    view.messages.push({id:'done',role:'assistant',time:at+230,task:task.identifier,text:'任务记录已更新'});
    push();await tap('通知');await p.locator('.pm-job').first().tap();await text('继续处理').waitFor();await snap('12-result');
    await tap('我的');await snap('13-me');
    await tap('会话');await p.locator('.pm-card').waitFor();await snap('12b-receipt');
    await p.locator('.pm-card').tap();await text('继续处理').waitFor();await tap('返回列表');
    await tap('添加附件或操作电脑');await text('浏览电脑文件').tap();await text('三维样本.sdf').tap();
    await text('重新加载').waitFor();await snap('14a-viewer-retry');
    const reads=counts.file;
    await tap('原文');await p.getByText(/V2000/).waitFor();await tap('三维结构');
    await tap('重新加载');await text('3 个原子').waitFor({timeout:16000});
    assert.equal(counts.file,reads);assert.equal(viewerLoads,2);
    await snap('14-structure');await tap('原文');await snap('15-source');await tap('关闭');
    await tap('新建会话');await p.locator('.pm-title').filter({hasText:'新会话'}).waitFor();
    await tap('通知');await p.locator('.pm-job').first().tap();await text('继续处理').waitFor();
    assert.equal(view.focus,first.focus);
    await tap('返回列表');await p.locator('.pm-title').filter({hasText:'通知'}).waitFor();
    await tap('会话列表');
    const more = '新会话的更多操作';
    await tap(more);
    assert.equal(await p.locator('.pm-drawer:visible').count(),1);
    await p.getByRole('button',{name:'返回会话列表'}).waitFor();
    assert.equal(await p.locator('.pm-drawer aside:visible').count(),1);
    await tap('返回会话列表');
    await tap(more);
    await tap('删除会话');await text('确认删除').waitFor();await snap('16-review');
    await tap('取消');assert.equal(counts.delete,undefined);
    await tap(more);await tap('删除会话');await tap('确认删除');
    await p.getByRole('button',{name:more}).waitFor({state:'detached'});
    await p.getByRole('button',{name:'赛程安排的更多操作'}).waitFor();
    assert.equal(counts.delete,1);assert.equal(counts['review-delete'],2);
    assert.equal(view.focus,first.focus);
    await snap('17-removed');
    assert.equal(counts.new,1);assert.equal(counts.approve,1);assert.equal(counts.send,undefined);
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({counts,errors}));
  }catch(error){
    console.error(errors.slice(0,3), (await p.locator('body').innerText()).slice(-350));
    if(out)await p.screenshot({path:join(out,'issue.png'),scale:'css'});
    throw error;
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
