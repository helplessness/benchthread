import { describe, expect, it } from 'vitest';
import { reconcile, type Detail, type Editor, where } from './workbench';
import type { Connection } from './SiteConnections';

const draft = { draft_id: 'own', revision: 4, text: 'stored' };
const original: Editor = { text: 'changed', base: draft, version: 'v1', dirty: true, model: 'model' };
const next: Detail = {
  workspace_id: 'a', generation: 2, session_id: 'one', updated: 1, title: 'test', running: false,
  chat_version: 'v1', draft, messages: [], before: null, models: [{ id: 'model', name: 'M' }], model: 'model'
};

describe('workspace editor', () => {
  it('only a matching acceptance can settle an unknown send', () => {
    const frozen = { ...original, pending: 'one' };
    for (const latest of [{ request_id: 'two', status: 'accepted' }, { request_id: 'one', status: 'unknown' }] as const) {
      expect(reconcile(frozen, { ...next, latest })).toEqual(frozen);
    }
    const settled = reconcile(frozen, { ...next, latest: { request_id: 'one', status: 'accepted' } });
    expect(settled.text).toBe('');
    expect(settled.pending).toBeUndefined();
    expect(frozen.text).toBe('changed');
  });
  it('keeps local edits on remote draft and history conflicts', () => {
    for (const data of [{ ...next, chat_version: 'v2' }, { ...next, draft: { ...draft, revision: 5, text: 'new' } }]) {
      const updated = reconcile(original, data);
      expect(updated.text).toBe('changed');
      expect(updated.conflict).toBeTruthy();
      expect(updated.version).toBe('v1');
      expect(updated.base).toBe(draft);
    }
  });
  it('does not revive explicitly cleared saved text or restore model permission', () => {
    const updated = reconcile({ ...original, dirty: false, text: 'stored' },
      { ...next, draft: { ...draft, text: '', revision: 5 }, models: [], model: '' });
    expect(updated.text).toBe('');
    expect(updated.model).toBe('');
  });
  it('uses the official identity from the installed app', () => {
    expect(where({ official: true, alias: 'forged' } as Connection)).toBe('官方云端');
  });
});
