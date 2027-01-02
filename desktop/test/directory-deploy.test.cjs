const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { createHash } = require('node:crypto');
const { deployments, environment, authorizationURL, wranglerLogin } = require('../directory-deploy.cjs');
const { mobileHost, localSession } = require('../mobile-host.cjs');

const accounts = ['a', 'b'].map(letter=>({id:letter.repeat(32),name:'Lab '+letter}));
const directory = 'https://example.lab.workers.dev';
const login = {method:'login'};
const granted = {verify:()=>{},current:'',apply:change=>change};
const hash = x=>createHash('sha256').update(x).digest('hex');
function temporary(t) {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(),'phone-deploy-test-'));
  t.after(()=>fs.rmSync(folder,{recursive:true,force:true}));
  return folder;
}

test('login ignores existing Wrangler profiles, dotenv, inherited credentials and keyring', () => {
  const env = environment({HOME:'/other',PATH:'/bin',XDG_CONFIG_HOME:'/other',
    NODE_OPTIONS:'bad',WRANGLER_API_TOKEN:'bad',CLOUDFLARE_API_TOKEN:'bad',
    CF_API_KEY:'bad',CLOUDFLARE_ACCOUNT_ID:'bad',CLOUDFLARE_AUTH_USE_KEYRING:'true'},'/isolated');
  assert.equal(env.HOME,'/isolated');
  assert.equal(env.XDG_CONFIG_HOME,'/isolated');
  assert.equal(env.CLOUDFLARE_AUTH_USE_KEYRING,'false');
  assert.equal(env.WRANGLER_WRITE_LOGS,'false');
  assert.equal(JSON.stringify(env).includes('bad'),false);
  const manual = environment({HOME:'/local',CLOUDFLARE_API_TOKEN:'explicit',OTHER_SECRET:'private'});
  assert.equal(manual.CLOUDFLARE_API_TOKEN,'explicit');
  assert.equal(manual.OTHER_SECRET,undefined);
});

test('only the Wrangler login origin, localhost callback, PKCE and limited scope are accepted',()=>{
  const url = new URL('https://dash.cloudflare.com/oauth2/auth');
  const query = {redirect_uri:'http://localhost:8976/oauth/callback',response_type:'code',
    code_challenge_method:'S256',code_challenge:'challenge', state:'state',
    scope:'account:read workers_scripts:write d1:write offline_access'};
  url.search = new URLSearchParams(query).toString();
  assert.equal(authorizationURL('Open '+url.href),url.href);
  assert.equal(authorizationURL(url.href.replace('dash.cloudflare.com','example.org')),undefined);
  for(const edit of [{redirect_uri:'http://example.org/'},{code_challenge_method:'plain'},{state:''},
    {scope:query.scope+' zone:write'}]) {
    url.search = new URLSearchParams({...query,...edit}).toString();
    assert.equal(authorizationURL(url.href),undefined);
  }
});

test('one account deploys immediately, registration and publishing credentials are separate',async t=>{
  const temp=temporary(t), records=[];
  const flow=deployments({temp,login:async({home})=>{assert(fs.existsSync(home));},
    run:async(home,input)=>{assert(home.startsWith(fs.realpathSync(temp)));records.push(input);
      return input.accounts ? {accounts:accounts.slice(0,1)} : {directory};}});
  const r=await flow.start(login,granted);
  assert.equal(r.action,'route-save');
  assert.equal(r.mode,'cloudflare');
  assert.equal(records[1].account,accounts[0].id);
  assert.equal(hash(r.token),records[1].digest);
  assert(!JSON.stringify(records).includes(r.token));
  assert.deepEqual(fs.readdirSync(temp),[]);
});

test('a busy OAuth callback does not send the user to the browser',async t=>{
  const home=temporary(t), server=require('node:net').createServer(socket=>socket.destroy());
  await new Promise((resolve,reject)=>{
    server.once('error',reject);
    server.listen({host:'localhost',port:8976,exclusive:true},resolve);
  });
  t.after(()=>new Promise(resolve=>server.close(resolve)));
  let opened=false;
  await assert.rejects(wranglerLogin({home,signal:AbortSignal.timeout(6000),open:()=>{opened=true;}}),/8976/);
  assert.equal(opened,false);
  assert.deepEqual(fs.readdirSync(home),[]);
});

test('Electron can launch the real Wrangler CLI up to the login prompt and cancel twice', {timeout:35000}, async t=>{
  let exe;
  try { exe=require('electron'); } catch { return t.skip('Electron not installed'); }
  if (!fs.existsSync(exe)) return t.skip('Electron executable not installed');
  for (let attempt=0;attempt<2;attempt++) {
    const home=temporary(t);
    const controller=new AbortController();
    let prompted=0;
    const timeout=setTimeout(()=>controller.abort(),15000);
    try {
      await assert.rejects(wranglerLogin({
        home,exe,signal:controller.signal,source:{...process.env,CLOUDFLARE_API_TOKEN:'should-never-be-used'},
        open:url=>{
          if (new URL(url).origin==='https://dash.cloudflare.com') prompted++;
          controller.abort(); // never open a browser or accept a grant in automation
        },
      }),/已取消/);
      assert.equal(prompted,1);
      assert.ok(!fs.existsSync(path.join(home,'.wrangler/config/default.toml')));
    } finally {
      clearTimeout(timeout);
    }
  }
});

test('multi-account authorization is bound to the login attempt and may be cancelled',async t=>{
  const temp=temporary(t);
  let called=0;
  const flow=deployments({temp,login:async()=>{},run:async(home,input)=>{
    if(input.accounts)return {accounts};
    assert.equal(input.account,accounts[1].id);
    called++;return {directory};
  }});
  assert.deepEqual(await flow.start(login,granted),{accounts});
  await assert.rejects(flow.start({method:'select',account:'e'.repeat(32)},granted),/失效/);
  assert.equal(called,0);
  flow.cancel();
  assert.deepEqual(fs.readdirSync(temp),[]);
  await assert.rejects(flow.start({method:'select',account:accounts[1].id},granted),/失效/);
  await flow.start(login,granted);
  const result=await flow.start({method:'select',account:accounts[1].id},granted);
  assert.equal(result.directory,directory);
  assert.equal(called,1);
  assert.deepEqual(fs.readdirSync(temp),[]);
});

test('cancelled login never falls back to a manual token and can be retried',async t=>{
  let count=0, finish;
  const temp=temporary(t);
  const flow=deployments({temp,run:async()=>{count++;return {directory};},
    login:async({home,signal})=>{
      fs.writeFileSync(path.join(home,'private'),'isolated');
      await new Promise(resolve=>{finish=resolve;signal.addEventListener('abort',resolve,{once:true});});
    }});
  const result=flow.start(login,granted);
  assert.equal(typeof finish,'function');
  flow.cancel();
  await assert.rejects(result,/已取消/);
  assert.equal(count,0);
  assert.deepEqual(fs.readdirSync(temp),[]);
  const retry=await flow.start({method:'token'},granted);
  assert.equal(retry.action,'route-save');
  assert.equal(count,1);
});

test('desktop shutdown cleans up a pending login before the child resolves',async t=>{
  const temp=temporary(t);
  let done;
  const flow=deployments({temp,login:({home})=>new Promise(resolve=>{
    fs.writeFileSync(path.join(home,'private'),'isolated');
    done=resolve;
  })});
  const operation=flow.start(login,granted);
  flow.shutdown();
  assert.deepEqual(fs.readdirSync(temp),[]);
  done();
  await assert.rejects(operation,/已取消/);
  await assert.rejects(flow.start(login,granted),/已取消/);
});

test('first workers.dev enrollment requires explicit confirmation. No silent rename',async t=>{
  const temp=temporary(t);
  let accepted=false;
  const calls=[];
  const flow=deployments({temp,run:async(home,input)=>{
    calls.push(input);return input.register ? {directory} : {needsSubdomain:true};
  },confirmSubdomain:async label=>{assert.match(label,/^bt-[a-f0-9]{16}$/);return accepted;}});
  await assert.rejects(flow.start({method:'token'},granted),/未开通/);
  assert.equal(calls.length,1);
  accepted=true;
  const result=await flow.start({method:'token'},granted);
  assert.equal(result.directory,directory);
  assert.equal(calls.length,3);
  assert.equal(calls[1].digest,calls[2].digest);
});

test('an update checks the same publisher without writing new settings',async()=>{
  const flow=deployments({run:async()=>({directory})});
  assert.deepEqual(await flow.start({method:'token'},{...granted,current:directory}),{action:'route-check'});
  await assert.rejects(flow.start({method:'token'},{...granted,current:'https://old.lab.workers.dev'}),/不符/);
});

test('only uncommitted registrations can be discarded, never an uncertain result',async()=>{
  let discarded=0;
  const flow=deployments({run:async(home,input)=>{if(input.discard)discarded++;return {directory};}});
  const fail=notApplied=>async()=>{throw Object.assign(new Error('failed'),{notApplied});};
  for(const notApplied of [false,true]){
    await assert.rejects(flow.start({method:'token'},{...granted,apply:fail(notApplied)}),/failed/);
    assert.equal(discarded,Number(notApplied));
  }
});

test('a transient worker propagation delay retries the check but never creates another deployment', async()=>{
  let checks=0, runs=0;
  const flow=deployments({run:async()=>{runs++;return {directory};}});
  const seen=new Set();
  const applied=await flow.start({method:'token'},{...granted,apply:async data=>{
    seen.add(data.token);
    if(++checks===1)throw Object.assign(new Error('delay'),{notApplied:true,temporary:true});
    return true;
  }});
  assert(applied);
  assert.deepEqual([checks,runs,seen.size],[2,1,1]);
});

test('Windows idle and locked states and Linux graphical sessions are distinct',()=>{
  let state='idle';
  const host=mobileHost({platform:'win32',monitor:{getSystemIdleState:()=>state}});
  assert(host.unlocked());state='locked';assert(!host.unlocked());
  state='unknown';assert(!host.unlocked());
  const fields='User=31\nActive=yes\nRemote=no\nLockedHint=no\nType=wayland\n';
  assert(localSession(fields,31));
  for (const [from,to] of [['User=31','User=70'],['wayland','tty'],['Remote=no','Remote=yes'],
      ['LockedHint=no','LockedHint=yes'],['Active=yes','Active=no']])
    assert(!localSession(fields.replace(from,to),31));
  assert(!mobileHost({platform:'darwin',screenLocked:()=>undefined}).unlocked());
});
