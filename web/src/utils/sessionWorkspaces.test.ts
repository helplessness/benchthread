import {expect,it} from 'vitest';
import {
  parseWorkspaceList, sessionActivity, sessionIsRunning, sessionWorkspaceKey, sidebarRuntime,
  workspaceAccentHue, workspaceActivity, workspaceDisplayLabel,
} from './sessionWorkspaces';
import type {Session} from '../stores/session';
import {reorderSessions} from './sessionReorder';
it('uses human names without exposing generated keys while loading or after restore',()=>{
  const id='ws-'+ 'a'.repeat(24);
  expect(workspaceDisplayLabel(id)).toBe('工作区');
  expect(workspaceDisplayLabel(id,id)).toBe('工作区');
  expect(workspaceDisplayLabel(id,'交互验收')).toBe('交互验收');
  expect(workspaceDisplayLabel('my-lab')).toBe('my-lab');
  expect(sessionWorkspaceKey({workspace_id:id,workdir_name:'交互验收'})).toBe('id:'+id);
});
it('keeps project accents stable across rename, filtering and sort',()=>{
  const before=sessionWorkspaceKey({workspace_id:'project-a',workdir_name:'旧名字'});
  const after=sessionWorkspaceKey({workspace_id:'project-a',workdir_name:'新名字'});
  expect(workspaceAccentHue(before)).toBe(workspaceAccentHue(after));
  expect(workspaceAccentHue('id:project-a')).not.toBe(workspaceAccentHue('id:project-b'));
  for(const id of ['', 'unassigned','path:/中文/课题', 'id:project-a']) {
    expect(workspaceAccentHue(id)).toBeGreaterThanOrEqual(0);
    expect(workspaceAccentHue(id)).toBeLessThan(360);
  }
});
it('groups by workspace identity, not a possibly duplicated display name',()=>{
  expect(sessionWorkspaceKey({workspace_id:'a',workdir_name:'相同名称'})).not.toBe(sessionWorkspaceKey({workspace_id:'b',workdir_name:'相同名称'}));
  expect(sessionWorkspaceKey({workdir:'/a/test'})).not.toBe(sessionWorkspaceKey({workdir:'/b/test'}));
  expect(sessionWorkspaceKey({})).toBe('unassigned');
});
it('round trips grouping, aliases, pins, fold and sort preferences safely',()=>{
  const value={grouped:true,order:['id:b','id:a'],pinned:['id:b'],collapsed:['id:a'],names:{'id:b':'新名字'}};
  expect(parseWorkspaceList(JSON.stringify(value))).toEqual(value);
  expect(parseWorkspaceList('bad')).toEqual({grouped:false,order:[],pinned:[],collapsed:[],names:{}});
  expect(parseWorkspaceList('{"order":["a",3,"a"],"names":{"a":5}}').order).toEqual(['a']);
});
it('cannot move a session across workspace boundaries and retains filtered-out slots',()=>{
  const order=['a1','b1','a2','b2'];
  expect(reorderSessions(order,['a1','a2'],'a1','b1')).toBe(order);
  expect(reorderSessions(order,['a1','a2'],'a1','a2')).toEqual(['a2','b1','a1','b2']);
  expect(reorderSessions(['w1','hidden','w2'],['w1','w2'],'w2','w1')).toEqual(['w2','hidden','w1']);
});

it('shows each expanded session independently and clears only the viewed reply', () => {
  const base: Session = {session_id:'a',workspace_id:'lab',created_at:1,updated_at:1,messages:[]};
  const first = {...base, completed_reply_id:'first', viewed_reply_id:''};
  const second = {...base, session_id:'b', async_completion_unread_count:1};
  expect(sessionActivity(first, true)).toBe('running');
  expect(sessionActivity(second, true)).toBe('running');
  expect([first,second,base].map(session => sessionActivity(session, false))).toEqual(['unread','unread',undefined]);
  const read = {...first, viewed_reply_id:'first'};
  expect(sessionActivity(read, false)).toBeUndefined();
  expect(sessionActivity(second, false)).toBe('unread');
  expect(workspaceActivity([read,second], () => false).get('id:lab')).toBe('unread');
  expect(sessionActivity({...second,async_completion_unread_count:0}, false)).toBeUndefined();
  expect(sessionActivity({...first,is_archived:true}, true)).toBeUndefined();
});

it('shows a single running indicator ahead of unread replies in either order, then reveals remaining unread results', () => {
  const base: Session = {session_id:'a',workspace_id:'lab',created_at:1,updated_at:1,messages:[]};
  const pending = {...base,completed_reply_id:'result',viewed_reply_id:'previous'};
  const active = {...base,session_id:'b',chat_running:true};
  const asyncResult = {...base,session_id:'c',workspace_id:'other',async_completion_unread_count:1};
  const running = (session: Session) => sessionIsRunning(session, sidebarRuntime(session, {isRunning:false}, false));
  for (const both of [[active,pending],[pending,active]]) {
    expect([...workspaceActivity([...both,asyncResult],running)]).toEqual([['id:lab','running'],['id:other','unread']]);
  }
  expect(workspaceActivity([{...active,chat_running:false},pending],running).get('id:lab')).toBe('unread');
  expect(workspaceActivity([{...pending,viewed_reply_id:'result'},{...active,is_archived:true}],running).size).toBe(0);
});

it('prefers live chat updates, then lets the server release a stale background spinner after a reload', () => {
  const session: Session = {session_id:'s',created_at:1,updated_at:2,messages:[],chat_running:false};
  const local = {isRunning:true,runningTool:{tool_name:'read'}};
  expect(sidebarRuntime(session, local, true)).toBe(local);
  expect(sidebarRuntime(session, local, false)).toMatchObject({isRunning:false,runningTool:null});
  expect(sidebarRuntime({...session,chat_running:true}, {isRunning:false}, false).isRunning).toBe(true);
});

it('distinguishes active work from a pending review, blocked task or idle history', () => {
  const session: Session = {session_id:'a',created_at:1,updated_at:1,messages:[]};
  const idle = {isRunning:false};
  const task = {session_id:'a',active_total:1,counts:{},updated_at:10};
  expect(sessionIsRunning(session, {isRunning:true})).toBe(true);
  expect(sessionIsRunning(session, {...idle,runningTool:{}})).toBe(true);
  expect(sessionIsRunning({...session,goal_status:'recovering'},idle)).toBe(true);
  for (const status of ['running','waiting_external','waiting_review','waiting_user','blocked']) {
    expect(sessionIsRunning({...session,task_runtime:{...task,active_counts:{[status]:1}}},idle))
      .toBe(['running','waiting_external'].includes(status));
  }
  expect(sessionIsRunning({...session,status:'active',goal_status:'paused'},idle)).toBe(false);
});
