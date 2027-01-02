import { For, Show, createMemo, createSignal, onCleanup } from 'solid-js';
import { listResearchExperiments, type ResearchExperiment } from '../api/research';
import { readGoalHistory, type GoalBatch, type GoalRecord, type GoalState } from '../api/goalMode';
import { jobLabel, jobProgress, jobStamp, localStamp } from '../utils/goalResearch';
import { hideTargetId } from '../utils/asyncResultSummary';
import GoalBatchTable from './GoalBatchTable';
import GoalBatchForm from './GoalBatchForm';
import ResearchDecisionPanel from './ResearchDecisionPanel';
import './GoalResearchPanel.css';

type PanelProps = {
  goal: GoalState; sessionId: string; workspaceId: string; busy: boolean; now: number;
  close: (after?: () => void) => void; send: (payload:Record<string,unknown>) => Promise<boolean>;
  onDraft: (dirty:boolean) => void;
};

function GoalJobs(props: PanelProps) {
  const jobs = () => props.goal.external_runtime?.jobs || [];
  const [all,setAll] = createSignal(false);
  const openJob = (id:string) => {
    props.close(() => window.dispatchEvent(new CustomEvent('tcode-open-goal-result', {
      detail:{sessionId:props.sessionId, workspaceId:props.workspaceId, id},
    })));
  };
  const unavailable = () => props.goal.external_runtime?.source === 'unavailable';
  const unconfirmed = () => props.goal.external_runtime?.unconfirmed || 0;
  const openList = () => props.close(() => window.dispatchEvent(new CustomEvent('tcode-open-goal-jobs', {
    detail:{sessionId:props.sessionId, workspaceId:props.workspaceId},
  })));
  const rows = createMemo(() => {
    const sorted = jobs().slice().reverse().map(job => ({job, ...jobProgress(job, props.now)}))
      .sort((a,b) => a.priority - b.priority);
    return new Map(sorted.map(row => [row.job.identifier, row]));
  });
  // Key by acceptance ID so an open disclosure and keyboard focus survive polling.
  const visible = () => Array.from(rows().keys()).slice(0, all() ? undefined : 3);
  return <Show when={jobs().length || unconfirmed() || unavailable() || props.goal.status === 'waiting_external'}>
    <section class="goal-lab-section" aria-label="MCP 作业">
      <div class="goal-heading">
        <h3>MCP 作业</h3>
        <Show when={jobs().length} fallback={<button type="button" class="goal-text-action" onClick={openList}>查看作业列表</button>}>
          <small>{jobs().filter(job => job.validated).length} / {jobs().length} 份回执已核验</small>
        </Show>
      </div>
      <Show when={jobs().length > 0 && (unavailable() || unconfirmed())}>
        <div class="goal-job-check">
          <span>{unconfirmed() ? `${unconfirmed()} 项审批尚未关联到具体作业。` : '本地记录暂不可用，以下进度可能有延迟。'}</span>
          <button type="button" class="goal-text-action" onClick={openList}>查看作业列表</button>
        </div>
      </Show>
      <ol class="goal-jobs">
        <For each={visible()}>{id => {
          const row = () => rows().get(id)!;
          const job = () => row().job;
          const label = () => hideTargetId(job().tool || job().server || '异步作业');
          const server = () => job().server || '';
          const opaque = () => hideTargetId(server()) !== server();
          return <li>
            <div class="goal-job-summary">
              <span data-status={job().validated ? 'received' : row().priority === 0 ? 'attention' : 'pending'}>{jobLabel(job())}</span>
              <strong>{label()}</strong>
              <button class="goal-text-action" type="button" aria-label={'查看原作业 · ' + label()} onClick={() => openJob(id)}>查看原作业</button>
            </div>
            <small>{server() && job().tool && !opaque() ? server() + ' · ' : ''}{job().received_at ? '收到回执' : job().heartbeat_at ? '心跳' : job().updated_at ? '同步' : '提交'} {localStamp(jobStamp(job()))}
              {job().validated && job().artifacts != null ? ' · ' + job().artifacts + ' 个产物' : ''}
              {job().recovered ? ' · 已恢复关联' : ''}</small>
            <Show when={row().hint}><p>{row().hint}</p></Show>
            <details><summary>作业编号与时间</summary>
              <code>{id}</code>
              <Show when={opaque()}><p>服务编号 <code>{server()}</code></p></Show>
              <p>受理 {localStamp(job().created_at)} · 最近同步 {localStamp(job().updated_at)}</p>
              <Show when={job().heartbeat_at}><p>最近心跳 {localStamp(job().heartbeat_at)}</p></Show>
            </details>
          </li>;
        }}</For>
      </ol>
      <Show when={jobs().length > 3}><button type="button" class="goal-text-action" aria-expanded={all()} onClick={() => setAll(!all())}>{all() ? '收起作业' : '查看全部作业（' + jobs().length + '）'}</button></Show>
      <Show when={jobs().some(j => j.validated)}><p>核验表示计算结果已收回，不能替代实验实测。</p></Show>
    </section>
  </Show>;
}

function GoalExperimentLink(props: PanelProps) {
  const [options, setOptions] = createSignal<ResearchExperiment[]>();
  const [selection, setSelection] = createSignal('');
  const [loading, setLoading] = createSignal(false);
  const [message,setMessage] = createSignal('');
  const [note,setNote] = createSignal('');
  const [writing,setWriting] = createSignal(false);
  const linked = () => props.goal.experiment;
  const choose = async () => {
    const project = props.goal.research_id;
    if (!project || loading()) return;
    setLoading(true); setMessage('');
    try {
      const result = await listResearchExperiments(project,props.workspaceId);
      if (project !== props.goal.research_id) return;
      setSelection(linked()?.experiment_id || (result.experiments.length===1 ? result.experiments[0].experiment_id : ''));
      setOptions(result.experiments);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : '暂时无法获取实验');
    } finally { setLoading(false); }
  };
  const bind = async () => {
    setMessage('');
    if (await props.send({action:'bind_experiment', experiment_id:selection()})) {
      setWriting(false); setNote(''); setOptions(undefined);
      setMessage(selection() ? '已关联，尚未写入实验记录。' : '已解除关联，已保存的记录不变。');
    }
  };
  const append = async () => {
    setMessage('');
    if (await props.send({action:'save_experiment', note:note()})) {
      setMessage('快照已保存，可在研究中心的实验记录中查看。');
      setNote(''); setWriting(false);
      window.dispatchEvent(new CustomEvent('tcode-experiment-recorded',{detail:{researchId:props.goal.research_id, workspaceId:props.workspaceId}}));
    }
  };
  const center = () => {
    props.close(() => window.dispatchEvent(new CustomEvent('tcode-open-research-center')));
  };
  return <section class="goal-lab-section">
    <div class="goal-heading">
      <h3>实验归档</h3><button type="button" class="goal-text-action" onClick={center}>研究中心</button>
    </div>
    <Show when={linked()}>{exp => <>
      <strong>{exp().title}</strong>
      <p>假设版本 {exp().hypothesis_revision} · {exp().frozen ? '已冻结，请将新记录保存到后续实验' : '当前关联'}{props.goal.research_round ? ' · 由所选运行指定' : ''}</p>
    </>}</Show>
    <Show when={props.goal.research_id} fallback={<p>当前会话还未关联课题。可在研究中心关联后将数据和作业回执保存到实验。</p>}>
      <Show when={!options() && !writing()}>
        <div class="goal-actions">
          <Show when={linked() && !linked()!.frozen}>
            <button type="button" disabled={props.busy} onClick={() => {setMessage(''); setWriting(true);}}>保存实验快照</button>
          </Show>
          <Show when={!props.goal.research_round}>
            <button type="button" disabled={props.busy || loading() || props.goal.status === 'running'} onClick={choose}>{loading() ? '正在获取…' : linked() ? '更改关联' : '关联已有实验'}</button>
          </Show>
        </div>
        <Show when={props.goal.status === 'running' && !linked()}><small>本轮结束后可关联实验。</small></Show>
      </Show>
      <Show when={options()}>{items => <div class="goal-entry">
        <Show when={items().length} fallback={<p>当前课题还没有实验，请先在研究中心创建。</p>}>
          <label>本课题的实验<select value={selection()} onChange={e => setSelection(e.currentTarget.value)}>
            <option value="">{linked() ? '解除当前关联' : '请选择实验'}</option>
            <For each={items()}>{exp => <option value={exp.experiment_id}>{exp.title} · 假设 v{exp.hypothesis_revision}{exp.frozen_at ? '（已冻结，仅引用）' : ''}</option>}</For>
          </select></label>
          <p>关联后在后续轮次使用该实验。历史记录不会迁移，是否写入由你决定。</p>
        </Show>
        <div class="goal-actions">
          <button type="button" disabled={props.busy || selection() === (linked()?.experiment_id || '') || props.goal.status === 'running'} onClick={bind}>{!selection() && linked() ? '解除关联' : '确认关联'}</button>
          <button type="button" disabled={props.busy} onClick={() => setOptions(undefined)}>取消选择</button>
        </div>
      </div>}</Show>
      <Show when={writing()}><div class="goal-entry">
        <label>结论或下一步（可选）<textarea rows={1} placeholder="留空即可直接保存当前数据" value={note()} maxLength={2000} onInput={e => setNote(e.currentTarget.value)}/></label>
        <p>将当前目标、资料版本、{props.goal.batches?.length || 0} 批数据与 {props.goal.external_runtime?.jobs?.length || 0} 项作业的本地记录追加到「{linked()?.title}」。不冻结实验，不启动计算。</p>
        <div class="goal-actions">
          <button type="button" class="btn-primary" disabled={props.busy} onClick={append}>确认保存快照</button>
          <button type="button" disabled={props.busy} onClick={() => setWriting(false)}>取消归档</button>
        </div>
      </div></Show>
    </Show>
    <Show when={message()}><p role="status">{message()}</p></Show>
  </section>;
}

function GoalHistory(props: PanelProps) {
  const [record, setRecord] = createSignal<GoalRecord>();
  const [loading, setLoading] = createSignal(false);
  const [error, setError] = createSignal('');
  let pending: AbortController | undefined;
  onCleanup(() => pending?.abort());
  const select = async (id:string) => {
    pending?.abort();
    setError(''); setRecord(undefined); setLoading(Boolean(id));
    if (!id) return;
    const controller = new AbortController();
    pending = controller;
    try {
      const result = await readGoalHistory(props.sessionId,props.workspaceId,id,controller.signal);
      if (!controller.signal.aborted) setRecord(result);
    } catch(err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '读取失败');
    } finally { if (!controller.signal.aborted) setLoading(false); }
  };
  return <details class="goal-lab-section">
    <summary>本会话的历史目标 · {props.goal.history?.length} 份</summary>
    <div class="goal-entry">
      <label>选择只读记录
        <select onChange={e => void select(e.currentTarget.value)}>
          <option value="">按目标查看数据</option>
          <For each={props.goal.history?.slice().reverse()}>{item =>
            <option value={item.goal_id}>{new Date(item.saved_at).toLocaleDateString()} · {item.objective} · {item.count} 批</option>
          }</For>
        </select>
      </label>
      <Show when={loading()}><p role="status">正在读取历史记录…</p></Show>
      <Show when={error()}><p role="alert">{error()}</p></Show>
      <Show when={record()}>{item => <>
        <strong>{item().objective}</strong>
        <p>{item().experiment?.title} · {item().status === 'stopped' ? '已停止' : '已结束'} · {new Date(item().saved_at!).toLocaleString()}</p>
        <p>完成条件 · {item().criteria}</p>
        <Show when={item().progress}><p>当时进展 · {item().progress}</p></Show>
        <For each={item().files}>{file => <p>{file.relative_path} · <code title={file.sha256}>{file.sha256.slice(0,12)}</code></p>}</For>
        <For each={item().jobs}>{job => <p>{job.tool || 'MCP'} · {jobLabel(job)} · <code>{job.identifier}</code></p>}</For>
        <Show when={item().batches.length}>
          <GoalBatchTable batches={item().batches} usage={item().batch_usage} limit={4} sessionId={props.sessionId} workspaceId={props.workspaceId} goalId={item().goal_id}/>
          <Show when={!['stopped','completed'].includes(props.goal.status)}>
            <p>可将重复次数足够的实测数据带入当前目标，之后记录新批次时再指定基线。不启动计算，不沿用授权。</p>
            <div class="goal-actions">
              <For each={item().batches.filter(b => !b.review_note && b.kind === 'measurement' && b.values.length >= b.min_repeats)}>{batch => {
                const included = () => props.goal.batches?.some(b => b.prior_goal_id === item().goal_id && b.prior_batch_id === batch.id);
                return <button type="button" disabled={props.busy || included()} onClick={() => props.send({
                  action:'reuse_baseline', prior_goal_id:item().goal_id, prior_batch_id:batch.id,
                })}>{included() ? '已带入' : '带入'}「{batch.label}」</button>;
              }}</For>
            </div>
          </Show>
        </Show>
      </>}</Show>
    </div>
  </details>;
}

export default function GoalResearchPanel(props: PanelProps) {
  const [researchOpen,setResearchOpen] = createSignal(false);
  const [editor,setEditor] = createSignal<'batch' | 'wait'>();
  const [correction,setCorrection] = createSignal<GoalBatch>();
  const [request,setRequest] = createSignal('');
  const [due,setDue] = createSignal('');
  const [feedback,setFeedback] = createSignal('');
  const active = () => !['stopped','completed'].includes(props.goal.status);
  const waiting = () => props.goal.status === 'waiting_data';
  const canWait = () => !props.goal.external_runtime?.unconfirmed && props.goal.review_wait_started_at == null &&
    ['ready','paused','blocked','needs_input','waiting_external','waiting_data'].includes(props.goal.status);
  const batches = () => props.goal.batches || [];
  const files = () => props.goal.files || [];
  const assets = () => props.goal.research_context?.assets || [];
  const wiki = () => props.goal.wiki_context?.page;
  const closeEditor = () => { setEditor(undefined); setCorrection(undefined); props.onDraft(false); };
  const changed = () => { if (editor()) props.onDraft(true); };
  onCleanup(() => props.onDraft(false));
  const openWait = () => {
    setRequest(waiting() ? props.goal.data_request || '' : '');
    const expected = props.goal.data_due_at;
    const date = expected && new Date(expected * 1000);
    setDue(date ? new Date(date.getTime() - date.getTimezoneOffset()*60000).toISOString().slice(0,16) : '');
    setEditor('wait'); setFeedback('');
  };
  const hold = async () => {
    const data_due_at = due() ? new Date(due()).getTime()/1000 : null;
    if (await props.send({action:'wait_data', note:request(), data_due_at})) closeEditor();
  };
  return <>
    <Show when={!waiting()}><GoalJobs {...props} /></Show>
    <section class="goal-lab-section" onInput={changed} onChange={changed}>
      <div class="goal-heading"><h3>实验数据 <small>{batches().length} 批</small></h3>
        <Show when={active() && !editor()}>
          <div class="goal-actions">
            <Show when={canWait()}><button type="button" disabled={props.busy} onClick={openWait}>{waiting() ? '调整等待' : '等待实验数据'}</button></Show>
            <button type="button" class={waiting() ? 'btn-primary' : ''} disabled={props.busy} onClick={() => {setEditor('batch'); setFeedback('');}}>记录批次</button>
          </div>
        </Show>
      </div>
      <Show when={!batches().length && !editor()}>
        <p>记录实测、预测或文献数据。可指定基线比较，原始读数和未达标结果都会保留。</p>
      </Show>
      <Show when={editor() === 'wait'}>
        <form class="goal-entry" onSubmit={e => {e.preventDefault(); void hold();}}>
          <div class="goal-actions"><For each={['补充重复读数','补充对照数据','核对实验条件']}>{choice=>
            <button type="button" aria-pressed={request()===choice} onClick={()=>{setRequest(choice);changed();}}>{choice}</button>
          }</For></div>
          <label>等待哪些数据<input maxLength={2000} required placeholder="点选上方选项，或简短说明" value={request()} onInput={e => setRequest(e.currentTarget.value)} /></label>
          <label>预期到达时间（可选）<input type="datetime-local" value={due()} onInput={e => setDue(e.currentTarget.value)} /></label>
          <p>等待时不计执行时间。远端作业会继续，结果回传和到达预期时间都不会自动启动下一轮。</p>
          <div class="goal-actions">
            <button type="submit" class="btn-primary" disabled={props.busy || !canWait() || !request().trim()}>{waiting() ? '保存等待设置' : '确认等待'}</button>
            <button type="button" disabled={props.busy} onClick={closeEditor}>取消设置</button>
          </div>
        </form>
      </Show>
      <Show when={editor() === 'batch'}>
        <GoalBatchForm goal={props.goal} sessionId={props.sessionId} workspaceId={props.workspaceId} correction={correction()}
          cancel={closeEditor} busy={props.busy || !active()}
          save={async (batch, resume) => {
            const saved = await props.send({action:'add_batch',batch,continue_after_save:resume});
            if (saved) setFeedback(waiting() ? '已保存，仍在等待实验数据。' : '已保存，目标按当前状态处理。');
            return saved;
          }} />
      </Show>
      <Show when={editor() && !active()}><p role="alert">目标已结束，当前草稿尚未保存。</p></Show>
      <Show when={feedback()}><p role="status">{feedback()}</p></Show>
      <Show when={batches().length && editor() !== 'batch'}>
        <GoalBatchTable batches={batches()} usage={props.goal.batch_usage} limit={4} sessionId={props.sessionId} workspaceId={props.workspaceId} goalId={props.goal.id}
          onCorrect={active() && !editor() ? b => {setCorrection(b); setFeedback(''); setEditor('batch');} : undefined}/>
      </Show>
    </section>
    <Show when={waiting()}><GoalJobs {...props} /></Show>
    <GoalExperimentLink {...props} />
    <Show when={props.goal.experiment?.research_id || props.goal.research_id}>{id=>
      <details class="goal-lab-section" onToggle={e=>setResearchOpen(e.currentTarget.open)}>
        <summary>问题、实验计划与科研建议</summary>
        <Show when={researchOpen()}><ResearchDecisionPanel researchId={id()} workspaceId={props.workspaceId}
          live={{sessionId:props.sessionId,goal:props.goal}}/></Show>
      </details>
    }</Show>
    <Show when={props.goal.history?.length}><GoalHistory {...props}/></Show>
    <Show when={files().length || assets().length || wiki() || props.goal.research_round}>
      <details class="goal-lab-section"><summary>已关联的资料与文件版本</summary>
        <For each={assets()}>{item => <p>{item.title || item.name || item.asset_id}</p>}</For>
        <Show when={wiki()}>{item => <p>Wiki · {item().title || item().page_id}{item().revision != null && ' · 版本 ' + item().revision}</p>}</Show>
        <Show when={props.goal.research_round}>{round => <p>实验运行 · {round().source_run_id || round().run_id || props.goal.experiment?.workflow_run_id || '已选定'}</p>}</Show>
        <For each={files()}>{(f,i) => <div class="goal-file"><p>{files().slice(i()+1).some(row => row.relative_path === f.relative_path) ? '历史' : '当前'} · {f.name} · {f.relative_path}</p><code>SHA-256 {f.sha256}</code></div>}</For>
      </details>
    </Show>
  </>;
}
