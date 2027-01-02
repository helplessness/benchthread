'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { benchthread, preset } = require('../benchthread.cjs');
const { resourceTerms, quota } = require('../site-inference.cjs');
const { SiteTimeout } = require('../site-transport.cjs');

const origin = 'https://station.example.test', issuer = 'https://accounts.example.test';
const config = { origin, issuer, version: 1, instance: '2'.repeat(32) };
const profile = '3'.repeat(32);
function temp(t) {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'bt-login-'));
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }));
  return folder;
}

test('community starts without an identity endpoint, profile or network', t => {
  const root = temp(t);
  assert.equal(preset({bundled:null}), null);
  assert.equal(benchthread({ root, profile, config:null, send:assert.fail }), null);
  assert.deepEqual(fs.readdirSync(root), []);
  assert.throws(() => preset({bundled:{...config, ca:'bad'}}));
  assert.throws(() => preset({bundled:{...config, trial:true}}));
  assert.throws(() => preset({trialFile:'relative'}));
  for (const bad of [{issuer:origin}, {origin:'http://station.example.test'}, {instance:'short'}]) {
    assert.throws(() => benchthread({root, profile, config:{...config, ...bad}, send:assert.fail}));
  }
});

test('the IPC projection never includes model usage, absolute quota, or prices', () => {
  const view = { percent:0, low:true, settling:true };
  const result = resourceTerms({ kind:'model', tokens:{...view, total:400, left:3, used:397},
    remaining:3, quote:{ceiling:123, input_rate:20}, balance:view, account:'private' });
  assert.deepEqual(result, {});
  assert.deepEqual(quota({...view, total:400, left:3, used:397}), view);
  for (const changed of [{percent:101}, {percent:1}, {percent:0.1}, {percent:-1}, {low:'0'}, {settling:1}]) {
    assert.throws(() => quota({...view,...changed}));
  }
  const shared = {kind:'compute', shared_credit:true, balance:view, remaining:null};
  const quote = {basis:'quantity', unit_rate:2, unit_size:3, ceiling:20};
  assert.deepEqual(resourceTerms({...shared, quote:{...quote, quote_id:'secret'}}), { balance:view, quote });
  assert.throws(() => resourceTerms({...shared, remaining:1}));
  assert.throws(() => resourceTerms({...shared, quote:{...quote, unit_size:0}}));
  assert.throws(() => resourceTerms({...shared, quote:{...quote, basis:'elapsed_ms'}}));
});

test('explicit consent is mandatory and an unavailable issuer never blocks an independent provider', async t => {
  const root = temp(t);
  let calls = 0;
  const send = async () => { ++calls; throw new SiteTimeout('private detail'); };
  const client = benchthread({root, profile, config, send});
  t.after(() => client.close());
  const input = {action:'login', email:'tester@example.test', password:'synthetic-password'};
  assert((await client.act(input)).error);
  assert.equal(calls, 0);
  const failed = await client.act({...input, approved:true});
  assert(!failed.signedIn && failed.error && !failed.error.includes('private detail'));
  assert.equal(calls, 1);
  const fallback = client.combine({run:async()=>['independent']});
  assert.deepEqual(await fallback.run({action:'models'}, ()=>{}, new AbortController().signal), ['independent']);
  assert.equal(calls, 1);
});

test('a damaged device file is removed locally without transport', async t => {
  const root = temp(t);
  const client = benchthread({root, profile, config, send:assert.fail});
  t.after(() => client.close());
  const file = path.join(root, 'benchthread', profile+'.device');
  fs.writeFileSync(file, 'corrupt', {mode:0o600});
  const result = await client.act({action:'status'});
  assert(!result.signedIn && result.notice);
  assert.equal(fs.existsSync(file), false);
});
