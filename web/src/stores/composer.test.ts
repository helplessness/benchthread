import { beforeEach, describe, expect, it, vi } from 'vitest';
import { addSmartReference, composerDrafts, composerKey } from './composer';
import { sideChatDraftKey } from '../utils/sideChat';

beforeEach(() => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    removeItem: (key: string) => values.delete(key),
    setItem: (key: string, value: string) => values.set(key, value),
  });
});

describe('composer draft persistence', () => {
  it('keeps pending research additions and removals scoped until the same assets are acknowledged', () => {
    const key = composerKey('pack-chat');
    const a = { asset_id: 'old', title: '同名研究' }, b = { asset_id: 'new', title: a.title };
    const selected = () => composerDrafts.selectedResearch(key, 'lab', [a]);
    composerDrafts.update(key, { researchSelection: { workspace: 'lab', assets: [b] } });
    composerDrafts.syncResearch(key, 'lab', [a]);
    composerDrafts.update(key, { text: '只读这份' });
    expect(selected()).toEqual([b]);
    expect(composerDrafts.selectedResearch(key, 'other', [])).toEqual([]);
    expect(composerDrafts.selectedResearch(composerKey('other-chat'), 'lab', [])).toEqual([]);
    composerDrafts.syncResearch(key, 'lab', [b]);
    expect(composerDrafts.get(key).researchSelection).toBeUndefined();
    composerDrafts.update(key, { researchSelection: { workspace: 'lab', assets: [] } });
    composerDrafts.syncResearch(key, 'lab', undefined);
    composerDrafts.syncResearch(key, 'lab', [b]);
    expect(selected()).toEqual([]);
    composerDrafts.syncResearch(key, 'lab', []);
    expect(selected()).toEqual([a]);
    composerDrafts.forgetSessions(['pack-chat']);
  });

  it('retires only confirmed workspace drafts, including side chats, and ignores late writes', () => {
    localStorage.setItem('tcode_agent_identity_scope', 'account-1');
    const first = composerKey('first'), next = composerKey('next'), other = composerKey('other');
    const side = sideChatDraftKey('first', 'child'), blank = sideChatDraftKey('first', '');
    composerDrafts.track('first', 'lab', 1);
    composerDrafts.track('other', 'lab-2', 1);
    composerDrafts.track('next', 'lab', 2);
    for (const key of [first, side, blank, other, next]) {
      composerDrafts.update(key, {text:'copy', files:[{id:'a', name:'a', mode:'content', content:'1'}]});
    }
    localStorage.setItem('tcode_agent_identity_scope', 'account-2');
    composerDrafts.retireWorkspace('lab', 1);
    localStorage.setItem('tcode_agent_identity_scope', 'account-1');
    composerDrafts.retireWorkspace('lab', 0);
    composerDrafts.track('already-cleared', 'lab', 1);
    composerDrafts.update(composerKey('already-cleared'), {text:'stale'});
    composerDrafts.retireWorkspace('lab', 1, new Set(['already-cleared']));
    expect(composerDrafts.get(composerKey('already-cleared')).text).toBe('');
    expect(composerDrafts.get(first).text).toBe('copy');
    composerDrafts.retireWorkspace('lab', 1);
    for (const key of [first, side, blank]) {
      composerDrafts.update(key, {text:'late'});
      expect(composerDrafts.get(key)).toMatchObject({text:'', files:[]});
      expect(localStorage.getItem('tcode-composer-v1:' + key)).toBeNull();
    }
    expect(composerDrafts.get(other).files).toHaveLength(1);
    expect(composerDrafts.get(next).text).toBe('copy');
    expect(composerDrafts.volatileInput()).toBe(true);
    composerDrafts.retireWorkspace('lab', 2);
    composerDrafts.forgetSessions(['other']);
    expect(composerDrafts.volatileInput()).toBe(false);
  });
  it('adds a reference when a Web client does not expose crypto.randomUUID', () => {
    vi.stubGlobal('crypto', {});
    try {
      addSmartReference('limited-web', '继续核对', '图表', '选中项');
      expect(composerDrafts.get(composerKey('limited-web')).files[0].id).toBeTruthy();
    } finally { vi.unstubAllGlobals(); }
  });
  it('adds one removable reference per snapshot without duplicating the question or replacing a draft', () => {
    const key = composerKey('smart-draft');
    composerDrafts.update(key, { text: '原有问题' });
    for (const data of ['图中第二项', '图中第二项', '图中第三项']) {
      addSmartReference('smart-draft', '比较一下', '图解', data);
    }
    const draft = composerDrafts.get(key);
    expect(draft.text).toBe('原有问题\n\n比较一下');
    expect(draft.files.map(f=>f.content)).toEqual(['图中第二项', '图中第三项']);
    expect(draft.files.every(f => f.sessionId === 'smart-draft' && f.source === 'smart')).toBe(true);
    expect(composerDrafts.get(composerKey('another-session')).files).toEqual([]);
  });

  it('restores smart context with the question without discarding later edits', () => {
    const key = composerKey('smart-retry');
    addSmartReference('smart-retry', '核对以下选择', '交互页面', '选区快照', '第二步');
    const draft = composerDrafts.get(key);
    composerDrafts.update(key, { text: '补充条件', files: [], failed: { ...draft, id: 'old', error: '503' } });
    composerDrafts.restoreFailed(key);
    expect(composerDrafts.get(key)).toMatchObject({
      text: '核对以下选择\n\n补充条件',
      files: [{ source: 'smart', selectionSummary: '第二步', content: '选区快照' }],
      failed: undefined,
    });
  });

  it('does not put a page-supplied slash command into the command path', () => {
    addSmartReference('smart-slash', ' /clear ', '标题', '只作为数据');
    expect(composerDrafts.get(composerKey('smart-slash')).text).toBe('问题：/clear');
  });
  it('restores a failed experiment submission intact only into an empty draft', () => {
    const key = composerKey('round-retry');
    const roundRef = { research_id: 'project', experiment_id: 'experiment', run_id: 'selected-not-latest' };
    const files = [{ id: 'replacement', name: 'replacement.txt', mode: 'content' as const, content: 'sample' }];
    const original = { text: '换这个文件继续', files, roundRef, selectedSkills: ['chosen'] };
    const failed = { ...original, error: '断开连接', id: 'test' };
    composerDrafts.update(key, { text: '新草稿', failed });
    expect(composerDrafts.restoreFailed(key)).toBe(false);
    expect(composerDrafts.get(key)).toMatchObject({ text: '新草稿', failed });
    composerDrafts.update(key, { text: '' });
    composerDrafts.restoreFailed(key);
    expect(composerDrafts.get(key)).toMatchObject({ ...original, failed: undefined });
  });
  it('rehydrates selected skills only in their own session draft', () => {
    const key = composerKey('skills-restored');
    localStorage.setItem('tcode-composer-v1:' + key, JSON.stringify({ text: '预测结构', selectedSkills: ['boltz-runner', null, 123] }));
    expect(composerDrafts.get(key).selectedSkills).toEqual(['boltz-runner']);
    expect(composerDrafts.get(composerKey('skills-other')).selectedSkills).toEqual([]);
  });

  it('reuses the guidance id after an uncertain response, including restored drafts', () => {
    const key = composerKey('guidance-retry');
    const sent = { text: 'keep going carefully', files: [] };
    composerDrafts.update(key, sent);
    expect(composerDrafts.guidanceRequest(key, sent, 'steer', 'first')).toBe('first');
    composerDrafts.update(key, { failed: { ...sent, id: 'first', error: 'network' } });
    composerDrafts.restoreFailed(key);
    expect(composerDrafts.guidanceRequest(key, sent, 'steer', 'retry')).toBe('first');
    const persistedKey = composerKey('guidance-rehydrated');
    localStorage.setItem('tcode-composer-v1:' + persistedKey, localStorage.getItem('tcode-composer-v1:' + key)!);
    expect(composerDrafts.guidanceRequest(persistedKey, sent, 'steer', 'reload')).toBe('first');
    composerDrafts.guidanceAccepted(key, 'first');
    expect(composerDrafts.guidanceRequest(key, sent, 'steer', 'next')).toBe('next');
    expect(composerDrafts.guidanceRequest(key, { text: 'changed', files: [] }, 'steer', 'changed')).toBe('changed');
  });

  it('separates both session and identity', () => {
    localStorage.setItem('tcode_agent_identity_scope', 'user-a:tenant-a');
    const a = composerKey('session-a');
    composerDrafts.update(a, { text: 'A only' });
    expect(composerDrafts.get(composerKey('session-b')).text).toBe('');
    localStorage.setItem('tcode_agent_identity_scope', 'user-b:tenant-b');
    expect(composerDrafts.get(composerKey('session-a')).text).toBe('');
    expect(composerDrafts.get(a).text).toBe('A only');
  });

  it('preserves edits made while an older submission was in flight', () => {
    const key = composerKey('concurrent-edit');
    const sent = { text: 'original request', files: [] };
    composerDrafts.update(key, sent);
    composerDrafts.update(key, { text: 'new draft' });
    composerDrafts.accepted(key, sent);
    expect(composerDrafts.get(key).text).toBe('new draft');
    composerDrafts.update(key, { failed: { ...sent, id: 'request-1', error: '503' } });
    composerDrafts.restoreFailed(key);
    expect(composerDrafts.get(key).text).toBe('original request\n\nnew draft');
  });

  it('rehydrates text and same-session references without binary File data', () => {
    const key = composerKey('restored');
    localStorage.setItem('tcode-composer-v1:' + key, JSON.stringify({ text: 'restored text', files: [
      { id: 'ok', name: 'a.csv', path: 'upload/a.csv', sessionId: 'restored', mode: 'path' },
      { id: 'wrong-owner', name: 'b.csv', path: 'upload/b.csv', sessionId: 'other', mode: 'path' },
    ] }));
    expect(composerDrafts.get(key).text).toBe('restored text');
    expect(composerDrafts.get(key).files.map(file => file.id)).toEqual(['ok']);
  });

  it('stages running guidance until the user confirms it', () => {
    const key = composerKey('staged-guidance');
    composerDrafts.update(key, { text: '先检查失败原因', files: [] });

    composerDrafts.stageGuidance(
      key,
      { text: '先检查失败原因', files: [] },
      'steer',
      'stage-1',
    );

    expect(composerDrafts.get(key).text).toBe('');
    expect(composerDrafts.get(key).stagedGuidance).toMatchObject([
      { id: 'stage-1', mode: 'steer', text: '先检查失败原因' },
    ]);

    composerDrafts.restoreStagedGuidance(key, 'stage-1');
    expect(composerDrafts.get(key).text).toBe('先检查失败原因');
    expect(composerDrafts.get(key).stagedGuidance).toEqual([]);

    composerDrafts.stageGuidance(
      key,
      { text: '先检查失败原因', files: [] },
      'steer',
      'stage-2',
    );
    composerDrafts.removeStagedGuidance(key, 'stage-2');
    expect(composerDrafts.get(key).stagedGuidance).toEqual([]);
  });
});
