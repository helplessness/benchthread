import { For, Show, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import {
  getWorkflowVersion, listWorkflowVersions,
  type WorkflowDraft, type WorkflowScope, type WorkflowVersion, type WorkflowVersionSummary,
} from '../api/workflow';
import { formatTimestamp } from './WorkflowWorkspacePanel.helpers';

function versionLabel(row: WorkflowVersionSummary) {
  if (row.restored_from) return `从修订 ${row.restored_from} 恢复`;
  return { initial: '初始版本', manual: '手动保存', auto: '自动保存', restore: '恢复' }[row.kind];
}

export default function WorkflowDraftHistory(props: {
  scope: WorkflowScope;
  draft: WorkflowDraft;
  busy: boolean;
  restore: (version: WorkflowVersion, current: WorkflowDraft) => void;
  refresh: () => Promise<void>;
}) {
  const [open, setOpen] = createSignal(false);
  const [retry, setRetry] = createSignal(0);
  const [rows, setRows] = createSignal<WorkflowVersionSummary[]>([]);
  const [limit, setLimit] = createSignal(0);
  const [selected, select] = createSignal(0);
  const [preview, setPreview] = createSignal<WorkflowVersion>();
  const [error, setError] = createSignal('');
  const key = createMemo(() => JSON.stringify([props.scope, props.draft.desktop_scope, props.draft.owner_user_id,
    props.draft.draft_id, props.draft.revision, open(), retry()]));
  const copying = () => props.draft.status !== 'editing';
  createEffect(on(key, () => {
    setRows([]); select(0); setPreview(undefined); setError('');
    if (!open()) return;
    const draft = props.draft;
    let active = true;
    onCleanup(() => { active = false; });
    void listWorkflowVersions(draft.draft_id, props.scope).then(result => {
      if (!active) return;
      if (draft.revision !== result.revision) {
        setError('草稿已更新，请刷新后核对。');
        return;
      }
      setLimit(result.limit);
      setRows(result.versions);
      select((result.versions[1] ?? result.versions[0])?.revision || 0);
    }).catch(() => { if (active) setError('版本列表读取失败。'); });
  }));
  createEffect(on([key, selected], ([, revision]) => {
    setPreview(undefined);
    if (!revision || !open()) return;
    let active = true;
    onCleanup(() => { active = false; });
    setError('');
    void getWorkflowVersion(props.draft.draft_id, props.scope, revision)
      .then(result => { if (active) setPreview(result.version); })
      .catch(() => { if (active) setError('版本内容读取失败。'); });
  }));
  return <details class="workflow-draft-history" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>历史版本</summary>
    <Show when={open()}>
      <Show when={rows().length}>
        <select aria-label="选择历史版本" value={selected()} disabled={props.busy}
          onChange={e => select(Number(e.currentTarget.value))}>
          <For each={rows()}>{(row, i) =>
            <option value={row.revision} selected={row.revision === selected()}>
              修订 {row.revision}{i() === 0 ? '（当前）' : ''} · {versionLabel(row)} · {formatTimestamp(row.saved_at)}
            </option>
          }</For>
        </select>
      </Show>
      <Show when={error()} fallback={
        <Show when={preview()} fallback={<small>正在读取版本…</small>}>{version => <>
          <strong>{version().name} · {version().template.stages.length} 个节点</strong>
          <p>{version().template.stages.map(s => s.label || s.stage_id).join('、')}</p>
          <details>
            <summary>查看该版本的节点契约</summary>
            <pre>{JSON.stringify(version().template, null, 2)}</pre>
          </details>
          <Show when={copying() || selected() !== rows()[0]?.revision}>
            <button disabled={props.busy} onClick={() => props.restore(version(), props.draft)}>
              {copying() ? '从此版本新建草稿' : '恢复此版本'}
            </button>
          </Show>
          <small>历史只记录流程定义，最多保留 {limit()} 个旧版本，含初始版本。恢复不会启动任务。</small>
        </>}</Show>
      }>
        <p role="alert">{error()}</p>
        <button disabled={props.busy} onClick={async () => { await props.refresh(); setRetry(n => n + 1); }}>刷新版本</button>
      </Show>
    </Show>
  </details>;
}
