import { expect, it, vi } from 'vitest';
import { getFollowUp, type FeedbackRef, type FollowUp } from '../../api/findingReviews';
import { composerDrafts, composerKey, type AttachedFile } from '../../stores/composer';
import { bindDesktopEditor, openSessionEditor } from '../../stores/desktopDraft';
import type { PresentedChatTurn } from '../../utils/chatPresentation';
import { receipts, reviewPayload } from '../turnReceipts';
import { checkFeedback, feedbackLabel, feedbackPayload } from './findingFeedback';
import { desktopDraftText, readDesktopDraft } from './findingDraft';
import { buildFinalMessage } from './messagePayload';

vi.mock('../../api/findingReviews', () => ({ getFollowUp: vi.fn() }));

const ref: FeedbackRef = { session_id: 's', workspace_id: 'a', research_id: 'study', review_id: 'r' };
const current = {
  review_id: 'r',
  revision: 2,
  finding_revision: 1,
  finding_id: 'f',
  statement_excerpt: 'private statement',
  reason: 'review',
  source_version: 'original',
  source: {
    key: 'evidence:x',
    kind: 'evidence',
    version: 'reordered',
    content: 'selected row',
    title: 'table',
    status: 'active',
    locator: 'data',
  },
  closed: false,
  done: 0,
  total: 0,
} satisfies FollowUp;

it('sends only stable references and two distinct notes, rechecking the live record on every send', async () => {
  const notes = feedbackPayload(ref, current, ['scope', 'size']);
  expect(notes.comments).toEqual([
    { id: 'C1', comment: 'scope' },
    { id: 'C2', comment: 'size' },
  ]);
  const file: AttachedFile = {
    source: 'smart',
    mode: 'content',
    name: feedbackLabel + '2 条',
    content: JSON.stringify(notes),
    id: 'smart',
  };
  expect(file.content).not.toMatch(/private statement|selected row/);
  const check = (files = [file], session = 's', work = 'a', project = 'study') =>
    checkFeedback(files, session, work, project);
  const read = vi.mocked(getFollowUp);
  await expect(check([file, file])).rejects.toThrow();
  await expect(check([file], 'other')).rejects.toThrow();
  await expect(check([file], 's', 'other')).rejects.toThrow();
  await expect(check([file], 's', 'a', 'other')).rejects.toThrow();
  expect(read).not.toHaveBeenCalled();
  read.mockResolvedValueOnce(current);
  await expect(check()).resolves.toBeUndefined();
  for (const change of [
    { closed: true },
    { total: 2 },
    { revision: 3 },
    { source_version: 'other' },
    { source: undefined },
  ]) {
    read.mockResolvedValueOnce({ ...current, ...change });
    await expect(check()).rejects.toThrow();
  }
  read.mockRejectedValueOnce(Error('unavailable'));
  await expect(check()).rejects.toThrow('unavailable');
  expect(JSON.parse(file.content!)).toEqual(notes);
});

it('round-trips only the notes and owned reference through a rejected desktop draft', () => {
  const notes = feedbackPayload(ref, current, ['scope', 'size']);
  const file: AttachedFile = {
    id: 'review', sessionId: 's', source: 'smart', mode: 'content', name: feedbackLabel + '2 条',
    content: JSON.stringify({ ...notes, source: current.source, statement_excerpt: current.statement_excerpt }),
  };
  const text = '  保留我的说明\n第二行\n';
  const saved = desktopDraftText(text, file, 'a', 's');
  expect(saved).not.toMatch(/private statement|selected row/);
  const restored = readDesktopDraft(saved, 'a', 's');
  expect(restored.text).toEqual(text);
  expect(restored.file?.selectionSummary).toEqual('[C1] scope\n[C2] size');
  expect(JSON.parse(restored.file!.content!)).toEqual(notes);
  expect(desktopDraftText(text, restored.file, 'a', 's')).toEqual(saved);
  const outgoing = buildFinalMessage(text, [{ ...file, content: JSON.stringify(notes) }], []);
  expect(buildFinalMessage(restored.text, [restored.file!], [])).toEqual(outgoing);
  const onlyNotes = readDesktopDraft(desktopDraftText('', file, 'a', 's'), 'a', 's');
  expect(onlyNotes.text).toBe('');
  expect(onlyNotes.file?.content).toBe(JSON.stringify(notes));
  expect(readDesktopDraft(saved, 'b', 's').file).toBeUndefined();
  expect(readDesktopDraft(saved, 'a', 'different').file).toBeUndefined();
  expect(desktopDraftText(text, file, 'b', 's')).toBe(text);
  expect(desktopDraftText(text, { ...file, name: '普通引用' }, 'a', 's')).toBe(text);
  expect(desktopDraftText(text, { ...file, content: 'invalid' }, 'a', 's')).toBe(text);
  expect(desktopDraftText(text, undefined, 'a', 's')).toBe(text);
});

it('restores a refused desktop submission and clears the stored notes when the user removes the card', async () => {
  const file: AttachedFile = {
    id: 'review', sessionId: 's', source: 'smart', mode: 'content', name: feedbackLabel + '2 条',
    content: JSON.stringify(feedbackPayload(ref, current, ['scope', 'size'])),
  };
  const saved = desktopDraftText('我的说明', file, 'a', 's');
  const base = { workspace_id: 'a', session_id: 's', draft_id: 'session', generation: 1, context: 'local',
    pending: [], drafts: [], text: '' };
  const ticket = { request_id: 'turn', text: saved, revision: 1, kind: 'chat' };
  const responses = [
    base, { ...base, text: saved }, { ...base, pending: [ticket] },
    { ...base, text: saved }, { ...base, text: '我的说明' },
  ];
  const writes: { action?: string; text?: string }[] = [];
  vi.stubGlobal('fetch', vi.fn((_url, init) => {
    const revision = writes.length;
    writes.push(JSON.parse(init.body));
    const result = ['read', 'saved', 'pending', 'restored', 'saved'][revision];
    return Promise.resolve(Response.json({ ...responses[revision], revision, decision: { result, revision } }));
  }));
  bindDesktopEditor('desktop/feedback');
  try {
    const key = composerKey('s');
    const editor = openSessionEditor(key, 'a', 's', text => composerDrafts.restoreText(key, text))!;
    await editor.flush();
    composerDrafts.update(key, { text: '我的说明', files: [file] });
    const reservation = await editor.prepare('chat', saved, 'turn', () => true);
    expect(composerDrafts.get(key)).toMatchObject({ text: '', files: [] });
    expect(await editor.settle(reservation, 'unsent')).toBe(true);
    expect(composerDrafts.get(key)).toMatchObject({ text: '我的说明', files: [{ content: file.content }] });
    composerDrafts.update(key, { files: [] });
    await editor.flush();
    expect(writes.map(w => w.action)).toEqual([undefined, 'save', 'prepare', 'unsent', 'save']);
    expect(writes[1].text).toEqual(saved);
    expect(writes[4].text).toEqual('我的说明');
  } finally {
    bindDesktopEditor('');
    vi.unstubAllGlobals();
  }
});

it('keeps evidence versions distinct in ordinary turn feedback without creating a review', () => {
  const sources = ['v1', 'v1', 'v2'].map((source_version) => ({
    asset_id: 'a',
    chunk_id: 'c',
    source_version,
  }));
  const turn = {
    key: 'turn',
    running: false,
    processMessages: [],
    user: { id: 'u', role: 'user', content: 'notes' },
    result: { id: 'reply', role: 'assistant', content: 'summary', research_grounding: { sources } },
  } as PresentedChatTurn;
  const rows = receipts(turn);
  expect(rows.map((row) => row.source_version)).toEqual(['v1', 'v2']);
  const payload = JSON.parse(
    reviewPayload(
      's',
      turn,
      rows.map((target) => ({ target, text: 'check' }))
    )
  );
  expect(payload.comments.map((c: { source_version: string }) => c.source_version)).toEqual(['v1', 'v2']);
  expect(payload).not.toHaveProperty('review_id');
});
