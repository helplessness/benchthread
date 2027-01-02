import { For, Show, createSignal } from 'solid-js';
import { downloadGoalTable, type BatchUse, type GoalBatch } from '../api/goalMode';
import { batchResult, localStamp, resultNumber, sourceLabels, thresholdLabel } from '../utils/goalResearch';
import './GoalResearchPanel.css';
import {ReadingPage} from './ResearchReadings';

export default function GoalBatchTable(props: {
  batches: GoalBatch[]; preview?: GoalBatch; limit?: number; onCorrect?:(item:GoalBatch) => void;
  sessionId?:string; workspaceId?:string; goalId?:string;
  usage?:BatchUse[];
  initialBatchId?: string;
  onSelectBatch?: (batch?: GoalBatch) => void;
  onTransfer?: (batch: GoalBatch) => Promise<void>;
}) {
  const [all, setAll] = createSignal(Boolean(props.initialBatchId));
  const [error,setError] = createSignal('');
  const [loading,setLoading] = createSignal(false);
  const download = async (batch:GoalBatch) => {
    if (!props.sessionId || !props.workspaceId || !props.goalId) return;
    setError(''); setLoading(true);
    try { await downloadGoalTable(props.sessionId,props.workspaceId,props.goalId,batch); }
    catch(err) { setError(err instanceof Error ? err.message : '下载失败'); }
    finally { setLoading(false); }
  };
  const transfer = async (batch: GoalBatch) => {
    if (!props.onTransfer || loading()) return;
    setLoading(true); setError('');
    try { await props.onTransfer(batch); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '读取批次失败'); }
    finally { setLoading(false); }
  };
  const [open, setOpen] = createSignal<string | undefined>(props.initialBatchId);
  const select = (batch?: GoalBatch) => {
    setOpen(batch?.id);
    props.onSelectBatch?.(batch);
    if (batch && props.onSelectBatch) requestAnimationFrame(() => {
      if (!table.isConnected || open() !== batch.id) return;
      const detail = table.querySelector<HTMLElement>('.goal-batch-detail');
      if (detail?.closest('[data-research-view=true]')) detail.scrollIntoView({block:'nearest', inline:'nearest'});
    });
  };
  let table!: HTMLTableElement;
  const numberOf = (batch:GoalBatch) => batch === props.preview ? props.batches.length + 1
    : props.batches.findIndex(row => row.id === batch.id) + 1;
  const jumpTo = (batch:GoalBatch) => {
    if (!props.preview) setAll(true);
    select(batch);
    queueMicrotask(() => {
      const button = table.querySelector<HTMLButtonElement>(`[data-batch-number="${numberOf(batch)}"]`);
      button?.focus({preventScroll:true});
      button?.scrollIntoView({block:'center'});
    });
  };
  const rows = () => {
    const items = props.batches.slice().reverse();
    const preview = props.preview;
    if (!preview) return all() || !props.limit ? items : items.slice(0, props.limit);
    return [preview, ...items.filter(b => b.id === preview.baseline_id)];
  };
  return <div class="goal-batches">
    <table ref={table} aria-label={props.preview ? '预览本批和基线' : '实验数据批次'}>
      <thead><tr><th>批次与来源</th><th>均值</th><th>较基线</th><th>判断</th></tr></thead>
      <tbody><For each={rows()}>{batch => {
        const baseline = () => props.batches.find(b => b.id === batch.baseline_id);
        const expanded = () => open() === batch.id;
        const provided = () => props.usage?.slice().reverse().find(item => item.provided.includes(numberOf(batch)))?.round;
        const cited = () => props.usage?.filter(item => item.cited.includes(numberOf(batch))).map(item => item.round) || [];
        return <>
          <tr data-preview={batch === props.preview} data-warning={Boolean(batch.review_note || batch.issues.length || batch.meets_threshold === false)}>
            <th scope="row">
              <button type="button" class="goal-disclose" aria-expanded={expanded()} title="查看读数和来源" data-batch-number={numberOf(batch)}
                onClick={() => select(expanded() ? undefined : batch)}>{batch.label}<span aria-hidden="true">{expanded() ? '−' : '+'}</span></button>
              <small>第 {numberOf(batch)} 批 · {batch.prior_batch_id ? '沿用实测' : sourceLabels[batch.kind]} · {batch.values.length} 次</small>
            </th>
            <td title={String(batch.mean)}>{resultNumber(batch.mean)} <small>{batch.metric} · {batch.unit}</small></td>
            <td title={batch.delta == null ? '' : String(batch.delta)}>
              {batch.review_note || batch.delta == null ? '—' : (batch.delta > 0 ? '+' : '') + resultNumber(batch.delta)}
              <Show when={baseline()}>{b => <small><button type="button" class="goal-baseline" title="展开基线读数"
                onClick={() => jumpTo(b())}>{b().label}</button></small>}</Show>
            </td>
            <td>{batch.review_note || batchResult(batch)}<Show when={batch.threshold != null}><small>{thresholdLabel(batch)}</small></Show></td>
          </tr>
          <Show when={expanded()}><tr class="goal-batch-detail"><td colSpan={4}>
            <p>条件 · {batch.conditions}　方法 · {batch.method || '未填写'}</p>
            <Show when={!props.preview}>
              <p>在指导中用 <code>【批次{numberOf(batch)}】</code> 指定这批数据。</p>
              <p>{provided() ? '最近向模型提供摘要的轮次为第 ' + provided() + ' 轮。' : '暂无提供给模型的记录。'}
                {cited().length ? '第 ' + cited().join('、') + ' 轮答复或进展明确引用。' : '尚未发现明确编号引用。'}</p>
              <small>引用仅表示答复提及该编号，原始文件是否逐行核对需查阅运行记录。</small>
            </Show>
            <Show when={batch.review_note}><p>更正前的判断 · {batchResult(batch)}{batch.delta == null ? '' : ' · 原差值 ' + batch.delta}</p></Show>
            <Show when={batch.supersedes_id}><p>更正「{props.batches.find(b => b.id === batch.supersedes_id)?.label}」 · {batch.correction_reason}</p></Show>
            <p>至少 {batch.min_repeats} 次 · 原始读数（{batch.unit}）</p>
            <ReadingPage values={batch.values}/>
            <Show when={batch.reference}><p>出处 · {batch.reference}</p></Show>
            <Show when={batch.job_id}><p>MCP 作业 · <code>{batch.job_id}</code></p></Show>
            <Show when={batch.filename}><p>{batch.generated_table ? '读数导出' : '原表'} · {batch.filename}　列 · {batch.column}</p></Show>
            <Show when={batch.sha256}><details>
              <summary>文件版本 · <code>{batch.sha256!.slice(0,12)}</code></summary>
              <Show when={batch.relative_path}><p>工作区 · {batch.relative_path}</p></Show>
              <p>SHA-256 · <code>{batch.sha256}</code></p>
            </details></Show>
            <Show when={batch.recorded_at}><p>记录于 {localStamp(batch.recorded_at)} · 目标版本 {batch.revision}</p></Show>
            <Show when={batch.prior_batch_id}><p>沿用历史目标的数据 · 原记录时间 {localStamp(batch.prior_recorded_at)}</p></Show>
            <div class="goal-actions">
              <Show when={batch.table_goal_id && props.goalId && props.workspaceId && props.sessionId}>
                <button type="button" disabled={loading()} onClick={() => download(batch)}>{batch.generated_table ? '下载读数' : '下载原表'}</button>
              </Show>
              <Show when={props.onTransfer && !props.preview && !batch.review_note}>
                <button type="button" disabled={loading()} onClick={() => transfer(batch)}>带到其他会话</button>
              </Show>
              <Show when={props.onCorrect && !props.batches.some(b => b.supersedes_id === batch.id)}>
                <button type="button" onClick={() => props.onCorrect?.(batch)}>更正这批数据</button>
              </Show>
            </div>
          </td></tr></Show>
        </>;
      }}</For></tbody>
    </table>
    <Show when={error()}><p role="alert">{error()}</p></Show>
    <Show when={!props.preview && props.limit && props.batches.length > (props.limit || 0)}>
      <button class="goal-text-action" type="button" onClick={() => setAll(!all())}>{all() ? '收起早期记录' : '查看全部 ' + props.batches.length + ' 批'}</button>
    </Show>
  </div>;
}
