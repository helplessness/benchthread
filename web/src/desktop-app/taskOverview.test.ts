import { describe, expect, it, vi } from 'vitest';
import { sourceProblem, deliveryLabel, mergeTasks, readTaskPages, reconcileTasks, type TaskSummary } from './taskOverview';
import { marker, taskHistory } from './taskHistory';
import { type Site, where } from './workbench';

const a: Site = {
  origin: 'https://one.test', name: 'S1', alias: '实验室', id: 'id1', binding: 'bound1', instance: 's1',
  status: 'online', subject: {userId:'owner1', email:'me@example.test', tenant:'lab'},
  registration: 'invite', official:false, remember:true, warning:false,
};
it('separates login, certificate review, disconnection and a failed board read', () => {
  expect(sourceProblem({site:a},false)).toBeUndefined();
  expect(sourceProblem({site:a},true)).toBe('暂不可用');
  expect(sourceProblem({site:a, recovery:{due:0,attempt:1,fallbackExpiry:1}},false)).toBe('离线');
  expect(sourceProblem({site:{...a,status:'reauth'}},true)).toBe('需登录');
  expect(sourceProblem({site:{...a,status:'review'}},true)).toBe('需核对');
  expect(sourceProblem({site:{...a,status:'checking'}},false)).toBe('连接中');
});

const b = {...a, origin:'https://two.test', id:'id2', instance:'s2', binding:'bound2'};
const c = {...a, origin:'https://office.test', id:'id3', instance:'o', binding:'bound3', official:true};
const job: TaskSummary = {
  source:'desktop', receipt:'sig', execution_id:'exec-' + '1'.repeat(32), target_label:'demo',
  session:null, detached:false, revision:1, attempt:1, check_state:'known', execution_state:'running',
  stopping:false, accepted_ms:10, updated_ms:15, allowed_actions:['cancel'], publication_state:'pending', file_required:true,
};
const siteJob: TaskSummary = {...job, source:'site', receipt:undefined, execution_id:'exec-' + '2'.repeat(32),
  session:{session_id:'one', workspace_id:'lab', generation:1}};
const local = {target:{site:a.id, binding:a.binding}, created_ms:0, workspace_id:'lab', session_id:'one',
  reference:'local1', receipt:job.receipt, execution_id:job.execution_id};
const open = vi.fn(), origin = vi.fn();

describe('P7-B execution identity, routing and delivery', () => {
  it('shows the current folder alias without confusing equal ids at another site or generation', () => {
    const project = { workspace_id:'lab', generation:1, name:'Lab', sessions:[] };
    const alias = { ...project, folder:{ alias:'本周报告', pinned:false, rank:0 } };
    const result = mergeTasks([
      {site:a, jobs:[siteJob], projects:[alias]},
      {site:b, jobs:[siteJob], projects:[{...project,name:'第二站'}]},
      {site:c, jobs:[siteJob], projects:[{...project,generation:2}]}
    ], [], new Map(), where, open, origin);
    expect(result.map(r => r.projectName)).toEqual(['本周报告', '第二站', '']);
    expect(result.every(r => r.issue.workspace?.workspace_id === 'lab')).toBe(true);
    const [gone] = mergeTasks([{site:a, jobs:[{ ...siteJob, detached:true }], projects:[alias]}],
      [], new Map(), where, open, origin);
    expect(gone.projectName).toBe('');
  });
  it('retains only original handoff proof and the local follow-up known to this computer', () => {
    const proof = {instance_id:a.instance,execution_id:job.execution_id,attempt:1,revision:job.revision,
      request_key:'sha256:'+'b'.repeat(64),acceptance:'accepted',handoff_state:'independent',
      time_limits:{total_deadline_ms:30000},run_deadline_ms:20000};
    const entry = {...job,handoff:proof};
    const [board, other] = mergeTasks([{site:a,jobs:[entry]},{site:b,jobs:[entry]}],
      [{...local,later:true}],new Map(),where,open,origin);
    expect(board.later).toBe(true);
    expect(board.unresolved).toBe(false);
    expect(board.issue.workspace?.handoff?.handoff_state).toBe('independent');
    expect(other.issue.workspace?.handoff).toBeUndefined();
    expect(other.unresolved).toBe(true);
    for (const change of [{revision:7},{attempt:2},{check_state:'unknown' as const}]) {
      const [row] = mergeTasks([{site:a,jobs:[{...entry,...change}]}],[{...local,later:false}],new Map(),where,open,origin);
      expect(row.unresolved).toBe(true);
    }
  });
  it('merges only a verified receipt, with the same execution and request ids on two sites', () => {
    const snapshots = [{site:a, jobs:[job, siteJob]}, {site:b, jobs:[job, siteJob]}];
    const two = {...local, target:{site:b.id, binding:b.binding}, reference:'local2'};
    const rows = mergeTasks(snapshots, [local, two], new Map(), where, open, origin);
    expect(new Set(rows.map(r => r.key)).size).toBe(4);
    expect(rows.map(r => r.source)).toEqual(['site:id1','site:id1','site:id2','site:id2']);
    rows[2].open?.(); rows[2].origin?.();
    expect(open).toHaveBeenCalledWith(b, job);
    expect(origin).toHaveBeenCalledWith(two);
    expect(rows[1].origin).toBeUndefined();
    expect(mergeTasks(snapshots, [local], new Map(), where, open, origin)[2].origin).toBeUndefined();
  });
  it('shows three independent remote executions plus the local board, and two more with official service', () => {
    const base = [{site:a, jobs:[job,siteJob]}, {site:b, jobs:[siteJob]}];
    const second = {...local, reference:'local3', target:{site:c.id,binding:c.binding}};
    expect(mergeTasks(base, [local], new Map(), where, open, origin)).toHaveLength(3);
    const all = mergeTasks([...base,{site:c,jobs:[job,siteJob]}], [local,second], new Map(), where, open, origin);
    expect(all).toHaveLength(5);
    expect(all.map(r => r.route)).toEqual(['本机 → 实验室','实验室','实验室','本机 → 官方云端','官方云端']);
    const newer = mergeTasks([{site:{...a,binding:'new'}, jobs:[job]}], [], new Map(), where, open, origin);
    expect(newer[0].key).toEqual(all[0].key);
    const other = mergeTasks([{site:{...a,subject:{...a.subject,userId:'B'}}, jobs:[job]}], [], new Map(), where, open, origin);
    expect(other[0].key).not.toEqual(all[0].key);
  });
  it.each([{receipt:'other'}, {target:null}, {target:{site:a.id,binding:'new'}}, {execution_id:'other'}])(
    'retains the unresolved local entry and never assigns foreign authority %o', change => {
      const rows = mergeTasks([{site:a,jobs:[job]}], [{...local,...change}], new Map(), where, open, origin);
      expect(rows.length).toBe(2);
      expect(rows[0].origin).toBeUndefined();
      expect(rows[1].open).toBeUndefined();
      expect(rows[1].issue.title).not.toContain(job.target_label);
    });
  it('correlates a still-pending local request with its trusted receipt and never invents a site job offline', () => {
    const pending = {...local,execution_id:null};
    const rows = mergeTasks([{site:a, jobs:[job]}], [pending], new Map(), where, open, origin);
    expect(rows).toHaveLength(1);
    const [offline] = mergeTasks([], [pending], new Map(), where, open, origin);
    expect(offline.status).toBe('需原账号访问');
    expect(offline.open).toBeUndefined();
    expect(offline.key).not.toContain(job.execution_id);
  });
  it('keeps input-only file grants distinct from missing published outputs', () => {
    const inline: TaskSummary = {...job, execution_state:'succeeded', check_state:'known',
      file_required:true, publication_state:'none'};
    const [row] = mergeTasks([{site:a, jobs:[inline]}], [], new Map(), where, open, origin);
    expect(row.issue.state).toBe('completed');
    expect(row.delivery).toBe('结果在本站');
    expect(deliveryLabel({...inline, publication_state:'published'})).toBe('结果待核实');
  });

  it('does not present computed but unsealed files as completed on either board', () => {
    for (const check_state of ['known', 'unknown'] as const) {
      const record: TaskSummary = {...job, check_state, execution_state:'succeeded', publication_state:'pending'};
      const [row] = mergeTasks([{site:a, jobs:[record]}], [], new Map(), where, open, origin);
      expect(row.issue.state).toBe(check_state === 'known' ? 'running' : 'pending');
      expect(row.issue.workspace?.transfer_state).toBe(check_state === 'known' ? 'publishing' : 'publication_held');
      expect(row.issue.workspace?.handoff).toBeUndefined();
      expect(row.delivery).toBe('');
    }
  });

  it('carries a confirmed pre-dispatch timeout through to the shared card without inventing a result', () => {
    const expired: TaskSummary = { ...siteJob, execution_state: 'failed', publication_state: 'none',
      reason_code: 'expired_before_send', allowed_actions: [] };
    const [row] = mergeTasks([{site:a, jobs:[expired]}], [], new Map(), where, open, origin);
    expect(row.issue.workspace?.reason_code).toBe('expired_before_send');
    expect(row.delivery).toBe('');
  });
  it('distinguishes terminal, cancel pending, unknown, cloud only and partially delivered on one board', () => {
    const done: TaskSummary = {...job, execution_state:'succeeded', publication_state:'published', delivery:{count:2,version:'v1'}};
    const snapshots = [{site:a, jobs:[done, {...siteJob,stopping:true},
      {...job, execution_id:'third', check_state:'unknown' as const}]}];
    const [first,pending,unknown] = mergeTasks(snapshots, [], new Map(), where, open, origin);
    expect(first.issue.state).toBe('completed'); expect(first.delivery).toBe('仅云端');
    expect(pending.status).toBe('取消待确认'); expect(unknown.status).toBe('待核实');
    expect(unknown.issue.workspace?.recovery?.state).toBe('retry_wait');
    expect(pending.issue.workspace?.cancellation?.state).toBe('pending');
    expect(deliveryLabel(done,new Set([0,0,3]))).toBe('已部分保存 1/2');
    expect(deliveryLabel(done,new Set([0,1]))).toBe('已保存到本机');
    expect(deliveryLabel({...done,detached:true})).toMatch(/移除/);
    expect(deliveryLabel({...done,publication_state:'pending'})).toContain('保存中');
  });
  it('delivers late pages to the original binding only and does not wait on another server', async () => {
    let defer!: (jobs:{jobs:TaskSummary[];next:null}) => void;
    let live = true;
    const slow = readTaskPages(a, () => live, () => new Promise(resolve => {defer = resolve;}));
    const fresh = await readTaskPages(b, () => true, async () => ({jobs:[siteJob], next:null}));
    expect(fresh).toEqual([siteJob]);
    live = false; defer({jobs:[job],next:null});
    expect(await slow).toBeUndefined();
  });
  it('pages through 1041 tasks and deduplicates a stale repeated revision at a boundary', async () => {
    const jobs = Array.from({length:1041}, (_,i) => ({...job, execution_id:'exec-' + i, revision:5}));
    const load = vi.fn(async (_s: Site, query?: Record<string, unknown>) => {
      const start = Number(query?.after || 1100);
      const batch = jobs.slice(start-100,start);
      return {jobs:start === 100 ? [...batch,{...batch[1],revision:1}] : batch, next:start === 100 ? null : start-100};
    });
    const result = await readTaskPages(a, () => true, load);
    expect(result).toHaveLength(1041);
    expect(result?.every(row => row.revision === 5)).toBe(true);
    expect(load).toHaveBeenCalledTimes(11);
    await expect(readTaskPages(a, () => true, async () => ({jobs:[job],next:1}))).rejects.toThrow();
  });
  it('starts quietly, catches jobs created and finished between reads, and merges an offline burst after restart', async () => {
    const snapshot = new Map<string,string>();
    const storage = {getItem:(key:string)=>snapshot.get(key) ?? null,
      setItem:(key:string,v:string)=>{snapshot.set(key,v);}, removeItem:(key:string)=>{snapshot.delete(key);}};
    const owner = await marker('one');
    const completed: TaskSummary = {...siteJob, revision:10, execution_state:'succeeded',
      publication_state:'published',delivery:{version:'v1',count:1}};
    const first = await reconcileTasks(a, [completed]);
    expect(first.finished).toEqual([]);
    const initial = await reconcileTasks(a, []);
    taskHistory(storage).checkpoint(owner, initial.cursors);
    const old = taskHistory(storage).cursors(owner);
    expect(old?.size).toBe(0);
    const burst = Array.from({length: 1041}, (_, i) => ({...completed, execution_id:'fast-' + i}));
    const resumed = await reconcileTasks(a, burst, old);
    expect(resumed.finished).toEqual(burst.map(j => j.execution_id));
    taskHistory(storage).checkpoint(owner, resumed.cursors);
    const saved = taskHistory(storage).cursors(owner);
    const replay = await reconcileTasks(a, [...burst].reverse(), saved);
    expect(replay.finished).toEqual([]);
    expect(JSON.stringify([...snapshot])).not.toMatch(/fast-|siteJob|workspace_id/);
    const duplicate = await reconcileTasks(a, [{...burst[0],revision:13}], replay.cursors);
    expect(duplicate.finished).toEqual([]);
    expect(duplicate.cursors.size).toBe(1);
  });
  it('keeps pending publication, stale revisions, deleted sources and a second account independent', async () => {
    const publishing = {...siteJob, execution_state:'succeeded' as const, revision:5};
    const initial = await reconcileTasks(a, [publishing]);
    const gap = await reconcileTasks(a, [siteJob], initial.cursors);
    expect(gap.finished).toEqual([]);
    expect(gap.rows[0].check_state).toBe('unknown');
    expect(gap.rows[0].allowed_actions).toEqual([]);
    expect(gap.cursors).toEqual(initial.cursors);
    const done = {...publishing, revision:7, publication_state:'published' as const};
    const terminal = await reconcileTasks(a, [done], gap.cursors);
    expect(terminal.finished).toEqual([done.execution_id]);
    expect((await reconcileTasks(a, [done], terminal.cursors)).finished).toEqual([]);
    expect((await reconcileTasks(a, [{...done, detached:true}], initial.cursors)).finished).toEqual([]);
    const second = await reconcileTasks(b, [siteJob]);
    expect((await reconcileTasks(b, [done], second.cursors)).finished).toEqual([done.execution_id]);
    expect([...second.cursors.keys()]).not.toEqual([...terminal.cursors.keys()]);
    expect((await reconcileTasks(a, [{...siteJob,execution_state:'cancelled',publication_state:'none',revision:8}],
      initial.cursors)).finished).toEqual([siteJob.execution_id]);
  });
  it('rebuilds damaged cursors without announcing an entire station history', async () => {
    const broken = taskHistory({getItem:()=>JSON.stringify({version:1,rows:[['invalid',-1,true]]}),
      setItem:()=>{throw Error('quota')},removeItem:()=>{}});
    const done = {...siteJob,execution_state:'failed' as const,publication_state:'none' as const};
    const next = await reconcileTasks(a, [done], broken.cursors('broken'));
    expect(next.finished).toEqual([]);
    expect(() => broken.checkpoint('broken', next.cursors)).not.toThrow();
  });
  it('keeps only opaque per-user markers through a restart, never file paths or session ids', async () => {
    const map = new Map<string,string>();
    const memory = {getItem:(k:string)=>map.get(k)||null,setItem:(k:string,v:string)=>{map.set(k,v);},removeItem:(k:string)=>{map.delete(k);}};
    const key = await marker('site.account-A'), other = await marker('site.account-B'), version = await marker('secret/private.dat');
    const old = taskHistory(memory);
    old.record(key,version,0); old.record(key,version,0); old.record(key,version,1);
    old.checkpoint(key, new Map([[version, {revision:9,settled:false}]]));
    const next = taskHistory(memory);
    expect(next.saved(other).size).toBe(0);
    expect(next.cursors(key)?.get(version)).toEqual({revision:9,settled:false});
    expect(next.saved(key).get(version)).toEqual(new Set([0,1]));
    expect(JSON.stringify([...map])).not.toMatch(/account|private/);
    next.clear(key);
    expect(next.saved(key).size).toBe(0);
    expect(next.cursors(key)).toBeUndefined();
  });
});
