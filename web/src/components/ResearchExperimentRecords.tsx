import { For, Show, createSignal } from 'solid-js';
import { downloadExperimentOutput, type ResearchExperiment } from '../api/research';
import { jobLabel, localStamp } from '../utils/goalResearch';
import { goalLabels } from '../utils/goalStatus';
import { researchFieldLabel, researchValueText } from '../utils/userFacingLabels';
import ResearchRecordDetails from './ResearchRecordDetails';
import GoalBatchTable from './GoalBatchTable';
import './ResearchExperimentRecords.css';

function recordStatus(status:string) {
  if (status === 'completed') return '已结束';
  if (status === 'blocked') return '受阻';
  return goalLabels[status as keyof typeof goalLabels] || '已记录';
}

export function ResearchExperimentRecords(props:{item:ResearchExperiment; workspaceId?:string}) {
  const records = () => (props.item.goal_records || []).slice().reverse();
  const outputs = () => props.item.output_artifacts || [];
  const [saving,setSaving] = createSignal<number>();
  const [error,setError] = createSignal('');
  const download = async (index:number) => {
    setError(''); setSaving(index);
    try { await downloadExperimentOutput(props.item,index,props.workspaceId); }
    catch(err) { setError(err instanceof Error ? err.message : '下载失败，请重试'); }
    finally { setSaving(undefined); }
  };
  return <div class="experiment-records">
    <Show when={records().length}>
      <details>
        <summary>目标与数据快照 · {records().length} 份</summary>
        <For each={records()}>{record =>
          <details>
            <summary>{record.saved_at && new Date(record.saved_at).toLocaleString()} · {record.batches.length} 批 · {recordStatus(record.status)}</summary>
            <p>目标 v{record.revision} · {record.objective}</p>
            <p>完成条件 · {record.criteria}</p>
            <Show when={record.note}><p>记录人说明 · {record.note}</p></Show>
            <Show when={record.progress}><p>当时进展 · {record.progress}</p></Show>
            <Show when={record.next_step}><p>计划下一步 · {record.next_step}</p></Show>
            <Show when={record.batches.length}><GoalBatchTable batches={record.batches} usage={record.batch_usage} limit={5} sessionId={record.session_id}
              workspaceId={props.workspaceId} goalId={record.goal_id}/></Show>
            <For each={record.files}>{file => <p class="experiment-version">{file.relative_path}<code title={file.sha256}>{file.sha256.slice(0,12)}</code></p>}</For>
            <For each={record.jobs}>{job => <p>{job.tool || job.server || 'MCP'} · {jobLabel(job)} · {localStamp(job.received_at || job.updated_at)} <code>{job.identifier}</code></p>}</For>
          </details>
        }</For>
      </details>
    </Show>
    <Show when={outputs().some(item => item.archived)}>
      <details><summary>冻结产物 · 可按原版本下载</summary>
        <For each={outputs()}>{(file,i) => <Show when={file.archived}>
          <p class="experiment-version"><span>{file.relative_path} <code title={file.sha256}>{file.sha256?.slice(0,12)}</code></span>
            <button type="button" disabled={saving() != null} onClick={() => download(i())}>{saving() === i() ? '正在核对…' : '下载冻结副本'}</button>
          </p>
        </Show>}</For>
        <Show when={error()}><p role="alert">{error()}</p></Show>
      </details>
    </Show>
  </div>;
}

function DifferenceValue(props:{name:string; value:unknown}) {
  if (props.name === 'goal_records') {
    const records = () => (props.value as ResearchExperiment['goal_records']) || [];
    return <For each={records().slice().reverse()} fallback={<p>尚无目标快照</p>}>{entry =>
      <div class="experiment-comparison-record">
        <p>{entry.saved_at && new Date(entry.saved_at).toLocaleString()} · {recordStatus(entry.status)}</p>
        <strong>{entry.objective}</strong>
        <p>{entry.batches.length} 批 · {entry.jobs.length} 项作业 · {entry.files.length} 份文件</p>
        <Show when={entry.note || entry.progress}><p>{entry.note || entry.progress}</p></Show>
      </div>
    }</For>;
  }
  if (props.name === 'hypothesis_id') return <p>关联假说 <code>{String(props.value || '未记录')}</code></p>;
  return <Show when={props.value && typeof props.value === 'object'}
    fallback={<p>{researchValueText(props.value,props.name)}</p>}>
    <ResearchRecordDetails value={props.value}/>
  </Show>;
}

export function ExperimentDifferences(props: {differences:Record<string,{left:unknown;right:unknown}>}) {
  const rows = () => Object.keys(props.differences);
  return <section class="experiment-differences">
    <h4>差异项 · {rows().length}</h4>
    <For each={rows()} fallback={<p>已登记的比较字段相同。</p>}>{name => {
      const fileList = (side:'left'|'right') => props.differences[name][side] as ResearchExperiment['input_artifacts'];
      const isFiles = name === 'input_artifacts' || name === 'output_artifacts';
      return <details open={isFiles}>
        <summary>{researchFieldLabel(name)}</summary>
        <div class="experiment-sides">
          <For each={['left','right'] as const}>{side =>
            <div><strong>{side === 'left' ? '实验 A' : '实验 B'}</strong>
              <Show when={isFiles} fallback={<DifferenceValue name={name} value={props.differences[name][side]}/>}>
                <For each={fileList(side)} fallback={<p>无文件</p>}>{file =>
                  <p>{file.relative_path || file.name || '外部引用'}<br/><code>{file.sha256 || '没有文件校验值'}</code></p>
                }</For>
              </Show>
            </div>
          }</For>
        </div>
      </details>;
    }}</For>
  </section>;
}
