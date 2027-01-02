import { expect, it, vi } from 'vitest';
import { createRoot, createSignal } from 'solid-js';
import { receipts, reviewPayload } from './turnReceipts';
import {
  contextMention,
  experimentMention,
  recentSessions,
  sessionExcerpt,
} from './composer/contextMentions';
import { createSnooze, shouldWake } from './sessionSnooze';
import type { Session } from '../stores/session';
vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));

const row = {
  session_id: 'one',
  workspace_id: 'lab',
  title: '复验',
  messages: [],
  created_at: 0,
  updated_at: 0,
} as Session;
it('limits references to visible sessions in this workspace, without copying history', () => {
  const rows = [
    row,
    { ...row, session_id: 'two' },
    { ...row, workspace_id: 'elsewhere' },
    { ...row, is_archived: true },
    { ...row, metadata: { side_question: true } },
  ];
  const hits = recentSessions(rows, 'lab', 'two', '复');
  expect(hits).toHaveLength(1);
  const item = contextMention(hits[0], 'lab');
  expect(item.type === 'reference' && item.reference).toContain('"session_id":"one"');
  const detail = {
    ...row,
    current_revision: 3,
    messages: [{ id: 'answer', role: 'assistant' as const, content: '字'.repeat(500) }],
  };
  const checked = sessionExcerpt(item, detail)!;
  expect(checked.display_path.length).toBe(400);
  expect(checked.reference).toContain('"revision":3');
  expect(checked.hit).toMatchObject({ id: 'answer', kind: 'message', sessionId: 'one' });
  expect(sessionExcerpt(item, { ...detail, metadata: { side_question: true } })).toBeUndefined();
  expect(checked.reference).toContain('"message_id":"answer"');
  expect(sessionExcerpt(item, { ...detail, workspace_id: 'other' })).toBeUndefined();
  expect(sessionExcerpt(item, { ...detail, is_archived: true })).toBeUndefined();
  expect(recentSessions(rows, 'lab', 'one', 'missing')).toHaveLength(0);
});
it('wakes deferred work on attention or expiry, and optionally completion', () => {
  const saved = { until: 20, wakeOnFinish: false, unread: 0 };
  expect(shouldWake(row, saved, 10, false, false)).toBe(false);
  expect(shouldWake(row, saved, 20, true, false)).toBe(true);
  expect(shouldWake(row, { ...saved, until: null }, 20, false, false)).toBe(false);
  expect(
    shouldWake({ ...row, pending_question_ids: ['q'] }, { ...saved, until: null }, 20, false, false)
  ).toBe(true);
  expect(shouldWake(row, saved, 10, true, true)).toBe(true);
  expect(shouldWake({ ...row, status: 'failed' }, saved, 10, false, false)).toBe(true);
  const finish = { ...saved, wakeOnFinish: true };
  expect(shouldWake(row, finish, 10, false, false)).toBe(false);
  expect(shouldWake(row, finish, 10, false, false, { running: true, unread: 0 })).toBe(true);
});

it('keeps another tab’s snooze until this tab actually observes a reply', () => {
  const tab = new EventTarget();
  const saved = new Map<string, string>();
  vi.stubGlobal('window', tab);
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => saved.get(k),
    setItem: (k: string, v: string) => saved.set(k, v),
  });
  const [rows, update] = createSignal([{ ...row, completed_reply_id: 'old' }]);
  const [snooze, stop] = createRoot((dispose) => [
    createSnooze('later', rows, () => false, () => false, vi.fn()),
    dispose,
  ] as const);
  try {
    const remote = { until: null, wakeOnFinish: true, unread: 0, reply: 'seen', wasRunning: true };
    saved.set('later', JSON.stringify({ one: remote }));
    tab.dispatchEvent(Object.assign(new Event('storage'), { key: 'later' }));
    expect(snooze.get('one')).toEqual(remote);
    update([{ ...row, completed_reply_id: 'seen' }]);
    expect(snooze.get('one')).toEqual(remote);
    update([{ ...row, completed_reply_id: 'new' }]);
    expect(snooze.get('one')).toBeUndefined();
    expect(saved.get('later')).toBe('{}');
  } finally {
    stop();
    vi.unstubAllGlobals();
  }
});

it('does not treat a lagging tab as a completion, even with an older unread reply', () => {
  const remote = { until: null, wakeOnFinish: true, unread: 0, reply: 'seen', wasRunning: true };
  const local = { running: false, reply: 'older', unread: 1 };
  const stale = { ...row, completed_reply_id: 'older', async_completion_unread_count: 1 };
  expect(shouldWake(stale, remote, 10, false, false, local)).toBe(false);
  expect(shouldWake(stale, remote, 10, false, true, local)).toBe(true);
  expect(shouldWake({ ...stale, completed_reply_id: 'seen' }, remote, 10, false, false, local)).toBe(false);
  expect(shouldWake({ ...stale, completed_reply_id: 'new' }, remote, 10, false, false, local)).toBe(true);
  expect(shouldWake({ ...stale, async_completion_unread_count: 2 }, remote, 10, false, false, local)).toBe(
    true
  );
});

it('keeps experiment ancestry, scoped evidence, completion receipts and verification in feedback', () => {
  const branch = experimentMention(
    {
      title: '方案乙',
      research_id: 'r',
      experiment_id: 'b',
      parent_experiment_id: 'a',
      hypothesis_revision: 7,
      status: 'recorded',
      result_summary: '本周对比',
    } as Parameters<typeof experimentMention>[0],
    'lab'
  );
  expect(branch.reference).toContain('"parent_experiment_id":"a"');
  expect(branch.label).toBe('研究分支');
  const result = {
    id: 'r1',
    role: 'assistant' as const,
    presentation: 'async_completion',
    content: '本地统计 异步任务已完成。\n[Symphony:job_2]\n结果摘要: 共两组',
    verification: {
      verification_status: 'UNVERIFIED' as const,
      confidence: 0,
      findings: [{ title: '需核验来源', status: 'unverified' as const, reason: '未复核' }],
    },
    research_grounding: {
      sources: [
        { asset_id: 'a', chunk_id: '1' },
        { asset_id: 'a', chunk_id: '1' },
        { asset_id: 'b', chunk_id: '1' },
      ],
    },
  };
  const turn = {
    user: { role: 'user' as const, id: 'u1', content: '汇总结果', metadata: { model_call_user_id: 'saved' } },
    key: 'u1',
    running: false,
    processMessages: [],
    result,
  };
  const rows = receipts(turn);
  expect(rows.map((row) => row.kind)).toEqual(['计算', '证据', '证据', '待核对']);
  const feedback = JSON.parse(
    reviewPayload(
      'thread',
      turn,
      rows.map((target, i) => ({ target, text: '核对' + i }))
    )
  );
  expect(feedback).toMatchObject({ session_id: 'thread', user_message_id: 'saved', answer_id: 'r1' });
  expect(feedback.comments.map((item: { comment: string }) => item.comment)).toEqual([
    '核对0',
    '核对1',
    '核对2',
    '核对3',
  ]);
  expect(feedback.comments[0].id).toEqual('job_2');
});
