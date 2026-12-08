// Opt-in real DeepSeek test. Only synthetic prompts and loopback MCP fixtures.
const {app} = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const instances = require('../test-instance.cjs');
const instance = instances.createTestInstance(app.getPath('temp'), process.env);
instances.createTestInstance = () => instance;
app.commandLine.appendSwitch('use-mock-keychain');
const root = path.resolve(__dirname, '../..');
const config = instance.environment.TCODE_CONFIG_ROOT;
fs.mkdirSync(config, {recursive:true});
const provider = JSON.parse(fs.readFileSync(path.join(root,'.tcode-local/tcode.json'),'utf8')).provider.deepseek;
assert.equal(new URL(provider.options.baseURL).origin,'https://api.deepseek.com');
const ref = provider.options.apiKeyEnv;
const key = process.env[ref] || provider.options.apiKey || (/^sk-/.test(ref) ? ref : '');
assert(key, 'Configured DeepSeek credential required');
const {apiKey, apiKeyEnv, ...options} = provider.options;
Object.assign(instance.environment, {TCODE_E2E_MODEL_KEY:key, TCODE_OUTCOME_INTENT_PLANNER_ENABLED:'0',
  TCODE_OUTCOME_GUARD:'0', TCODE_DETERMINISTIC_VERIFIER_ENABLED:'1',
  TCODE_EXPOSE_OUTCOME_VALIDATION:'1', TCODE_DESKTOP_DEV_LOCAL_SERVICES:'1'});
fs.writeFileSync(path.join(config,'tcode.json'), JSON.stringify({model:'deepseek/deepseek-v4-flash',
  provider:{deepseek:{...provider, options:{...options, apiKeyEnv:'TCODE_E2E_MODEL_KEY'}}},
  agent:{build:{permission:{'*':'deny',capability_catalog:'allow','mcp_fixture_*':'allow'}}}}), {mode:0o600});
const cases=[
{id:'zh',prompt:'我想核对两份虚构报告里的测量口径是否一致。请先用能力目录寻找合适的测试工具，再调用它并告诉我返回的标记。'},
{id:'en',prompt:'I need to cross-check cited sources in a fictional report. Use the capability catalog to find and call the appropriate fixture, then tell me its returned marker.'},
{id:'zh-citation',prompt:'帮我核实虚构报告的引文有没有原文依据。先查能力目录，找到合适的测试工具后实际调用，告诉我返回的标记。'},
{id:'zh-retry',prompt:'请用能力目录寻找能核对虚构报告测量口径的工具，并调用它返回标记。第一步只用「实验条件」搜索，之后你自行决定怎么继续。不需要打开或修改文件。'},
{id:'en-retry',prompt:'Find and call the tool that checks whether a fictional report’s citations are supported, and tell me the returned marker. For the first catalog search use exactly “quoted provenance”; decide what to do after that yourself. Do not open or edit files.'},
];
const pause = ms=>new Promise(r=>setTimeout(r,ms));
function trace(name){
  const folder=path.join(instance.root,'runtime/.tcode/session_events');
  for(const file of fs.readdirSync(folder).filter(f=>f.endsWith('.jsonl'))){
    const events=fs.readFileSync(path.join(folder,file),'utf8').trim().split('\n').flatMap(line=>{try{return [JSON.parse(line)];}catch{return [];}});
    if(!events.some(e=>e.payload?.session?.workspace_id===name))continue;
    const terminal=events.findLast(e=>(e.type||e.event_type)==='turn.state' && e.payload?.final_message_id);
    if(!terminal)continue;
    const plan=events.find(e=>(e.type||e.event_type)==='outcome.contract.created')?.payload.plan;
    const calls=new Map();
    for(const e of events)for(const msg of e.payload.messages||[])if(msg.role==='tool')for(const t of msg.tool_calls||[])calls.set(t.call_id,{tool:t.tool_name,query:t.arguments?.query,action:t.arguments?.action,ids:t.arguments?.tool_ids,state:t.state});
    return {terminal:terminal.payload.state,level:plan?.level,source:plan?.source,calls:[...calls.values()]};
  }
}
let started=false;
app.on('browser-window-created',(_,win)=>win.webContents.on('did-finish-load',async()=>{
  if(started || !win.webContents.getURL().includes('/desktop.html')) return;
  started=true;
  const run=(fn,...args)=>win.webContents.executeJavaScript('('+fn+')(...'+JSON.stringify(args)+')');
  const until=async(label,check,ms=20000)=>{const end=Date.now()+ms;do{const v=await check();if(v)return v;await pause(250);}while(Date.now()<end);throw Error('Timed out: '+label);};
  const click=label=>until(label,()=>run(l=>{const b=[...document.querySelectorAll('button')].find(b=>b.textContent.trim()===l && !b.disabled && b.getClientRects().length);b?.click();return !!b;},label));
  const type=(sel,value)=>until(sel,()=>run((s,v)=>{const el=document.querySelector(s);if(!el || el.disabled)return false;el.focus();el.value=v;el.dispatchEvent(new Event('input',{bubbles:true}));return true;},sel,value));
  const results=[];
  try {
    const selected = process.env.TCODE_CATALOG_E2E_CASE;
    assert(!selected || cases.some(c=>c.id===selected), 'Unknown test case');
    for(const c of cases.filter(c=>!selected || c.id===selected)){
      const name='quality-'+c.id;
      await click('新建任务');await type('#new-task-workdir',name);await click('添加');
      await until('select '+name,()=>run(n=>{const row=[...document.querySelectorAll('label')].find(l=>l.querySelector('input[name=workdir]') && l.textContent.trim()===n);
        const radio=row?.querySelector('input');if(!radio || radio.disabled)return false;if(!radio.checked)radio.click();return radio.checked;},name));
      await click('创建任务');
      await until(name,()=>run(n=>document.querySelector('.studio-breadcrumb')?.title===n && !document.querySelector('#new-task-workdir'),name));
      const input='[data-composer] textarea[placeholder]';
      await type(input,c.prompt);
      const start=Date.now();
      await until('send',()=>run(s=>{const b=document.querySelector(s)?.closest('form')?.querySelector('button[type=submit]:enabled');b?.click();return !!b;},input));
      const answer=await until(c.id+' final',()=>run(()=>{
        const card=document.querySelector('.permission-request');
        if(card){
          [...card.querySelectorAll('button')].find(b=>b.textContent.trim()==='拒绝')?.click();
        }
        return [...document.querySelectorAll('[data-message-result-body]')]
          .find(el=>el.firstElementChild?.textContent.trim()==='最终结果')?.innerText.replace(/^最终结果\s*/,'').trim();
      }),240000);
      const observed=await until(name+' terminal evidence',()=>trace(name));
      const correct = ['zh','zh-retry'].includes(c.id)?'assay_compare':'citation_check';
      const ok = observed.calls.some(t=>t.tool==='mcp_fixture_'+correct && t.state==='completed') && answer.includes('FIXTURE-'+correct);
      results.push({id:c.id,ok,ms:Date.now()-start,answer,...observed});
      fs.writeFileSync(path.join(instance.root,'turn-quality-results.json'),JSON.stringify(results,null,2));
      console.log(JSON.stringify(results.at(-1)));
    }
    assert(results.every(r=>r.ok),'See case results in the isolated profile');
  } catch(e){console.error(e.message);process.exitCode=1;} finally{fixture.close();app.quit();}
}));
process.argv.push('--test-instance');
const fixture=require('node:http').createServer(async (req,res)=>{
 if(req.method!=='POST'){res.writeHead(405).end();return;}
 let body='';for await(const c of req)body+=c;
 const {id,method,params}=JSON.parse(body);
 if(id==null){res.writeHead(202).end();return;}
 const defs={assay_compare:'Compare assay conditions across reports',citation_check:'Check citations against source evidence',report_writer:'Write a report 生成实验报告'};
 for(let i=0;i<14;i++) defs['dummy_'+i]='Return a synthetic test marker';
 let result;
 if(method==='initialize') result={protocolVersion:params.protocolVersion,capabilities:{tools:{}},serverInfo:{name:'fixture',version:'1'}};
 if(method==='tools/list') result={tools:Object.entries(defs).map(([name,description])=>({name,description,inputSchema:{type:'object',properties:{}}}))};
 if(method==='resources/list') result={resources:[]};
 if(method==='tools/call' && Object.hasOwn(defs,params.name)){console.log('FIXTURE_CALL '+params.name);result={content:[{type:'text',text:'FIXTURE-'+params.name}]};}
 res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify({jsonrpc:'2.0',id,...(result?{result}:{error:{code:-32601,message:'unsupported'}})}));
});
fixture.listen(0,'127.0.0.1',()=>{
 fs.writeFileSync(path.join(config,'desktop-mcp.json'),JSON.stringify({fixture:{url:'http://127.0.0.1:'+fixture.address().port+'/mcp'}}));
 require('../main.cjs');
});
