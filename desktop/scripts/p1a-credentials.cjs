// Loopback-only. Inert credentials and a test vault never touch a system keychain.
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const {startBackend} = require('../backend.cjs');
const {modelSecrets, requestModelSettings} = require('../model-secrets.cjs');
const {createTestInstance} = require('../test-instance.cjs');

const projectRoot = path.resolve(__dirname, '../..');
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'p1a-model-'));
const fixture = createTestInstance(dir, {PATH:process.env.PATH, TMPDIR:dir, LANG:'en_US.UTF-8'});
const values = new Map();
const storage = {
  isEncryptionAvailable: () => true,
  encryptString: text => { const ref = crypto.randomUUID(); values.set(ref, text); return Buffer.from(ref); },
  decryptString: data => values.get(data.toString()),
};
const canaries = Object.fromEntries(['alpha','beta'].map(k => [k,'tc-invalid-' + crypto.randomUUID()]));
const received = [];
const server = http.createServer(async (req,res) => {
  let text = '';
  for await (const chunk of req) text += chunk;
  const id = req.url.split('/')[1];
  const ok = Object.hasOwn(canaries,id) && req.headers.authorization === 'Bearer '+canaries[id]
    && !text.includes('tc-invalid-') && JSON.parse(text).model === 'fixture';
  received.push([id,ok]);
  res.writeHead(ok ? 200 : 403, {'Content-Type':'application/json'});
  res.end(JSON.stringify({choices:[{message:{role:'assistant',content:'OK'}}]}));
});

// Observe the actual backend while an approved adapter holds its credential.
// Child probes exercise launcher environments, not production compute or plugins.
const probe = String.raw`
import json, os, pathlib, runpy, subprocess, sys
sys.path.insert(0, os.getcwd())
from tcode_agent.config.options import DesktopKeyChannel
original = DesktopKeyChannel.lookup
check_process = """import json, os, sys
print(json.dumps([k for k,v in os.environ.items() if v.startswith('tc-invalid-') or k.startswith('TCODE_DESKTOP_MODEL_')]))
assert not any(v.startswith('tc-invalid-') for v in sys.argv)
try: os.fstat(4)
except OSError: pass
else: raise RuntimeError('inherited credential channel')
"""
def observe(self, name, service, *, check):
    value = original(self, name, service, check=check)
    if not check:
        from tcode_agent.config.options import service_credential
        from tcode_agent.external_harness.security import minimal_environment
        from tcode_agent.runtime.desktop_permissions import host_command_environment
        from tcode_agent.maintenance.runtime import child_options
        from mcp.client.stdio import get_default_environment
        result = {'backend': [k for k,v in os.environ.items() if v.startswith('tc-invalid-')]}
        assert value.startswith('tc-invalid-') and not self.pipe.get_inheritable()
        # One service comes from the parent. The other comes from desktop.env.
        artifact = service_credential('artifact', 'TMCP_ARTIFACT_API_TOKEN')
        audio = service_credential('transcription', 'TCODE_GROQ_API_KEY')
        assert artifact.startswith('tc-invalid-artifact-') and audio.startswith('tc-invalid-voice-')
        assert not service_credential('artifact',name)
        assert not service_credential('artifact','TCODE_GROQ_API_KEY')
        assert not service_credential('transcription','TMCP_ARTIFACT_API_TOKEN')
        assert not service_credential('artifact','TCODE_BOOTSTRAP_PASSWORD')
        for label, options in [
            ('tool',{'env':host_command_environment()}), ('terminal',{}),
            ('external_agent',{'env':minimal_environment()}), ('plugin',{'env':dict(os.environ)}),
            ('mcp',{'env':get_default_environment()}), ('worker',child_options())]:
            cmd = [sys.executable, '-B', '-c', check_process]
            if label == 'terminal':
                cmd = ['/bin/sh', '-c', 'exec "$@"', 'sh', *cmd]
            result[label] = json.loads(subprocess.check_output(cmd, **options))
        with (pathlib.Path.home()/'observations').open('a') as f:
            print(json.dumps(result), file=f)
    return value
DesktopKeyChannel.lookup = observe
runpy.run_module('tcode_agent.server.desktop_launcher', run_name='__main__')
`;
async function main(){
  const python = process.env.TCODE_DESKTOP_PYTHON || path.join(projectRoot,'.desktop-venv/bin/python');
  const wrapper = path.join(dir,'python');
  fs.writeFileSync(path.join(fixture.environment.HOME,'probe.py'), probe);
  fs.writeFileSync(wrapper,'#!/bin/sh\nexec '+JSON.stringify(python)+' -B "$HOME/probe.py"\n',{mode:0o700});
  await new Promise(resolve => server.listen(0, '127.0.0.1',resolve));
  const serviceEnv = path.join(dir,'desktop.env');
  fs.writeFileSync(serviceEnv, 'TCODE_GROQ_API_KEY=tc-invalid-voice-'+crypto.randomUUID()+'\n',
    {mode:0o600, flag:'wx'});
  let vault;
  const calls = [];
  const logPath = path.join(fixture.root,'logs/backend.log');
  const service = startBackend({projectRoot, python:wrapper, runtimeRoot:path.join(fixture.root,'runtime'), logPath,
    environment:{...fixture.environment, TCODE_DESKTOP_PAUSE_REMOTE_SERVICES:'1', TCODE_ENV_FILE:serviceEnv,
      TMCP_ARTIFACT_API_TOKEN:'tc-invalid-artifact-'+crypto.randomUUID(),
      TCODE_DESKTOP_MODEL_ALPHA_KEY:canaries.alpha, TCODE_DESKTOP_MODEL_BETA_KEY:canaries.beta,
      OPENAI_API_KEY:canaries.beta, TCODE_BOOTSTRAP_PASSWORD:canaries.alpha},
    onReserved: ({instance}) => { vault = modelSecrets(fixture.root, storage, instance); return {}; },
    modelSecret:(name,endpoint,action) => {
      if(action==='read') calls.push(name);
      return vault.lookup(name,endpoint);
    },
  });
  try {
    const origin = await service.ready;
    const cookies = {get:async()=>[{name:'tcode_desktop_gate', value:service.token}]};
    async function invoke(action,id,extra={}) {
      const payload = {action,id,kind:'chat',name:'model '+id,models:['fixture'],protocol:'openai_compatible',
        base_url:'http://127.0.0.1:'+server.address().port+'/'+id+'/v1/', ...extra};
      const result = await requestModelSettings(payload, vault, cookies, origin, service.token, (url,opts)=>{
        assert(!opts.body.includes('tc-invalid-'));
        return fetch(url,opts);
      });
      assert(!JSON.stringify(result).includes('tc-invalid-'));
      return result;
    }
    for (const id of ['alpha','beta']) {
      const saved = await invoke('save',id,{api_key:canaries[id]});
      assert(saved.services?.find(s=>s.id===id)?.key_saved, saved.message);
    }
    assert.equal(calls.length,0);
    assert.equal((await invoke('test','alpha',{base_url:'http://127.0.0.1:'+server.address().port+'/beta/v1'})).ok,false);
    assert.equal(calls.length,0);
    for (const id of ['alpha','beta']) {
      const result = await invoke('test',id);
      assert(result.ok && result.text_verified,result.message);
    }
    assert.deepEqual(received,[['alpha',true],['beta',true]]);
    assert.deepEqual(calls,['TCODE_DESKTOP_MODEL_ALPHA_KEY','TCODE_DESKTOP_MODEL_BETA_KEY']);
    const observations=fs.readFileSync(path.join(fixture.environment.HOME,'observations'),'utf8').trim().split('\n').map(x=>JSON.parse(x));
    assert.equal(observations.length,2);
    for (const row of observations) for (const seen of Object.values(row)) assert.deepEqual(seen,[]);
    assert.deepEqual(modelSecrets(fixture.root,storage,'a'.repeat(32)).read(),{});
    for (const item of [logPath,path.join(fixture.root,'runtime/config/tcode.json')]) {
      assert(!fs.readFileSync(item,'utf8').includes('tc-invalid-'));
    }
    console.log('PASS F06',JSON.stringify({received,reads:calls, markers:observations, serviceSources:['parent','desktop.env'],wrongPurpose:0, changedEndpoint:0,otherInstance:0,logAndConfig:0}));
  } finally { await service.stop(); }
}
main().catch(error=>{console.error(error.message);process.exitCode=1;}).finally(()=>{
  server.close();
  if(process.env.TCODE_DESKTOP_KEEP_TEST_DATA==='1') console.log('EVIDENCE '+dir);
  else fs.rmSync(dir,{recursive:true,force:true});
});
