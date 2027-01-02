import { namedSite } from '../siteSession';
import { researchStatusLabel, userFacingTitle } from '../utils/userFacingLabels';
import { continuationNotice, continuationBudgetExhausted, formatKnownCost } from '../utils/runBudget';
import ResearchDecisionPanel from './ResearchDecisionPanel';
import ExperimentInputs, { type InputPlan } from './ExperimentInputs';
import { ResearchExperimentRecords, ExperimentAssessment, ExperimentDifferences, SnapshotSummary } from './ResearchExperimentRecords';
import ResearchRecordDetails from './ResearchRecordDetails';
import FindingReviews from './FindingReviews';
import { proteinRunArtifactUrl } from '../api/proteinRuns';
import { isStructurePath } from '../structure/files';
import { pendingReproduction, readResearchSections, type ReproductionRun } from '../utils/researchReads';
import { latestScopedRead } from '../utils/latestScopedRead';
import { confirmAction } from './FeedbackDialog';
import { For, Show, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import {
  compareResearchExperiments,
  compareResearchReproduction,
  controlResearchContinuation,
  createResearchExperiment,
  createResearchHypothesis,
  getResearchCheckpoint,
  getResearchContinuation,
  getResearchKnowledge,
  getResearchProjectProvenance,
  generateResearchHypotheses,
  listResearchExperiments,
  listResearchExperimentRuns,
  listResearchFindings,
  listResearchHypotheses,
  reviseResearchHypothesis,
  setResearchHypothesisStatus,
  startResearchContinuation,
  updateResearchExperiment,
  type ResearchCheckpoint,
  type ResearchContinuation,
  type ResearchExperiment,
  type ExperimentComparison,
  type ResearchFinding,
  type ResearchHypothesis,
  type ResearchKnowledgeSnapshot,
  type ResearchProjectProvenance,
} from '../api/research';
import './ResearchSessionPanel.css';
import type { SessionReading } from '../stores/sessionPlaces';
import { openCitation } from '../utils/citations';
import { researchSourceLabel, researchSourceTypeLabel, researchRelationLabel } from '../utils/researchKnowledgeDisplay';

export type ResearchSessionTab = 'overview' | 'hypotheses' | 'experiments' | 'evidence' | 'findings' | 'continuation';


export default function ResearchSessionPanel(props: { tab: ResearchSessionTab; workflowRuns?: ReproductionRun[] | null; followUp?:string; onFollowUp?:(id:string)=>void; questionsDialog?: boolean; reading?: SessionReading; researchId: string; workspaceId?: string; readOnly?: boolean; onNavigateTab?: (tab: ResearchSessionTab) => void; onChanged?: () => void; onOpenStructure?: () => void }) {
  const readOnly = () => namedSite || props.readOnly;
  const [provenance, setProvenance] = createSignal<ResearchProjectProvenance | null>(null);
  const [checkpoint, setCheckpoint] = createSignal<ResearchCheckpoint | null>(null);
  const [continuation, setContinuation] = createSignal<ResearchContinuation | null>(null);
  const [decisionMode,setDecisionMode] = createSignal('off');
  const [canContinue,setCanContinue] = createSignal(true);
  const [maxRuns, setMaxRuns] = createSignal(10);
  const [maxMinutes, setMaxMinutes] = createSignal(1440);
  const [maxTokens, setMaxTokens] = createSignal(0);
  const [maxToolCalls, setMaxToolCalls] = createSignal(0);
  const [maxFailures, setMaxFailures] = createSignal(3);
  const [maxCost, setMaxCost] = createSignal(0);
  const [hypotheses, setHypotheses] = createSignal<ResearchHypothesis[]>([]);
  const [experiments, setExperiments] = createSignal<ResearchExperiment[]>([]);
  const [runOptions, setRunOptions] = createSignal<Array<{run_id: string; title: string; status: string}>>([]);
  const [runPage, setRunPage] = createSignal(1), [runPages, setRunPages] = createSignal(1), [runError, setRunError] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const draftResearch = (prompt: string, roundRef?: {experiment_id:string;run_id:string;research_id:string}) => window.dispatchEvent(new CustomEvent('tcode-continue-research', {detail: {
    researchId: props.researchId, workspaceId: props.workspaceId, roundRef, prompt,
  }}));
  const talkAboutResearch = (prompt: string, roundRef?: {experiment_id:string;run_id:string;research_id:string}) =>
    draftResearch(roundRef ? prompt : `${prompt}\n当前课题请按平台提供的研究上下文定位。请先查询真实研究目标，再展示操作预览；存在同名记录时请让我确认，不要猜测。仅创建记录不代表启动计算；未经独立确认不要提交计算任务。`, roundRef);
  const loadRuns = async (page = 1) => {
    const current = runReads.begin(); setRunError('');
    try { const result = await listResearchExperimentRuns(props.researchId, props.workspaceId, page);
      if (!current()) return;
      setRunOptions(result.items); setRunPage(result.pagination.page); setRunPages(result.pagination.pages);
    } catch (cause) { if (current()) setRunError(cause instanceof Error ? cause.message : '运行列表读取失败，可重试或使用高级 ID 输入'); }
  };
  const [knowledge, setKnowledge] = createSignal<ResearchKnowledgeSnapshot | null>(null);
  const [findings, setFindings] = createSignal<ResearchFinding[]>([]);
  const [loading, setLoading] = createSignal(false);
  const [saving, setSaving] = createSignal(false);
  const [error, setError] = createSignal('');
  const [reloadRevision, setReloadRevision] = createSignal(0);
  const [showHypothesisForm, setShowHypothesisForm] = createSignal(false);
  const [editingHypothesis, setEditingHypothesis] = createSignal<ResearchHypothesis | null>(null);
  const [statement, setStatement] = createSignal('');
  const [rationale, setRationale] = createSignal('');
  const [testPlan, setTestPlan] = createSignal('');
  const [falsification, setFalsification] = createSignal('');
  const [showExperimentForm, setShowExperimentForm] = createSignal(false);
  const [inputPlan, setInputPlan] = createSignal<InputPlan>({ready:false});
  const [parentExperimentId, setParentExperimentId] = createSignal<string | null>(null);
  const [experimentHypothesisId, setExperimentHypothesisId] = createSignal('');
  const [experimentTitle, setExperimentTitle] = createSignal('');
  const [experimentReason, setExperimentReason] = createSignal('');
  const [workflowRunId, setWorkflowRunId] = createSignal('');
  const [executionMode, setExecutionMode] = createSignal<'shared_workspace' | 'isolated_directory' | 'git_worktree'>('shared_workspace');
  const [compareLeft, setCompareLeft] = createSignal('');
  const [compareRight, setCompareRight] = createSignal('');
  const changeComparison = (side: 'left' | 'right', id: string) => {
    comparisonReads.invalidate();
    setComparisonState(null);
    if (side === 'left') setCompareLeft(id);
    else setCompareRight(id);
    if (props.reading) {
      props.reading.comparison = [compareLeft(), compareRight()];
      props.reading.compared = false;
    }
  };
  const recordList = (element: HTMLDivElement) => {
    const reading = props.reading;
    if (!reading) return;
    const tab = props.tab;
    const version = JSON.stringify(tab === 'hypotheses' ? hypotheses().map(h => [h.hypothesis_id, h.revision])
      : tab === 'experiments' ? experiments().map(e => [e.experiment_id, e.updated_at])
      : tab === 'findings' ? findings().map(f => [f.finding_id, f.current_revision])
      : knowledge()?.links?.map(link => [link.link_id, link.revision, link.source_hash]));
    const saved = reading.lists?.[tab];
    const frame = requestAnimationFrame(() => {
      if (saved?.version === version) element.scrollTop = saved.top;
    });
    element.onscroll = () => {
      if (element.clientHeight) reading.lists = {...reading.lists, [tab]: {top: element.scrollTop, version}};
    };
    onCleanup(() => { cancelAnimationFrame(frame); element.onscroll = null; });
  };
  const [comparisonState, setComparisonState] = createSignal<{
    result?: ExperimentComparison; error?: string; pending?: boolean;
  } | null>(null);
  const comparison = () => comparisonState()?.result;
  const [reproductionComparison, setReproductionComparison] = createSignal<Awaited<ReturnType<typeof compareResearchReproduction>> | null>(null);
  // Session 列表会定期刷新并替换 Session 对象。把三个原始属性压缩为
  // 具有值相等判断的 memo，避免相同研究页被轮询重复加载和重建。
  const researchLoadKey = createMemo(() => JSON.stringify([
    props.researchId,
    props.workspaceId || '',
    props.tab,
    reloadRevision(),
  ]));

  const hypothesisReads = latestScopedRead(researchLoadKey);
  const runReads = latestScopedRead(researchLoadKey);
  const loadHypotheses = async () => {
    const current = hypothesisReads.begin();
    const result = await listResearchHypotheses(props.researchId, props.workspaceId);
    if (current()) setHypotheses(result.hypotheses || []);
  };
  const experimentReads = latestScopedRead(researchLoadKey);
  const comparisonReads = latestScopedRead(() => JSON.stringify([researchLoadKey(),compareLeft(),compareRight()]));
  const reproductionReads = latestScopedRead(researchLoadKey);
  createEffect(on(researchLoadKey, () => {
    setComparisonState(null);
    const reset = () => {
      hypothesisReads.invalidate(); runReads.invalidate(); experimentReads.invalidate();
      comparisonReads.invalidate(); reproductionReads.invalidate();
    };
    reset();
    onCleanup(reset);
  }));
  const loadExperiments = async () => {
    const current = experimentReads.begin();
    const {results:[hypothesisResult, experimentResult]} = await readResearchSections([
      listResearchHypotheses(props.researchId, props.workspaceId),
      listResearchExperiments(props.researchId, props.workspaceId),
    ], ['假说','实验']);
    if (!current()) return;
    setSectionErrors({hypotheses:hypothesisResult.status === 'rejected',experiments:experimentResult.status === 'rejected'});
    setHypotheses(hypothesisResult.status === 'fulfilled' ? hypothesisResult.value.hypotheses || [] : []);
    const items = experimentResult.status === 'fulfilled' ? experimentResult.value.experiments || [] : [];
    setExperiments(items);
    const previous = props.reading?.comparison;
    if (previous && experimentResult.status === 'fulfilled') {
      const exists = (id: string) => items.some(item => item.experiment_id === id);
      setCompareLeft(exists(previous[0]) ? previous[0] : '');
      setCompareRight(exists(previous[1]) ? previous[1] : '');
      if (props.reading) {
        props.reading.comparison = [compareLeft(), compareRight()];
        // Restore only a comparison explicitly requested in this session. Re-read
        // the frozen evidence under the current owner instead of caching results.
        if (!compareLeft() || !compareRight()) props.reading.compared = false;
        if (props.reading.compared) void runComparison();
      }
    }
  };

  const pendingRun = (item: ResearchExperiment) => pendingReproduction(item, props.workflowRuns, props.workspaceId);
  createEffect(on(() => props.workflowRuns, () => {
    if (props.tab === 'experiments' && experiments().some(item => pendingRun(item)?.terminal)) {
      void loadExperiments().catch(() => setNotice('请刷新实验记录。'));
    }
  }));
  const experimentStatus = (item: ResearchExperiment) => {
    if (!item.source_experiment_id || item.frozen_at || !item.workflow_run_id) return researchStatusLabel(item.status);
    const run = pendingRun(item);
    if (!run) return '复现已提交，等待工作流状态';
    return run.terminal ? '工作流已结束，正在同步结果' : '复现工作流 · ' + researchStatusLabel(run.status, '请查看运行详情');
  };
  const focusRecord = (element: HTMLElement, id: string) => {
    const reading = props.reading;
    if (!reading || reading.focusExperiment !== id) return;
    const frame = requestAnimationFrame(() => {
      if (reading.focusExperiment !== id || !element.isConnected) return;
      reading.focusExperiment = undefined;
      element.scrollIntoView({ block: 'nearest' });
    });
    onCleanup(() => cancelAnimationFrame(frame));
  };
  const refreshGoalRecords = (event: Event) => {
    const detail = (event as CustomEvent).detail;
    if (props.tab === 'experiments' && detail?.workspaceId === props.workspaceId && detail.researchId === props.researchId) {
      comparisonReads.invalidate(); setComparisonState(null);
      void loadExperiments().catch(() => setNotice('请刷新实验记录。'));
    }
  };
  window.addEventListener('tcode-experiment-recorded',refreshGoalRecords);
  onCleanup(() => window.removeEventListener('tcode-experiment-recorded',refreshGoalRecords));
  type Section = 'hypotheses' | 'experiments' | 'source' | 'state' | 'continuous';
  const [sectionErrors, setSectionErrors] = createSignal<Partial<Record<Section, boolean>>>({});
  const retrySection = (name: string) => <p role="alert">{name}暂时无法读取。 <button type="button" class={buttonClass} onClick={() => setReloadRevision(v => v + 1)}>重试读取</button></p>;
  let loadedScope = '';
  createEffect(on(
    researchLoadKey,
    async () => {
    const researchId = props.researchId;
    const workspaceId = props.workspaceId;
    const tab = props.tab;
    let active = true;
    onCleanup(() => { active = false; });
    const scope = JSON.stringify([researchId, workspaceId || '']);
    if (scope !== loadedScope) {
      loadedScope = scope;
      setCompareLeft(''); setCompareRight('');
      setDecisionMode('off'); setCanContinue(true);
      setProvenance(null); setCheckpoint(null); setContinuation(null); setHypotheses([]); setExperiments([]); setKnowledge(null); setFindings([]);
      setShowHypothesisForm(false); setShowExperimentForm(false); setComparisonState(null); setReproductionComparison(null);
      setRunOptions([]); setRunPage(1); setRunPages(1); setRunError(''); setNotice('');
    }
    if (!researchId) return;
    setLoading(true); setError('');
    try {
      if (tab === 'overview' || tab === 'continuation') {
        const [source, state, continuous] = await Promise.allSettled([getResearchProjectProvenance(researchId, workspaceId), getResearchCheckpoint(researchId, workspaceId), getResearchContinuation(researchId, workspaceId)]);
        if (!active) return;
        setSectionErrors({source: source.status === 'rejected', state: state.status === 'rejected', continuous: continuous.status === 'rejected'});
        setProvenance(source.status === 'fulfilled' ? source.value : null);
        setCheckpoint(state.status === 'fulfilled' ? state.value.checkpoint : null);
        setContinuation(continuous.status === 'fulfilled' ? continuous.value.continuation : null);
        setCanContinue(continuous.status!=='fulfilled' || continuous.value.capabilities?.continuation!==false);
        setDecisionMode(continuous.status==='fulfilled' ? continuous.value.capabilities?.decision_mode || 'off' : 'off');
      } else if (tab === 'hypotheses') await loadHypotheses();
      else if (tab === 'experiments') await loadExperiments();
      else if (tab === 'evidence') {
        const [sources, snapshots] = await Promise.allSettled([
          getResearchKnowledge(researchId, workspaceId), listResearchExperiments(researchId, workspaceId),
        ]);
        if (!active) return;
        setSectionErrors({source: sources.status === 'rejected', experiments: snapshots.status === 'rejected'});
        setKnowledge(sources.status === 'fulfilled' ? sources.value : null);
        setExperiments(snapshots.status === 'fulfilled' ? snapshots.value.experiments || [] : []);
      } else {
        const result = await listResearchFindings(researchId, workspaceId);
        if (active) setFindings(result.findings || []);
      }
    } catch (cause) { if (active) setError(cause instanceof Error ? cause.message : '研究数据加载失败'); }
    finally { if (active) setLoading(false); }
    },
  ));

  const values = (items: Array<Record<string, any>> | undefined) => (items || []).map((item) => String(item.statement || item.value || item.summary || item.title || '').trim()).filter(Boolean);
  const approvedHypotheses = createMemo(() => hypotheses().filter((item) => ['approved', 'testing'].includes(item.status)));
  const hasExperimentBranches = createMemo(() => experiments().some((item) => !!item.parent_experiment_id));
  const hypothesisById = createMemo(() => new Map(hypotheses().map((item) => [item.hypothesis_id, item])));
  const experimentDepth = (item: ResearchExperiment) => {
    const byId = new Map(experiments().map((entry) => [entry.experiment_id, entry]));
    let depth = 0; let parent = item.parent_experiment_id;
    while (parent && depth < 8) { depth += 1; parent = byId.get(parent)?.parent_experiment_id || null; }
    return depth;
  };

  const openHypothesisForm = (item?: ResearchHypothesis) => {
    setEditingHypothesis(item || null); setStatement(item?.statement || ''); setRationale(item?.rationale || '');
    setTestPlan(item?.test_plan || ''); setFalsification(item?.falsification_condition || ''); setShowHypothesisForm(true);
  };
  const saveHypothesis = async () => {
    if (readOnly()) return;
    if (!statement().trim()) return;
    setSaving(true); setError('');
    const payload = { statement: statement().trim(), rationale: rationale().trim(), test_plan: testPlan().trim(), falsification_condition: falsification().trim() };
    try {
      if (editingHypothesis()) await reviseResearchHypothesis(editingHypothesis()!.hypothesis_id, payload, props.workspaceId);
      else await createResearchHypothesis(props.researchId, payload, props.workspaceId);
      setShowHypothesisForm(false); await loadHypotheses(); props.onChanged?.();
    } catch (cause) { setError(cause instanceof Error ? cause.message : '保存假说失败'); }
    finally { setSaving(false); }
  };
  const changeHypothesisStatus = async (item: ResearchHypothesis, status: string) => {
    if (readOnly()) return;
    setSaving(true); setError('');
    try { await setResearchHypothesisStatus(item.hypothesis_id, status, props.workspaceId); await loadHypotheses(); props.onChanged?.(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '更新假说失败'); }
    finally { setSaving(false); }
  };
  const generateHypotheses = async () => {
    if (readOnly()) return;
    setSaving(true); setError('');
    try { await generateResearchHypotheses(props.researchId, 3, props.workspaceId); await loadHypotheses(); props.onChanged?.(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '生成候选假说失败'); }
    finally { setSaving(false); }
  };
  const experimentSuggestion = () => {
    const subject = approvedHypotheses().find(h=>h.hypothesis_id===experimentHypothesisId());
    return subject ? '验证 · '+subject.statement.trim().slice(0,48) : '';
  };
  const experimentName = () => experimentTitle().trim() || experimentSuggestion();
  const openExperimentForm = (parent?: ResearchExperiment) => {
    setInputPlan({ready:false});
    setParentExperimentId(parent?.experiment_id || null); setExperimentHypothesisId(parent?.hypothesis_id || (approvedHypotheses().length===1 ? approvedHypotheses()[0].hypothesis_id : ''));
    setExperimentTitle(parent ? `${parent.title} 的后续实验` : ''); setExperimentReason(parent ? '基于上一实验结果继续验证' : ''); setWorkflowRunId(''); setExecutionMode(parent?.execution_mode || 'shared_workspace'); setShowExperimentForm(true);
    setRunOptions([]); void loadRuns();
  };
  const saveExperiment = async () => {
    if (readOnly()) return;
    if (!experimentName() || !experimentHypothesisId() || !inputPlan().ready) return;
    setSaving(true); setError('');
    try {
      await createResearchExperiment(props.researchId, { hypothesis_id: experimentHypothesisId(), title: experimentName(), reason: experimentReason().trim(), workflow_run_id: workflowRunId().trim(), parent_experiment_id: parentExperimentId(), execution_mode: executionMode(), input_artifacts: inputPlan().inputs }, props.workspaceId);
      setShowExperimentForm(false); await loadExperiments(); props.onChanged?.();
      setNotice('实验记录已创建；计算尚未由此操作启动。可通过对话另行准备计算并确认资源。');
    } catch (cause) { setError(cause instanceof Error ? cause.message : '创建实验失败'); }
    finally { setSaving(false); }
  };
  const finishExperiment = async (item: ResearchExperiment, decision: string) => {
    if (readOnly()) return;
    if (!await confirmAction(`将“${item.title}”标记完成并冻结，判断为“${researchStatusLabel(decision) || decision}”？后续修改需要新建路线。Git 隔离模式可能提交文件变更；“纳入研究”不执行 Git 合并。此操作不启动计算。`)) return;
    setSaving(true); setError('');
    try {
      await updateResearchExperiment(item.experiment_id, { status: 'completed', decision, result_summary: item.result_summary, workflow_run_id: item.workflow_run_id }, props.workspaceId);
      await loadExperiments();
      props.onChanged?.(); setNotice('实验记录已完成并冻结；没有启动计算。');
    } catch (cause) { setError(cause instanceof Error ? cause.message : '更新实验失败'); }
    finally { setSaving(false); }
  };
  const runComparison = async () => {
    if (!compareLeft() || !compareRight() || compareLeft() === compareRight()) return;
    const current = comparisonReads.begin();
    setComparisonState({ pending: true });
    try {
      const result = await compareResearchExperiments(compareLeft(), compareRight(), props.workspaceId);
      if (current()) {
        setComparisonState({ result });
        if (props.reading) props.reading.compared = true;
      }
    } catch (cause) {
      if (current()) setComparisonState({ error: cause instanceof Error ? cause.message : '实验对比失败' });
    }
  };
  const runReproductionComparison = async (item: ResearchExperiment) => {
    const current = reproductionReads.begin(); setReproductionComparison(null);
    try { const value = await compareResearchReproduction(item.experiment_id, props.workspaceId); if (current()) setReproductionComparison(value); }
    catch (cause) { if (current()) setError(cause instanceof Error ? cause.message : '复现差异加载失败'); }
  };
  const changeContinuation = async (action: 'start' | 'pause' | 'resume') => {
    if (readOnly()) return;
    setSaving(true); setError('');
    try {
      const result = action === 'start'
        ? await startResearchContinuation(props.researchId, maxRuns(), maxMinutes(), props.workspaceId, { max_tokens: maxTokens(), max_tool_calls: maxToolCalls(), max_failures: maxFailures(), max_cost_micros: Math.round(maxCost() * 1_000_000) })
        : await controlResearchContinuation(props.researchId, action, props.workspaceId);
      setContinuation(result.continuation); props.onChanged?.();
    } catch (cause) { setError(cause instanceof Error ? cause.message : '持续研究设置失败'); }
    finally { setSaving(false); }
  };

  const inputClass = 'w-full rounded-lg border border-[#30383e] bg-[#0d1215] px-3 py-2 text-sm text-[#d7dee4] outline-none focus:border-[#5ba8d8]';
  const buttonClass = 'rounded-lg border border-[#35434c] px-3 py-1.5 text-xs text-[#b9c6cf] hover:border-[#5ba8d8] hover:text-[#e6f4ff] disabled:opacity-50';

  return <div class="research-session-panel mx-auto w-full max-w-5xl px-1" classList={{'py-6': !(props.questionsDialog && props.tab==='continuation')}}>
    <Show when={readOnly()}><p role="status" class="mb-4 text-sm">{namedSite ? '本站可查看研究记录，编辑和自动续跑未开放。' : '已归档课题，只供查看；恢复课题后可继续修改。'}</p></Show>
    <Show when={props.onNavigateTab && (!props.questionsDialog || props.tab!=='continuation')}><nav aria-label="课题操作" class="mb-4 flex flex-wrap gap-3">
      <Show when={props.tab !== 'hypotheses'}>
        <button type="button" class={buttonClass} onClick={() => props.onNavigateTab?.('hypotheses')}>提出研究假说 / 查看历史</button>
      </Show>
      <Show when={props.tab !== 'experiments'}>
        <button type="button" class={buttonClass} onClick={() => props.onNavigateTab?.('experiments')}>创建实验 / 查看分支</button>
      </Show>
      <Show when={props.tab !== 'continuation'}>
        <button type="button" class={buttonClass} onClick={() => props.onNavigateTab?.('continuation')}>{props.questionsDialog ? '问题与判断' : '持续研究设置'}</button>
      </Show>
    </nav></Show>
    <Show when={loading()}><div class="py-16 text-center text-sm text-[#8b99a4]">正在加载研究数据…</div></Show>
    <Show when={error()}><div role="alert" class="mb-4 rounded-xl border border-[#ef4444]/30 bg-[#ef4444]/8 p-4 text-sm text-[#fca5a5]">{error()} <button type="button" disabled={saving()} onClick={() => setReloadRevision(value => value + 1)}>重试读取</button></div></Show>
    <Show when={!loading()}>
      <Show when={props.tab === 'overview' || props.tab === 'continuation'}><div class="space-y-4">
        <Show when={props.tab === 'overview'}>
        <Show when={!sectionErrors().source} fallback={<>{retrySection('课题资料')}<Show when={checkpoint()?.research_goal}><p>{checkpoint()?.research_goal}</p></Show></>}><section class="research-overview-hero rounded-2xl border border-[#2a3136] bg-[#11171b] p-6"><div class="text-[10px] font-semibold uppercase tracking-[0.2em] text-[#8ed5ff]">研究概览</div><h2 class="research-project-title mt-2 text-2xl font-bold text-[#f1f5f9]">{provenance()?.project.title || '未命名研究课题'}</h2><p class="research-project-summary mt-3 text-sm leading-6 text-[#9faeb7]">{checkpoint()?.research_goal || provenance()?.project.description || provenance()?.initial_intent || (sectionErrors().state ? '研究检查点暂不可用。' : '尚未形成研究目标摘要。')}</p><div class="mt-5 grid gap-3 sm:grid-cols-3"><div class="research-metric rounded-xl bg-[#171c20] p-4"><div class="text-xs font-medium text-[#71808a]">关联会话</div><div class="mt-1 text-2xl font-semibold text-[#e6edf3]">{provenance()?.counts.sessions || 0}</div></div><div class="research-metric rounded-xl bg-[#171c20] p-4"><div class="text-xs font-medium text-[#71808a]">研究活动</div><div class="mt-1 text-2xl font-semibold text-[#e6edf3]">{provenance()?.counts.activities || 0}</div></div><div class="research-metric rounded-xl bg-[#171c20] p-4"><div class="text-xs font-medium text-[#71808a]">研究产物</div><div class="mt-1 text-2xl font-semibold text-[#e6edf3]">{provenance()?.counts.artifacts || 0}</div></div></div></section></Show>
        <Show when={!sectionErrors().state} fallback={retrySection('研究检查点')}><section class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5"><h3 class="text-sm font-semibold text-[#d7dee4]">下一步</h3><Show when={values(checkpoint()?.next_actions).length} fallback={<p class="mt-3 text-sm text-[#71808a]">尚未形成明确的下一步。</p>}><ul class="mt-3 space-y-2"><For each={values(checkpoint()?.next_actions)}>{(item) => <li class="rounded-lg bg-[#171c20] px-3 py-2 text-sm text-[#bdc8d1]">{item}</li>}</For></ul></Show></section></Show>
        </Show>
        <Show when={props.tab==='continuation'}>
          <ResearchDecisionPanel onExplore={props.questionsDialog ? props.onNavigateTab : undefined} researchId={props.researchId} workspaceId={props.workspaceId} mode={decisionMode()}
            readOnly={props.readOnly} onMode={setDecisionMode} onChanged={state=>{setContinuation(state);props.onChanged?.();}}/>
        </Show>
        <Show when={!continuation()?.plan_revision && (canContinue() || continuation())}>
        <Show when={!sectionErrors().continuous} fallback={retrySection('持续研究状态')}><details open={props.tab === 'continuation' && (decisionMode()==='off' || !!continuation())} class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5"><summary class="cursor-pointer text-sm font-semibold">
          <Show when={props.tab === 'overview' && continuation()} fallback="持续研究控制与预算">{item => <>
            持续研究：{researchStatusLabel(item().status)} · 已运行 {item().runs_started}/{item().max_runs} 轮
            <Show when={item().stop_reason}> · {researchStatusLabel(item().stop_reason, '请展开核对停止原因')}</Show>
          </>}</Show>
        </summary>
          <div class="flex items-center justify-between gap-4"><div><h3 class="text-sm font-semibold text-[#d7dee4]">持续研究</h3><p class="mt-1 text-xs leading-5 text-[#71808a]">设置自动续跑的停止条件。运行次数和持续时间必须填写；可选预算填 0 表示不单独限制。</p></div><span class="research-status-pill shrink-0 text-xs text-[#8ed5ff]">{continuation()?researchStatusLabel(continuation()?.status):'未启用'}</span></div>
          <Show when={continuation()} fallback={
            <fieldset disabled={readOnly()} class="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
              <label class="research-budget-field"><span>最多运行次数</span><small>达到后不再创建下一轮</small><input class={inputClass} type="number" min="1" value={maxRuns()} onInput={(e) => setMaxRuns(Number(e.currentTarget.value))}/></label>
              <label class="research-budget-field"><span>最长持续时间（分钟）</span><small>到期后不再创建下一轮，暂停也计时</small><input class={inputClass} type="number" min="1" value={maxMinutes()} onInput={(e) => setMaxMinutes(Number(e.currentTarget.value))}/></label>
              <label class="research-budget-field"><span>模型用量上限（令牌数）</span><small>所有续跑累计用量，0 为不限</small><input class={inputClass} type="number" min="0" value={maxTokens()} onInput={(e) => setMaxTokens(Number(e.currentTarget.value))}/></label>
              <label class="research-budget-field"><span>工具调用上限</span><small>累计调用工具次数，0 为不限</small><input class={inputClass} type="number" min="0" value={maxToolCalls()} onInput={(e) => setMaxToolCalls(Number(e.currentTarget.value))}/></label>
              <label class="research-budget-field"><span>已记录费用上限（美元）</span><small>仅依据已上报费用，未知费用无法据此限额；0 为不限</small><input class={inputClass} type="number" min="0" step="0.01" value={maxCost()} onInput={(e) => setMaxCost(Number(e.currentTarget.value))}/></label>
              <label class="research-budget-field"><span>允许失败次数</span><small>累计失败达到次数后不再创建下一轮</small><div class="flex gap-2"><input class={inputClass} type="number" min="0" value={maxFailures()} onInput={(e) => setMaxFailures(Number(e.currentTarget.value))}/><button class={`${buttonClass} shrink-0 px-4`} disabled={saving()} onClick={() => changeContinuation('start')}>启动</button></div></label>
            </fieldset>
          }>{(item) => <div class="mt-3 rounded-xl bg-[#171c20] p-3"><div class="flex flex-wrap items-center justify-between gap-2"><div class="text-xs text-[#9faeb7]">运行 {item().runs_started}/{item().max_runs} · 模型用量 {item().tokens_used}/{item().max_tokens || '∞'} · 工具 {item().tool_calls_used}/{item().max_tool_calls || '∞'} · 失败 {item().failures_used}/{item().max_failures || '∞'} · 费用 {formatKnownCost(item().cost_used_micros / 1_000_000, item().cost_status || 'unknown')} / 上限 {item().max_cost_micros ? `$${(item().max_cost_micros / 1_000_000).toFixed(2)}` : '不限'}<Show when={item().stop_reason}> · {researchStatusLabel(item().stop_reason,'停止原因尚未说明')}</Show></div><Show when={item().status === 'running'} fallback={<button class={buttonClass} disabled={readOnly() || saving() || continuationBudgetExhausted(item())} title={continuationBudgetExhausted(item()) ? '预算已达上限，恢复不会追加预算；请明确调整续跑预算后再继续。' : undefined} onClick={() => changeContinuation('resume')}>恢复续跑</button>}><button class={buttonClass} disabled={readOnly() || saving()} onClick={() => changeContinuation('pause')}>暂停续跑</button></Show></div><p class="mt-2 text-xs text-[#9faeb7]" role="status">{continuationNotice(item())}</p><Show when={item().cost_status !== 'known'}><p class="mt-2 text-xs text-[#9faeb7]">费用信息不完整，当前费用上限无法保证总支出；请同时限制轮次与时间。</p></Show><Show when={item().final_summary}><div class="mt-2 text-xs text-[#9ee6bb]">最佳交付：{item().final_summary}</div></Show></div>}</Show>
        </details></Show>
        </Show>
      </div></Show>

      <Show when={props.tab === 'hypotheses'}><fieldset disabled={readOnly()} class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5">
        <div class="flex items-center justify-between gap-3"><div><h2 class="text-lg font-semibold text-[#f1f5f9]">研究假说</h2><p class="mt-1 text-xs text-[#71808a]">Agent 可提出草案，只有用户批准的假说才能进入实验。</p></div><div class="flex gap-2"><button class={buttonClass} disabled={saving()} onClick={generateHypotheses}>从检查点提取候选</button><button class={buttonClass} onClick={() => openHypothesisForm()}>新增假说</button></div></div>
        <Show when={showHypothesisForm()}><div class="mt-4 grid gap-3 rounded-xl border border-[#355264] bg-[#121b20] p-4">
          <label>假说陈述（必填）<input class={inputClass} value={statement()} onInput={(e) => setStatement(e.currentTarget.value)} placeholder="可验证的假说陈述"/></label>
          <details open={!!editingHypothesis()}>
            <summary class="cursor-pointer text-sm">依据、验证计划与证伪条件（可选）</summary>
            <div class="mt-2 grid gap-3">
              <label>提出依据<input class={inputClass} value={rationale()} onInput={(e) => setRationale(e.currentTarget.value)}/></label>
              <label>验证计划<input class={inputClass} value={testPlan()} onInput={(e) => setTestPlan(e.currentTarget.value)}/></label>
              <label>证伪条件<input class={inputClass} value={falsification()} onInput={(e) => setFalsification(e.currentTarget.value)} placeholder="什么结果会证伪它？"/></label>
            </div>
          </details>
          <div class="flex justify-end gap-2"><button class={buttonClass} onClick={() => setShowHypothesisForm(false)}>取消</button><button class={buttonClass} disabled={saving() || !statement().trim()} onClick={saveHypothesis}>{editingHypothesis() ? '保存修订' : '创建草案'}</button></div></div></Show>
        <Show when={hypotheses().length} fallback={<p class="mt-4 text-sm text-[#71808a]">当前课题还没有结构化假说。</p>}><div ref={recordList} class="research-scroll-content mt-4 space-y-3"><For each={hypotheses()}>{(item) => <article class="rounded-xl border border-[#30383e] p-4"><div class="flex items-start justify-between gap-3"><div><div class="text-sm font-medium leading-6 text-[#d7dee4]">{item.statement}</div><div class="mt-1 text-[10px] text-[#71808a]">第 {item.revision} 版 · {researchStatusLabel(item.status)}</div></div><div class="flex shrink-0 gap-2"><button class={buttonClass} onClick={() => openHypothesisForm(item)}>修订</button><Show when={item.status === 'proposed'}><button class={buttonClass} disabled={saving()} onClick={() => changeHypothesisStatus(item, 'approved')}>批准</button></Show><Show when={['approved', 'testing'].includes(item.status)}><button class={buttonClass} disabled={saving()} onClick={() => changeHypothesisStatus(item, 'withdrawn')}>撤回</button></Show></div></div><Show when={item.rationale}><p class="mt-3 text-xs leading-5 text-[#9faeb7]">依据：{item.rationale}</p></Show><Show when={item.test_plan}><p class="mt-1 text-xs leading-5 text-[#9faeb7]">验证：{item.test_plan}</p></Show><Show when={item.falsification_condition}><p class="mt-1 text-xs leading-5 text-[#d2a978]">证伪条件：{item.falsification_condition}</p></Show></article>}</For></div></Show>
      </fieldset></Show>

      <Show when={props.tab === 'hypotheses' || props.tab === 'experiments'}><section class="mb-4 rounded-2xl border border-[#355264] p-4">
        <h2 class="text-sm font-semibold">用对话推进研究</h2><p class="mt-2 text-xs leading-6">先描述想验证什么、这次改变什么。Agent 查询记录并给出确认预览；创建实验只建立记录，启动计算需要另行确认。</p>
        <div class="mt-3 flex flex-wrap gap-2"><button type="button" class={buttonClass} onClick={() => talkAboutResearch('请列出当前假说和实验路线，说明已做过什么、哪些失败、下一步有哪些选择。只读取，不修改。')}>在对话中查看路线</button><button type="button" class={buttonClass} disabled={readOnly()} onClick={() => talkAboutResearch('我想提出一个研究假说，请先帮我澄清假说、验证计划和证伪条件，再生成待确认的假说创建预览。不要自动批准。')}>在对话中提出假说</button><button type="button" class={buttonClass} disabled={readOnly()} onClick={() => talkAboutResearch('我想尝试另一条实验路线，请先列出可作为起点的已冻结实验，让我选择并说明改动，然后生成创建记录的确认预览。不要启动计算。')}>在对话中尝试另一条路线</button></div>
      </section></Show>
      <Show when={notice()}><p role="status" class="mb-3 text-sm">{notice()}</p></Show>
      <Show when={props.tab === 'experiments'}><div class="space-y-4">
      <Show when={experiments().length > 1}>
        <section aria-label="对比实验" class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5">
          <h3 class="text-sm font-semibold">对比实验</h3>
          <p class="mt-2 text-xs">选择两份已有结果，核对冻结证据、样本和指标口径。不会启动计算。</p>
          <div class="mt-3 grid items-end gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]">
            <For each={['left', 'right'] as const}>{side => {
              const label = side === 'left' ? '实验 A' : '实验 B';
              const selection = side === 'left' ? compareLeft : compareRight;
              return <label class="min-w-0">{label}
                <select class={inputClass} value={selection()} onChange={e => changeComparison(side, e.currentTarget.value)}>
                  <option value="">选择{label}</option>
                  <For each={experiments()}>{item =>
                    <option value={item.experiment_id} selected={item.experiment_id === selection()}>
                      {item.title} · {researchStatusLabel(item.status)} · {item.experiment_id.slice(-8)}
                    </option>
                  }</For>
                </select>
              </label>;
            }}</For>
            <button type="button" class={buttonClass} disabled={comparisonState()?.pending || !compareLeft() || !compareRight() || compareLeft() === compareRight()}
              onClick={runComparison}>{comparisonState()?.pending ? '核对中…' : '对比'}</button>
          </div>
          <Show when={comparisonState()?.error}>{message => <p role="alert" class="mt-2 text-xs">{message()}</p>}</Show>
          <Show when={compareLeft() && compareLeft() === compareRight()}><p role="status" class="mt-2 text-xs">请选择两条不同的记录。</p></Show>
          <Show when={comparison()}>{result => <>
            <ExperimentAssessment result={result()}/>
            <div class="mt-3 flex flex-wrap items-center gap-2">
              <button type="button" class={buttonClass} onClick={() => draftResearch(
                `请在当前会话直接读取实验对比，无需委派。只比较 A（${result().left.experiment_id}）与 B（${result().right.experiment_id}）。只调用一次对比，缺项直接注明，不另查其他记录。用简短中文说明是否同批和依据，按 A、B 给出已核实的原始读数和 12 位证据版本号。省略内部字段名和长编号。不要排名、修改记录或启动计算。`
              )}>在对话中比较结果</button>
            </div>
            <div class="mt-4 grid gap-3 sm:grid-cols-2">
              <For each={[result().left, result().right]}>{(item, index) => <div class="min-w-0 rounded-xl bg-[#171c20] p-4">
                <h4 class="text-sm font-medium">{index() ? 'B' : 'A'} · {item.title}</h4>
                <p class="mt-2 text-xs leading-6">{item.result_summary || '暂无结果摘要'}</p>
                <ResearchExperimentRecords item={item} workspaceId={props.workspaceId}/>
                <details class="mt-2 text-xs">
                  <summary class="cursor-pointer">查看原始记录与运行快照</summary>
                  <p class="mt-2">判断 · {researchStatusLabel(item.decision,'尚未说明')}　假说 v{item.hypothesis_revision}</p>
                  <ResearchRecordDetails value={{指标:item.metrics||{}}}/><SnapshotSummary value={item.run_snapshot}/>
                </details>
              </div>}</For>
            </div>
            <ExperimentDifferences differences={result().differences}/>
          </>}</Show>
        </section>
      </Show>
      <section class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5">
        <div class="flex items-center justify-between gap-3"><div><h2 class="text-lg font-semibold text-[#f1f5f9]">{hasExperimentBranches() ? '实验路线与分支' : '实验记录'}</h2><p class="mt-1 text-xs text-[#9faeb7]">先创建记录，再独立准备并启动计算，最后关联运行与结果。完成后冻结，后续尝试保留为新路线。</p></div><button class={buttonClass} disabled={readOnly() || !approvedHypotheses().length} onClick={() => openExperimentForm()}>新建实验记录</button></div>
        <Show when={sectionErrors().hypotheses}>{retrySection('假说列表')}</Show>
        <Show when={showExperimentForm() && !sectionErrors().hypotheses}><fieldset disabled={readOnly()} class="mt-4 grid gap-3 rounded-xl border border-[#355264] bg-[#121b20] p-4">
          <label>已批准假说<select class={inputClass} value={experimentHypothesisId()} disabled={!!parentExperimentId()} onChange={(e) => setExperimentHypothesisId(e.currentTarget.value)}><option value="">选择已批准假说</option><For each={approvedHypotheses()}>{item => <option value={item.hypothesis_id}>{item.statement}</option>}</For></select></label>
          <label>实验名称<input class={inputClass} placeholder={experimentSuggestion() || '选定假说后自动命名'} value={experimentTitle()} onInput={(e) => setExperimentTitle(e.currentTarget.value)}/></label>
          <label>本次改变与验证目的（可选）<input class={inputClass} value={experimentReason()} onInput={(e) => setExperimentReason(e.currentTarget.value)}/></label>
          <Show when={parentExperimentId() || 'root'} keyed>{_id => <ExperimentInputs researchId={props.researchId} workspaceId={props.workspaceId}
            parent={experiments().find(e => e.experiment_id === parentExperimentId())} onChange={setInputPlan}/>}</Show>
          <details><summary class="cursor-pointer text-sm">关联已有计算运行（可选）{workflowRunId()?' · 已选择':''}</summary>
          <label>选择运行（不启动计算）<select class={inputClass} value={workflowRunId()} onChange={e => setWorkflowRunId(e.currentTarget.value)}><option value="">暂不关联，先创建记录</option><For each={runOptions()}>{r => <option value={r.run_id}>{userFacingTitle(r.title,'未命名计算')} · {researchStatusLabel(r.status)}</option>}</For></select></label>
          <div class="flex flex-wrap gap-2"><button type="button" class={buttonClass} disabled={runPage() <= 1} onClick={() => void loadRuns(runPage() - 1)}>上一页运行</button><span class="text-xs">{runPage()} / {runPages()}</span><button type="button" class={buttonClass} disabled={runPage() >= runPages()} onClick={() => void loadRuns(runPage() + 1)}>下一页运行</button><button type="button" class={buttonClass} onClick={() => void loadRuns(runPage())}>刷新运行列表</button></div>
          <Show when={runError()}><p role="alert" class="text-xs">{runError()}</p></Show>
          </details>

          <label>执行位置<select class={inputClass} value={executionMode()} onChange={(e) => setExecutionMode(e.currentTarget.value as any)}><option value="shared_workspace">共享工作区（不隔离）</option><option value="isolated_directory">独立运行目录（数据/远程任务）</option><option value="git_worktree">Git 隔离工作区（代码实验）</option></select></label>
          <p class="text-xs leading-6">此操作仅创建记录并准备执行位置，不提交计算。Git 模式要求干净且已有提交的仓库。</p>
          <div class="flex justify-end gap-2"><button class={buttonClass} onClick={() => setShowExperimentForm(false)}>取消</button><button class={buttonClass} disabled={saving() || !inputPlan().ready || !experimentName() || !experimentHypothesisId()} onClick={saveExperiment}>仅创建实验记录</button></div></fieldset></Show>
        <Show when={experiments().length} fallback={sectionErrors().experiments ? retrySection('实验列表') : <p class="mt-4 text-sm text-[#9faeb7]">当前还没有实验。先批准一个假说，再创建首个实验记录；创建不会启动计算。</p>}><div ref={recordList} class="research-scroll-content mt-4 space-y-3"><For each={experiments()}>{(item) => <article ref={el => focusRecord(el, item.experiment_id)} class="rounded-xl border border-[#30383e] p-4" style={{ 'margin-left': `${Math.min(experimentDepth(item), 4) * 20}px` }}>
          <div class="flex flex-wrap items-start justify-between gap-3"><div class="min-w-0"><h3 class="text-sm font-semibold">{item.title}</h3><p class="mt-1 text-xs">{experimentStatus(item)} · 假说第 {item.hypothesis_revision} 版{item.frozen_at ? ' · 已冻结，继续需新建路线' : item.source_experiment_id ? '' : ' · 可整理记录'}<Show when={item.decision}> · {researchStatusLabel(item.decision)}</Show></p></div>
            <div class="flex flex-wrap gap-2"><Show when={!item.source_experiment_id || item.frozen_at}><button type="button" class={buttonClass} disabled={readOnly()} onClick={() => talkAboutResearch(`请查看实验“${item.title}”。${item.frozen_at ? '我想基于它尝试另一条路线，请询问本次改动，展示新记录的创建预览。' : '请帮我整理结果或关联已有计算运行，先展示对应操作预览，不要直接冻结。'}`)}>{item.frozen_at ? '对话中尝试另一条路线' : '对话中整理这次尝试'}</button></Show>
            <Show when={item.source_experiment_id && item.frozen_at}><button class={buttonClass} onClick={() => runReproductionComparison(item)}>原始/复现差异</button></Show><Show when={item.frozen_at}><button class={buttonClass} disabled={readOnly()} onClick={() => openExperimentForm(item)}>手动创建后续记录</button></Show></div></div>
          <p class="mt-3 text-xs leading-6">验证：{hypothesisById().get(item.hypothesis_id)?.statement || '查看对应假说版本'}<br/>本次改变与目的：{item.reason || '尚未记录，可在对话中补充说明'}<br/>基于：{item.parent_experiment_id ? experiments().find(e => e.experiment_id === item.parent_experiment_id)?.title || '历史实验' : '首个尝试 / 独立路线'}<br/>计算：{item.workflow_run_id || item.protein_runs?.length ? '已关联运行；实际执行状态以运行详情为准' : '未关联运行；该记录不能证明计算已启动'}</p>
          <ResearchExperimentRecords item={item} workspaceId={props.workspaceId} reading={props.reading}/>
          <Show when={item.result_summary}><p class="mt-2 rounded-lg bg-[#171c20] p-2 text-xs">结果与理由：{item.result_summary}</p></Show>
          <Show when={item.protein_runs?.length}>
            <details class="mt-3 text-xs"><summary>关联计算运行（{item.protein_runs?.length}）</summary>
              <p>引用仅用于讨论。新一轮可以沿用原工具的参数，修改后须单独审批。工具离线时仍可查阅已保存的记录。</p>
              <button type="button" class={buttonClass} onClick={() => void loadExperiments().catch(() => setNotice('暂时无法刷新实验运行。'))}>刷新运行状态</button>
              <For each={item.protein_runs}>{run => <div class="mt-2 space-y-1">
                <p>{researchStatusLabel(run.lifecycle_status)} · {new Date(run.created_at).toLocaleString()} · 已回传 {run.outputs.length} 个产物{run.source_run_id ? ' · 有来源运行' : ''}</p>
                <For each={run.outputs}>{file => <Show when={file.artifact_url}>
                  <div class="flex flex-wrap items-center gap-2">
                    <a class="break-all underline" href={proteinRunArtifactUrl(file.artifact_url!, props.workspaceId)}>{file.relative_path}</a>
                    <Show when={isStructurePath(file.relative_path)}>
                      <button type="button" class={buttonClass}
                        aria-label={`三维查看 ${file.relative_path.split('/').pop()}`}
                        onClick={() => { props.onOpenStructure?.(); window.dispatchEvent(new CustomEvent('tcode-open-structure', {
                          detail: { path: file.relative_path, workspaceId: props.workspaceId, proteinRunId: run.run_id },
                        })); }}>三维查看</button>
                    </Show>
                  </div>
                </Show>}</For>
                <Show when={!item.frozen_at && !readOnly() && run.lifecycle_status === 'completed'}>
                  <button type="button" class={buttonClass} onClick={() => talkAboutResearch(`请查看实验“${item.title}”中选定的运行，说明已有结果和可选的后续步骤。不要提交计算。`, {research_id:props.researchId, experiment_id:item.experiment_id, run_id:run.run_id})}>在对话中引用</button>
                </Show>
              </div>}</For>
            </details>
          </Show>
          <details class="mt-3 text-xs"><summary>输入、产物、指标与高级操作</summary><p class="mt-2">输入引用 {item.input_artifacts?.length || 0} · 输出产物 {item.output_artifacts?.length || 0}</p><ResearchRecordDetails value={{输入:item.input_artifacts || [],产物:item.output_artifacts || [],指标:item.metrics || {}}}/><SnapshotSummary value={item.run_snapshot}/>
            <Show when={!item.frozen_at && !pendingRun(item)}><p class="mt-3">以下操作均会完成并冻结记录；不会启动计算。</p><div class="mt-2 flex flex-wrap gap-2"><For each={['recommended', 'retained', 'rejected', 'merged']}>{decision => <button type="button" class={buttonClass} disabled={readOnly() || saving()} onClick={() => finishExperiment(item, decision)}>完成并冻结 · {researchStatusLabel(decision)}</button>}</For></div></Show>
          </details>
          <Show when={reproductionComparison()?.reproduction.experiment_id === item.experiment_id && reproductionComparison()}>{result =>
            <section ref={el => requestAnimationFrame(() => el.isConnected && el.scrollIntoView({block:'nearest'}))}
              class="mt-4 rounded-2xl border border-[#c4a7ff]/30 bg-[#11171b] p-4">
              <h3 class="text-sm font-semibold text-[#d8c8ff]">原始实验与复现实验差异</h3>
              <ExperimentDifferences reproduction differences={Object.fromEntries(
                Object.entries(result().differences).map(([key, pair]) => [key, {left: pair.original, right: pair.reproduction}])
              )}/>
            </section>}
          </Show>
        </article>}</For></div></Show>
      </section>
      </div></Show>

      <Show when={props.tab === 'evidence'}>
        <section class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5">
          <h2 class="text-lg font-semibold text-[#f1f5f9]">证据</h2>
          <Show when={!sectionErrors().source} fallback={retrySection('关联证据')}>
            <Show when={knowledge()?.links?.length} fallback={<p class="mt-4 text-sm text-[#71808a]">当前还没有已关联的证据。</p>}>
              <div ref={recordList} class="research-scroll-content mt-4 space-y-3">
                <For each={knowledge()?.links || []}>{item => <article class="rounded-xl border border-[#30383e] p-4">
                  <div class="text-sm text-[#d7dee4]">{researchSourceLabel(item)}</div>
                  <div class="mt-1 text-xs text-[#596873]">{researchRelationLabel(item.relation)} · {researchSourceTypeLabel(item.object_type)}
                    {item.source_revision ? ' · 第 ' + item.source_revision + ' 版' : ''}</div>
                  <Show when={item.object_type === 'evidence' && item.object_id}>
                    <button type="button" class={buttonClass} onClick={e => openCitation({kind: 'evidence', id: item.object_id}, e.currentTarget)}>查看原文</button>
                  </Show>
                </article>}</For>
              </div>
            </Show>
          </Show>
        </section>
        <Show when={!sectionErrors().experiments} fallback={retrySection('实验快照')}>
          <Show when={experiments().some(experiment => experiment.goal_records?.some(record => record.batches?.length))}>
            <section class="rounded-2xl border border-[#2a3136] bg-[#11171b] p-5">
              <h2 class="text-lg font-semibold">已登记的实验批次</h2>
              <p class="mt-1 text-xs">展开快照核对原始读数。快照保留登记时的数据和判断。</p>
              <For each={experiments().filter(experiment => experiment.goal_records?.some(record => record.batches?.length))}>{item =>
                <article class="mt-4">
                  <h3 class="text-sm font-semibold">{item.title}</h3>
                  <ResearchExperimentRecords item={item} workspaceId={props.workspaceId} reading={props.reading}/>
                </article>
              }</For>
            </section>
          </Show>
        </Show>
      </Show>
      <Show when={props.tab === 'findings'}>
        <FindingReviews researchId={props.researchId} workspaceId={props.workspaceId} readOnly={readOnly()}
          followUp={props.followUp} onFollowUp={props.onFollowUp} findings={findings()} listRef={recordList} onDraft={talkAboutResearch} onReload={() => setReloadRevision(n => n + 1)}/>
      </Show>
    </Show>
  </div>;
}
