/* Real desktop component, isolated fixture APIs: no models or computations run. */
if (process.env.TCODE_GOAL_FIXTURE_MANUAL === '1') process.argv.push('--show-test-ui');
const {app,createTestWindow,background}=require('./test-electron.cjs');
const path=require('node:path');
const assert=require('node:assert/strict');
app.whenReady().then(async()=>{
  let server,window,goal=null,failStop=true,failRead=true;const writes=[];
  try{
    const root=path.resolve(__dirname,'../../web');
    const {createServer}=await import(path.join(root,'node_modules/vite/dist/node/index.js'));
    server=await createServer({root,configFile:path.join(root,'vite.config.ts'),server:{host:'127.0.0.1',port:0},plugins:[{
      name:'goal-mode-fixture',enforce:'pre',
      resolveId(id){if(id==='/__goal_fixture.tsx')return path.join(root,'__goal_fixture.tsx');},
      load(id){if(id===path.join(root,'__goal_fixture.tsx'))return `import {render} from 'solid-js/web';import {createSignal} from 'solid-js';import GoalModePanel from '/src/components/GoalModePanel';import '/src/index.css';render(()=>{const [context,setContext]=createSignal({sid:'fixture',workspace:'workspace'});const [mount,setMount]=createSignal();const [text,setText]=createSignal('');let submit;return <><form id="composer" onSubmit={e=>{e.preventDefault();void submit?.(text());}}><button type="button" onClick={()=>setContext({...context()})}>刷新会话</button><button type="button" onClick={()=>setContext({sid:"second", workspace:"workspace-b"})}>切换工作区</button><div ref={setMount}/><textarea aria-label="聊天输入" value={text()} onInput={e=>setText(e.currentTarget.value)}/><button>发送</button></form><GoalModePanel controlMount={mount()} sessionId={context().sid} workspaceId={context().workspace} native={true} onSubmitReady={handler=>submit=handler}/></>},document.getElementById('root'));`;},
      configureServer(dev){dev.middlewares.use((req,res,next)=>{
        const url=new URL(req.url,'http://local');
        const send=(data,status=200)=>{res.statusCode=status;res.setHeader('Content-Type','application/json');res.end(JSON.stringify(data));};
        if(url.pathname==='/__goal_fixture'){res.setHeader('Content-Type','text/html');res.end('<div id="root"></div><script type="module" src="/__goal_fixture.tsx"></script>');return;}
        if(url.pathname==='/api/config/rsi'&&req.method==='GET'){send({mode:'off',revision:0,history:[]});return;}
        if(url.pathname==='/api/fixture/mcp-wait'){const start=Date.now()/1000-43200;Object.assign(goal,{status:'waiting_external',mcp_wait_started_at:start,deadline:start+900,rounds_used:1,max_rounds:2});send({});return;}
        if(url.pathname==='/api/fixture/jobs'){
          const now=Date.now()/1000;
          goal.external_runtime={source:'local_snapshot',jobs:[
            {identifier:'LOCAL-A',tool:'拟合校准曲线',status:'completed',validated:true,received_at:now-60,recovered:true},
            {identifier:'LOCAL-B',tool:'合并校准批次',status:'queued',accepted:true,created_at:now-12},
            {identifier:'LOCAL-C',tool:'检查仪器漂移',status:'waiting_external',dispatched:true,updated_at:now-27},
            {identifier:'LOCAL-D',tool:'校准重复读数与不同批次基线之间的误差分析',status:'running',sync_error:true,updated_at:now},
          ]};
          send({});return;
        }
        if(url.pathname==='/api/fixture/uncertain'){
          delete goal.mcp_wait_started_at;
          Object.assign(goal,{deadline:Date.now()/1000+900,status:'needs_input',display_status:'submission_unknown',
            reason:'操作正在等待审批',external_runtime:{source:'local_snapshot',jobs:[],unconfirmed:1}});
          send({});return;
        }
        if(url.pathname==='/api/fixture/exhaust'){delete goal.mcp_wait_started_at;delete goal.external_runtime;delete goal.display_status;goal.reason='';goal.deadline=Date.now()/1000+1800;goal.status='budget_exhausted';goal.rounds_used=goal.max_rounds=100;goal.verification_gaps=['待核对开放时间'];send({});return;}
        if(url.pathname==='/api/fixture/complete'){goal.status='completed';goal.completion_verified=false;goal.validation={validator:'disabled'};send({});return;}
        if(url.pathname==='/api/fixture/replace'){goal={...goal,id:'goal-replacement-fixture',status:'paused'};send({});return;}
        if(url.pathname==='/api/sessions/second/goal'&&req.method==='GET'){send({goal:null});return;}
        if(!url.pathname.startsWith('/api/sessions/fixture/goal')&&url.pathname!=='/api/sessions/second/goal')return next();
        if(req.method==='GET'){if(failRead){failRead=false;console.log('Fixture: first goal read failed intentionally');send({detail:'测试状态暂时不可用'},503);return;}send({goal});return;}
        let text='';req.on('data',v=>text+=v);req.on('end',()=>{
          const body=JSON.parse(text);writes.push(body);
          if(!url.pathname.endsWith('/action'))goal={...body,id:'goal-internal-fixture',status:'ready',rounds_used:0,reason:'',progress:'',next_step:'',deadline:Date.now()/1000+1800};
          else if(body.action==='pause')goal.status='paused';
          else if(body.action==='edit'){setTimeout(()=>send({detail:'模拟保存失败，请重试'},503),250);return;}
          else if(body.action==='guide'){goal.next_step=body.note;goal.status='ready';}
          else if(body.action==='stop'){if(failStop){failStop=false;send({detail:'停止失败，请重试'},503);return;}goal.status='stopped';}
          else if(goal.status==='budget_exhausted'&&!body.extra_rounds){send({detail:'预算已耗尽，请明确增加预算'},409);return;}
          else{goal.status='ready';goal.max_rounds+=body.extra_rounds||0;}
          send({goal});
        });
      });}
    }]});await server.listen();
    window=createTestWindow({title:'Goal mode regression fixture',webPreferences:{backgroundThrottling:false}});
    await window.loadURL(`http://127.0.0.1:${server.httpServer.address().port}/__goal_fixture`);
    if(!background && process.env.TCODE_GOAL_FIXTURE_MANUAL==='1'){
      console.log('Manual fixture ready: first read fails once; use native UI to verify retry and draft cancellation.');
      await new Promise(resolve=>window.once('closed',resolve));return;
    }
    await window.webContents.executeJavaScript(`(async()=>{
      const wait=ms=>new Promise(r=>setTimeout(r,ms));
      const button=text=>[...document.querySelectorAll('button')].find(b=>b.textContent===text);
      const toggle=()=>document.querySelector('[role=switch]');
      const detail=()=>document.querySelector('[aria-label="查看目标状态"]');
      for(let i=0;i<100&&(!toggle()||toggle().disabled);i++)await wait(50);
      if(toggle().checked||document.querySelector('dialog'))throw Error('ordinary mode should not occupy chat space');
      const help=document.querySelector('[aria-label="目标模式说明"]');
      help.dispatchEvent(new MouseEvent('mouseenter'));await wait(20);
      if(!document.querySelector('[role=tooltip]')?.textContent.includes('限定预算'))throw Error('hover help missing');
      help.dispatchEvent(new MouseEvent('mouseleave'));await wait(20);
      if(document.querySelector('[role=tooltip]'))throw Error('hover help did not dismiss');
      help.focus();help.dispatchEvent(new FocusEvent('focus'));await wait(20);
      if(!document.querySelector('[role=tooltip]'))throw Error('keyboard help missing');
      window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));await wait(20);
      if(document.querySelector('[role=tooltip]'))throw Error('Escape did not dismiss help');
      help.click();await wait(20);
      if(!document.querySelector('[role=tooltip]')||document.querySelector('dialog')||toggle().checked)throw Error('help click changed goal mode');
      window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));help.blur();
      toggle().click();await wait(50);
      if(document.querySelector('dialog')||!toggle().checked)throw Error('mode selection must not open a dialog');
      document.querySelector('[aria-label="目标模式设置"]').click();await wait(50);
      const draftRounds=document.querySelector('dialog input[type=number]');draftRounds.value='1';draftRounds.dispatchEvent(new Event('input',{bubbles:true}));
      button('取消').click();await wait(50);
      document.querySelector('[aria-label="目标模式设置"]').click();await wait(50);
      if(document.querySelector('dialog input[type=number]').value!=='8')throw Error('cancel retained unsaved budget');
      const firstDialog=document.querySelector('dialog');
      if(!firstDialog?.open||firstDialog.closest('#composer'))throw Error('configuration must open outside composer form');
      // Equivalent to a fresh session-list object with unchanged scope IDs.
      button('刷新会话').click();await wait(50);
      if(document.querySelector('dialog')!==firstDialog)throw Error('session refresh closed configuration');
      const criteria=document.querySelector('dialog textarea');criteria.value='报告包含三个术语及解释';criteria.dispatchEvent(new Event('input',{bubbles:true}));
      document.querySelector('dialog form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await wait(100);
      const chat=document.querySelector('[aria-label="聊天输入"]');chat.value='整理蛋白术语报告';chat.dispatchEvent(new Event('input',{bubbles:true}));button('发送').click();await wait(100);
      if(document.querySelector('dialog')||!toggle().checked)throw Error('start must collapse details while keeping goal enabled');
      chat.value='面向初学者';chat.dispatchEvent(new Event('input',{bubbles:true}));button('发送').click();await wait(100);
      detail().click();await wait(50);
      if(!button('暂停目标'))throw Error('goal was not started');
      if(document.body.textContent.includes('goal-internal-fixture'))throw Error('internal ID exposed');
      button('暂停目标').click();await wait(100);if(!document.body.textContent.includes('已暂停'))throw Error('pause failed');
      const note=document.querySelector('dialog input[type=text], dialog input:not([type])');note.value='旧目标说明';note.dispatchEvent(new Event('input',{bubbles:true}));
      button('刷新会话').click();await wait(50);
      if(note.value!=='旧目标说明')throw Error('same goal refresh discarded draft');
      button('编辑目标').click();await wait(50);
      const fields=()=>[...document.querySelectorAll('dialog textarea')];
      ['新的地点','新的完成条件'].forEach((value,i)=>{fields()[i].value=value;fields()[i].dispatchEvent(new Event('input',{bubbles:true}));});
      button('保存目标').click();
      if(!fields().every(x=>x.readOnly))throw Error('draft writable while saving');
      for(let i=0;i<100 && fields()[0]?.readOnly;i++)await wait(30);
      if(!document.querySelector('[role=alert]')?.textContent.includes('模拟保存失败')||fields().some(x=>x.readOnly)||fields().map(x=>x.value).join('|')!=='新的地点|新的完成条件')throw Error('save failure did not restore editable draft');
      await fetch('/api/fixture/complete');await wait(2200);
      if(!document.querySelector('dialog')?.textContent.includes('已结束 · 未验收')||document.body.textContent.includes('已完成验收'))throw Error('skipped verification labelled passed');
      button('返回').click();detail().click();await wait(50);
      if(fields().map(x=>x.value).join('|')!=='新的地点|新的完成条件'||!fields().every(x=>x.readOnly)||!button('保存目标').disabled)throw Error('terminal goal lost or can submit draft');
      fields()[0].form.requestSubmit();await wait(50);
      await fetch('/api/fixture/replace');await wait(2200);
      if(fields().length)throw Error('replacement goal inherited old edit');
      if(document.querySelector('dialog input[type=text], dialog input:not([type])').value!=='')throw Error('new goal inherited old guidance draft');
      const resumeNote=document.querySelector('dialog input:not([type])');
      resumeNote.value='这次只核对时间';resumeNote.dispatchEvent(new Event('input',{bubbles:true}));
      button('继续目标').click();await wait(100);
      if(document.querySelector('dialog'))throw Error('resume should return space to chat');
      await fetch('/api/fixture/mcp-wait');await wait(2200);
      if(document.querySelector('dialog'))throw Error('waiting for MCP opened a dialog');
      detail().click();await wait(50);
      const waitText=document.querySelector('dialog').textContent;
      if(!waitText.includes('15 分钟（等待计算，已停表）')||!waitText.includes('预留一轮')||waitText.includes('时间上限')||!button('暂停目标'))throw Error('inconsistent MCP wait budget: '+waitText);
      const refreshJobs=async(path,ready)=>{
        await fetch('/api/fixture/'+path);
        window.dispatchEvent(new Event('focus'));
        for(let i=0;i<80;i++){if(ready())return;await wait(50);}
        throw Error('goal fixture did not refresh: '+path);
      };
      const rows=()=>[...document.querySelectorAll('dialog .goal-jobs li')];
      await refreshJobs('jobs',()=>rows().length===3);
      if(!rows()[0].textContent.includes('同步异常')||!rows()[1].textContent.includes('执行端已接单')||
        !rows()[2].textContent.includes('本地已受理'))throw Error('job attention order or dispatch state');
      button('查看全部作业（4）').click();
      if(!rows()[3].textContent.includes('已恢复关联'))throw Error('missing recovered receipt');
      const summary=rows()[0].querySelector('summary');
      summary.click();summary.focus();
      await refreshJobs('jobs',()=>rows().length===4);
      await wait(200);
      if(!summary.isConnected||!summary.parentElement.open||document.activeElement!==summary)throw Error('poll reset focused job details');
      summary.click();
      await refreshJobs('uncertain',()=>!!button('查看作业列表'));
      if(button('继续目标')||document.querySelector('dialog').textContent.includes('等待审批')||
        !document.querySelector('dialog').textContent.includes('提交结果待核对'))throw Error('ambiguous approval suggests replay');
      let jobList;
      window.addEventListener('tcode-open-goal-jobs',e=>jobList=e.detail,{once:true});
      button('查看作业列表').click();await wait(50);
      if(document.querySelector('dialog')||jobList?.sessionId!=='fixture'||jobList.workspaceId!=='workspace')
        throw Error('job list navigation lost the current session or workspace');
      await fetch('/api/fixture/exhaust');await wait(2200);
      if(detail().dataset.status!=='budget_exhausted')throw Error('budget state not shown');
      if(document.querySelector('dialog'))throw Error('polling must not open an overlay');
      detail().click();await wait(50);
      if(!button('继续目标').disabled)throw Error('exhausted budget allows resume');
      if(document.querySelector('dialog input:not([type])').value)throw Error('submitted note persisted');
      const extra=document.querySelector('dialog input[type=number]');
      if(!extra.closest('details').open||!document.body.textContent.includes('104 轮')||!document.body.textContent.includes('待核对开放时间'))throw Error('extension or verification gap missing');
      extra.value='0';extra.dispatchEvent(new Event('input',{bubbles:true}));
      if(!button('增加预算并继续').disabled)throw Error('time alone cannot extend exhausted rounds');
      extra.value='4';extra.dispatchEvent(new Event('input',{bubbles:true}));
      button('增加预算并继续').click();await wait(100);
      toggle().click();await wait(100);
      if(!toggle().checked||!button('暂停并聊天'))throw Error('switch should explain pause, never stop the goal');
      button('取消').click();button('停止目标').click();button('确认停止目标').click();await wait(100);
      if(!toggle().checked||!document.querySelector('[role=alert]')?.textContent.includes('停止失败'))throw Error('failed stop must retain enabled switch and show error');
      button('返回').click();await wait(50);
      detail().click();button('停止目标').click();button('确认停止目标').click();await wait(100);
      if(toggle().checked||document.querySelector('dialog'))throw Error('ordinary mode not restored');
      toggle().click();await wait(50);
      document.querySelector('[aria-label="目标模式设置"]').click();await wait(50);
      document.querySelector('dialog').dispatchEvent(new Event('cancel',{cancelable:true}));await wait(50);
      if(!toggle().checked||document.querySelector('dialog'))throw Error('cancel settings must not alter selected mode');
      document.querySelector('[aria-label="目标模式设置"]').click();await wait(50);
      const edit=(element,value)=>{element.value=value;element.dispatchEvent(new Event('input',{bubbles:true}));};
      if(document.querySelector('dialog textarea').value)throw Error('next goal inherited used criteria');
      edit(document.querySelector('dialog textarea'),'仅适用于工作区 A');
      const inputs=document.querySelectorAll('dialog input[type=number]');
      edit(inputs[0],'2');edit(inputs[1],'12');
      document.querySelector('dialog [role=switch]').click();
      button('保存设置').click();await wait(50);
      button('切换工作区').click();await wait(100);
      if(toggle().checked||toggle().disabled)throw Error('switch did not reset context');
      toggle().click();edit(chat,'工作区 B 的新目标');button('发送').click();await wait(100);
    })()`);
    assert.equal(writes[0].workspace_id,'workspace');assert.equal(writes[0].criteria,'报告包含三个术语及解释');
    assert.equal(writes[0].from_chat,true);assert.equal(writes[1].note,'面向初学者');
    assert.deepEqual(writes.slice(1,-1).map(v=>v.action),['guide','pause','edit','resume','resume','stop','stop']);
    assert.equal(writes[4].note,'这次只核对时间');assert.equal(writes[5].note,'');
    assert.deepEqual(writes.at(-1),{workspace_id:'workspace-b',objective:'工作区 B 的新目标',from_chat:true,reasoning_effort:'medium',max_rounds:8,max_minutes:30,auto_approve_reviews:false,max_auto_computations:3});
    assert.equal(writes[5].extra_rounds,4);assert.equal(writes[5].extra_minutes,15);
    console.log('PASS: desktop goal opt-in, pause/resume, budget confirmation, stop and hidden IDs');
    console.log('PASS: approval reconciliation, job progress, attention order and disclosure focus survive refresh');
    window.setSize(440,760);
    await window.loadURL(`http://127.0.0.1:${server.httpServer.address().port}/tests/acceptance/goal-experiments.html`);
    await window.webContents.executeJavaScript(`(async()=>{
      const wait=ms=>new Promise(r=>setTimeout(r,ms));
      const until=async(what,condition)=>{
        for(let i=0;i<100;i++){if(condition())return;await wait(40);}
        throw Error(what+' '+document.body.innerText.slice(-600));
      };
      const plan=()=>JSON.parse(document.querySelector('#result').dataset.plan);
      const choose=value=>{
        const input=document.querySelector('.experiment-inputs select');
        input.value=value;input.dispatchEvent(new Event('change',{bubbles:true}));
      };
      await until('changed parent blocks creation',()=>document.querySelector('#create')?.disabled&&document.body.innerText.includes('父文件已变化'));
      document.querySelector('.experiment-inputs [role=alert] button').click();
      await until('inherit is not an empty list',()=>plan().ready&&!('inputs' in plan()));
      choose('replace');
      await until('new inputs require preview',()=>!plan().ready&&document.querySelector('.experiment-file-list input'));
      if(document.body.innerText.includes('private-project-file.csv'))throw Error('project file shown as workspace input');
      document.querySelector('.experiment-file-list input').click();
      if(!document.querySelector('#create').disabled)throw Error('stale plan enabled');
      choose('empty');document.querySelector('#release').click();await wait(120);
      if(!plan().ready||plan().inputs.length)throw Error('late response replaced explicit empty inputs');
      choose('replace');document.querySelector('.experiment-file-list input').click();
      await until('new version selected',()=>plan().ready&&plan().inputs[0].sha256==='b'.repeat(64));
      const sides=document.querySelector('.experiment-sides');
      if(!sides.innerText.includes('a'.repeat(64))||!sides.innerText.includes('b'.repeat(64)))throw Error('same path versions not shown');
      document.querySelector('.experiment-differences details:last-child').open=true;
      if(!document.body.innerText.includes('核对仪器漂移')||document.body.innerText.includes('"objective"'))throw Error('raw snapshot displayed');
      if(document.querySelector('main').scrollWidth>window.innerWidth+1)throw Error('narrow comparison overflow');
    })()`);
    console.log('PASS: experiment input inheritance, empty selection, stale preview and narrow comparison');
  }catch(error){console.error(error);process.exitCode=1;}finally{if(window)window.destroy();if(server)await server.close();app.exit(process.exitCode || 0);}
});
