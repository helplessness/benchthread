import { For, Show, createMemo, createSignal, onCleanup } from 'solid-js';
import { createStore } from 'solid-js/store';
import { previewGoalBatch, type GoalState, type GoalBatch, type BatchInput } from '../api/goalMode';
import { goalBudgetExhausted } from '../utils/runBudget';
import { affectedBaselines, newBatchId, sourceLabels, tableContent } from '../utils/goalResearch';
import GoalBatchTable from './GoalBatchTable';
import {ResearchTable, TableColumn} from './ResearchTable';
import {createReadingFields, PreviousReadings} from './ResearchReadings';
import {amendedReadings,smallReadings,columnValues,guessHeader,type Table} from '../utils/researchTable';

export default function GoalBatchForm(props: {
  sessionId: string; workspaceId: string; goal: GoalState; busy: boolean;
  correction?: GoalBatch;
  save: (data:BatchInput, resume:boolean) => Promise<boolean>; cancel: () => void;
}) {
  const [draft, setDraft] = createStore<BatchInput>({
    request_id:'', label:'', kind:'measurement', metric:'', unit:'', conditions:'', method:'',
    min_repeats:1, direction:'le', threshold:null, reference:'', baseline_id:'', job_id:'',
  });
  if (props.correction) {
    const {id,label,kind,metric,unit,conditions,method,reference,min_repeats,direction,threshold,job_id} = props.correction;
    setDraft({label:label.slice(0,95)+'（更正）',kind,metric,unit,conditions,method,reference,min_repeats,direction,threshold,
      job_id,supersedes_id:id,correction_reason:'',
      baseline_id:props.goal.batches?.find(b=>b.id===props.correction?.baseline_id && !b.review_note)?.id || ''});
  }
  const prior=props.correction?.values || [];
  const ReadingFields=createReadingFields(prior);
  const [reuse,setReuse] = createSignal(prior.length>6);
  const [csv,setCsv] = createSignal(false);
  const [table,setTable] = createSignal<Table>();
  const [keepTable,keep] = createSignal(false);
  const [reason,chooseReason] = createSignal('');
  const [file,setFile] = createSignal<File>();
  const [column,setColumn] = createSignal('');
  const [working,setWorking] = createSignal(false);
  const [preview,setPreview] = createSignal<{request:BatchInput; batch:GoalBatch}>();
  const [error,setError] = createSignal('');
  const controller = new AbortController();
  onCleanup(() => controller.abort());
  let form!: HTMLFormElement;
  const pending = () => working() || props.busy;
  const label = () => (csv() && file()?.name.replace(/\.(csv|tsv)$/i,'').trim().slice(0,100))
    || '第 '+((props.goal.batches?.length || 0)+1)+' 批';
  function loadTable(data?:Table, _name?:string, original?:File) {
    setTable(data);setFile(original);keep(false);setError('');
    const headers=data?.headers || [];
    setColumn(headers.length===1 ? headers[0] : guessHeader(headers,['读数','value',draft.metric].filter(Boolean)));
  }
  const batches = () => props.goal.batches || [];
  const affected = createMemo(() => affectedBaselines(batches(), draft.supersedes_id));
  const predictions = () => props.goal.external_runtime?.jobs?.filter(job => job.validated) || [];
  const selectBaseline = (id: string) => {
    setDraft('baseline_id', id);
    const baseline = batches().find(b => b.id === id);
    if (!baseline) return;
    const {metric, unit, method, conditions, min_repeats, threshold, direction} = baseline;
    setDraft({metric, unit, method, conditions, min_repeats, threshold, direction});
  };

  const check = async () => {
    if (pending() || preview()) return;
    const fields=new FormData(form);
    setWorking(true); setError('');
    try {
      const request: BatchInput = {...draft,label:draft.label.trim() || label(),request_id:newBatchId()};
      if (request.kind !== 'prediction') delete request.job_id;
      if (reuse()) request.values=amendedReadings(prior,fields);
      else if (csv()) {
        const original = file(), data=table();
        if (!original || !data) throw new Error('请选择有效的表格');
        const values=columnValues(data,column());
        if (keepTable() || data.headers.length===1) {
          request.filename = original.name;
          request.column = column().trim();
          request.csv_base64 = await tableContent(original);
        } else request.values=values;
      } else {
        request.values = smallReadings(fields);
      }
      if (!request.label.trim() || !request.metric.trim() || !request.unit.trim() || !request.conditions.trim()) {
        throw new Error('请填写指标、单位和条件');
      }
      if (controller.signal.aborted) return;
      const batch = await previewGoalBatch(props.sessionId, props.workspaceId, props.goal.id, request, controller.signal);
      if (controller.signal.aborted) return;
      setPreview({request,batch});
      form.scrollIntoView({block:'nearest'});
    } catch(err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '暂时无法预览这批数据');
    } finally { setWorking(false); }
  };
  const submit = async (resume:boolean) => {
    const checked = preview();
    // Retain this exact request and its idempotency key if the save response is lost.
    if (!checked || pending()) return;
    if (await props.save(checked.request, resume)) props.cancel();
  };

  return <form class="goal-entry" ref={form} onSubmit={event => {event.preventDefault(); void check();}}>
    <fieldset disabled={pending()} hidden={Boolean(preview())}>
      <legend>{props.correction ? '更正「' + props.correction.label + '」' : '新批次'}</legend>
      <div class="goal-form-grid">
        <Show when={props.correction}>
          <label class="goal-full">更正原因<select required value={reason()} onChange={e=>{
            const value=e.currentTarget.value;chooseReason(value);setDraft('correction_reason',value==='其他'?'':value);
          }}>
            <option value="">请选择</option>
            <For each={['补全读数','修正录入错误','修正实验条件','其他']}>{r=><option value={r}>{r}</option>}</For>
          </select></label>
          <Show when={reason()==='其他'}><label class="goal-full">简述改动<input required maxLength={400}
            onInput={e=>setDraft('correction_reason',e.currentTarget.value)} /></label></Show>
        </Show>
        <label>批次名称<input maxLength={100} placeholder={label()} value={draft.label} onInput={e => setDraft('label',e.currentTarget.value)} /></label>
        <label>数据来源<select disabled={Boolean(props.correction)} value={draft.kind} onChange={e => setDraft('kind',e.currentTarget.value as BatchInput['kind'])}>
          <For each={Object.entries(sourceLabels)}>{([value,label]) => <option value={value}>{label}</option>}</For>
        </select></label>
        <Show when={draft.kind === 'prediction' && predictions().length}>
          <label class="goal-full">关联已核验的 MCP 回执（可选）
            <select value={draft.job_id} onChange={e => setDraft('job_id',e.currentTarget.value)}>
              <option value="">不关联作业</option>
              <For each={predictions()}>{job => <option value={job.identifier}>{job.tool || 'MCP'} · {job.identifier}</option>}</For>
            </select>
          </label>
        </Show>
        <Show when={draft.kind !== 'measurement'}><p class="goal-full">只作为参考记录，不参与实测阈值和差值判断。</p></Show>
        <Show when={batches().length}>
          <label class="goal-full">对照基线（选择后会带入条件与阈值）
            <select value={draft.baseline_id} onChange={e => selectBaseline(e.currentTarget.value)}>
              <option value="">独立记录，不计算差值</option>
              <For each={batches()}>{(b,i) => <option value={b.id} disabled={Boolean(b.review_note || affected().has(b.id) || b.kind !== 'measurement')}>
                第 {i()+1} 批 · {b.label} · {sourceLabels[b.kind]} · {b.metric}（{b.unit}）{b.review_note ? ' · 需复核' : affected().has(b.id) ? ' · 本次更正涉及' : ''}
              </option>}</For>
            </select>
          </label>
        </Show>
        <label>指标<input required maxLength={80} placeholder="如 误差" value={draft.metric} onInput={e => setDraft('metric',e.currentTarget.value)} /></label>
        <label>单位<input required maxLength={40} placeholder="如 %、无量纲" value={draft.unit} onInput={e => setDraft('unit',e.currentTarget.value)} /></label>
        <label class="goal-full">实验条件<input required maxLength={400} placeholder="如 25°C、仪器03" value={draft.conditions} onInput={e => setDraft('conditions',e.currentTarget.value)} /></label>
        <label>方法（可选）<input maxLength={160} value={draft.method} onInput={e => setDraft('method',e.currentTarget.value)} /></label>
        <label>出处{draft.kind !== 'literature' ? '（可选）' : ''}<input required={draft.kind === 'literature'} maxLength={400} value={draft.reference} onInput={e => setDraft('reference',e.currentTarget.value)} /></label>
        <div class="goal-full goal-heading"><strong>原始读数</strong>
          <button type="button" class="goal-text-action" onClick={() => {
            setReuse(prior.length>6 && csv()); setCsv(!csv()); loadTable();
          }}>{csv() ? (prior.length>6?'沿用原读数':'切换为手动填写') : '导入 CSV / TSV'}</button>
        </div>
        <Show when={!reuse()} fallback={<PreviousReadings values={prior} unit={props.correction?.unit}/>}>
        <Show when={csv()} fallback={<ReadingFields/>}>
          <div class="goal-full">
            <ResearchTable label="选择 CSV 或 TSV 表格" onTable={loadTable}
              hint="UTF-8，最多 1 MiB、1000 个读数。请确认每行条件一致。"/>
          </div>
          <Show when={table()}>{data=><>
            <TableColumn headers={data().headers} value={column()} update={setColumn} label="读数列名"/>
            <small>{data().rows.length} 行 · {data().headers.length===1 || keepTable()?'预览时上传整张表，保存时保留原表。':'仅上传所选列的数值。'}</small>
            <Show when={data().headers.length>1}>
              <label class="goal-full goal-table-consent"><input type="checkbox" checked={keepTable()}
                onChange={e=>keep(e.currentTarget.checked)}/>一并上传并保留原表中的其他列</label>
            </Show>
          </>}</Show>
        </Show>
        </Show>
        <label>最少重复次数<input type="number" required step="1" min="1" max="1000" value={draft.min_repeats} onInput={e => setDraft('min_repeats',e.currentTarget.valueAsNumber)} /></label>
        <div>均值阈值（可选）
          <div class="goal-threshold">
            <select aria-label="达标方向" value={draft.direction} onChange={e => setDraft('direction',e.currentTarget.value as 'ge'|'le')}><option value="le">≤</option><option value="ge">≥</option></select>
            <input aria-label="均值阈值" type="number" step="any" value={draft.threshold ?? ''} onInput={e => setDraft('threshold', e.currentTarget.value ? e.currentTarget.valueAsNumber : null)} />
          </div>
        </div>
      </div>
      <div class="goal-actions">
        <button type="submit" class="btn-primary">{working() ? '正在核对…' : '预览并核对'}</button>
        <button type="button" onClick={props.cancel}>取消记录</button>
      </div>
    </fieldset>
    <Show when={preview()}>{confirmed => <>
      <strong>核对本批数据</strong>
      <p>{confirmed().batch.conditions} · {confirmed().batch.method || '未填方法'} · 至少 {confirmed().batch.min_repeats} 次</p>
      <GoalBatchTable batches={batches()} preview={confirmed().batch}/>
      <p>展开批次名可核对读数。{props.correction ? '保存后标记旧批次及相关比较，保留原判断。' : '保存后可从批次详情更正，旧记录会保留。'}</p>
      <Show when={props.goal.status === 'waiting_data' && confirmed().batch.issues.length}>
        <p>请先单独保存，核对可比性后再决定是否继续。</p>
      </Show>
      <div class="goal-actions">
        <button type="button" class="btn-primary" disabled={pending()} onClick={() => submit(false)}>仅保存记录</button>
        <Show when={props.goal.status === 'waiting_data' && !props.goal.external_runtime?.unconfirmed && !confirmed().batch.issues.length && !goalBudgetExhausted(props.goal)}>
          <button type="button" disabled={pending()} onClick={() => submit(true)}>保存并继续分析</button>
        </Show>
        <button type="button" disabled={pending()} onClick={() => setPreview(undefined)}>返回修改</button>
      </div>
      <small>单独保存不改变目标状态。继续分析沿用已有预算和权限，数据未达标不会触发自动重算。</small>
    </>}</Show>
    <Show when={error()}><p role="alert">{error()}</p></Show>
  </form>;
}
