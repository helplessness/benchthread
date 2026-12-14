import { For, Show, createEffect, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import { excerptId, excerptLabel, selectedRange, verifyExcerpt, type ExcerptPreview, type ExcerptLocator } from '../api/sessionExcerpt';
import { composerDrafts, composerKey } from '../stores/composer';
import { sessionStore } from '../stores/session';
import type { SessionNavigator } from '../stores/sessionNavigation';
import type { SessionPlaceStore } from '../stores/sessionPlaces';
import { isOpenSession, researchLink, sessionTitle } from '../utils/sessionPlaces';
import { generateId } from '../utils/id';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';
import FeedbackDialog, { confirmAction } from './FeedbackDialog';
import DraftSummary from './DraftSummary';
import './SessionSwitcher.css';

export default function SessionExcerptDialog(props: {
  source: ExcerptPreview;
  navigation: SessionNavigator;
  places: SessionPlaceStore;
  onClose: () => void;
  onAppend: () => void;
}) {
  const { source, places } = props;
  const sourceKey = places.key();
  const [destination, setDestination] = createSignal<{id: string; key: string}>();
  const [selection, setSelection] = createSignal<[number, number]>(source.selection || [0, 0]);
  const [annotation, setAnnotation] = createSignal('');
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const targets = createMemo(() => new Map(sessionStore.sessions().filter(item => isOpenSession(item)
    && item.session_id !== source.sourceId && sessionWorkspaceId(item) === source.workspaceId
    && (!source.batch || !researchLink(item) || researchLink(item) === source.batch.research_id))
    .map(item => [item.session_id, item])));
  const target = createMemo(() => {
    const selected = destination();
    const session = selected && targets().get(selected.id);
    return session && places.keyFor(session) === selected.key ? session : undefined;
  });
  const targetLabel = (id: string) => {
    const item = targets().get(id);
    return item ? (researchLink(item) ? '研究' : '普通') + ' · ' + sessionTitle(item) : '';
  };
  let targetSelect!: HTMLSelectElement;
  const chooseTarget = (id: string) => {
    const item = targets().get(id);
    setDestination(item ? { id, key: places.keyFor(item) } : undefined);
    setError('');
  };
  // The sidebar refreshes summaries and can reorder or replace options.
  // Keep selection by session ID, and require a new choice if scope changes.
  createEffect(() => {
    const item = target();
    if (destination() && !item) {
      setDestination(undefined);
      setError('目标会话已不可用或课题已变化，请重新选择。');
    }
    targetSelect.value = item?.session_id || '';
  });
  const slice = createMemo(() => selectedRange(source.content, ...selection()));
  const length = () => slice().end - slice().start;
  const valid = () => source.batch ? Boolean(source.content.trim()) : length() <= 4000 && Boolean(slice().text.trim());
  const lines = () => {
    const [start, end] = selection();
    const first = source.content.slice(0, start).split('\n').length;
    const last = first + source.content.slice(start, end - 1).split('\n').length - 1;
    return first === last ? `第 ${first} 行` : `第 ${first}–${last} 行`;
  };
  const controller = new AbortController();
  onCleanup(() => controller.abort());
  let field!: HTMLTextAreaElement;
  onMount(() => {
    if (source.batch) return;
    const frame = requestAnimationFrame(() => {
      field.focus();
      field.setSelectionRange(...(source.selection || [0, 0] as [number, number]));
      const line = source.content.slice(0, source.selection?.[0] || 0).split('\n').length - 1;
      field.scrollTop = Math.max(0, (line - 2) * parseFloat(getComputedStyle(field).lineHeight));
    });
    onCleanup(() => cancelAnimationFrame(frame));
  });
  const select = () => {
    if (!busy()) setSelection([field.selectionStart, field.selectionEnd]);
  };
  const transfer = async () => {
    const item = target();
    if (!item || !valid() || busy()) return;
    if (targetSelect.value !== item.session_id) {
      chooseTarget('');
      setError('请重新确认目标会话。');
      return;
    }
    const draftKey = composerKey(item.session_id);
    const draft = composerDrafts.get(draftKey);
    const targetKey = places.keyFor(item);
    const { start, end } = slice();
    const text = source.batch ? source.content : slice().text;
    const locator: ExcerptLocator = {
      source_session_id: source.sourceId, workspace_id: source.workspaceId, sha256: source.sha256,
      ...(source.batch ? {batch: source.batch} : {path: source.path, start, end}),
    };
    const id = excerptId(locator);
    const check = () => {
      if (controller.signal.aborted || !sourceKey || places.key() !== sourceKey || targetKey !== places.keyFor(target())
        || draftKey !== composerKey(item.session_id)) throw new Error('会话已变化，请重新选择。');
      if (sessionStore.getSessionRuntimeState(item.session_id).isRunning) throw new Error('目标会话正在运行，请稍后再试。');
      const latest = composerDrafts.get(draftKey);
      if (latest.files.some(file => file.excerpt && excerptId(file.excerpt.locator) === id)) {
        throw new Error('目标草稿已包含该材料。可先在目标会话移除原引用。');
      }
      if (latest.text !== draft.text || JSON.stringify(latest.files) !== JSON.stringify(draft.files)) {
        throw new Error('目标草稿已更新，请重新确认。');
      }
    };
    setBusy(true);
    setError('');
    try {
      check();
      const details = await verifyExcerpt(item.session_id, locator, text, controller.signal);
      check();
      const excerpt = {...details, locator, annotation: annotation().trim()};
      const opened = await props.navigation.open(item.session_id, {expected: item, onVerified: () => {
        check();
        composerDrafts.update(draftKey, {files: [...draft.files, {
          id: generateId(), source: 'excerpt', mode: 'content', sessionId: item.session_id,
          name: excerptLabel(excerpt), content: text, excerpt,
        }]});
      }});
      if (!opened) throw new Error('未能确认目标会话，请重试。');
      props.onClose();
      props.onAppend();
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '未能转交材料。');
    } finally { setBusy(false); }
  };

  const close = async () => {
    if (busy()) return;
    if (annotation().trim() && !await confirmAction('批注还没有添加到目标草稿，关闭后将丢失。', {
      title: '放弃这段批注？', confirmLabel: '放弃批注',
    })) return;
    if (!controller.signal.aborted) props.onClose();
  };

  return <FeedbackDialog title="带到其他会话" eyebrow={source.workspaceId} closeButton busy={busy()} onClose={close}
    icon={<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H5v18h14v-5M9 9h12l-4-4m4 4-4 4M9 16h4"/></svg>}>
    <div class="session-switcher excerpt-dialog">
      <h3>{source.batch ? source.path : source.path.split('/').pop()} <small title={source.sha256}>SHA-256 · {source.sha256.slice(0, 12)}</small></h3>
      <Show when={source.batch} fallback={<>
        <label>在原文中选中要带走的文字
          <textarea ref={field} readonly aria-label="文件原文" autofocus class="excerpt-source"
            value={source.content} onSelect={select} onKeyUp={select} onPointerUp={select} />
        </label>
        <small role="status">{length() ? lines() + ' · 已选 ' + length() + ' 字' : '尚未选择文字'}{length() > 4000 ? '，最多 4000 字' : ''}</small>
        <Show when={valid()}><section class="switch-addition"><h3>所选片段</h3><p>{slice().text}</p></section></Show>
      </>}>
        <section class="switch-addition"><h3>已登记的批次摘要</h3><p>{source.content}</p></section>
      </Show>
      <label>目标会话
        <select ref={targetSelect} disabled={busy()} onChange={e => chooseTarget(e.currentTarget.value)}>
          <option value="">{targets().size ? '选择同一工作区的会话' : '此工作区还没有可接收的会话'}</option>
          <For each={Array.from(targets().keys())}>{id => <option value={id}>{targetLabel(id)}</option>}</For>
        </select>
      </label>
      <Show when={target()}>{item => <DraftSummary draft={composerDrafts.get(composerKey(item().session_id))}/>}</Show>
      <label>批注（可选）
        <textarea rows="2" maxlength={600} value={annotation()} disabled={busy()} onInput={e => setAnnotation(e.currentTarget.value)}
          placeholder="希望对方核对什么？" />
      </label>
      <p class="switch-note">只添加{source.batch ? '这批读数的摘要' : '所选片段'}、出处和批注。保留两边的草稿，不发送消息或登记证据。</p>
      <Show when={error()}><p role="alert">{error()}</p></Show>
      <footer class="feedback-dialog-actions">
        <button type="button" disabled={busy()} onClick={close}>取消</button>
        <button type="button" class="feedback-primary" disabled={busy() || !target() || !valid()} onClick={transfer}>
          {busy() ? '正在核对…' : '添加到目标草稿'}
        </button>
      </footer>
    </div>
  </FeedbackDialog>;
}
