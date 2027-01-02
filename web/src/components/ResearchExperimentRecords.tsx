import { For, Show, createMemo, createSignal, onCleanup } from 'solid-js';
import { readBatchExcerpt, excerptEvent } from '../api/sessionExcerpt';
import { sessionStore } from '../stores/session';
import { researchLink } from '../utils/sessionPlaces';
import { downloadExperimentOutput, type ExperimentComparison, type ExperimentFacts, type ResearchExperiment } from '../api/research';
import { jobLabel, localStamp } from '../utils/goalResearch';
import { goalLabels } from '../utils/goalStatus';
import { researchFieldLabel, researchStatusLabel, researchValueText, toolDisplayLabel } from '../utils/userFacingLabels';
import ResearchRecordDetails from './ResearchRecordDetails';
import GoalBatchTable from './GoalBatchTable';
import './ResearchExperimentRecords.css';
import type { SessionReading } from '../stores/sessionPlaces';

function recordStatus(status:string) {
  if (status === 'completed') return '已结束';
  if (status === 'blocked') return '受阻';
  return goalLabels[status as keyof typeof goalLabels] || '已记录';
}

export function ResearchExperimentRecords(props:{item:ResearchExperiment; workspaceId?:string; reading?:SessionReading}) {
  const controller = new AbortController();
  onCleanup(() => controller.abort());
  const records = () => (props.item.goal_records || []).slice().reverse();
  const outputs = () => props.item.output_artifacts || [];
  const saved = props.reading?.batch;
  const recordId = saved?.experimentId === props.item.experiment_id && records().find(record =>
    record.id === saved.recordId && record.revision === saved.revision &&
    record.batches.some(batch => batch.id === saved.batchId && batch.sha256 === saved.sha256)
  )?.id;
  if (saved?.experimentId === props.item.experiment_id && !recordId && props.reading) props.reading.batch = undefined;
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
      <details open={Boolean(recordId)}>
        <summary>目标与数据快照 · {records().length} 份</summary>
        <For each={records()}>{record =>
          <details open={record.id === recordId}>
            <summary>{record.saved_at && new Date(record.saved_at).toLocaleString()} · {record.batches.length} 批 · {recordStatus(record.status)}</summary>
            <p>目标 v{record.revision} · {record.objective}</p>
            <p>完成条件 · {record.criteria}</p>
            <Show when={record.note}><p>记录人说明 · {record.note}</p></Show>
            <Show when={record.progress}><p>当时进展 · {record.progress}</p></Show>
            <Show when={record.next_step}><p>计划下一步 · {record.next_step}</p></Show>
            <Show when={record.batches.length}><GoalBatchTable batches={record.batches} usage={record.batch_usage} limit={5} sessionId={record.session_id}
              workspaceId={props.workspaceId} goalId={record.goal_id}
              onTransfer={props.reading && props.workspaceId ? async batch => {
                const sourceId = sessionStore.currentSessionId();
                if (!sourceId || researchLink(sessionStore.currentSession()) !== props.item.research_id) {
                  throw new Error('当前会话的课题关联已变化。');
                }
                const preview = await readBatchExcerpt({
                  research_id: props.item.research_id, experiment_id: props.item.experiment_id,
                  record_id: record.id, batch_id: batch.id,
                }, props.workspaceId!, sourceId, undefined, controller.signal);
                if (controller.signal.aborted || sessionStore.currentSessionId() !== sourceId) return;
                window.dispatchEvent(new CustomEvent(excerptEvent, {detail:preview}));
              } : undefined}
              initialBatchId={record.id === recordId ? saved?.batchId : undefined}
              onSelectBatch={batch => {
                if (!props.reading) return;
                props.reading.batch = batch ? {
                  experimentId: props.item.experiment_id, recordId: record.id,
                  revision: record.revision, batchId: batch.id, sha256: batch.sha256,
                } : undefined;
              }}/></Show>
            <For each={record.files}>{file => <p class="experiment-version">{file.relative_path}<code title={file.sha256}>{file.sha256.slice(0,12)}</code></p>}</For>
            <For each={record.jobs}>{job => <p>{job.tool || job.server || 'MCP'} · {jobLabel(job)} · {localStamp(job.received_at || job.updated_at)} <code>{job.identifier}</code></p>}</For>
          </details>
        }</For>
      </details>
    </Show>
    <Show when={outputs().some(item => item?.archived)}>
      <details><summary>冻结产物 · 可按原版本下载</summary>
        <For each={outputs()}>{(file,i) => <Show when={file?.archived}>
          <p class="experiment-version"><span>{file.relative_path} <code title={file.sha256}>{file.sha256?.slice(0,12)}</code></span>
            <button type="button" disabled={saving() != null} onClick={() => download(i())}>{saving() === i() ? '正在核对…' : '下载冻结副本'}</button>
          </p>
        </Show>}</For>
        <Show when={error()}><p role="alert">{error()}</p></Show>
      </details>
    </Show>
  </div>;
}

const assessmentLabels = {
  comparable: '可按同批样本对照',
  incompatible: '不可直接比较',
  insufficient: '依据不足',
};

export function ExperimentAssessment(props: { result: ExperimentComparison }) {
  const check = () => props.result.assessment;
  const rows: [string, (item: ResearchExperiment, fact?: ExperimentFacts) => string][] = [
    ['原始读数', (_, f) => f?.value != null ? [f.value, f.unit].filter(v => v != null).join(' ') : '未核实'],
    ['样本', (_, f) => f?.sample_count == null ? '编号未核实' :
      [f.sample_count + ' 条', f.label_version && '标签 ' + f.label_version,
        f.evidence && '证据 ' + f.evidence.slice(0, 12)].filter(Boolean).join(' · ')],
    ['指标', (_, f) => [f?.metric, f?.definition].filter(Boolean).join(' · ') || '未记录'],
    ['本次改动', item => item.reason || '未记录'],
    ['输入版本', (_, f) => f?.input_versions.map(h => h.slice(0, 12)).join('、') || '未记录'],
    ['父实验', (item, f) => item.parent_experiment_id
      ? item.parent_experiment_id.slice(-8) + (f?.parent_frozen ? ' · 已冻结' : ' · 未核实') : '无关联'],
    ['运行状态', (item, f) => researchStatusLabel(item.status) + (f?.receipt ? ' · 已核对回执' : ' · 完成回执未核实')],
  ];
  const sides = ['left','right'] as const;
  return <div class="experiment-assessment">
    <div role="status" class="experiment-assessment-note" data-state={check()?.status}>
      <strong>{assessmentLabels[check()?.status ?? 'insufficient']}</strong>
      <Show when={check()} fallback={<p>当前服务未提供同批核对信息，可查看原始记录。</p>}>{facts => <>
        <For each={facts().mismatches}>{reason => <p>{reason}</p>}</For>
        <Show when={facts().missing.length && facts().status === 'incompatible'}><p>以下依据不足</p></Show>
        <For each={facts().missing}>{gap => <p>{gap}</p>}</For>
        <Show when={facts().status === 'comparable'}><p>样本编号、输入版本与指标口径一致。请结合原始证据判断。</p></Show>
      </>}</Show>
    </div>
    <table aria-label="两路实验核对">
      <thead><tr><th scope="col">核对项</th>
        <For each={sides}>{(side, index) => <th scope="col">{index() ? 'B' : 'A'} · {props.result[side].title}
          <code>{props.result[side].experiment_id.slice(-8)}</code></th>}</For>
      </tr></thead>
      <tbody><For each={rows}>{([title, value]) => <tr>
        <th scope="row">{title}</th>
        <For each={sides}>{side => <td>{value(props.result[side], check()?.[side])}</td>}</For>
      </tr>}</For></tbody>
    </table>
  </div>;
}

export const SnapshotSummary = (props: { value: ResearchExperiment['run_snapshot'] }) => {
  const snapshot = () => props.value || {};
  const version = () => String(snapshot().template_digest || '').replace(/^sha256:/, '');
  const stages = createMemo(() => {
    const list = snapshot().stages;
    return Array.isArray(list) ? list.filter(stage => stage && typeof stage === 'object') : [];
  });
  const artifacts = () => stages().reduce((count, stage) => count + Object.keys(stage.artifacts || {}).length, 0);
  const validations = () => stages().filter(stage => Object.keys(stage.validation || {}).length > 0).length;
  return <Show when={snapshot().workflow_run_id || snapshot().template_key} fallback={<span>未记录运行快照</span>}>
    <div class="mt-3 rounded-lg border border-[#2a3136] bg-[#101518] p-3 text-[11px] text-[#8b99a4]">
      <div>计算流程：{toolDisplayLabel(snapshot().template_key)} · 工作流版本 {/^[a-f0-9]{64}$/i.test(version()) ? version().slice(0, 12) : '未记录'} · 模型 {snapshot().environment?.model || '未记录'} · 后端：{researchStatusLabel(snapshot().environment?.backend,'执行位置未说明')}</div>
      <div class="mt-1">代码版本：{snapshot().environment?.git_commit?'已保存执行时的代码版本':'未记录'}<Show when={snapshot().environment?.git_dirty}> · 工作区有未提交修改</Show> · 产物 {artifacts()} · 验证记录 {validations()}</div>
      <details class="mt-2"><summary class="cursor-pointer text-[#8ed5ff]">查看冻结输入</summary><ResearchRecordDetails value={snapshot().input||{}}/></details>
    </div>
  </Show>;
};

function DifferenceValue(props:{name:string; value:unknown}) {
  if (props.name === 'run_snapshot') return <SnapshotSummary value={props.value as ResearchExperiment['run_snapshot']}/>;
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

export function ExperimentDifferences(props: {reproduction?: boolean; differences:Record<string,{left:unknown;right:unknown}>}) {
  const rows = () => Object.keys(props.differences);
  return <section class="experiment-differences">
    <h4>差异项 · {rows().length}</h4>
    <For each={rows()} fallback={<p>已登记的比较字段相同。</p>}>{name => {
      const fileList = (side:'left'|'right') => {
        const files = props.differences[name][side];
        return Array.isArray(files) ? files.filter(file => file && typeof file === 'object') : [];
      };
      const isFiles = name === 'input_artifacts' || name === 'output_artifacts';
      return <details open={isFiles || (props.reproduction && ['status','decision','result_summary'].includes(name))}>
        <summary>{name === 'run_snapshot' ? '工作流版本与冻结输入' : researchFieldLabel(name)}</summary>
        <div class="experiment-sides">
          <For each={['left','right'] as const}>{side =>
            <div><strong>{props.reproduction ? (side === 'left' ? '原始' : '复现') : (side === 'left' ? '实验 A' : '实验 B')}</strong>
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
