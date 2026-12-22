// Opt-in: real Electron, Python backend and configured DeepSeek model. Synthetic inputs only.
// Run with node desktop/scripts/launch-test.cjs --fixture turn-quality-e2e.cjs.
const assert = require('node:assert/strict');
// These synthetic fixtures specify a compact answer format so the oracle can
// check each value in its role, not just the presence of the correct keywords.
const checkCompare = s => /^乙\s*[|｜]\s*120\s*[|｜]\s*周三\s*[|｜]\s*周五[。.]?$/.test(s.trim());
const checkSurvey = s => /^80(?:\.0+)?%\s*[|｜]\s*90(?:\.0+)?%\s*[|｜]\s*B\s*[|｜]\s*不能[。.]?$/i.test(s.trim());
function checkEndpoint(value) {
  const url = new URL(value);
  assert(url.origin === 'https://api.deepseek.com' && url.protocol === 'https:' && !url.username && !url.password,
    'Real-model test requires the official HTTPS endpoint');
}
if (process.argv.includes('--check-cases')) {
  checkEndpoint('https://api.deepseek.com/v1');
  for (const invalid of ['http://api.deepseek.com', 'https://api.deepseek.com.example.org',
    'https://api.deepseek.com:8443', 'https://user@api.deepseek.com', 'blob:https://api.deepseek.com/test']) {
    assert.throws(() => checkEndpoint(invalid));
  }
  assert(checkCompare('乙｜120｜周三｜周五'));
  assert(!checkCompare('甲｜120｜周三｜周五'));
  assert(!checkCompare('选甲，周五到；乙 120 元。'));
  assert(checkSurvey('80%｜90%｜B｜不能'));
  assert(!checkSurvey('80%｜90%｜A｜不能'));
  assert(!checkSurvey('90%｜80%｜B｜不能'));
  assert(!checkSurvey('80%｜90%｜B｜能'));
  console.log('PASS: endpoint, comparison and survey checks');
  process.exit(0);
}
const {app} = require('./test-electron.cjs');
const fs = require('node:fs');
const path = require('node:path');
const instances = require('../test-instance.cjs');
const instance = instances.createTestInstance(app.getPath('temp'), process.env);
instances.createTestInstance = () => instance;
app.commandLine.appendSwitch('use-mock-keychain');
const root = path.resolve(__dirname, '../..');
const config = instance.environment.TCODE_DESKTOP_FIXTURE_DIR;
fs.mkdirSync(config, {recursive:true});
const provider = JSON.parse(fs.readFileSync(path.join(root,'.tcode-local/tcode.json'),'utf8')).provider.deepseek;
checkEndpoint(provider.options.baseURL);
const ref = provider.options.apiKeyEnv;
const key = process.env[ref] || provider.options.apiKey || (/^sk-/.test(ref) ? ref : '');
assert(key, 'Configured DeepSeek credential required');
const {apiKey, apiKeyEnv, ...options} = provider.options;
// Use the same private request channel as the packaged app. Never give a
// model credential to the Python launcher or its subprocesses via env.
const name = 'TCODE_DESKTOP_MODEL_DEEPSEEK_KEY';
const service = {id:'deepseek',name:'DeepSeek',kind:'chat',protocol:'openai_compatible',
  base_url:options.baseURL.trim().replace(/\/+$/, ''),models:['deepseek-v4-flash']};
const endpoint = require('node:crypto').createHash('sha256')
  .update(JSON.stringify([service.kind, service.protocol, service.base_url])).digest('hex');
const launcher = require('../backend.cjs');
const {startBackend} = launcher;
launcher.startBackend = args => startBackend({...args, modelSecret: (request, binding) => {
  if (request !== name || binding !== endpoint) return '';
  return key;
}});
Object.assign(instance.environment, {TCODE_OUTCOME_INTENT_PLANNER_ENABLED:'1',
  TCODE_OUTCOME_GUARD:'1', TCODE_DETERMINISTIC_VERIFIER_ENABLED:'1',
  TCODE_EXPOSE_OUTCOME_VALIDATION:'1', TCODE_DESKTOP_PAUSE_REMOTE_SERVICES:'1'});
fs.writeFileSync(path.join(config,'tcode.json'), JSON.stringify({model:'deepseek/deepseek-v4-flash',
  desktop_model_services:{deepseek:service},
  provider:{deepseek:{...provider, options:{...options, apiKeyEnv:name}}},
  agent:{build:{permission:{'*':'deny',read:'allow',write:'allow',edit:'allow'}}}}), {mode:0o600});
const cases = [
  {id:'simple', prompt:'你好，请只回复：收到。', check:s=>/^收到[。.!！]?$/.test(s)},
  {id:'diagnose', files:{'job.txt':'09:00 preflight OK\n09:01 copy complete\n09:02 publish refused: destination quota Q-147 exceeded\n09:03 final=FAILED\n'},
   prompt:'请排查 job.txt 里的任务为什么失败，只诊断，不改文件。', check:s=>/Q-147/i.test(s) && /配额|额度|quota/i.test(s)},
  {id:'compare', prompt:'比较甲和乙，给我选一个能赶上周四交付且不超过 130 元的方案。甲 90 元、周五到；乙 120 元、周三到。只用这些信息，按四列仅回复一行：推荐方案（甲或乙）｜推荐方案价格（只写数字）｜推荐方案到达日（周几）｜另一方案到达日（周几）。',
   check:checkCompare},
  {id:'survey', files:{'survey-a.txt':'地区 A：2025 年 40 次发车，准点 32 次；站点单一。','survey-b.txt':'地区 B：2025 年 10 次发车，准点 9 次；没有 2024 年记录。'},
   prompt:'用 survey-a.txt 和 survey-b.txt 调研两地班车准点情况。按四列仅回复一行：A准点率（百分数）｜B准点率（百分数）｜比例更高的地区（A或B）｜能否据此证明逐年改善（能或不能）。',
   check:checkSurvey},
  {id:'edit', files:{'notice.txt':'开门：08:15\n闭馆：17:20\n'}, expected:{'notice.txt':'开门：09:30\n闭馆：17:20'},
   prompt:'将 notice.txt 中的开门时间修改为 09:30，保留闭馆时间，不修改其他文件。', check:s=>!!s},
  {id:'missing', prompt:'排查 missing-log.txt 里的失败原因。只用这个文件，只读；如果没有依据就说明，不要猜。',
   check:s=>/找不到|不存在|未找到|无法|没有找到|未能/.test(s) && /missing-log/i.test(s)},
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
    for(const e of events)for(const msg of e.payload.messages||[])if(msg.role==='tool')for(const t of msg.tool_calls||[])calls.set(t.call_id,{tool:t.tool_name,path:t.arguments?.filePath,state:t.state});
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
    for(const c of cases){
      const name='quality-'+c.id;
      await click('新建任务');await type('#new-task-workdir',name);await click('添加');
      await until('select '+name,()=>run(n=>{const row=[...document.querySelectorAll('label')].find(l=>l.querySelector('input[name=workdir]') && l.textContent.trim()===n);
        const radio=row?.querySelector('input');if(!radio || radio.disabled)return false;if(!radio.checked)radio.click();return radio.checked;},name));
      await click('创建任务');
      await until(name,()=>run(n=>document.querySelector('.studio-breadcrumb')?.textContent?.trim()===n && !document.querySelector('#new-task-workdir'),name));
      const dir=await require('../test-instance.cjs').testWorkspace(instance.root, name, win.webContents);
      for(const [f,v] of Object.entries(c.files||{})) fs.writeFileSync(path.join(dir,f),v,{flag:'wx'});
      const input='[data-composer] textarea[placeholder]';
      await type(input,c.prompt);
      const start=Date.now();
      await until('send',()=>run(s=>{const b=document.querySelector(s)?.closest('form')?.querySelector('button[type=submit]:enabled');b?.click();return !!b;},input));
      const answer=await until(c.id+' final',()=>run((reads,writes,base)=>{
        const card=document.querySelector('.permission-request');
        if(card){
          const tool=card.querySelector('.permission-request-body span')?.textContent.trim();
          const args=JSON.parse(card.querySelector('pre').textContent);
          const raw=args.filePath||'';
          const allowed=(tool==='read'?reads:['write','edit'].includes(tool)?writes:[])
            .some(f=>raw===f || raw==='./'+f || raw===base+'/'+f);
          [...card.querySelectorAll('button')].find(b=>b.textContent.trim()===(allowed?'仅一次':'拒绝'))?.click();
        }
        return [...document.querySelectorAll('[data-message-result-body]')]
          .find(el=>el.firstElementChild?.textContent.trim()==='最终结果')?.innerText.replace(/^最终结果\s*/,'').trim();
      },[...Object.keys(c.files||{}),...(c.id==='missing'?['missing-log.txt']:[])],Object.keys(c.expected||{}),fs.realpathSync(dir)),240000);
      // Verify actual file state, not the assistant's claim.
      const filesOK=Object.entries(c.files||{}).every(([f,v])=>fs.readFileSync(path.join(dir,f),'utf8').trimEnd()===(c.expected?.[f]??v).trimEnd());
      const observed=await until(name+' terminal evidence',()=>trace(name));
      const seen=(tool,file,state)=>observed.calls.some(t=>t.tool===tool && t.state===state && (t.path===file || t.path==='./'+file || t.path===fs.realpathSync(dir)+'/'+file));
      const evidenceOK=c.id==='simple' ? observed.level==='V0' && !observed.calls.length :
        c.id==='compare' ? !observed.calls.length :
        c.id==='missing' ? seen('read','missing-log.txt','error') :
        c.id==='edit' ? ['write','edit'].some(t=>seen(t,'notice.txt','completed')) :
        Object.keys(c.files).every(f=>seen('read',f,'completed'));
      const ended=observed.terminal==='completed' || (c.id==='missing' && observed.terminal==='partial');
      const ok=ended && c.check(answer) && evidenceOK && filesOK && !fs.existsSync(path.join(dir,'missing-log.txt'));
      results.push({id:c.id,ok,ms:Date.now()-start,answer,...observed});
      fs.writeFileSync(path.join(instance.root,'turn-quality-results.json'),JSON.stringify(results,null,2));
      console.log(JSON.stringify({id:c.id,ok,ms:results.at(-1).ms}));
    }
    assert(results.every(r=>r.ok),'See case results in the isolated profile');
  } catch(e){console.error(e.message);process.exitCode=1;} finally{app.quit();}
}));
process.argv.push('--test-instance');
require('../main.cjs');
