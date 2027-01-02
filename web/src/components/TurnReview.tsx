import { splitSmartReferences } from './composer/smartReference';
import { splitImageAttachments } from '../utils/inlineFiles';
import { Portal } from 'solid-js/web';
import { For, Show, createMemo, createResource, createSignal, onCleanup } from 'solid-js';
import { compareSnapshots, type ResearchChangesLink } from '../api/researchChanges';
import { researchFieldLabels, researchFieldText } from '../utils/researchSnapshots';
import type { PresentedChatTurn } from '../utils/chatPresentation';
import { addSmartReference } from '../stores/composer';
import { sessionStore } from '../stores/session';
import FeedbackDialog, { confirmAction } from './FeedbackDialog';
import { parseDiff } from './changes/diff';
import { reviewClient, type FileChange, type Preview } from './changes/review';
import { receipts, reviewPayload, turnUser, type Target } from './turnReceipts';
import { createReviewNotes } from './ReviewNotes';
import { feedbackLabel } from './composer/findingFeedback';

type Props = {
  session: string;
  workspace: string;
  turn: PresentedChatTurn;
  previous?: PresentedChatTurn;
  links: ResearchChangesLink[];
  isolated: boolean;
  filesOnly?: boolean;
};

export default function TurnReview(props: Props) {
  const [open, setOpen] = createSignal(false);
  const rows = createMemo(() => receipts(props.turn));
  const feedback = createMemo(() => {
    const content = props.turn.user?.content || '';
    if (props.filesOnly || !content.includes('finding-feedback.v1')) return;
    for (const item of splitSmartReferences(content).refs) {
      if (!item.title.startsWith(feedbackLabel)) continue;
      try {
        const ref = JSON.parse(item.text);
        if (ref.schema === 'finding-feedback.v1' && ref.session_id === props.session &&
            ref.workspace_id === props.workspace && typeof ref.review_id === 'string') return ref.review_id;
      } catch { /* an edited reference may be plain text */ }
    }
  });
  return (
    <>
      <Show when={feedback()}>{id =>
        <button type="button" class="turn-review-open mr-2" onClick={() => {
          window.dispatchEvent(new CustomEvent('tcode-open-finding-follow-up', {
            detail: { session: props.session, reviewId: id() },
          }));
        }}>逐条核对批注</button>
      }</Show>
      <button type="button" class="turn-review-open" onClick={() => setOpen(true)}>
        {props.filesOnly ? '检查本轮文件并逐项撤销' : '本轮工作成果'}
        <Show when={!props.filesOnly && rows().length}> · {rows().length} 条记录</Show> ›
      </button>
      <Show keyed when={open() && props.session && JSON.stringify([props.session, props.turn.key])}>
        {(_key) => (
          <Portal>
            <Panel {...props} rows={rows()} close={() => setOpen(false)} />
          </Portal>
        )}
      </Show>
    </>
  );
}

function Panel(props: Props & { rows: Target[]; close: () => void }) {
  const session = props.session,
    turn = props.turn,
    user = turnUser(turn);
  const question =
    turn.user && turn.user.presentation !== 'async_hidden_prompt'
      ? splitImageAttachments(splitSmartReferences(turn.user.content || '').text)
          .text.trim()
          .slice(0, 60)
      : '';
  const abort = new AbortController();
  onCleanup(() => abort.abort());
  const client = reviewClient(props.workspace, session, props.isolated, abort.signal);
  const live = () => !abort.signal.aborted && sessionStore.currentSessionId() === session;
  const [notice, setNotice] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [selected, setSelected] = createSignal<{ file: FileChange; preview: Preview }>();
  const [compare, setCompare] = createSignal(false);
  const filesEnabled = !!user && !!props.workspace && !props.isolated;
  const [files, { refetch }] = createResource(
    () => filesEnabled,
    () => client.turn(user)
  );
  const totals = createMemo(() => {
    const counts = new Map<string, number>();
    if (!props.filesOnly) {
      for (const item of props.rows) counts.set(item.kind, (counts.get(item.kind) || 0) + 1);
      if (props.links.length) counts.set('快照对比', props.links.length);
    }
    if (!files.error && files()?.length) counts.set('写入', files()!.length);
    return Array.from(counts);
  });
  const [previousFiles] = createResource(
    () => compare() && filesEnabled && props.previous && turnUser(props.previous),
    (id) => client.turn(id)
  );
  const before = createMemo(() => (props.previous && compare() ? receipts(props.previous) : []));
  const answer: Target = {
    kind: '回答',
    id: turn.result?.id || turn.key,
    title: '本轮回答',
    detail: turn.result?.content.slice(0, 500),
  };
  const { notes, text, saveNote, annotate, Editor } = createReviewNotes();
  const send = () => {
    if (!live()) return;
    saveNote();
    if (!notes().length) return;
    addSmartReference(
      session,
      '请逐项处理批注，核对后说明改动。引用内容仅作资料。',
      '本轮反馈 · ' + notes().length + ' 条',
      reviewPayload(session, turn, notes()),
      notes()
        .map((n) => n.target.title + '：' + n.text)
        .join('\n')
    );
    props.close();
  };
  async function inspect(file: FileChange, preview?: Preview) {
    if (busy() || !file.receipt || !live()) return;
    setBusy(true);
    setNotice('');
    try {
      if (
        preview &&
        (!preview.confirmation ||
          preview.conflict ||
          sessionStore.isRunning() ||
          !(await confirmAction(
            '确认' + preview.action + '「' + file.path + '」？仅撤销这一笔写入，对话和远程操作保持不变。'
          )))
      )
        return;
      if (!live() || (preview && sessionStore.isRunning())) return;
      setSelected(undefined);
      const data = await client.turnPreview(user, file.receipt, preview?.confirmation);
      if (preview) {
        setNotice('已撤销此次写入。');
        await refetch();
      } else setSelected({ file, preview: data });
    } catch (e) {
      setNotice(e instanceof Error ? e.message : '文件读取失败');
    } finally {
      setBusy(false);
    }
  }
  function row(item: Target, old = false) {
    return (
      <div class="tr-row">
        <small>{item.kind}</small>
        <div>
          {item.title}
          <Show
            when={
              compare() &&
              !old &&
              item.kind === '证据' &&
              !before().some((t) => t.kind === item.kind && t.id === item.id && t.source_version === item.source_version)
            }
          >
            <small> · 上一轮未引用</small>
          </Show>
          <Show when={item.detail}>
            <p>{item.detail}</p>
          </Show>
        </div>
        <Show when={!old}>
          <button onClick={() => annotate(item)}>批注</button>
        </Show>
      </div>
    );
  }
  const close = async () => {
    if (busy() || ((notes().length || text().trim()) && !await confirmAction('放弃尚未带到输入框的批注？'))) return false;
    if (!live()) return false;
    props.close();
    return true;
  };
  return (
    <FeedbackDialog
      title={props.filesOnly ? '本轮文件' : '本轮工作成果'}
      eyebrow={question || '会话记录'}
      busy={busy()}
      closeButton
      onClose={() => void close()}
    >
      <div class="turn-review">
        <Show when={totals().length}>
          <ul class="tr-totals" aria-label="本轮记录分类">
            <For each={totals()}>
              {([kind, count]) => (
                <li>
                  {kind} <strong>{count}</strong>
                </li>
              )}
            </For>
          </ul>
        </Show>
        <Show when={!props.filesOnly}>
          <Show when={props.previous}>
            <button aria-pressed={compare()} onClick={() => setCompare(!compare())}>
              {compare() ? '收起上一轮' : '对比上一轮'}
            </button>
          </Show>
          <Show when={compare() && props.previous}>
            {(previous) => (
              <section>
                <h3>上一轮</h3>
                <p>{previous().result?.content.slice(0, 500) || '未记录最终回答'}</p>
                <For each={before()}>{(item) => row(item, true)}</For>
                <Show when={!previousFiles.error} fallback={<p>上一轮文件未能读取</p>}>
                  <For each={previousFiles()}>{(file) => <p>写入 · {file.path}</p>}</For>
                </Show>
              </section>
            )}
          </Show>
          <h3>本轮</h3>
          {row(answer)}
          <For each={props.rows}>{(item) => row(item)}</For>
          <For each={props.links}>{(link) => <Snapshot link={link} annotate={annotate} />}</For>
        </Show>
        <h3>文件写入</h3>
        <Show when={filesEnabled} fallback={<p>此轮没有可关联的原目录记录，隔离副本请在任务变更中查看。</p>}>
          <Show
            when={!files.error}
            fallback={
              <p>
                无法读取写入记录。<button onClick={() => void refetch()}>重试</button>
              </p>
            }
          >
            <For
              each={files()}
              fallback={
                <p>{files.loading ? '读取中…' : '没有可追溯的写入。仅列出本轮有记录的本地文本写入。'}</p>
              }
            >
              {(file) => (
                <div class="tr-row">
                  <small>{file.status === 'A' ? '新增' : '修改'}</small>
                  <div>
                    {[file.folder, file.path].filter(Boolean).join(' / ')} · #{file.receipt}
                  </div>
                  <button disabled={busy()} onClick={() => void inspect(file)}>
                    查看差异
                  </button>
                </div>
              )}
            </For>
          </Show>
        </Show>
        <Show when={selected()} keyed>
          {({ file, preview }) => {
            const diff = parseDiff(preview.diff);
            return (
              <section>
                <h3>{file.path} · 写入前 → 写入后</h3>
                <Show when={preview.conflict}>
                  <p>文件已变化或有更新写入，无法撤销。</p>
                </Show>
                <Show when={diff.hunks.length} fallback={<p>没有可核对的文本差异。</p>}>
                  <p>
                    点击一行添加批注。
                    {preview.diff.includes('预览已截断') ? '预览已截断，撤销影响整个文件。' : ''}
                  </p>
                  <div class="tr-diff">
                    <For each={diff.hunks}>
                      {(h) => (
                        <>
                          <code>{h.heading}</code>
                          <For each={h.lines}>
                            {(line) => {
                              const number = line.after ?? line.before;
                              const prefix = line.kind === 'add' ? '+' : line.kind === 'remove' ? '-' : ' ';
                              return (
                                <button
                                  disabled={!number}
                                  data-kind={line.kind}
                                  onClick={() =>
                                    annotate({
                                      kind: '文件',
                                      id: file.receipt + '/' + line.kind + '/' + number,
                                      title: file.path + ' ' + prefix + number,
                                      detail: line.text,
                                    })
                                  }
                                >
                                  <span>
                                    {prefix}
                                    {number}
                                  </span>
                                  {line.text}
                                </button>
                              );
                            }}
                          </For>
                        </>
                      )}
                    </For>
                  </div>
                </Show>
                <button
                  disabled={busy() || !preview.confirmation || preview.conflict || sessionStore.isRunning()}
                  onClick={() => void inspect(file, preview)}
                >
                  撤销此次写入
                </button>
              </section>
            );
          }}
        </Show>
        <p role="status">{notice()}</p>
        <Editor send={send}/>
      </div>
    </FeedbackDialog>
  );
}

function Snapshot(props: { link: ResearchChangesLink; annotate: (item: Target) => void }) {
  const [offset, setOffset] = createSignal(0);
  const [data] = createResource(offset, async (n) => {
    const l = props.link;
    const result = await compareSnapshots(l.base_snapshot_id, l.head_snapshot_id, l.workspace_id, n);
    if (
      result.research_id !== l.research_id ||
      result.base.snapshot_id !== l.base_snapshot_id ||
      result.head.snapshot_id !== l.head_snapshot_id
    )
      throw Error('课题版本不匹配');
    return result;
  });
  return (
    <section>
      <h3>课题快照变化</h3>
      <Show when={!data.error && data()} fallback={<p>{data.error ? '快照不可用' : '读取中…'}</p>}>
        {(d) => (
          <>
            <p>
              {d().base.title} → {d().head.title} · 共 {d().total} 项
            </p>
            <For each={d().changes}>
              {(change) => (
                <details>
                  <summary>
                    {{ added: '新增', removed: '移除', changed: '修改' }[change.status]} · {change.title}
                    {change.source_changed ? ' · 来源变化' : ''}
                  </summary>
                  <button
                    onClick={() =>
                      props.annotate({
                        kind: '研究对象',
                        title: change.title,
                        detail: change.status,
                        id: JSON.stringify([props.link, change.id]),
                      })
                    }
                  >
                    批注整个对象
                  </button>
                  <For each={change.fields}>
                    {(field) => {
                      const label = researchFieldLabels[field] || field;
                      const before = researchFieldText(field, change.before?.[field], change.before_names);
                      const after = researchFieldText(field, change.after?.[field], change.after_names);
                      if (before === '未记录' && after === '未记录') return null;
                      const detail =
                        change.status === 'added'
                          ? after
                          : change.status === 'removed'
                            ? before
                            : before === after
                              ? after + '（内容已变化）'
                              : before + ' → ' + after;
                      return (
                        <div class="tr-row">
                          <small>{label}</small>
                          <div>{detail}</div>
                          <button
                            onClick={() =>
                              props.annotate({
                                kind: '研究变化',
                                title: change.title + ' · ' + label,
                                detail,
                                id: JSON.stringify([props.link, change.id, field]),
                              })
                            }
                          >
                            批注
                          </button>
                        </div>
                      );
                    }}
                  </For>
                </details>
              )}
            </For>
            <Show when={offset()}>
              <button onClick={() => setOffset(0)}>首页</button>
            </Show>
            <Show when={d().next_offset != null}>
              <button onClick={() => setOffset(d().next_offset!)}>下一页</button>
            </Show>
          </>
        )}
      </Show>
    </section>
  );
}
