import { createSignal, For, onCleanup, onMount, Show } from 'solid-js';
import {
  decideFollowUp,
  getFollowUp,
  type FeedbackNote,
  type FeedbackRef,
  type FollowUp,
} from '../api/findingReviews';
import { addSmartReference, composerDrafts, composerIdentity, composerKey } from '../stores/composer';
import { sessionStore } from '../stores/session';
import { researchLink } from '../utils/sessionPlaces';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';
import FeedbackDialog, { confirmAction } from './FeedbackDialog';
import { createReviewNotes } from './ReviewNotes';
import {
  feedbackPayload,
  feedbackPrompt,
  feedbackLabel,
  isFindingFeedback,
} from './composer/findingFeedback';

export default function FindingFollowUp(props: {
  target: FeedbackRef;
  close: () => void;
  changed: () => void;
}) {
  const ref = props.target,
    identity = composerIdentity();
  const [record, setRecord] = createSignal<FollowUp>();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [reasons, setReasons] = createSignal<Record<string, string>>({});
  const { notes, text, saveNote, annotate, Editor } = createReviewNotes();
  let disposed = false;
  let list: HTMLDivElement | undefined;
  onCleanup(() => {
    disposed = true;
  });
  const live = () =>
    !disposed &&
    identity === composerIdentity() &&
    sessionStore.currentSessionId() === ref.session_id &&
    researchLink(sessionStore.currentSession()) === ref.research_id &&
    sessionWorkspaceId(sessionStore.currentSession()) === ref.workspace_id;
  const load = async () => {
    const next = await getFollowUp(ref);
    if (!live() || next.review_id !== ref.review_id) return;
    // A decision made on another page supersedes only that item's local draft.
    const pending = new Set(next.comments?.filter((note) => !note.confirmation).map((note) => note.id));
    setReasons((old) =>
      Object.fromEntries(Object.entries(old).filter(([id]) => !next.closed && pending.has(id)))
    );
    setRecord(next);
    if (next.closed) props.changed();
    requestAnimationFrame(() =>
      list?.querySelector('[data-pending=true]')?.scrollIntoView({ block: 'nearest' })
    );
  };
  const run = async (operation: () => Promise<void>) => {
    if (!live() || busy()) return;
    setBusy(true);
    setError('');
    try {
      await operation();
    } catch (cause) {
      if (!live()) return;
      setError(cause instanceof Error ? cause.message : '读取失败，请重试。');
      const status = (cause as { status?: number }).status;
      if (status === 409 || status === 404 || status === 403 || status === 401 || status === 410) {
        setRecord(undefined);
        props.changed();
      }
    } finally {
      setBusy(false);
    }
  };
  onMount(() => void run(load));
  const close = async () => {
    if (busy()) return;
    if (
      (text().trim() || notes().length || Object.values(reasons()).some((s) => s.trim())) &&
      !(await confirmAction('放弃尚未保存的输入？已提交的批注和确认记录会保留。'))
    )
      return;
    if (live()) props.close();
  };
  const draft = (item: FollowUp) => {
    if (!live() || !item.source || item.total || item.closed) return;
    saveNote();
    if (!notes().length || notes().length > 20) {
      setError('每组请填写 1 至 20 条批注。');
      return;
    }
    const comments = notes().map((n) => n.text);
    const content = JSON.stringify(feedbackPayload(ref, item, comments));
    const selected = composerDrafts.get(composerKey(ref.session_id)).files.find(isFindingFeedback);
    if (selected && selected.content !== content) {
      setError('输入框已有另一组退修批注，请先发送或移除原引用。');
      return;
    }
    addSmartReference(
      ref.session_id,
      feedbackPrompt,
      feedbackLabel + comments.length + ' 条',
      content,
      comments.map((c, i) => '[C' + (i + 1) + '] ' + c).join('\n')
    );
    window.dispatchEvent(
      new CustomEvent('tcode-open-finding-follow-up', { detail: { session: ref.session_id, reviewId: '' } })
    );
  };
  const decide = (item: FollowUp, note?: FeedbackNote) =>
    void run(async () => {
      if (
        !note &&
        !(await confirmAction('撤回本次退修后不再提醒。保留原结论、批注与已有的人工确认。', {
          title: '撤回退修？',
          confirmLabel: '撤回退修',
        }))
      )
        return;
      if (!live()) return;
      await decideFollowUp(ref, {
        revision: item.revision,
        action: note ? 'confirm' : 'withdraw',
        comment_id: note?.id,
        answer_id: item.answer_id,
        answer_version: item.answer_version,
        reason: note && reasons()[note.id],
      });
      if (!live()) return;
      props.changed();
      if (!note) {
        props.close();
        return;
      }
      setReasons((previous) => ({ ...previous, [note.id]: '' }));
      await load();
    });
  return (
    <FeedbackDialog
      title="核对退修"
      tone="info"
      eyebrow={record() ? '结论 · 第 ' + record()!.finding_revision + ' 版' : '结论复核'}
      closeButton
      busy={busy()}
      onClose={() => void close()}
    >
      <div class="finding-editor finding-follow-up" ref={list}>
        <Show when={error()}>
          <p role="alert">{error()}</p>
        </Show>
        <Show
          when={record()}
          keyed
          fallback={
            <Show when={busy()}>
              <p role="status">正在确认原文和来源…</p>
            </Show>
          }
        >
          {(item) => (
            <>
              <div class="review-toolbar">
                <b>原句</b>
                <strong>
                  {item.closed && (!item.total || item.done < item.total)
                    ? '已撤回'
                    : item.total
                      ? '已确认 ' + item.done + '/' + item.total
                      : '待批注'}
                </strong>
              </div>
              <blockquote>{item.statement_excerpt}</blockquote>
              <small>复核意见 · {item.reason}</small>
              <Show when={!item.source}>
                <small>原来源版本 · {item.source_version.slice(0, 12)}</small>
              </Show>
              <Show when={item.notice}>
                <p role="alert">{item.notice}</p>
              </Show>
              <Show when={item.source}>
                {(source) => (
                  <>
                    <div class="review-source">
                      <b>{source().title}</b>
                      <small>
                        {source().locator} {source().line ? '· 第 ' + source().line + ' 行' : ''} ·{' '}
                        {source().version.slice(0, 12)}
                      </small>
                      <Show when={item.source_version !== source().version}>
                        <small>仅行序变化 · 原版本 {item.source_version.slice(0, 12)}</small>
                      </Show>
                      <Show when={source().header}>
                        <small>{source().header}</small>
                      </Show>
                      <p>{source().content.slice(0, 4000)}</p>
                      <Show when={source().content_truncated || source().content.length > 4000}>
                        <small>仅使用当前显示的片段。</small>
                      </Show>
                      <Show when={source().notice}>
                        <small>{source().notice}</small>
                      </Show>
                    </div>
                    <Show when={!item.closed && !item.total}>
                      <div class="turn-review">
                        <button
                          type="button"
                          onClick={() => annotate({ kind: '证据', id: source().key, title: '原句与材料' })}
                        >
                          写批注
                        </button>
                        <Editor disabled={busy()} send={() => draft(item)} />
                      </div>
                      <small>发送后，Agent 将收到这些批注、原句和上面的材料片段。只有你能逐条确认。</small>
                    </Show>
                  </>
                )}
              </Show>
              <Show when={item.running}>
                <p role="status">等待本轮结束，请稍后刷新。</p>
              </Show>
              <For each={item.comments}>
                {(note) => (
                  <section class="review-entry" data-pending={!note.confirmation}>
                    <div class="review-toolbar">
                      <b>
                        {note.id} · {note.comment}
                      </b>
                      <small>
                        {note.confirmation
                          ? '已人工确认'
                          : note.reply?.kind === '已修改'
                            ? '待人工确认'
                            : '待补充'}
                      </small>
                    </div>
                    <Show
                      when={note.reply}
                      fallback={
                        <p>
                          {note.confirmation
                            ? '原核对版本不可用，已保留人工记录。'
                            : '未找到可明确对应的回复。'}
                        </p>
                      }
                    >
                      {(reply) => (
                        <p>
                          {reply().kind === '已修改' ? '修订建议' : reply().kind} · {reply().text}
                        </p>
                      )}
                    </Show>
                    <Show when={note.confirmation}>
                      {(ack) => (
                        <small>
                          {new Date(ack().at).toLocaleString()} {ack().reason}
                        </small>
                      )}
                    </Show>
                    <Show when={!item.closed && !note.confirmation && !item.running && item.source}>
                      <Show when={note.reply?.kind !== '已修改'}>
                        <label>
                          补充核对依据
                          <textarea
                            rows="2"
                            maxlength="2000"
                            placeholder="未解决可留待下次，确认前请补充依据"
                            value={reasons()[note.id] || ''}
                            onInput={(e) => setReasons({ ...reasons(), [note.id]: e.currentTarget.value })}
                          />
                        </label>
                      </Show>
                      <button
                        type="button"
                        aria-label={'确认 ' + note.id}
                        disabled={busy() || (note.reply?.kind !== '已修改' && !reasons()[note.id]?.trim())}
                        onClick={() => decide(item, note)}
                      >
                        确认这一条
                      </button>
                    </Show>
                  </section>
                )}
              </For>
              <Show when={item.total}>
                <small>确认只记录批注处理进度，正式结论与 Wiki 保持原样。</small>
              </Show>
            </>
          )}
        </Show>
        <footer class="feedback-dialog-actions">
          <Show when={record() && !record()!.closed && !record()!.running}>
            <button type="button" disabled={busy()} onClick={() => decide(record()!)}>
              撤回退修
            </button>
          </Show>
          <button type="button" disabled={busy()} onClick={() => void run(load)}>
            刷新进度
          </button>
          <button type="button" class="feedback-primary" disabled={busy()} onClick={() => void close()}>
            关闭
          </button>
        </footer>
      </div>
    </FeedbackDialog>
  );
}
