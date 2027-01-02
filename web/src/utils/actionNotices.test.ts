import { expect, it } from 'vitest';
import type { FindingRequest } from '../api/findingReviews';
import type { QuestionHistoryItem, Session } from '../stores/session';
import { actionNotices, distinctRequests } from './actionNotices';
import { activeRuntimeNotices, type RuntimeNotice } from './sessionRuntimeNotices';

const session = (session_id: string, workspace_id: string) =>
  ({
    session_id,
    workspace_id,
    title: '周报',
    mode: 'research',
    research_id: 'study',
    messages: [],
    created_at: 1,
    updated_at: 1,
  }) as Session;
const finding: FindingRequest = {
  session_id: 's',
  workspace_id: 'wa',
  research_id: 'study',
  finding_id: 'row',
  finding_revision: 2,
  review_id: 'same',
  total: 2,
  done: 0,
  revision: 3,
};

it('counts requests separately across workspaces, keeps mirrors together and never collapses by title', () => {
  const sessions = [session('s', 'wa'), session('other', 'wb')];
  const projected = activeRuntimeNotices(
    sessions,
    '',
    null,
    sessions.map((s) => ({
      id: 'r',
      identifier: 'review-1',
      status: 'pending_review',
      tool_server: 'local',
      tool_name: 'draft',
      review_data: { session_id: s.session_id, workspace_id: s.workspace_id },
    }))
  );
  const mirror = { ...projected[0], reviewId: undefined, externalId: 'r', runtimeId: 'research:1' };
  const anonymous = { ...mirror, externalId: '', runtimeId: 'legacy:2' };
  const actions = actionNotices(
    sessions,
    projected,
    [],
    () => ({}),
    () => false,
    []
  );
  const result = distinctRequests([
    ...actions,
    projected[0],
    mirror,
    anonymous,
    { ...anonymous, runtimeId: 'legacy:3' },
  ]);
  expect(result.map((n) => n.workspaceId)).toEqual(['wa', 'wb', 'wa', 'wa']);
  expect(result[0].reviewId).toBe('r');
});

it('keeps one permission and one report with two notes while excluding obsolete and foreign requests', () => {
  const s = { ...session('s', 'wa'), pending_permission_id: 'same', pending_question_ids: ['answered'] };
  const runtime = () => ({ permissionRequest: { session_id: 's', request_id: 'same' }, isRunning: true });
  const closed = [{ session_id: 's', request_id: 'answered', status: 'answered' }] as QuestionHistoryItem[];
  const rows = (current: FindingRequest) =>
    actionNotices(
      [s],
      [],
      [
        { ...current, workspace_id: 'wb' },
        { ...current, research_id: 'different' },
        { ...current, session_id: 'other' },
        current,
      ],
      runtime,
      () => true,
      closed
    );
  expect(rows(finding).map((n) => [n.action, n.kind])).toEqual([
    ['permission', 'review'],
    ['finding', 'review'],
  ]);
  expect(rows({ ...finding, running: true })[1].kind).toBe('async');
  expect(rows({ ...finding, done: 1 })[1].progress).toBe('1/2');
  expect(actionNotices([{ ...s, is_archived: true }], [], [finding], runtime, () => true, [])).toEqual([]);
});

it('deduplicates each question ID across history, summary and current runtime', () => {
  const s = { ...session('s', 'wa'), pending_question_ids: ['q', 'next'] };
  const questionRequest = { session_id: 's', request_id: 'q' };
  const rows = actionNotices(
    [s],
    [],
    [],
    () => ({ questionRequest }),
    () => true,
    [
      { ...questionRequest, status: 'pending' },
      { ...questionRequest, session_id: 'other', status: 'answered' },
    ] as QuestionHistoryItem[]
  );
  expect(rows.map((n) => n.externalId)).toEqual(['q', 'next']);
  expect(rows.every((n: RuntimeNotice) => n.action === 'question')).toBe(true);
});
