import {sourceVersion} from '../api/researchDecision';
import {For, Show, createSignal, onCleanup, onMount} from 'solid-js';
import ResearchHandoff from './ResearchHandoff';
import ResearchDiscovery from './ResearchDiscovery';
import ResearchHistory from './ResearchHistory';
import ResearchFollowup from './ResearchFollowup';
import ResearchProvenance from './ResearchProvenance';
import ResearchMethods from './ResearchMethods';
import ResearchMethodReview from './ResearchMethodReview';
import {ExecutionCard} from './ResearchExecution';
import {updateResearchExperiment, getResearchContinuation, listResearchHypotheses, listResearchExperiments,
  type ResearchContinuation, type ResearchExperiment, type ResearchHypothesis} from '../api/research';
import {readResearch,postResearch,projectPath,localTime,modelAvailability,researchWriter,listenResearchChanges,explain, type ProjectBudget, type Page} from '../api/researchControl';
import {checks, phases, roles, needs, reviewLabels, textValue, type ResearchQuestion, type RouteDecision, type QuestionDetails,
  type PlanView,type DecisionInput, type Evaluation, type Analysis} from '../api/researchDecision';
import {frequencies} from '../utils/researchBudget';
import {LimitFeedback} from './ResearchUsage';
import {ReadingPage} from './ResearchReadings';
import {composerIdentity} from '../stores/composer';
import ResearchQuestionForm from './ResearchQuestionForm';
import ResearchPlanForm, {PlanSummary} from './ResearchPlanForm';
import {ResearchMaterialForm} from './ResearchMaterialForm';
import type {LiveGoal} from '../utils/researchSources';
import {Judgment} from './ResearchJudgment';
import './ResearchControls.css';

type Section = 'question'|'experiment'|'history';
type Editor = 'track'|'edit'|'plan'|'input'|'correct'|'withdraw'|'snooze'|'stop'|'resolve'|'end';
type Props = {researchId:string;onExplore?:(tab:'hypotheses'|'experiments')=>void;workspaceId?:string;mode?:string;readOnly?:boolean;live?:LiveGoal;
  onMode?:(mode:string)=>void; onChanged?:(value:ResearchContinuation|null)=>void; initialQuestion?:string; initialDecision?:string; compact?:boolean};

function pages<T>(get:(cursor:number)=>Promise<Page<T>>) {
  const [items,setItems] = createSignal<T[]>([]);
  const [next,setNext] = createSignal<number|null>(null);
  const load = async (cursor=0) => {
    const page = await get(cursor);
    setItems(prev=>cursor ? [...prev,...page.items] : page.items);
    setNext(page.next_cursor);
  };
  return {items,next,load,more:()=>load(next()||0)};
}

export default function ResearchDecisionPanel(props:Props) {
  return <Show keyed when={JSON.stringify([composerIdentity(),props.workspaceId,props.researchId,props.live?.goal.id,props.initialQuestion,props.initialDecision])}>
    {_key=><Panel {...props}/>}
  </Show>;
}
function Panel(props:Props) {
  const path = projectPath(props.researchId), ws = props.workspaceId;
  const identity = composerIdentity();
  const client = researchWriter(ws);
  const write = <T,>(endpoint:string,data:object,revision:number)=>client<T>(path+endpoint,data,revision);
  const read = <T,>(url:string,query:Record<string,number|string>={})=>readResearch<T>(path+url,ws,query);
  const [section,setSection] = createSignal<Section>(props.initialDecision ? 'history' : props.live?.goal.experiment ? 'experiment':'question');
  const [mode,setMode] = createSignal(props.mode || 'off');
  const [editor,setEditor] = createSignal<Editor>();
  const [loading,setLoading] = createSignal(true), [busy,setBusy] = createSignal(false);
  const [error,setError] = createSignal(''), [feedback,setFeedback] = createSignal('');
  const [questionsId,setQuestionsId] = createSignal(props.initialQuestion || '');
  const [detail,setDetail] = createSignal<QuestionDetails>();
  const [plan,setPlan] = createSignal<PlanView>({plan:null,revision:0});
  const [handoff,setHandoff]=createSignal(false);
  const [discovery,setDiscovery]=createSignal(false);
  const [methods,setMethods]=createSignal(false);
  const [execution,setExecution]=createSignal(false);
  const [previousPlan,setPreviousPlan] = createSignal<PlanView>();
  const [policy,setPolicy] = createSignal<ResearchContinuation|null>(null);
  const [experiments,setExperiments] = createSignal<ResearchExperiment[]>([]);
  const [hypotheses,setHypotheses] = createSignal<ResearchHypothesis[]>([]);
  const [focusedInput,setFocusedInput] = createSignal<DecisionInput>();
  const [chosen,setChosen] = createSignal<string[]>([]);
  const [evaluation,setEvaluation] = createSignal<Evaluation>();
  const [judgment,setJudgment] = createSignal<RouteDecision>();
  const [replay,setReplay] = createSignal('');
  const [original,setOriginal] = createSignal<DecisionInput>();
  const [selectedExperiment,setSelectedExperiment] = createSignal(props.live?.goal.experiment?.experiment_id || '');
  let disposed = false;
  onCleanup(()=>{disposed=true;});
  const active = () => !disposed && identity===composerIdentity();
  const editable = () => mode()==='suggest' && !props.readOnly;
  const questions = pages<ResearchQuestion>(cursor=>read('/questions',{cursor}));
  const decisions = pages<RouteDecision>(cursor=>read('/route-decisions',{cursor}));
  const materials = pages<DecisionInput>(cursor=>read('/decision-inputs',{cursor}));
  const [budget,setBudget] = createSignal<ProjectBudget|null>();
  let request = 0;
  const analysisPage = async (cursor:number) => {
    const seq=cursor ? 0 : ++request;
    const page=await read<Page<Analysis> & {budget?:ProjectBudget}>('/analyses',{cursor});
    if (seq && seq===request && active()) setBudget(page.budget);
    return page;
  };
  const analyses = pages<Analysis>(analysisPage);
  const question = () => detail()?.question;
  const [planQuestions,setPlanQuestions]=createSignal<ResearchQuestion[]>([]);
  const openPlan = () => void run(async()=>{
    const options=new Map(questions.items().map(q=>[q.question_id,q]));
    const current=question(), linked=plan().plan?.question_id;
    if (current) options.set(current.question_id,current);
    if (linked && !options.has(linked)) {
      const saved=await read<QuestionDetails>('/questions/'+encodeURIComponent(linked));
      options.set(linked,saved.question);
    }
    if (active()) {setPlanQuestions(Array.from(options.values()));edit('plan');}
  });
  const experiment = () => experiments().find(e=>e.experiment_id===selectedExperiment());
  const isPlan = () => !!plan().plan && plan().plan?.experiment_id===selectedExperiment();
  const isQuestion = () => section()==='question';
  const choose = (keys:string[])=>{setChosen(keys);setEvaluation();};
  const shownMaterials = () => materials.items().filter(m=>isQuestion() ? m.question_id===questionsId() :
    m.experiment_id===selectedExperiment() || ['baseline','independent'].includes(m.role));
  const initialManual = () => {
    const q=question(), d=judgment();
    return isQuestion() && !props.compact && !detail()?.followup && !detail()?.question_offer && editable() && q?.tracking_state==='tracking' && q.revisit_when.type==='manual'
      && !q.revisit_when.review_at && !q.missing_info && d?.question_id===q.question_id
      && d.decision_id===detail()?.decision?.decision_id && !d.review && !d.superseded_by
      && d.quality==='insufficient' && d.action==='REQUEST_INPUT' && !d.input_ids.length
      && !detail()?.method_events.length && !shownMaterials().length && !materials.next();
  };
  const run = async (fn:()=>Promise<void>)=>{
    if (busy() || !active()) return;
    setBusy(true);setError('');setFeedback('');
    try {await fn();}
    catch(err) { if (active()) setError(explain(err)); }
    finally {if (active()) {setBusy(false);setLoading(false);}}
  };
  const edit = (key?:Editor) => {setError('');setFeedback('');setEditor(key);};
  const clear = () => {setFocusedInput();setJudgment();setReplay('');setPreviousPlan();choose([]);edit();};
  const showDecision = async (key:string) => {
    const d = await read<RouteDecision>('/route-decisions/'+encodeURIComponent(key));
    setJudgment(d);setReplay('');setEvaluation();
  };
  let refreshId=0, questionLoad=0;
  const showQuestion = async (id:string) => {
    const serial=++questionLoad;
    ++refreshId;
    const info = id ? await read<QuestionDetails>('/questions/'+encodeURIComponent(id)) : undefined;
    if(!active() || serial!==questionLoad) return;
    setQuestionsId(id);setDetail(info);
    if (isQuestion()) {setJudgment(info?.decision || undefined);setReplay('');}
  };
  const refreshFollowup=async()=>{
    const id=questionsId();
    if (!id || !active() || !isQuestion() || editor() || busy() || !detail())return;
    const serial=++refreshId, previous=detail();
    try {
      const info=await read<QuestionDetails>('/questions/'+encodeURIComponent(id));
      if(serial!==refreshId || !active() || !isQuestion() || busy() || editor() || previous!==detail())return;
      setDetail(info);
      if(judgment()?.decision_id===previous?.decision?.decision_id)setJudgment(info.decision || undefined);
    }catch(err){
      if(!active() || serial!==refreshId || busy() || previous!==detail())return;
      setError(explain(err));
      if([401,403,404,410].includes(Number((err as {status?:number})?.status))){
        setDetail();setJudgment();setFocusedInput();
      }
    }
  };
  const followupSubmit=(endpoint:string,body:object,revision:number)=>void run(async()=>{
    const id=questionsId();
    try {await write(endpoint,body,revision);}
    finally {if(active() && isQuestion() && id===questionsId())await showQuestion(id);}
  });
  const showInput = (id:string) => void run(async()=>{
    const item = await read<DecisionInput>('/decision-inputs/'+encodeURIComponent(id));
    setFocusedInput(item);
  });
  const load = async (initial=false) => {
    const state = await getResearchContinuation(props.researchId,ws);
    if (!active()) return;
    setPolicy(state.continuation);
    setExecution(!!state.capabilities?.consent_workflow);
    setMethods(!!state.capabilities?.research_methods);
    setHandoff(!!state.capabilities?.research_handoff);
    setDiscovery(!!state.capabilities?.research_discovery);
    const level = state.capabilities?.decision_mode || props.mode || 'off';
    setMode(level);
    props.onMode?.(level);
    if (level==='off') {clear();setDetail();return;}
    if(props.compact) {
      await showQuestion(props.initialQuestion||'');
      return;
    }
    const [p,ex,hs] = await Promise.all([
      read<PlanView>('/research-plans'),listResearchExperiments(props.researchId,ws),
      listResearchHypotheses(props.researchId,ws),questions.load(),decisions.load(),materials.load(),analyses.load(),
    ]);
    if (!active()) return;
    setPlan(p);setExperiments(ex.experiments);setHypotheses(hs.hypotheses);
    const eid = selectedExperiment() || p.plan?.experiment_id || ex.experiments[0]?.experiment_id || '';
    setSelectedExperiment(eid);
    const qid = questionsId() || p.plan?.question_id || questions.items()[0]?.question_id || '';
    await showQuestion(qid);
    if (initial && props.initialDecision) await showDecision(props.initialDecision);
    else if (section()==='experiment' && isPlan() && state.continuation?.current_decision_id)
      await showDecision(state.continuation.current_decision_id);
    if (!initial && active()) props.onChanged?.(state.continuation);
  };
  onMount(()=>{
    void run(()=>load(true));
    onCleanup(listenResearchChanges(kind=>{
      if (kind==='suggestions' && active()) void run(()=>load(true));
      if(kind==='autonomy' && active()){
        ++questionLoad;
        ++refreshId;
        // Invalidate the old grant before awaiting a new network response, including
        // while the editor is open. Leave the editor, focus and unsent draft intact.
        setDetail(d=>d && ({...d, inquiry:undefined, followup:undefined, follow_preview:undefined,
          question_offer:undefined, file_options:undefined, can_propose:undefined, method_preview:undefined}));
      }
      if (['record','autonomy','execution'].includes(kind))void refreshFollowup();
      if (kind==='autonomy' && active() && mode()!=='off') {
        setBudget(null);
        void analysisPage(0).catch(()=>{ /* A status refresh must not replace an open editor. */ });
      }
    }));
  });
  const updated = async (message:string,decisionId='') => {
    clear();
    try {
      await load();
      if (decisionId) await showDecision(decisionId);
    } catch(err) {setError('已保存，但刷新失败。'+explain(err));}
    setFeedback(message);
  };
  const questionPath = () => '/questions/'+encodeURIComponent(questionsId())+'/actions';
  const questionAction = (action:string,extra:object={}) => void run(async()=>{
    const result = await write<{decision?:RouteDecision}>(questionPath(),{action,...extra},question()!.revision);
    await updated(action==='stop'?'已停止跟踪，未停止实验。':action==='recheck'?'已按现有材料复查。':'问题记录已更新。',result.decision?.decision_id);
  });
  const saveQuestion = (data:object) => {
    if (editor()==='edit') return questionAction('edit',{question:data});
    void run(async()=>{
      const result = await write<QuestionDetails>('/questions',data,0);
      setQuestionsId(result.question.question_id);
      await updated('已开始跟踪，无需先创建实验。');
    });
  };
  const changeSection = (s:Section) => void run(async()=>{
    clear();setSection(s);
    if (s==='question') await showQuestion(questionsId());
    if (s==='experiment' && isPlan() && policy()?.current_decision_id) await showDecision(policy()!.current_decision_id!);
  });
  const changeExperiment = (id:string) => void run(async()=>{
    clear();setSelectedExperiment(id);
    if (isPlan() && policy()?.current_decision_id) await showDecision(policy()!.current_decision_id!);
  });
  const saveInput = (data:object) => void run(async()=>{
    const q = isQuestion() ? question() : undefined;
    const result = await write<{duplicate:boolean;invalidated:string[];decision?:RouteDecision}>('/decision-inputs',data,
      q?.revision ?? plan().revision);
    const message = result.duplicate?'同一原始材料已登记，未重复计入。':result.invalidated.length ?
      '原材料已变化，相关判断需要复核。':'材料已保存。';
    await updated(message,result.decision?.decision_id);
  });
  const preview = () => void run(async()=>{
    const value = await postResearch<Evaluation>(path+'/route-decisions/preview',{
      plan_revision:plan().plan_revision,input_ids:chosen()},ws);
    setJudgment();setEvaluation(value);setReplay('');
  });
  const record = () => void run(async()=>{
    const data = evaluation()!;
    const result = await write<{decision:RouteDecision}>('/route-decisions',{
      plan_revision:plan().plan_revision,input_ids:chosen(),preview_digest:data.preview_digest},data.revision);
    await updated('已保存判断，执行情况可在下方核对。',result.decision.decision_id);
  });
  const review = (action:string,reason:string) => void run(async()=>{
    const d = judgment()!;
    const result = await write<{decision:RouteDecision}>('/route-decisions/'+encodeURIComponent(d.decision_id)+'/review',
      {action,reason,input_digest:d.input_digest},d.revision);
    await updated('复核已记录，未启动实验。',result.decision.decision_id);
  });
  const freeze = (ex:ResearchExperiment) => void run(async()=>{
    const original=judgment()!;
    await updateResearchExperiment(ex.experiment_id,{status:'completed',decision:ex.decision||'inconclusive',
      result_summary:ex.result_summary,workflow_run_id:''},ws);
    if (!active()) return;
    const args={plan_revision:original.plan_revision,input_ids:original.input_ids};
    const check=await postResearch<Evaluation>(path+'/route-decisions/preview',args,ws);
    if (!active()) return;
    const saved=await write<{decision:RouteDecision}>('/route-decisions',{...args,preview_digest:check.preview_digest},check.revision);
    await updated('原实验已冻结，请核对本次复核范围。',saved.decision.decision_id);
  });
  const control = (action:string) => void run(async()=>{
    await write('/continuation/'+action,{generation:policy()?.generation},policy()!.revision!);
    await updated('已更新计划状态。');
  });
  const addMaterial = () => {setOriginal();edit('input');};
  const inspect = (id:string) => void run(()=>showDecision(id));
  const inspectMaterial = (item:DecisionInput,action:'correct'|'withdraw') => {
    setOriginal(item);edit(action);
  };
  const anyMore = (p:{next:()=>number|null;more:()=>Promise<void>},label:string) =>
    <Show when={p.next()}><button type="button" disabled={busy()} onClick={()=>void run(p.more)}>加载更多{label}</button></Show>;
  return <section class="rd rd-work" aria-label="科研决策" aria-busy={busy()}>
    <Show when={!props.compact && (!props.onExplore || !editor())}>
      <div class="rd-line rd-toolbar">
        <Show when={props.onExplore} fallback={<h2>问题与判断</h2>}>{navigate=>
          <nav class="rd-actions" aria-label="课题操作">
            <button type="button" disabled={busy()} onClick={()=>navigate()('hypotheses')}>研究假说</button>
            <button type="button" disabled={busy()} onClick={()=>navigate()('experiments')}>实验与分支</button>
          </nav>}
        </Show>
        <div class="rd-actions">
          <button type="button" aria-label="刷新研究记录" disabled={busy()||!!editor()} onClick={()=>void run(async()=>{clear();await load();})}>{props.onExplore?'刷新':'刷新研究记录'}</button>
          <button type="button" onClick={()=>window.dispatchEvent(new Event('tcode:open-research-settings'))}>自主研究设置</button>
        </div>
      </div>
    </Show>
    <Show when={error()}><p class="rd-error" role="alert">{error()}</p></Show>
    <Show when={feedback()}><p class="rd-result" role="status">{feedback()}</p></Show>
    <Show when={loading()}><p>正在核对课题版本…</p></Show>
    <Show when={!loading() && mode()==='off'}><p>科研建议未开启。可在自主研究设置中查看站点能力。</p></Show>
    <Show when={!loading() && mode()!=='off'}>
      <Show when={budget()}>{data=><div aria-label="本课题后台研究">
        <Show when={!data().blocked} fallback={<p class="rd-warn">{explain(data().blocked)}</p>}>
          <p>后台研究 · {data().paused?'已暂停':frequencies[data().frequency!]} · {
            modelAvailability(data().next_check,data().server_time,data().timezone)}</p>
          <Show when={data().remaining}>{left=><small>今日还可用 {left().rounds} 轮、{left().requests} 次请求、{left().tokens} token，受账号和课题共同限制。</small>}</Show>
          <LimitFeedback item={data().last_limit || null} currency={data().currency} zone={data().timezone}/>
        </Show>
      </div>}</Show>
      <Show when={!props.compact && editable() && !editor() && !props.initialDecision && !props.live}>
        <ResearchHistory project={props.researchId} ws={ws}
          onBudget={data=>{if(active()){++request;setBudget(data);}}}
          onTracked={qid=>void run(async()=>{setSection('question');setQuestionsId(qid);await load();})}/>
      </Show>
      <Show when={!props.compact}><nav class="rd-actions rd-tabs" aria-label="研究记录">
        <For each={(['question','experiment','history'] as const)}>{key=>
          <button type="button" disabled={busy()||!!editor()} aria-pressed={section()===key} onClick={()=>changeSection(key)}>
            {{question:'问题跟踪',experiment:'实验计划',history:'判断历史'}[key]}</button>}</For>
      </nav></Show>
      <Show when={mode()==='shadow'}><p>当前服务只允许策略对照。</p></Show>
      <Show when={isQuestion()}>
        <Show when={!props.compact}>
        <Show when={editor()!=='track' && questions.items().length > 0} fallback={
          <Show when={editable() && !editor()}><button type="button" class="rd-primary" disabled={busy()} onClick={()=>edit('track')}>跟踪新问题</button></Show>
        }><div class="rd-line">
          <Show when={questions.items().length>1 || questions.next() || !question() || questions.items()[0]?.question_id!==questionsId()}
            fallback={<h3>{question()?.text}</h3>}>
          <label>跟踪的问题<select value={questionsId()} disabled={busy() || !!editor()} onChange={e=>{
            const key=e.currentTarget.value;void run(async()=>{clear();await showQuestion(key);});
          }}>
            <option value="">选择问题</option>
            <Show when={question() && !questions.items().some(q=>q.question_id===questionsId())}>
              <option value={questionsId()}>{question()?.text}</option>
            </Show>
            <For each={questions.items()}>{q=><option value={q.question_id} selected={q.question_id===questionsId()}>{q.text}（{phases[q.tracking_state]}）</option>}</For>
          </select></label></Show>
          {anyMore(questions,'问题')}
          <Show when={editable() && !editor()}><button type="button" disabled={busy()} onClick={()=>edit('track')}>跟踪新问题</button></Show>
        </div></Show>
        <Show when={!questions.items().length && !editor()}><p>从一个待判断的问题开始。没有实验也可以登记已有线索和复查条件。</p></Show>
        <Show when={editor()==='track' || editor()==='edit'}>
          <ResearchQuestionForm original={editor()==='edit'?question():undefined} busy={busy()} submit={saveQuestion} cancel={()=>edit()}
            objective={props.live?.goal.objective}
            sources={[
              ...hypotheses().map(h=>({id:h.hypothesis_id,label:'假说 · '+h.statement,question:h.statement})),
              ...experiments().map(e=>({id:e.experiment_id,label:'实验 · '+e.title,question:e.reason || e.title})),
              ...materials.items().filter(m=>!m.stale && m.source_type!=='withdraw')
                .map(m=>({id:m.input_id,label:m.source+'（'+sourceVersion(m.source_version)+'）'})),
            ]}/>
        </Show>
        </Show>
        <Show when={question() && !['track','edit'].includes(editor()||'')}>
          <Show when={questions.items().length>1 || questions.next() || questions.items()[0]?.question_id!==questionsId()}>
            <h3>{question()!.text}</h3>
          </Show>
          <Show when={!['核对现有材料能否回答这个问题','核对可用于回答这个问题的材料'].includes(question()!.purpose)}><p>{question()!.purpose}</p></Show>
          <Show when={!detail()?.followup || question()!.snoozed_until || question()!.revisit_when.review_at}>
          <p>{phases[question()!.tracking_state]} · 版本 {question()!.revision} · {checks[question()!.revisit_when.type]}
            {question()!.snoozed_until && '，暂缓至 '+localTime(question()!.snoozed_until)}
            {question()!.revisit_when.review_at && '，计划复查 '+localTime(question()!.revisit_when.review_at)}</p>
          </Show>
          <Show when={!editor() && (detail()?.followup || detail()?.follow_preview || detail()?.question_offer)}>
            <ResearchFollowup detail={detail()!} project={props.researchId} ws={ws} disabled={busy()}
              editable={editable()} action={questionAction} submit={followupSubmit} refresh={()=>void refreshFollowup()}/>
          </Show>
          <Show when={editable() && !editor()}>
            <div class="rd-actions">
              <Show when={['tracking','snoozed'].includes(question()!.tracking_state)} fallback={
                <button type="button" disabled={busy()} onClick={()=>questionAction('reopen')}>重新跟踪</button>}>
                <Show when={!detail()?.followup}>
                <Show when={initialManual()} fallback={<button type="button" class="rd-primary" disabled={busy()} onClick={()=>questionAction('recheck')}>复查问题</button>}>
                  <button type="button" class="rd-primary" disabled={busy()} onClick={addMaterial}>添加材料</button>
                </Show>
                </Show>
                <Show when={question()!.tracking_state==='tracking'} fallback={
                  <button type="button" disabled={busy()} onClick={()=>questionAction('resume')}>恢复跟踪</button>}>
                  <button type="button" disabled={busy()} onClick={()=>edit('snooze')}>暂缓跟踪</button>
                </Show>
                <button type="button" disabled={busy()} onClick={()=>edit('stop')}>停止跟踪</button>
                <Show when={!props.compact}><details class="rd-more"><summary>更多操作</summary><div class="rd-actions">
                  <Show when={initialManual()}><button type="button" disabled={busy()} onClick={()=>questionAction('recheck')}>复查问题</button></Show>
                  <button type="button" disabled={busy()} onClick={()=>edit('edit')}>修订条件</button>
                  <button type="button" disabled={busy()} onClick={()=>edit('resolve')}>标记解决</button>
                </div></details></Show>
                <Show when={!detail()?.followup}><small>{initialManual() ? '有新线索时记一个数或一句话即可。' : '手动复查仅核对现有材料，不调用模型。'}</small></Show>
              </Show>
            </div>
          </Show>
          <Show when={editor()==='snooze'}>
            <form class="rd-confirm" onSubmit={e=>{e.preventDefault();const value=textValue(new FormData(e.currentTarget),'until');
              questionAction('snooze',{until:new Date(value).toISOString()});}}>
              <button type="button" disabled={busy()} onClick={()=>questionAction('snooze',{until:new Date(Date.now()+86400000).toISOString()})}>暂缓一天</button>
              <label>暂缓到（本地时间）<input type="datetime-local" name="until" required/></label>
              <button type="submit" disabled={busy()}>确认暂缓</button><button type="button" onClick={()=>edit()}>取消</button>
            </form>
          </Show>
          <Show when={editor()==='stop' || editor()==='resolve'}><div class="rd-confirm">
            <p>不再跟踪该问题，保留判断历史。正在进行的实验仍按原设置运行。</p>
            <button type="button" disabled={busy()} onClick={()=>questionAction(editor()!)}>{editor()==='stop'?'确认停止跟踪':'确认已解决'}</button>
            <button type="button" onClick={()=>edit()}>取消</button></div></Show>
          <details hidden={!!editor()}><summary>问题原版和历次修订</summary>
            <For each={detail()?.versions}>{q=><div class="rd-entry">
              <strong>版本 {q.revision} · {q.text}</strong><p>{q.purpose} {q.missing_info}</p>
              <p>{checks[q.revisit_when.type]} {needs[q.revisit_when.field] || q.revisit_when.field} {q.revisit_when.description} {phases[q.tracking_state]}</p>
              <Show when={q.revisit_when.comparison}>{plan=><>
                <p>单次检查额度 {plan().budget}</p>
                <For each={plan().worlds}>{(w,i)=><p>解释 {i()+1} · {w.explanation || w.id} → {w.action}
                  {w.forecast && '，后续预测为「'+w.forecast+'」'}</p>}</For>
                <For each={plan().choices}>{c=><p>{c.key} · 成本 {c.cost}{!c.available && ' · 不可用'}<br/>
                  {plan().worlds.map(w=>(w.explanation || w.id)+' 预测为'+
                    (typeof c.predictions[w.id]==='string' ? c.predictions[w.id] : '未知')).join('，')}
                </p>}</For>
              </>}</Show>
              <Show when={q.revisit_when.type==='paired_count'}><p>{q.revisit_when.sample_id}，标签版本 {q.revisit_when.label_version}，门槛 {q.revisit_when.threshold}。
                {q.revisit_when.groups.map(g=>g.group+' 组 '+g.n+' 个，A 对 '+g.a+' 个，B 对 '+g.b+' 个').join('。')}</p></Show>
              <small>{localTime(q.created_at)} {q.origin_refs.join('、')}</small>
            </div>}</For>
          </details>
        </Show>
      </Show>
      <Show when={section()==='experiment'}>
        <div class="rd-line">
          <label>关联实验<select value={selectedExperiment()} disabled={busy()||!!editor()} onChange={e=>changeExperiment(e.currentTarget.value)}>
            <option value="">选择实验</option>
            <For each={experiments()}>{ex=><option value={ex.experiment_id} selected={ex.experiment_id===selectedExperiment()}>{ex.title}</option>}</For>
          </select></label>
          <Show when={!props.readOnly && !editor()}><button type="button" class="rd-primary" disabled={busy()||!experiment()}
            onClick={openPlan}>{plan().plan?'修订计划':'登记计划'}</button></Show>
        </div>
        <Show when={!experiments().length}><p>还没有实验。可以先跟踪问题，或在实验页创建实验后登记计划。</p></Show>
        <Show when={editor()==='plan'}>
          <ResearchPlanForm path={path} ws={ws} mode={mode()} current={plan()} experiment={experiment()!} hypotheses={hypotheses()}
            live={props.live} materials={materials.items()}
            questions={planQuestions()} onSaved={()=>void run(async()=>{setSelectedExperiment('');await updated('已确认计划，未启动实验。');})} onCancel={()=>edit()}/>
        </Show>
        <Show when={plan().plan && editor()!=='plan'}>
          <PlanSummary plan={plan().plan!} version={plan().plan_revision}/>
          <Show keyed when={methods() && isPlan() && plan().plan_revision}>{rev=>
            <ResearchMethods path={path} ws={ws} plan={plan().plan!} revision={rev} editable={editable() && !editor()}
              busy={busy()} materials={materials.items().filter(m=>m.experiment_id===selectedExperiment())} hypotheses={hypotheses()}/>
          }</Show>
          <Show when={!isPlan()}><button type="button" disabled={busy()||!!editor()} onClick={()=>changeExperiment(plan().plan!.experiment_id)}>切到计划中的实验</button></Show>
          <Show when={(plan().plan_revision||0)>1}>
            <details><summary>查阅旧计划</summary>
              <form class="rd-actions" onSubmit={e=>{e.preventDefault();const revision=Number(textValue(new FormData(e.currentTarget),'revision'));
                void run(async()=>{setPreviousPlan(await read<PlanView>('/research-plans',{revision}));});}}>
                <label>原版本<input type="number" name="revision" required min={1} max={plan().plan_revision!-1} value={plan().plan_revision!-1}/></label>
                <button type="submit" disabled={busy()}>查阅</button></form>
              <Show when={previousPlan()?.plan}><PlanSummary plan={previousPlan()!.plan!} version={previousPlan()!.plan_revision}/></Show>
            </details>
          </Show>
          <Show when={policy()}>{item=><>
            <p>当前状态 · {phases[item().phase||''] || item().phase}。已使用 {item().runs_started} / {item().max_runs} 次运行。在途 {item().active_runs ?? '待核实'}。</p>
            <Show when={editable() && !editor()}><div class="rd-actions">
              <Show when={item().status!=='stopped'}>
                <Show when={item().phase==='user_paused'} fallback={<button type="button" disabled={busy()} onClick={()=>control('pause')}>暂停计划</button>}>
                  <button type="button" disabled={busy()} onClick={()=>control('resume')}>恢复建议</button>
                </Show>
                <button type="button" disabled={busy()} onClick={()=>edit('end')}>停止计划</button>
              </Show>
              <button type="button" disabled={busy()} onClick={()=>control('reconcile')}>核对在途与用量</button>
            </div></Show>
            <Show when={editor()==='end'}><div class="rd-confirm"><p>停止本计划，保留已受理的运行与历史用量。</p>
              <button type="button" disabled={busy()} onClick={()=>control('stop')}>确认停止计划</button>
              <button type="button" onClick={()=>edit()}>取消</button></div></Show>
          </>}</Show>
        </Show>
      </Show>
      <Show when={judgment() && !editor() && !initialManual() && !(isQuestion() && detail()?.followup &&
        (judgment()?.reason_codes?.includes('follow_review') || (judgment()?.action==='REQUEST_INPUT' && !judgment()?.input_ids?.length)))?judgment()?.decision_id:''} keyed>{key=>
        <Judgment value={judgment()!} busy={busy()} replay={replay()}
          foldReview={execution() && !!experiments().find(e=>e.experiment_id===judgment()?.experiment_id)?.frozen_at &&
            ['CONCLUDE','BRANCH'].includes(judgment()!.action) && !judgment()!.required_information} waiting={isQuestion()?question()?.missing_info:undefined}
          onInput={showInput} onPrevious={inspect} onReview={editable()?review:undefined}
          onReplay={()=>void run(async()=>{setReplay((await read<{status:string}>('/route-decisions/'+encodeURIComponent(key)+'/replay')).status);})}/>
      }</Show>
      <Show keyed when={execution() && editable() && !!judgment()?.plan_revision && !editor() &&
        ['CONCLUDE','BRANCH'].includes(judgment()!.action) && judgment()!.quality==='usable' &&
        !judgment()!.required_information && judgment()?.decision_id}>{key=>
        <ExecutionCard project={props.researchId} ws={ws} decision={key} disabled={busy()} openInput={showInput}
          experiment={experiments().find(e=>e.experiment_id===judgment()?.experiment_id)} freeze={freeze}
          explore={props.onExplore?()=>props.onExplore!('experiments'):undefined}
          changed={()=>void run(async()=>{await load();await showDecision(key);})}/>
      }</Show>
      <Show when={section()==='history'}>
        <Show when={handoff()}><ResearchHandoff path={path} ws={ws} readOnly={props.readOnly}
          questions={questions.items()} experiments={experiments()}/></Show>
        <p>选择一项记录，查看当时使用的材料、方法和复核意见。</p>
        <div class="rd-list rd-decisions"><For each={decisions.items()} fallback={<p>尚未保存判断。</p>}>{d=>
          <button type="button" aria-pressed={judgment()?.decision_id===d.decision_id} disabled={busy()} onClick={()=>inspect(d.decision_id)}>
            <span>{d.review ? '复核 · '+reviewLabels[d.review.action] : d.action_label} · {d.summary}</span><small>{localTime(d.created_at)}</small></button>}</For></div>
        {anyMore(decisions,'判断')}
      </Show>
      <Show when={!props.compact && isQuestion() && question() && !editor() && !initialManual()}>
        <Show keyed when={discovery() && questionsId()}>{qid=>
          <ResearchDiscovery qid={qid} path={path} ws={ws} editable={editable() && !busy()}
            tracking={question()?.tracking_state==='tracking'} proposed={detail()?.proposed||0}
            version={[question()?.revision,detail()?.proposed,judgment()?.decision_id].join('/')}
            autoOpen={props.initialQuestion===qid} show={showInput}
            open={id=>void run(async()=>{setQuestionsId(id);await updated('已打开跟踪问题，未启动实验。');})}/>
        }</Show>
        <Show keyed when={questionsId()}>{qid=>
          <ResearchMethodReview qid={qid} path={path} ws={ws} detail={detail()!} allow={methods()}
            editable={editable() && judgment()?.question_id===qid && !busy()} tracking={question()?.tracking_state==='tracking'}
            note={(stage,note)=>questionAction(stage,{note,decision_id:judgment()!.decision_id})}
            refresh={()=>void run(()=>showQuestion(qid))}/>
        }</Show>
      </Show>
      <Show when={!props.compact && section()!=='history' && (!initialManual() || editor()) && (isQuestion() ? !!question() : !!experiment()) &&
          (!editor() || ['input','correct','withdraw'].includes(editor()!))}>
        <section class="rd-section">
          <Show when={!editor()}><div class="rd-line"><h3>材料与来源</h3>
            <Show when={editable()}>
              <button type="button" disabled={busy()} onClick={addMaterial}>添加材料</button>
            </Show>
          </div></Show>
          <Show when={editor()==='input'||editor()==='correct'}>
            <ResearchMaterialForm question={isQuestion()?question():undefined} experiment={isQuestion()?undefined:experiment()}
              suggestedCheck={isQuestion()?detail()?.decision?.required_information:undefined}
              live={props.live} plan={plan().plan} materials={materials.items()} original={original()} busy={busy()}
              onSave={saveInput} onCancel={()=>edit()}/>
          </Show>
          <Show when={editor()==='withdraw'}><form class="rd-confirm" onSubmit={e=>{
            e.preventDefault(); const item = original()!;
            saveInput({kind:'withdraw',source:'withdraw-'+item.input_id,supersedes_id:item.input_id,
              question_id:item.question_id,experiment_id:item.experiment_id,reason:textValue(new FormData(e.currentTarget),'reason')});
          }}><p>撤回“{original()?.source}”会使依赖它的判断转为待复核，保留原始历史。</p>
            <label>撤回原因<select name="reason">
              <option>来源撤回</option><option>重复记录</option><option>测量有误</option><option>材料归属有误</option>
            </select></label>
            <button type="submit" disabled={busy()}>确认撤回</button><button type="button" onClick={()=>edit()}>取消</button></form>
          </Show>
          <Show when={!editor()}>
            <For each={shownMaterials()} fallback={<p>还没有材料。可以先记录已有事实，确认计划后再补充读数。</p>}>{m=>
              <div class="rd-entry rd-line">
                <div><strong>{m.source_type==='withdraw'?'已撤回一份材料':m.source+'（'+sourceVersion(m.source_version)+'）'}</strong>
                  <p>{m.source_type==='withdraw'?'撤回记录':m.stale?'已失效':m.batch ?
                    (roles[m.role]+' · '+m.batch.metric+' · '+m.batch.count+' 个读数') :
                    (isQuestion() && question()?.revisit_when.comparison && m.field) || needs[m.field] || m.field || (m.count!=null ? '配对计数 '+m.count : '引用')}
                    {m.reason && ' · '+m.reason}</p></div>
                <div class="rd-actions">
                  <Show when={!isQuestion() && isPlan() && editable() && !!m.batch && !m.stale}>
                    <label class="rd-check"><input type="checkbox" checked={chosen().includes(m.input_id)} disabled={busy()}
                      onChange={e=>choose(e.currentTarget.checked?[...chosen(),m.input_id]:chosen().filter(id=>id!==m.input_id))}/>用于判断</label>
                  </Show>
                  <button type="button" disabled={busy()} onClick={()=>showInput(m.input_id)}>查看原材料</button>
                </div>
              </div>}</For>
            {anyMore(materials,'材料')}
            <Show when={!isQuestion() && isPlan() && editable()}>
              <p>{chosen().length?'已选 '+chosen().length+' 份。将核对依赖基线。':'未勾选时核对本实验当前有效批次。有多个判断批次时请明确选择。'}</p>
              <button type="button" class="rd-primary" disabled={busy()} onClick={preview}>预览判断</button>
              <Show when={evaluation()}>{value=><>
                <Judgment value={value().decision} title="预览" onInput={showInput}/>
                <button type="button" disabled={busy()} class="rd-primary" onClick={record}>保存本次判断</button>
              </>}</Show>
            </Show>
          </Show>
        </section>
      </Show>
      <Show when={focusedInput() && !editor()?focusedInput():undefined}>{item=>
        <section aria-label="原材料" class="rd-confirm">
          <div class="rd-line"><strong>{item().source_type==='withdraw'?'撤回记录 · '+item().reason : item().source+' · '+sourceVersion(item().source_version)}</strong>
            <button type="button" onClick={()=>setFocusedInput()}>收起材料</button></div>
          <p>{item().value} {item().count!=null && '配对计数 '+item().count}</p>
          <Show when={item().batch}>{batch=><>
            <p>{batch().metric} · {batch().method} · {batch().conditions}</p>
            <ReadingPage values={batch().values || []} unit={batch().unit}/>
            <Show when={batch().issues?.length}><p>{batch().issues?.join('。')}</p></Show>
          </>}</Show>
          <small>{localTime(item().captured_at)}</small>
          <Show keyed when={methods() && item().source_type!=='withdraw' && item().input_id}>{_id=>
            <ResearchProvenance path={path} ws={ws} input={item()} materials={materials.items()} show={showInput}
              editable={editable() && !busy()} changed={()=>void run(()=>updated('已核对来源，请查看受影响的判断。'))}/>
          }</Show>
          <details><summary>核对材料编号</summary><code>{item().input_id}</code></details>
          <Show when={item().stale}><p class="rd-warn">该材料已有更正或撤回。</p></Show>
          <For each={item().depends}>{key=><button type="button" disabled={busy()} onClick={()=>showInput(key)}>查看引用来源</button>}</For>
          <Show when={editable() && !item().stale && item().source_type!=='withdraw' && section()!=='history' &&
            (isQuestion() ? item().question_id===questionsId() && !item().experiment_id : item().experiment_id===selectedExperiment() && !item().question_id)}>
            <div class="rd-actions">
              <Show when={item().source_type!=='goal'}><button type="button" disabled={busy()} onClick={()=>inspectMaterial(item(),'correct')}>更正材料</button></Show>
              <button type="button" disabled={busy()} onClick={()=>inspectMaterial(item(),'withdraw')}>撤回材料</button>
            </div>
          </Show>
        </section>
      }</Show>
      <Show when={analyses.items().length && !editor()}>
      <details><summary>后台分析建议（{analyses.items().length}{analyses.next()?'+':''}）</summary>
        <p>模型内容待独立核实，不能作为实测材料或审批授权。</p>
        <For each={analyses.items()}>{item=><article class="rd-entry">
          <strong>{item.status==='unverified'?'待核实':'原依据已变化'} · {item.model}</strong>
          <p>{item.summary}</p>
          <Show when={item.status==='unverified'&&item.comparison}>{comparison=>
            <details><summary>{{agreed:'与登记条件一致',insufficient:'证据不足，双方保留判断',
              truncated:'模型回复被截断',invalid:'模型格式无效',disagreed:'与登记条件有分歧'}[comparison().status]}</summary>
              <p>模型列出 · {comparison().model_rows?.join('、')??'无法核对'}
                {comparison().model_rows?.length===0?'无匹配':''}{comparison().model_status==='stop'?'，保留判断':''}</p>
              <p>本地核对 · {comparison().rule_rows.join('、')||'无匹配'}
                {comparison().rule_can_predict?'，有明确预测':'，暂不作完整预测'}</p>
              <Show when={comparison().model_status==='answer'}>
                <p>处置{comparison().action_matches?'相同':'不同'}，预测{comparison().forecast_matches?'相同':'不同'}。</p>
              </Show>
            </details>}</Show>
          <small>{localTime(item.created_at)}</small>
          <div class="rd-actions"><button type="button" disabled={busy()||!!editor()} onClick={()=>{
            setSection('history');inspect(item.decision_id);
          }}>查看关联判断</button></div>
        </article>}</For>
        {anyMore(analyses,'分析')}
      </details></Show>
    </Show>
  </section>;
}
