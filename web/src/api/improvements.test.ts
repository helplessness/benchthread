import {afterEach, expect, it, vi} from 'vitest';
import {improvements, rsiPreference, trialSummary, type Trial} from './improvements';
import {goalRequest} from './goalMode';
import {availableSettingsSections} from '../utils/settingsSections';

afterEach(() => vi.unstubAllGlobals());

it('keeps one RSI entry even before a workspace or chat is selected', () => {
  for (const hasWorkspace of [false,true]) {
    const list = availableSettingsSections(true,hasWorkspace);
    expect(list.filter(item => item.id === 'rsi').map(item => item.label)).toEqual(['RSI 自我改进']);
    expect(list.some(item=>item.id==='knowledge')).toBe(hasWorkspace);
  }
});

it('only reads the scoped workspace summary without project paths', async () => {
  const current = {revision:1, enabled:true, learning_enabled:true, adaptive_enabled:true, editable:true, effective_active:'abc'};
  const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(current)));
  vi.stubGlobal('fetch', fetcher);
  expect(await improvements('a/b', 'a & b', 1)).toEqual(current);
  expect(fetcher.mock.calls).toEqual([
    ['/api/config/learning/improvements?session_id=a%2Fb&workspace_id=a+%26+b', {method: 'GET', cache: 'no-store'}],
  ]);
});

it('never combines settings and workspace results from different revisions', async () => {
  const stale = {revision:1, enabled:true, learning_enabled:true, adaptive_enabled:true, editable:true, effective_active:'abc'};
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(stale))));
  await expect(improvements('session', 'mine', 2)).rejects.toThrow('账号设置已更新');
});

it('rejects unavailable or malformed workspace summaries', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(new Response('{"detail":"记录不可用"}', {status:503}))
    .mockResolvedValueOnce(new Response('{"revision":4,"effective_active":"","enabled":"false"}'))
    .mockResolvedValueOnce(new Response('not json'));
  vi.stubGlobal('fetch', fetcher);
  const load = () => improvements('session','mine',4);
  await expect(load()).rejects.toThrow('记录不可用');
  await expect(load()).rejects.toThrow('未确认');
  await expect(load()).rejects.toThrow('未确认');
});

it('reads and writes the account mode without needing a current session', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(new Response('{"mode":"off","revision":0,"release":"","history":[]}'))
    .mockResolvedValueOnce(new Response('{"mode":"observe","revision":1,"release":"abc","history":[]}'));
  vi.stubGlobal('fetch', fetcher);
  const current = await rsiPreference();
  const change = {mode:'observe' as const, revision:current.revision};
  expect((await rsiPreference(change)).mode).toBe('observe');
  expect(fetcher.mock.calls).toEqual([
    ['/api/config/rsi',{cache:'no-store'}],
    ['/api/config/rsi',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(change)}],
  ]);
});

it('does not show success for stale, unrelated or invalid RSI saves', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(new Response('{"detail":"另一窗口已更新"}', {status:409}))
    .mockResolvedValueOnce(new Response('{"mode":"observe","revision":2,"history":[]}'))
    .mockResolvedValueOnce(new Response('{"mode":"off","revision":3,"history":[]}'))
    .mockResolvedValueOnce(new Response('{"mode":"constructor","revision":2,"history":[]}'));
  vi.stubGlobal('fetch', fetcher);
  const save = () => rsiPreference({mode:'observe',revision:2});
  await expect(save()).rejects.toThrow('另一窗口已更新');
  await expect(save()).rejects.toThrow('确认 RSI');
  await expect(save()).rejects.toThrow('确认 RSI');
  await expect(rsiPreference()).rejects.toThrow('确认 RSI');
});

it('omits per-goal settings by default and preserves explicit API overrides', async () => {
  const fetcher = vi.fn(async (_:string, _opts:RequestInit) => new Response('{"goal":{"id":"g","status":"ready"}}'));
  vi.stubGlobal('fetch', fetcher);
  await goalRequest('s','w',{objective:'整理资料',improvement_mode:'local'});
  await goalRequest('s','w',{objective:'只做检查'});
  const bodies = fetcher.mock.calls.map(([,opt]) => JSON.parse(String(opt.body)));
  expect(bodies[0]).toMatchObject({workspace_id:'w',improvement_mode:'local'});
  expect(bodies[1]).not.toHaveProperty('improvement_mode');
});

it('distinguishes reserved, interrupted, shadow and applied plans', () => {
  const trial: Trial = {state:'reserved',round:2,kind:'model',calls:0,signals:['repeat','evidence']};
  expect(trialSummary(trial)).toContain('尚无完整回执');
  expect(trialSummary(trial)).not.toContain('0 次');
  expect(trialSummary({...trial,state:'withdrawn',calls:1})).toContain('未采用对照结果，模型规划 1 次');
  expect(trialSummary({...trial,kind:'local',state:'shadow'})).toContain('仅观察');
  expect(trialSummary({...trial,kind:'local',state:'shadow'},'model')).toContain('未调用模型');
  expect(trialSummary({...trial,state:'selected',calls:4})).toContain('尚未确认本轮使用');
  expect(trialSummary({...trial,state:'adopted',calls:4})).toContain('重复调用、证据核对');
});

it('separates measured answer comparisons, local actions and reuse from final acceptance', () => {
  const trial: Trial = {state:'adopted',round:1,kind:'replay',phase:'discover',calls:3,signals:['aggregate']};
  expect(trialSummary(trial)).toContain('仍需在新材料上复验，额外调用模型 3 次');
  expect(trialSummary({...trial, state:'unchanged', result:'tie', calls:2})).toContain('沿用原流程');
  expect(trialSummary({...trial,phase:'local',calls:0})).toContain('本地建议，未额外调用主模型');
  expect(trialSummary({...trial,phase:'reuse',calls:0})).toContain('已复用');
});

it('shows delivery of an experience without treating it as verified', () => {
  const line = trialSummary({state:'adopted',round:2,kind:'local',phase:'experience',calls:0,signals:['experience']});
  expect(line).toContain('相似任务经验');
  expect(line).toContain('已向模型提供历史核对问题，未额外调用主模型');
  expect(line).not.toContain('通过');
});
