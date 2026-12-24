import { describe, expect, it, vi } from 'vitest';
import { deliveryLabel, mergeTasks, readTaskPages, type TaskSummary } from './taskOverview';
import { marker, taskHistory } from './taskHistory';
import { type Site, where } from './workbench';

const a: Site = {
  origin: 'https://one.test', name: 'S1', alias: '实验室', id: 'id1', binding: 'bound1', instance: 's1',
  status: 'online', subject: {userId:'owner1', email:'me@example.test', tenant:'lab'},
  registration: 'invite', official:false, remember:true, warning:false,
};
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
  it('distinguishes terminal, cancel pending, unknown, cloud only and partially delivered on one board', () => {
    const done: TaskSummary = {...job, execution_state:'succeeded', publication_state:'published', delivery:{count:2,version:'v1'}};
    const snapshots = [{site:a, jobs:[done, {...siteJob,stopping:true},
      {...job, execution_id:'third', check_state:'unknown' as const}]}];
    const [first,pending,unknown] = mergeTasks(snapshots, [], new Map(), where, open, origin);
    expect(first.issue.state).toBe('completed'); expect(first.delivery).toBe('仅云端');
    expect(pending.status).toBe('取消待确认'); expect(unknown.status).toBe('待核实');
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
  it('keeps only opaque per-user markers through a restart, never file paths or session ids', async () => {
    const map = new Map<string,string>();
    const memory = {getItem:(k:string)=>map.get(k)||null,setItem:(k:string,v:string)=>{map.set(k,v);},removeItem:(k:string)=>{map.delete(k);}};
    const key = await marker('site.account-A'), other = await marker('site.account-B'), version = await marker('secret/private.dat');
    const old = taskHistory(memory);
    old.record(key,version,0); old.record(key,version,0); old.record(key,version,1);
    old.remember(key, new Map([[version,9]]));
    const next = taskHistory(memory);
    expect(next.saved(other).size).toBe(0);
    expect(next.running(key).get(version)).toBe(9);
    expect(next.saved(key).get(version)).toEqual(new Set([0,1]));
    expect(JSON.stringify([...map])).not.toMatch(/account|private/);
    next.clear(key);
    expect(next.saved(key).size + next.running(key).size).toBe(0);
  });
});
