import { For, Show, createSignal, createEffect, createMemo, createUniqueId, onCleanup, untrack } from 'solid-js';
import { Portal } from 'solid-js/web';
import { goalRequest, goalQuestionNotice, type GoalState, type SubmitGoal } from '../api/goalMode';
import { improvements, probeNames, rsiLabels, rsiPreference, trialSummary } from '../api/improvements';
import { goalStatusLabel as statusLabel, goalSummaryStatus, goalWaitLabel } from '../utils/goalStatus';
import { listResearchExperiments } from '../api/research';
import GoalResearchPanel from './GoalResearchPanel';
import QuestionPager from './QuestionPager';
import { getSession } from '../api/client';
import { sessionStore } from '../stores/session';
import { mergeAndStabilizeVisibleMessages } from '../utils/messageSnapshots';
import { chatPollDelayMs } from '../utils/chatSocketLifecycle';
import { createPageVisibleSignal } from '../utils/pageVisibility';
import ResearchDialog from './ResearchDialog';
import { goalAnswerNotice, goalBudgetClock, goalBudgetExhausted, goalControlNotice, goalExtensionHint, externalRuntimeNotice } from '../utils/runBudget';
import './GoalModePanel.css';
import type { DesktopPermissionMode } from '../desktop-app/bridge';

const advancing = (status: string) => ['ready','running','waiting_external','recovering'].includes(status);
const needsPauseForChat = (goal: GoalState) => advancing(goal.status) || goal.review_wait_started_at != null
  || (goal.status === 'needs_input' && goal.waiting_questions && goal.questions?.some(q => q.status === 'pending'));

export default function GoalModePanel(props: {
  sessionId?: string; workspaceId: string; native: boolean; desktopPermissionMode?: DesktopPermissionMode;
  permissionPending?: boolean; identityKey?: string; controlMount?: HTMLElement;
  onRunning?: (value: boolean) => void; onMode?: (enabled: boolean, guidingExistingGoal: boolean) => void;
  onStatus?: (label: string) => void; onSubmitReady?: (handler: SubmitGoal | undefined) => void;
}) {
  const [goal, setGoal] = createSignal<GoalState | null>(null);
  const [editing, setEditing] = createSignal(false);
  const [details, setDetails] = createSignal(false);
  const [chatOnly, setChatOnly] = createSignal(false);
  const [confirm, setConfirm] = createSignal<'chat' | 'stop'>();
  const [dataDraft, setDataDraft] = createSignal(false);
  const [discard, setDiscard] = createSignal<{leave: () => void}>();
  const [armed, setArmed] = createSignal(false);
  const [criteria, setCriteria] = createSignal('');
  const [rounds, setRounds] = createSignal(8);
  const [minutes, setMinutes] = createSignal(30);
  const [draftCriteria, setDraftCriteria] = createSignal('');
  const [draftRounds, setDraftRounds] = createSignal(8);
  const [draftMinutes, setDraftMinutes] = createSignal(30);
  const [rsiStatus, setRsiStatus] = createSignal('');
  createEffect(() => {
    if (!editing()) return;
    const session = props.sessionId, workspace = props.workspaceId;
    let request = 0;
    const refresh = () => {
      const id = ++request;
      void rsiPreference().then(async value => {
        if (id !== request) return;
        let text = value.paused ? '已暂停' : rsiLabels[value.mode];
        if (!value.paused && value.mode !== 'off' && session && workspace) {
          const local = await improvements(session, workspace, value.revision);
          if (!local.enabled) text = '此工作区已暂停';
        }
        if (id === request) setRsiStatus(text);
      }).catch(() => { if (id === request) setRsiStatus('暂未读取'); });
    };
    setRsiStatus('');
    refresh();
    window.addEventListener('tcode:settings-changed',refresh);
    onCleanup(()=>{ request++; window.removeEventListener('tcode:settings-changed',refresh); });
  });
  const [experiment,setExperiment] = createSignal('');
  const [draftExperiment,setDraftExperiment] = createSignal('');
  const [choices,setChoices] = createSignal<{experiment_id:string;title:string;frozen_at:string}[]>([]);
  const [choiceNote,setChoiceNote] = createSignal('');
  const [now,setNow] = createSignal(Date.now()/1000);
  const minutesLeft = (goal:GoalState) => Math.max(0, Math.ceil((goal.deadline - goalBudgetClock(goal,now())) / 60));
  createEffect(() => {
    if (!details() && !editing()) return;
    const tick = () => setNow(Date.now()/1000);
    tick();
    const timer = setInterval(tick,15000);
    onCleanup(() => clearInterval(timer));
  });
  const [autoReviews, setAutoReviews] = createSignal(false);
  const [autoLimit, setAutoLimit] = createSignal(3);
  const [draftAutoReviews, setDraftAutoReviews] = createSignal(false);
  const [draftAutoLimit, setDraftAutoLimit] = createSignal(3);
  const [settingsFor, setSettingsFor] = createSignal<string>();
  const [note, setNote] = createSignal('');
  const [editDraft, setEditDraft] = createSignal<{id: string; revision: number; objective: string; criteria: string}>();
  const [extraRounds, setExtraRounds] = createSignal(4);
  const [extraMinutes, setExtraMinutes] = createSignal(15);
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [loaded, setLoaded] = createSignal(false);
  const [answerSaved, setAnswerSaved] = createSignal(false);
  const resetSettings = () => {
    setCriteria(''); setRounds(8); setMinutes(30); setExperiment(''); setDraftExperiment('');
    setAutoReviews(false); setAutoLimit(3);
  };
  const resetGoalDrafts = () => {
    setChatOnly(false); setConfirm(undefined);
    setDataDraft(false); setDiscard(undefined);
    setNote(''); setEditDraft(undefined); setAnswerSaved(false);
    setExtraRounds(4); setExtraMinutes(15);
  };
  const questionIds = createMemo(() => (goal()?.questions || []).filter(question => question.status !== 'answered').map(question => question.id));
  const tipId = createUniqueId();
  const [tipPosition, setTipPosition] = createSignal<{left: number; bottom: number} | null>(null);
  let tipTrigger: HTMLButtonElement | undefined;
  const showTip = () => {
    if (!tipTrigger) return;
    const rect = tipTrigger.getBoundingClientRect();
    setTipPosition({left: Math.max(12, Math.min(rect.right - 240, window.innerWidth - 252)), bottom: window.innerHeight - rect.top + 8});
  };
  const leaveTip = (event: MouseEvent) => {
    if (!(event.relatedTarget instanceof Element) || !event.relatedTarget.closest('.goal-mode-help, .goal-mode-help-tip')) setTipPosition(null);
  };
  createEffect(() => {
    if (!tipPosition()) return;
    const closeTip = () => setTipPosition(null);
    const keydown = (event: KeyboardEvent) => { if (event.key === 'Escape') closeTip(); };
    const outside = (event: PointerEvent) => { if (!tipTrigger?.contains(event.target as Node)) closeTip(); };
    window.addEventListener('keydown', keydown);
    window.addEventListener('pointerdown', outside);
    window.addEventListener('resize', closeTip);
    window.addEventListener('scroll', closeTip, true);
    onCleanup(() => {
      window.removeEventListener('keydown', keydown);
      window.removeEventListener('pointerdown', outside);
      window.removeEventListener('resize', closeTip);
      window.removeEventListener('scroll', closeTip, true);
    });
  });
  let generation = 0;
  let updateRevision = 0;
  let readFailed = false;
  const pageVisible = createPageVisibleSignal();
  const contextKey = createMemo(() => JSON.stringify([props.sessionId, props.workspaceId, props.identityKey]));
  createEffect(() => {
    const [sid, workspace] = JSON.parse(contextKey()) as [string | undefined, string];
    const current = ++generation;
    const controller = new AbortController();
    setGoal(null); setArmed(false); setEditing(false); setDetails(false); setError(''); setBusy(false); setLoaded(false); setTipPosition(null);
    resetSettings(); resetGoalDrafts();
    readFailed = false;
    let syncedHistory = '';
    const poll = async () => {
      if (!sid || !workspace || busy()) return;
      const revision = updateRevision;
      try {
        const state = await goalRequest(sid, workspace, undefined, false, controller.signal, goal());
        if (current !== generation || revision !== updateRevision) return;
        const previous = goal();
        const changed = state?.batches !== previous?.batches
          || JSON.stringify(state && {...state, batches: undefined}) !== JSON.stringify(previous && {...previous, batches: undefined});
        if (state?.id !== goal()?.id) {
          resetGoalDrafts(); resetSettings(); setEditing(false);
        }
        if (changed) {
          setGoal(state);
          if (state && previous && statusLabel(state) !== statusLabel(previous)) reflectStatus(state);
        }
        if (readFailed) { setError(''); readFailed = false; }
        if (changed && state && ['completed', 'stopped'].includes(state.status)) setArmed(false);
        setLoaded(true);
        const stageId = state?.stage_message_id;
        const stageMissing = Boolean(stageId && !sessionStore.messages().some(message =>
          message.id === stageId && message.metadata?.goal_stage_result));
        // Only a new turn, message or state transition needs the full conversation.
        // Remote heartbeats can change for days without changing a single message.
        const historyKey = state && JSON.stringify([state.id, state.status, state.rounds_used, state.message_count, stageId]);
        if (state && historyKey && (historyKey !== syncedHistory || stageMissing)
            && sessionStore.currentSessionId() === sid && (!sessionStore.isRunning() || stageMissing)) {
          const previousMessages = sessionStore.messages();
          const detail = await getSession(sid, {bustCache:true});
          if (current === generation && revision === updateRevision && detail && sessionStore.currentSessionId() === sid) {
            if (!sessionStore.isRunning() && sessionStore.messages() === previousMessages) {
              syncedHistory = historyKey;
              const messages = mergeAndStabilizeVisibleMessages(previousMessages, detail.messages || []);
              if (messages !== previousMessages) sessionStore.setMessages(messages);
            } else if (stageMissing && goal()?.stage_message_id === stageId) {
              const stage = detail.messages.find(message => message.id === stageId && message.metadata?.goal_stage_result);
              if (stage) sessionStore.setMessages(messages => messages.some(message => message.id === stage.id)
                ? messages.map(message => message.id === stage.id ? stage : message) : [...messages, stage]);
            }
          }
        }
      } catch (err) { if (current === generation && revision === updateRevision && !controller.signal.aborted) { readFailed = true; setError(err instanceof Error ? err.message : '目标状态读取失败'); } }
    };
    let inflight = false, failures = 0, nextRead = 0, lastRevision = updateRevision;
    const refresh = async () => {
      if ((!goal() && loaded()) || inflight || busy() || !sid || !workspace) return;
      inflight = true;
      lastRevision = updateRevision;
      try { await poll(); } finally { inflight = false; }
      if (controller.signal.aborted || lastRevision !== updateRevision) return;
      failures = readFailed ? failures + 1 : 0;
      const state = goal();
      const active = !state || needsPauseForChat(state) || state.display_status === 'submission_unknown';
      nextRead = active && !failures ? 0 : Date.now() + chatPollDelayMs(active, failures);
    };
    // Visibility changes suspend only the view. The server continues watching
    // the jobs, and the current goal and any unsent edits stay in place.
    createEffect(() => {
      if (!pageVisible()) return;
      void untrack(refresh);
      const timer = setInterval(() => {
        if (lastRevision !== updateRevision || Date.now() >= nextRead) void refresh();
      }, 2000);
      window.addEventListener('focus', refresh);
      onCleanup(() => { clearInterval(timer); window.removeEventListener('focus', refresh); });
    });
    onCleanup(() => controller.abort());
  });
  onCleanup(() => { generation += 1; props.onSubmitReady?.(undefined); props.onStatus?.(''); });
  const reflectStatus = (state: GoalState, updateSources = false) => {
    const sid = props.sessionId;
    if (!sid || sid !== sessionStore.currentSessionId()) return;
    const next = goalSummaryStatus(state);
    sessionStore.setSessions(list => {
      const entry = list.find(s => s.session_id === sid);
      if (!entry || (!updateSources && entry.goal_status === next.goal_status && entry.goal_terminal_status === next.goal_terminal_status)) return list;
      return list.map(s => s === entry ? {...s, ...next, ...(updateSources ? {
        title:state.session_title || s.title, metadata:{...s.metadata,
          research_context:state.research_context, wiki_context:state.wiki_context},
      } : {})} : s);
    });
  };
  createEffect(() => props.onRunning?.(Boolean(goal() && ['ready','running','waiting_external','recovering'].includes(goal()!.status))));
  const send = async (payload: Record<string, unknown>, action = false) => {
    if (!props.sessionId || busy()) return false;
    const usesPermissions = !action || payload.continue_after_save === true || ['resume', 'guide', 'answer'].includes(String(payload.action));
    if (usesPermissions && props.permissionPending) {
      setError('请先确认桌面权限设置');
      return false;
    }
    const current = generation;
    updateRevision += 1;
    readFailed = false;
    setBusy(true); setError('');
    try {
      const settings = usesPermissions && props.desktopPermissionMode
        ? {desktop_permission_mode: props.desktopPermissionMode} : {};
      const state = await goalRequest(props.sessionId, props.workspaceId, {...payload, ...settings}, action);
      if (current !== generation) return false;
      if (state?.id !== goal()?.id) resetGoalDrafts();
      setGoal(state); setEditing(false);
      if (state) reflectStatus(state, !action || payload.action === 'guide');
      if (payload.action === 'resume' || payload.continue_after_save || payload.action === 'stop') setChatOnly(false);
      setAnswerSaved(payload.action === 'answer');
      if (payload.action === 'answer' && state && !['ready', 'running', 'waiting_external', 'recovering'].includes(state.status)) {
        setDetails(true);
      }
      // Settings are for one new goal. A failed request keeps the draft intact.
      if (!action) resetSettings();
      if (payload.action === 'resume' && payload.note === note()) setNote('');
      if (payload.action === 'stop') setArmed(false);
      if (!action || payload.continue_after_save || ['stop','resume','guide'].includes(String(payload.action))) setDetails(false);
      return true;
    } catch (err) {
      if (current === generation) {
        // The server may have saved a new goal before the response was lost.
        // Reconcile by reading, never by automatically resubmitting the action.
        if (!action && !goal()) setLoaded(false);
        setError(err instanceof Error ? err.message : '目标操作失败');
        setDetails(true);
      }
      return false;
    }
    finally { if (current === generation) setBusy(false); }
  };
  const action = (value: string, extra = {}) => void send({action: value, goal_id: goal()!.id, ...extra}, true);
  const active = () => goal() && !['completed', 'stopped'].includes(goal()!.status);
  const openSettings = () => {
    setSettingsFor(active() ? goal()?.id : undefined);
    setDraftExperiment(experiment()); setDraftCriteria(criteria());
    setDraftRounds(rounds()); setDraftMinutes(minutes());
    setDraftAutoReviews(active() ? Boolean(goal()?.auto_approve_reviews) : autoReviews());
    setDraftAutoLimit(active() ? goal()?.max_auto_computations || 3 : autoLimit());
    setEditing(true); setDetails(false);
  };
  const settingsStale = () => settingsFor() !== (active() ? goal()?.id : undefined);
  const project = createMemo(() => props.sessionId && (goal()?.research_id ||
    sessionStore.currentSession()?.research_id || sessionStore.currentSession()?.metadata?.research_id));
  createEffect(() => {
    if (!editing() || !project()) return;
    let current = true;
    setChoices([]); setChoiceNote('正在读取本课题的实验…');
    void listResearchExperiments(project()!,props.workspaceId).then(result => {
      if (!current) return;
      setChoices(result.experiments.map(({experiment_id,title,frozen_at}) => ({experiment_id,title,frozen_at})));
      setChoiceNote(result.experiments.length ? '' : '当前课题暂时没有实验，可以先开始目标。');
    }).catch(() => { if (current) setChoiceNote('暂时无法读取实验，稍后可在目标详情中关联。'); });
    onCleanup(() => { current = false; });
  });
  const enabled = () => active() ? !chatOnly() : armed();
  createEffect(() => {
    const state = goal();
    if (state && (needsPauseForChat(state) || !active())) setChatOnly(false);
    props.onStatus?.(error() ? '需要处理' : state ? statusLabel(state) : '');
  });
  const switchMode = (checked: boolean) => {
    const state = goal();
    if (!active() || !state) setArmed(checked);
    else if (!checked && needsPauseForChat(state)) { setDetails(true); setConfirm('chat'); }
    else setChatOnly(!checked);
  };
  const pauseForChat = async () => {
    if (!goal() || !active()) return;
    if (needsPauseForChat(goal()!) && !await send({action:'pause', goal_id:goal()!.id}, true)) return;
    setChatOnly(true); close();
  };
  createEffect(() => {
    props.onMode?.(enabled(), Boolean(enabled() && active()));
    props.onSubmitReady?.(enabled() && loaded() && props.native ? async (text, sources) => {
      const limit = active() ? 2000 : 4000;
      if (text.length > limit) {
        setError(`目标${active() ? '指导' : '描述'}及附件上下文最多 ${limit} 字符；请缩短文字，或将内容附件切换为路径模式。附件仍保留在输入框。`);
        setDetails(true);
        return false;
      }
      if (active()) return send({action: 'guide', goal_id: goal()!.id, ...sources, note: text}, true);
      return send({...sources, objective: text, from_chat: true, max_rounds: rounds(), max_minutes: minutes(),
        reasoning_effort: sessionStore.selectedReasoningEffort(),
        auto_approve_reviews: autoReviews(), max_auto_computations: autoLimit(),
        ...(experiment() ? {experiment_id:experiment()} : {}),
        ...(criteria().trim() ? {criteria: criteria().trim()} : {})});
    } : undefined);
  });
  const leaveDetails = (after?: () => void) => {
    const leave = () => {
      setDataDraft(false); setDiscard(undefined); setConfirm(undefined); setEditing(false); setDetails(false);
      after?.();
    };
    if (dataDraft()) setDiscard({leave});
    else leave();
  };
  const close = () => leaveDetails();
  const openReceipt = (event:Event) => {
    const request = (event as CustomEvent).detail;
    if (!props.sessionId || request?.sessionId !== props.sessionId) return;
    if (request.current || (request.goalId && goal()?.id === request.goalId)) setDetails(true);
    else if (request.identifier) window.dispatchEvent(new CustomEvent('tcode-open-goal-result', {
      detail:{sessionId:props.sessionId,workspaceId:props.workspaceId,id:request.identifier},
    }));
  };
  window.addEventListener('tcode-open-goal-details', openReceipt);
  onCleanup(() => window.removeEventListener('tcode-open-goal-details', openReceipt));
  const tip = () => !props.sessionId ? '先创建或选择一个会话' : !props.native ? '当前仅支持 BenchThread 原生 Agent' : '开启后在聊天框描述目标，后续消息会作为指导。切回普通聊天会保留目标，正在推进时需先确认暂停。';
  const control = () => <div class="flex items-center gap-1.5 text-xs" style={{ color: 'var(--tcode-text)' }}>
    <Show when={goal() || error()}><button type="button" onClick={() => setDetails(true)} aria-label="查看目标状态" aria-haspopup="dialog" class="goal-mode-status" data-status={goal()?.status} data-unverified={goal()?.status === 'completed' && !goal()?.completion_verified} data-attention={Boolean(error() || ['needs_input','blocked','waiting_data','budget_exhausted'].includes(goal()?.status || ''))}>
      <span class="goal-mode-status-dot" aria-hidden="true" />
      <span role="status">{error() ? '需要处理' : goal()?.status === 'paused' && goal()?.received_result_identifier ? '已收回结果 · 目标暂停' : statusLabel(goal()!)}</span>
      <span class="hidden xl:inline tabular-nums">{goal() ? `${goal()!.rounds_used}/${goal()!.max_rounds}` : ''}</span>
    </button></Show>
    <label class="inline-flex min-h-8 cursor-pointer items-center gap-2">
      <span class="hidden sm:inline">目标模式</span>
      <input type="checkbox" role="switch" aria-label="目标模式" aria-describedby={tipId} checked={enabled()}
        disabled={!props.sessionId || !props.native || !loaded() || busy()} class="peer sr-only"
        onChange={event => { switchMode(event.currentTarget.checked); event.currentTarget.checked = enabled(); }} />
      {/* Visual reference: Javierrocadev / bright-catfish-97 (Uiverse); compact track and sliding thumb. */}
      <span aria-hidden="true" class="relative h-6 w-12 rounded-full bg-rose-400 shadow-md transition-colors duration-300 peer-checked:bg-emerald-500 peer-focus-visible:ring-2 peer-focus-visible:ring-sky-400 peer-focus-visible:ring-offset-2 peer-disabled:opacity-40 motion-reduce:transition-none">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="absolute left-1 top-1 h-4 w-4 text-gray-900"><path d="M7 10V7a5 5 0 0 1 10 0"/><rect x="5" y="10" width="14" height="11" rx="2"/></svg>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="absolute right-1 top-1 h-4 w-4 text-gray-900"><path d="M7 10V7a5 5 0 0 1 10 0v3"/><rect x="5" y="10" width="14" height="11" rx="2"/></svg>
        <span class="absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-gray-50 shadow-sm transition-transform duration-300 motion-reduce:transition-none" style={{ transform: enabled() ? 'translateX(24px)' : 'translateX(0)' }} />
      </span>
    </label>
    <button type="button" aria-label="目标模式设置" aria-haspopup="dialog" disabled={busy()} onClick={openSettings} class="min-h-8 rounded-full border px-2.5">设置</button>
    <Show when={active() && goal()?.auto_approve_reviews}><span class="text-xs" title="仅对当前目标生效，文件和命令仍按原权限处理">自动审核</span></Show>
    <button ref={tipTrigger} type="button" aria-label="目标模式说明" aria-describedby={tipId} class="goal-mode-help"
      onMouseEnter={showTip} onMouseLeave={leaveTip} on:focus={showTip} on:blur={() => setTipPosition(null)} onClick={showTip}>
      <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="9"/><path d="m15.5 8.5-2 5-5 2 2-5 5-2Z"/></svg>
      <span>指南</span>
    </button>
    <span id={tipId} class="sr-only">{tip()}</span>
  </div>;

  return <>
    <Show when={tipPosition()}>{position => <Portal><div class="goal-mode-help-tip" role="tooltip" style={{left: `${position().left}px`, bottom: `${position().bottom}px`}}
      onMouseEnter={showTip} onMouseLeave={leaveTip}>
      <strong>让目标持续推进</strong>
      <p>{tip()}</p>
      <div class="goal-mode-help-steps"><span>设定目标</span><span aria-hidden="true">→</span><span>限定预算</span><span aria-hidden="true">→</span><span>检查结果</span></div>
      <small>等待人工审核、实验数据或本目标的异步计算不计时 · 手动暂停仍计时</small>
    </div></Portal>}</Show>
    <Show when={props.controlMount} fallback={control()}>{mount => <Portal mount={mount()}>{control()}</Portal>}</Show>
    <Show when={answerSaved() && goal()}>{state => <p class="goal-mode-notice mt-2" role="status">{goalAnswerNotice(state())}</p>}</Show>
    <Show when={goal()?.status !== 'stopped' && goal()?.questions?.some(question => question.status !== 'answered')}>
      <div class="mt-2" aria-label="目标待回答问题">
          <QuestionPager compact requests={questionIds().map(id => ({request_id:id, session_id:props.sessionId || '', question:{...goal()!.questions!.find(question => question.id === id)!.payload, required:goal()!.questions!.find(question => question.id === id)!.required}}))}
            notice={request => { const question = goal()?.questions?.find(question => question.id === request.request_id); return question ? goalQuestionNotice(question) : ''; }} onAnswers={async answers => {
              const ok = await send({action:'answer', goal_id:goal()!.id, answers}, true);
              if (!ok) throw new Error(error() || '提交失败，请重试');
            }} />
      </div>
    </Show>
    <Show when={editing() || details()}><Portal><div class="goal-mode-overlay"><ResearchDialog portal={false} title={editing() ? '目标模式设置' : '目标模式'} onClose={close} busy={busy()}>
    <Show when={editing() && active()}><div class="goal-heading">
      <strong>当前目标还剩 {Math.max(0,goal()!.max_rounds-goal()!.rounds_used)} 轮 · {minutesLeft(goal()!)} 分钟</strong>
      <button type="button" class="goal-text-action" onClick={() => {setEditing(false);setDetails(true);}}>查看当前目标</button>
    </div></Show>
    <Show when={!props.sessionId || !props.native}><p>{tip()}</p></Show>
    <Show when={editing()}><form class="mt-3 space-y-3" onSubmit={async event => {
      event.preventDefault();
      if (settingsStale()) return;
      if (active() && (Boolean(goal()?.auto_approve_reviews) !== draftAutoReviews() || (goal()?.max_auto_computations || 3) !== draftAutoLimit())
        && !await send({action:'review_policy', goal_id:goal()!.id, auto_approve_reviews:draftAutoReviews(), max_auto_computations:draftAutoLimit()}, true)) return;
      setExperiment(draftExperiment()); setCriteria(draftCriteria()); setRounds(draftRounds()); setMinutes(draftMinutes());
      setAutoReviews(active() ? false : draftAutoReviews()); setAutoLimit(active() ? 3 : draftAutoLimit()); close();
    }}>
      <h3 class="font-semibold">下一个目标 · 完成条件与预算</h3>
      <Show when={project()}><label class="block">关联本课题的实验（可选）
        <select class="goal-experiment-select" value={draftExperiment()} onChange={e => setDraftExperiment(e.currentTarget.value)}>
          <option value="">暂不关联，或使用聊天框选中的运行</option>
          <For each={choices()}>{item => <option value={item.experiment_id} selected={draftExperiment() === item.experiment_id}>{item.title}{item.frozen_at ? '（已冻结，仅引用）' : ''}</option>}</For>
        </select>
        <Show when={choiceNote()}><small>{choiceNote()}</small></Show>
      </label></Show>
      <label class="block">完成条件（可选）<textarea maxLength={4000} value={draftCriteria()} onInput={e => setDraftCriteria(e.currentTarget.value)}
        placeholder="例如，核对两批读数，注明条件差异和未达标的结果。留空时按聊天中的要求验收。" class="mt-1 block w-full rounded border p-2" /></label>
      <div class="flex flex-wrap gap-3"><label>最多轮次 <input type="number" min="1" max="100" required value={draftRounds()} onInput={e => setDraftRounds(e.currentTarget.valueAsNumber)} class="w-20 rounded bg-[#11171b] p-1" /></label>
        <label>时间预算（分钟） <input type="number" min="1" max="1440" required value={draftMinutes()} onInput={e => setDraftMinutes(e.currentTarget.valueAsNumber)} class="w-20 rounded bg-[#11171b] p-1" /></label></div>
      <p class="text-xs">等待人工审核、实验数据或本目标的异步计算时停表。提交计算需留出至少一轮处理结果。权限与安全检查不变。</p>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span>新目标沿用 RSI 账号设置{rsiStatus() ? ' · '+rsiStatus() : ''}</span>
        <button type="button" class="goal-text-action" onClick={()=>window.dispatchEvent(new Event('tcode:open-rsi'))}>管理 RSI 自我改进</button>
      </div>
      <fieldset class="space-y-2 rounded border p-3" style={{'border-color':'var(--tcode-border)'}}>
        <legend>{active() ? '当前目标的工具审核' : '下一个目标的工具审核'}</legend>
        <label class="flex min-h-10 cursor-pointer items-center justify-between gap-4"><span>自动通过工具人工审核</span><input type="checkbox" role="switch" aria-label="自动通过工具人工审核" checked={draftAutoReviews()} onChange={e => setDraftAutoReviews(e.currentTarget.checked)} /></label>
        <p class="text-xs">默认逐项确认。开启后，本目标可在上限内自动提交计算，可能消耗远程资源。文件和命令仍按原权限处理。</p>
        <Show when={draftAutoReviews()}><label class="flex items-center gap-2">自动计算提交上限 <input aria-label="自动计算提交上限" type="number" required min="1" max="100" value={draftAutoLimit()} onInput={e => setDraftAutoLimit(e.currentTarget.valueAsNumber)} class="w-20 rounded border p-1" /></label><p class="text-xs">每项申请仅执行一次。结果回传后自动继续，达到上限后新计算需人工审核。读取大文件时仍可能需要你批准。</p></Show>
      </fieldset>
      <Show when={settingsStale()}><p role="alert">目标已变化，为了避免沿用旧审核设置，请重新打开设置。</p></Show>
      <button disabled={busy() || settingsStale()} class="btn-primary rounded px-3 py-2">保存设置</button>
      <button type="button" disabled={busy()} onClick={close} class="ml-3 underline">取消</button>
    </form></Show>
    <Show when={!editing() ? goal() : null}>{g => {
      const exhausted = () => goalBudgetExhausted(g(),now());
      const checking = () => (g().external_runtime?.unconfirmed ?? 0) > 0;
      const jobCount = () => g().external_runtime?.jobs?.length ?? 0;
      const waitingAnswer = () => g().status === 'needs_input' && g().waiting_questions && g().questions?.some(q => q.status === 'pending');
      const hint = () => goalExtensionHint(g(), extraRounds(), extraMinutes(), now());
      const canExtend = () => !busy() && !dataDraft() && !hint() && (extraRounds() > 0 || extraMinutes() > 0);
      return <div class="space-y-3">
      <header class="goal-current">
        <div class="goal-heading">
          <strong>{statusLabel(g())}</strong>
          <span class="goal-mode-intro">{goalWaitLabel(g(), now())}</span>
        </div>
        <p title={g().objective}>{g().experiment?.title || g().objective.split('\n')[0]}</p>
        <div class="goal-mode-metrics">
          <div><span>执行轮次</span><strong>{g().rounds_used} <small>/ {g().max_rounds}</small></strong></div>
          <div><span>MCP 作业</span><strong>
            <Show when={checking() && !jobCount()} fallback={<>{g().external_runtime?.source === 'unavailable' && !jobCount() ? '—' : jobCount()} <small>项</small></>}>
              {g().external_runtime?.unconfirmed} <small>项待核对</small>
            </Show>
          </strong></div>
          <div><span>实验数据</span><strong>{g().batches?.length || 0} <small>批</small></strong></div>
        </div>
      </header>
      <Show when={active()}>
        <p class="goal-mode-intro goal-mode-remaining">
          剩余 {Math.max(0, g().max_rounds - g().rounds_used)} 轮，{minutesLeft(g())} 分钟
          {g().status === 'waiting_data' ? (g().data_wait_started_at != null ? '（等待实验数据，已停表）' : '（需要补充预算）') : g().review_wait_started_at != null ? '（审核期间停表）' : g().mcp_wait_started_at != null ? '（等待计算，已停表）' : g().status === 'paused' ? '（手动暂停仍计时）' : ''}
        </p>
      </Show>
      <Show when={active() && confirm()}>
        <div class="goal-mode-confirm" ref={element => queueMicrotask(() => element.scrollIntoView({block:'nearest'}))} role="group" aria-label="确认目标操作">
          <strong>{confirm() === 'chat' ? '暂停目标后切回普通聊天？' : '确定停止这个目标？'}</strong>
          <p>{confirm() === 'chat' ? '进度会保留，手动暂停期间仍计时。' : '停止后无法恢复推进，已有记录会保留。'}已提交的远端作业不会被取消。{dataDraft() && '当前未保存的实验草稿将丢失。'}</p>
          <div class="goal-actions">
            <Show when={confirm() === 'chat'} fallback={<button type="button" class="goal-danger" disabled={busy()} onClick={() => action('stop')}>确认停止目标</button>}>
              <button type="button" class="btn-primary" disabled={busy()} onClick={pauseForChat}>暂停并聊天</button>
            </Show>
            <button type="button" disabled={busy()} onClick={() => setConfirm(undefined)}>取消</button>
          </div>
        </div>
      </Show>
      <p class="goal-mode-notice" classList={{'goal-mode-check': checking() || g().external_runtime?.source === 'unavailable'}} role="status">{goalControlNotice(g(), now())}</p>
      <Show when={g().verification_gaps?.length}><section class="goal-mode-section">
        <h3>上次验收待核对</h3>
        <ul class="goal-mode-gaps"><For each={g().verification_gaps}>{gap => <li>{gap}</li>}</For></ul>
      </section></Show>
      <Show when={g().status === 'waiting_data'}><div class="goal-data-request">
        <strong>{g().data_request}</strong>
        <Show when={g().data_due_at}>{due => <p>{due() < now() ? '已过预期时间' : '预期到达'} · {new Date(due()*1000).toLocaleString()}</p>}</Show>
      </div></Show>
      <Show when={g().status === 'paused' && g().received_result_identifier}>{identifier =>
        <p class="goal-mode-notice">本目标已有计算结果收回，不会自动继续。
          <button type="button" class="ml-2 underline" onClick={() => leaveDetails(() => {
            window.dispatchEvent(new CustomEvent('tcode-open-goal-result', {detail:{sessionId:props.sessionId, workspaceId:props.workspaceId, id:identifier()}}));
          })}>查看原任务结果</button>
        </p>}
      </Show>
      <Show when={active()}>
        <Show when={g().review_wait_started_at != null || g().display_status === 'submission_unknown' || ['ready','running','waiting_external','recovering'].includes(g().status)}>
          <button type="button" disabled={busy()} onClick={() => action('pause')} class="rounded border px-3 py-1">暂停目标</button>
        </Show>
        <Show when={!checking() && g().review_wait_started_at == null && ['paused','needs_input','blocked','budget_exhausted','waiting_data'].includes(g().status)}>
          <Show when={waitingAnswer()}>
            <button type="button" disabled={busy()} class="btn-primary px-3" onClick={close}>返回回答问题</button>
          </Show>
          <Show when={!waitingAnswer() || exhausted()}>
            <div class="goal-resume">
              <label>补充说明（可选）<input value={note()} disabled={busy()} onInput={e => setNote(e.currentTarget.value)} maxLength={2000} /></label>
              <button type="button" disabled={busy() || exhausted() || dataDraft()} title={exhausted() ? '请先增加预算' : undefined} onClick={() => action('resume', {note: note()})} class="btn-primary px-3">继续目标</button>
            </div>
            <Show when={dataDraft()}><p class="goal-mode-intro">实验草稿还没有保存，请先保存或取消填写。</p></Show>
            <details class="goal-mode-section goal-extension" open={exhausted()}>
              <summary>{exhausted() ? goalExtensionHint(g(), 0, 0) || '增加预算' : '增加预算（可选）'}</summary>
              <form onSubmit={event => {
                event.preventDefault();
                if (canExtend()) action('resume', {note: note(), extra_rounds: extraRounds(), extra_minutes: extraMinutes()});
              }}>
                <label>增加轮次<input type="number" min="0" max="100" step="1" required value={extraRounds()} onInput={e => setExtraRounds(e.currentTarget.valueAsNumber)} /></label>
                <label>增加时间（分钟）<input type="number" min="0" max="1440" step="1" required value={extraMinutes()} onInput={e => setExtraMinutes(e.currentTarget.valueAsNumber)} /></label>
                <small class="goal-mode-intro" role="status">{hint() || `每次最多增加 100 轮，确认后共 ${g().max_rounds + (extraRounds() || 0)} 轮。`}</small>
                <button type="submit" disabled={!canExtend()} class="btn-primary px-3">增加预算并继续</button>
              </form>
            </details>
          </Show>
        </Show>
      </Show>
      <Show when={g().id} keyed>{_id => <GoalResearchPanel goal={g()} workspaceId={props.workspaceId}
        sessionId={props.sessionId!} busy={busy()} now={now()} close={leaveDetails} onDraft={setDataDraft}
        send={payload => send({...payload, goal_id:g().id}, true)} />}</Show>
      <section class="goal-mode-section">
        <div class="flex flex-wrap items-center justify-between gap-2"><h3>研究目标</h3>
          <Show when={active() && !editDraft() && props.native}><button type="button" class="min-h-8 rounded border px-3"
            onClick={() => setEditDraft({id:g().id, revision:g().revision ?? 1, objective:g().objective, criteria:g().criteria})}>编辑目标</button></Show>
        </div>
        <Show when={editDraft()} fallback={<p>{g().objective}</p>}>{draft =>
          <form class="mt-2 space-y-3" onSubmit={async e => { e.preventDefault();
            if (!active()) return;
            if (await send({action:'edit', goal_id:draft().id, revision:draft().revision, objective:draft().objective.trim(), criteria:draft().criteria.trim()}, true)) setEditDraft(undefined);
          }}>
            <label class="block">目标描述<textarea required maxLength={4000} rows={3} class="mt-1 block w-full rounded border p-2"
              readOnly={!active() || busy()} value={draft().objective} onInput={e => setEditDraft({...draft(), objective:e.currentTarget.value})} /></label>
            <label class="block">完成条件<textarea required maxLength={4000} rows={3} class="mt-1 block w-full rounded border p-2"
              readOnly={!active() || busy()} value={draft().criteria} onInput={e => setEditDraft({...draft(), criteria:e.currentTarget.value})} /></label>
            <p class="goal-mode-intro" role="status">{active() ? '下轮按新目标执行。保留历史和剩余预算，不会恢复暂停的目标，也不会取消或重跑已有计算。' : '目标已结束，以下改动未保存。你可以复制草稿，用于新目标。'}</p>
            <Show when={(g().revision ?? 1) !== draft().revision}><p role="alert">目标已有新版，请取消后重新编辑。</p></Show>
            <div class="flex gap-3"><button class="btn-primary rounded px-3 py-2" disabled={!active() || busy() || !draft().objective.trim() || !draft().criteria.trim() || (g().revision ?? 1) !== draft().revision}>{busy() ? '正在保存…' : '保存目标'}</button>
              <button type="button" disabled={busy()} onClick={() => setEditDraft(undefined)}>{active() ? '取消编辑' : '丢弃草稿'}</button></div>
          </form>}</Show>
        <Show when={g().edit_history?.length}><details class="mt-3"><summary>修改历史（{g().edit_history!.length}）</summary>
          <For each={g().edit_history!.slice().reverse()}>{item => <div class="mt-2"><strong>版本 {item.revision}</strong>
            <p>{item.objective}</p><p>完成条件：{item.criteria}</p></div>}</For></details></Show>
      </section>
      <Show when={g().progress}><section class="goal-mode-section"><h3>最新进展</h3><p>{g().progress}</p></section></Show>
      <Show when={g().improvement_mode && g().improvement_mode !== 'off'}>
        <details class="goal-mode-section">
          <summary>RSI 自我改进 · {g().rsi_mode ? rsiLabels[g().rsi_mode!] : g().improvement_mode === 'model' ? '模型规划' : '本地'}</summary>
          <Show when={g().improvement_trial} fallback={<p>尚未触发。符合条件时会核对已有进展或参考相似任务的经验。</p>}>{trial => <>
            <p>{trialSummary(trial(), g().improvement_mode)}</p>
            <For each={trial().probes}>{probe => <p>{probeNames[probe.role]}覆盖 {probe.passed} / {probe.total} 项检查</p>}</For>
            <p>目标是否完成仍由原验收流程判断。</p>
          </>}</Show>
        </details>
      </Show>
      <Show when={g().next_step}><section class="goal-mode-section"><h3>下一步</h3><p>{g().next_step}</p></section></Show>
      <Show when={!checking() && g().reason && g().reason !== goalControlNotice(g(), now()) && !['waiting_data','waiting_external'].includes(g().status)}><p class="goal-mode-notice">{g().reason}</p></Show>
      <section class="goal-mode-section"><h3>完成条件</h3><p class="whitespace-pre-wrap">{g().criteria}</p></section>
      <details class="goal-mode-section"><summary>时间与作业记录</summary><p class="mt-2">
        {g().review_wait_started_at == null && g().mcp_wait_started_at == null && g().data_wait_started_at == null ? `时间上限：${new Date(g().deadline * 1000).toLocaleString()}` : `剩余执行时间：${minutesLeft(g())} 分钟（等待期间不计时）`}
      </p><p class="goal-mode-intro">{externalRuntimeNotice(g().external_runtime)}</p></details>
      <Show when={g().auto_approve_reviews}><p class="goal-mode-intro">自动审核已用 {g().auto_approved_review_ids ? g().auto_approved_review_ids!.length : '未记录'} / {g().max_auto_computations ?? '未记录'}。达到上限后新计算转人工审核，不代表取消已有作业或禁止所有人工授权提交。</p></Show>
      <Show when={active() && !confirm()}><button type="button" disabled={busy()} onClick={() => setConfirm('stop')} class="goal-danger rounded border px-3 py-1">停止目标</button></Show>
    </div>;
    }}</Show>
    <Show when={!editing() && goal()}><p class="goal-mode-intro mt-4">返回聊天不会改变目标状态。</p></Show>
    <Show when={error()}><p role="alert" class="mt-2 text-[#ffb3ad]">{error()}</p></Show>
    <Show when={discard()}>{pending =>
      <ResearchDialog title="实验草稿尚未保存" portal={false} onClose={() => setDiscard(undefined)}>
        <p>离开会丢失这次填写的内容。已经保存的记录不受影响。</p>
        <div class="goal-actions mt-4">
          <button type="button" class="btn-primary" onClick={() => setDiscard(undefined)}>继续填写</button>
          <button type="button" class="goal-danger" onClick={() => pending().leave()}>放弃草稿并离开</button>
        </div>
      </ResearchDialog>
    }</Show>
  </ResearchDialog></div></Portal></Show></>;
}
