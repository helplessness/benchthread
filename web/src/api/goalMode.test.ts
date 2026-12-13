import {afterEach, expect, it, vi} from 'vitest';
import {goalRequest, type GoalState} from './goalMode';
afterEach(() => vi.unstubAllGlobals());
it('reuses immutable readings on heartbeats only for the same goal and version', async () => {
  const previous = {id:'g',status:'waiting_data',batch_revision:'saved',batches:[{values:[1,2]}]} as GoalState;
  let id = 'g';
  const fetcher = vi.fn(async (_url:string) => new Response(JSON.stringify({
    goal:{id,status:'waiting_data',batch_revision:'saved',batches_unchanged:true},
  })));
  vi.stubGlobal('fetch',fetcher);
  const read = () => goalRequest('s','w',undefined,false,undefined,previous);
  expect((await read())?.batches).toBe(previous.batches);
  expect(fetcher.mock.calls[0][0]).toContain('known_batches=saved');
  id = 'other';
  await expect(read()).rejects.toThrow('版本未确认');
});
it('changes only the exact goal review policy without resetting its runtime budget', async () => {
  const fetcher = vi.fn(async () => new Response(JSON.stringify({goal:{id:'g',status:'paused',auto_approve_reviews:true}})));
  vi.stubGlobal('fetch', fetcher);
  await goalRequest('s','w',{action:'review_policy',goal_id:'g',auto_approve_reviews:true,max_auto_computations:3},true);
  expect(fetcher.mock.calls[0]).toEqual(['/api/sessions/s/goal/action',expect.objectContaining({
    body:JSON.stringify({action:'review_policy',goal_id:'g',auto_approve_reviews:true,max_auto_computations:3,workspace_id:'w'}),
  })]);
});
it('submits chat goals and guidance through scoped goal APIs, not ordinary chat', async () => {
  const fetcher = vi.fn(async (_url: string, _options: RequestInit) => new Response(JSON.stringify({goal: {id:'g',status:'ready'}})));
  vi.stubGlobal('fetch', fetcher);
  await goalRequest('session','workspace',{objective:'解释蛋白置信度',from_chat:true,max_rounds:8,max_minutes:30});
  expect(JSON.parse(fetcher.mock.calls[0][1].body as string)).toEqual({workspace_id:'workspace',objective:'解释蛋白置信度',from_chat:true,max_rounds:8,max_minutes:30});
  await goalRequest('session','workspace',{goal_id:'g',action:'guide',note:'面向初学者'},true);
  expect(fetcher.mock.calls[1][0]).toContain('/goal/action');
  expect(JSON.parse(fetcher.mock.calls[1][1].body as string).note).toBe('面向初学者');
});
it('scopes reads and explicit writes without changing ordinary chat', async () => {
  const fetcher = vi.fn(async (_url: string, options: RequestInit) =>
    new Response(JSON.stringify({goal:options.method === 'GET' ? null : {id:'g',status:'paused'}})));
  vi.stubGlobal('fetch', fetcher);
  expect(await goalRequest('session', 'workspace')).toBeNull();
  expect(fetcher.mock.calls[0][0]).toBe('/api/sessions/session/goal?workspace_id=workspace');
  expect(fetcher.mock.calls[0][1].method).toBe('GET');
  expect(await goalRequest('session', 'workspace', {action:'pause',goal_id:'g'}, true)).toMatchObject({id:'g',status:'paused'});
  expect(fetcher.mock.calls[1][0]).toBe('/api/sessions/session/goal/action');
  expect(JSON.parse(fetcher.mock.calls[1][1].body as string)).toEqual({workspace_id:'workspace',action:'pause',goal_id:'g'});
});
it('does not conceal a budget or ownership error', async () => {
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({detail:'预算已耗尽'}),{status:409}));
  await expect(goalRequest('session','workspace',{action:'resume'},true)).rejects.toThrow('预算已耗尽');
});
it('never clears an active goal or acknowledges a draft on a broken response', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(new Response('unavailable'))
    .mockResolvedValueOnce(new Response('{"goal":null}'))
    .mockResolvedValueOnce(new Response('{"goal":{"id":"other","status":"ready"}}')));
  await expect(goalRequest('s','w')).rejects.toThrow('未确认');
  await expect(goalRequest('s','w',{objective:'新目标'})).rejects.toThrow('未确认');
  await expect(goalRequest('s','w',{action:'resume',goal_id:'g'},true)).rejects.toThrow('未确认');
});
it('binds a late answer to its exact goal and question without submitting ordinary chat', async () => {
  const fetcher = vi.fn(async () => new Response(JSON.stringify({goal:{id:'g',status:'ready'}})));
  vi.stubGlobal('fetch', fetcher);
  await goalRequest('s','w',{goal_id:'g',question_id:'q',action:'answer',note:'详细'},true);
  expect(fetcher.mock.calls[0]).toEqual(['/api/sessions/s/goal/action',expect.objectContaining({
    method:'POST',body:JSON.stringify({goal_id:'g',question_id:'q',action:'answer',note:'详细',workspace_id:'w'}),
  })]);
});
