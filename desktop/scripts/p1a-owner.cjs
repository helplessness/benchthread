// Two separate source installs, a single empty physical root. This exercises
// the real backend launcher, not a test lock or a simulated scheduler.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {createHash} = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {createTestInstance} = require('../test-instance.cjs');
const src = path.resolve(__dirname, '../..');
const python = process.env.TCODE_DESKTOP_PYTHON || path.join(src, '.desktop-venv/bin/python');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'p1a-owner-'));
const {root,environment} = createTestInstance(temp, {PATH:process.env.PATH, TMPDIR:temp, LANG:'en_US.UTF-8'});
const runtime = path.join(root,'runtime'), alias = path.join(temp,'alias');
const probe = path.join(root,'probe.py');
const runner = path.join(root,'launcher');
const calls = path.join(environment.HOME,'scheduler.jsonl');
const children = [];
const hash = value => createHash('sha256').update(value).digest('hex');
const folder = name => path.join(temp,name);
fs.mkdirSync(runtime, {mode:0o700});
fs.symlinkSync(runtime, alias, 'dir');
fs.writeFileSync(probe, String.raw`
import asyncio, json, os, pathlib, runpy, sys
from pathlib import Path
base = Path.cwd()
sys.path[:0] = [str(base), str(base / 'packages/artifact-sdk/src')]
original = asyncio.create_task
def record(coro, *args, **kwargs):
    task = original(coro, *args, **kwargs)
    if task.get_name() == 'tcode-scheduled-task-loop':
        assert Path(coro.cr_code.co_filename).resolve().is_relative_to(base.resolve())
        with (Path.home()/'scheduler.jsonl').open("a") as f:
            print(json.dumps(dict(pid=os.getpid(),source=base.name)),file=f)
    return task
asyncio.create_task = record
runpy.run_module('tcode_agent.server.desktop_launcher',run_name='__main__')
`);
fs.writeFileSync(runner,'#!/bin/sh\nexec '+JSON.stringify(python)+' -B '+JSON.stringify(probe)+'\n',{mode:0o700});
const installs = ['install-a','install-b'].map(folder);
async function run(){
  const entries = execFileSync('git',['ls-files','--cached','--others','--exclude-standard','-z','--',
    'tcode_agent','desktop/backend.cjs','desktop/backend.sh','packages/artifact-sdk/src','scripts'],
    {cwd:src,encoding:'utf8',maxBuffer:4*1024*1024}).split('\0').filter(Boolean);
  for (const project of installs) for (const entry of entries) {
    const source = path.join(src,entry), destination = path.join(project,entry);
    if (!fs.existsSync(source)) continue;
    assert.ok(fs.lstatSync(source).isFile());
    fs.mkdirSync(path.dirname(destination),{recursive:true});
    fs.copyFileSync(source,destination,fs.constants.COPYFILE_FICLONE);
  }
  const reservations = [];
  const start = (index, runtimeRoot, log) => {
    const projectRoot = installs[index];
    const child = require(path.join(projectRoot, 'desktop/backend.cjs')).startBackend({
      projectRoot, python:runner, runtimeRoot, logPath:path.join(root,'logs',log),
      environment:{ ...environment, TCODE_DESKTOP_PAUSE_REMOTE_SERVICES:'1' },
      onReserved:receipt => {
        assert.equal(receipt.root,fs.realpathSync(runtime));
        assert.equal(receipt.background,true);
        reservations.push(receipt);
        return {};
      },
    });
    children.push(child);
    return child;
  };
  const observations = () => fs.readFileSync(calls,'utf8').trim().split('\n').map(line => JSON.parse(line));
  const contestants = [start(0,runtime,'a.log'), start(1,alias,'b.log')];
  const decisions = await Promise.allSettled(contestants.map(service => service.ready));
  const winner = decisions.findIndex(result => result.status === 'fulfilled');
  assert.ok(winner >= 0, decisions.map(r=>String(r.reason)).join(' '));
  const loser = 1-winner;
  assert.match(String(decisions[loser].reason),/owner_busy/);
  assert.equal(fs.existsSync(path.join(root,'logs',loser?'b.log':'a.log')),false);
  assert.equal(reservations.length,1);
  const active = contestants[winner];
  const address = decisions[winner].value;
  const credential = 'tcode_desktop_gate='+active.token;
  const identity = async (url, cookie) => fetch(url+'/api/auth/me',{headers:{Cookie:cookie}});
  for (const invalid of ['', 'tcode_auth_session=fake', 'tcode_desktop_gate='+contestants[loser].token]) {
    assert.equal((await identity(address,invalid)).status,403);
  }
  const me = await (await identity(address,credential+'; tcode_auth_session=fake')).json();
  assert.equal(me.user.user_id, 'local-'+reservations[0].instance);
  assert.deepEqual(observations(), [{pid:active.child.pid, source:path.basename(installs[winner])}]);
  const portPath = path.join(runtime,'.tcode/desktop-port.json');
  const portBefore = fs.readFileSync(portPath);
  const extra = start(loser, path.join(alias,'.'),'third.log');
  await assert.rejects(extra.ready,/owner_busy/);
  assert.equal(reservations.length,1);
  assert.equal(observations().length,1);
  assert.deepEqual(fs.readFileSync(portPath),portBefore);
  console.log('PASS', JSON.stringify({contenders:2, simultaneousIdentities:reservations.length,
    schedulers:observations(), loser:'owner_busy', third:'owner_busy', gateDenials:3, loserLog:false,
    ownerDigest:hash(me.user.user_id)}));
  await active.stop();
  const replacement = start(loser, alias,'reopen.log');
  const reopened = await replacement.ready;
  assert.equal((await identity(reopened,credential)).status,403);
  assert.equal((await (await identity(reopened,'tcode_desktop_gate='+replacement.token)).json()).user.user_id,me.user.user_id);
  assert.equal(reservations.length,2);
  assert.equal(reservations[1].instance,reservations[0].instance);
  assert.equal(observations().length,2);
  assert.equal(observations()[1].pid,replacement.child.pid);
  assert.notEqual(observations()[0].source, observations()[1].source);
  assert.equal((await (await fetch(reopened+'/api/health',{headers:{
    Cookie:'tcode_desktop_gate='+replacement.token}})).json()).maintenance.dispatch_epoch,2);
  await replacement.stop();
  const count = execFileSync(python,['-B','-c',String.raw`
import pathlib,sys,sqlite3
root=pathlib.Path(sys.argv[1]).resolve()/'.tcode'
for db in ('auth.sqlite','workspaces.sqlite3'):
    con=sqlite3.connect((root/db).as_uri()+'?mode=ro&immutable=1',uri=True)
    print(con.execute('SELECT COUNT(*) FROM desktop_identity').fetchone()[0],end=' ')
    con.close()
`,runtime], {encoding:'utf8'});
  assert.equal(count.trim(),'1 1');
  console.log('PASS other installation after release, one identity row in each database, epoch 2, old Gate denied',
    JSON.stringify(observations()));
}
run().catch(err => {console.error(err);process.exitCode=1;}).finally(async () => {
  await Promise.allSettled(children.map(child=>child.stop()));
  if (process.env.TCODE_DESKTOP_KEEP_TEST_DATA==='1') console.log('EVIDENCE '+root);
  else fs.rmSync(temp,{recursive:true,force:true});
});
