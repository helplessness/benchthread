import type {GoalBatch} from './goalMode';
import type {Investigation, MethodPlan, Supplement} from './researchStudy';

export type CheckPlan = {
  budget:number;
  worlds:{id:string; explanation:string; action:string; forecast:string}[];
  choices:{key:string; title:string; cost:number; available:boolean; predictions:Record<string,string|null>}[];
};
export type Recheck = {
  type: string; field: string; description: string; review_at: string;
  comparison?:CheckPlan;
  groups: {group:string; n:number; a:number; b:number}[];
  threshold: number|null; sample_id: string; label_version: string; same_samples: boolean; disjoint: boolean;
};
export type ResearchQuestion = {
  question_id:string; text:string; purpose:string; revision:number; content_revision:number;
  tracking_state:string; snoozed_until:string; missing_info:string; origin_refs:string[];
  revisit_when: Recheck; decision?: RouteDecision|null; created_at:string;
};
export type FollowPreview = {
  kind:string; waiting:string; preview_digest:string; can_judge:boolean;
  inquiry?:boolean;
  question_id?:string; existing?:boolean; exact?:boolean;
};
export type EvidenceOption = {id:string;label:string};
export type FollowUp = {
  state:string; revision:number; kind:string; original:string; waiting:string; summary?:string;
  reason?:string; previous?:string; basis?:string; checked_at?:number; change?:boolean;
  options?:EvidenceOption[]; selection_digest?:string; job_id?:string;
  forecast?:{locked_at:number;origin:number;alternatives?:{explanation:string;prediction:string}[];
    minimum_check?:string;stop_when?:string;decision_at_stake?:string;unknowns?:string[]};
  trail?:{checked_at:number;observed:NonNullable<FollowUp['observed']>;reason:string}[];
  observed?:{adjusted:number;points:number;before:[number,number];after:[number,number];
    groups:{name:string;first:[number,number];second:[number,number]}[]};
};
export type QuestionOffer = {
  analysis?:MethodPlan;analysis_digest?:string;
  kind:'question_check';question_id:string;offer_id:string;revision:number;binding:string;
  target_version:string;contract:string;
  workspace?:import('./jobs').JobWorkspace;
  state:string;reason:string;step:string;title:string;expires:number;unavailable?:boolean;
  job_state?:string;job_id?:string;accepted_id?:string;result_state?:string;
  limits:{wall_seconds:number;max_rows:number;cost_micros:number;currency:string};
  charge?:{cost_micros:number;elapsed_ms?:number;rows?:number};
  inputs:{label:string;size:number;version:string;rows?:number}[];
};
export type InquirySummary = {
  analysis?:Supplement;report_available?:boolean;investigation_version?:string;investigation_disputed?:boolean;
  revision:number; phase:string; change:string; basis:string; counter:number;
  next:string; stop_reason:string; resume_when:string; as_of:number; through:number; references:number;
};
export type InquiryStep = {
  evidence?:string;changed?:boolean;
  position:number; stage:string; created:number; unavailable?:boolean; sealed?:number;
  change?:string; next?:string; check?:string; outcomes?:[string,string][]; stop?:string;
  branches?:{id:string;explanation:string;prediction:string}[];
  relations?:{from:string;kind:string;to:string}[];
  sources?:{index:number;label:string;counter:boolean;version:string;archived:boolean}[];
  observed?:FollowUp['observed']; interpretation?:string;
  audit?:{revision:boolean;passed?:boolean;issue:string};
};
export type InquiryPage = {through:number; before:number;items:InquiryStep[];investigation?:Investigation};
export type InquirySource = {text:string;version:string;aggregate?:string;kind:string;domain:string};
export type QuestionDetails = {
  method_preview?:MethodPlan;
  inquiry?:InquirySummary;
  question:ResearchQuestion; versions:ResearchQuestion[]; decision:RouteDecision|null;
  follow_preview?:FollowPreview;followup?:FollowUp;question_offer?:QuestionOffer;
  file_options?:EvidenceOption[];can_propose?:boolean;
  proposed?:number;
  method_events:{stage:string;rules_version:string;note:string;recorded_at:string;decision_id:string}[];
};
export type Observation = {
  metric:string; unit:string; conditions:string; method:string; threshold:number;
  min_repeats:number; statistic:'mean'|'delta'; direction:'le'|'ge'; baseline_required:boolean;
};
export type ResearchPlan = {
  experiment_id:string; purpose:string; observation:Observation; hypothesis_revision:number;
  question_id:string; hypothesis:{id:string;statement:string}; alternative?:{id:string;statement:string};
  alternative_id:string; alternative_revision:number; question_revision:number;
  observations_seen?:boolean; prospective:boolean; next_check:string; stop_condition:string; step_id:string; met:string; missed:string;
  branches:{when:string;action:string;cost:string}[]; limits:{max_runs:number; max_minutes:number}; rules_version:string;
};
export type PlanView = {revision:number;plan_revision?:number;plan:ResearchPlan|null;confirmed_at?:string};
export type PlanPreview = PlanView & {plan:ResearchPlan;preview_digest:string;gaps:string[];take_over:boolean};
export type DecisionInput = {
  sample_id?:string;label_version?:string; input_id:string; experiment_id:string; question_id:string; source:string; source_type:string; role:string;
  source_version:string; stale:boolean; reason:string; field:string; value?:string; count?:number; captured_at:string;
  depends:string[]; batch?:Partial<GoalBatch> & {count:number};
};
export type RouteDecision = {
  decision_id:string; plan_revision:number; question_id:string; experiment_id?:string; revision:number;
  created_at:string; summary:string; required_information:string; scope?:string; rules_version?:string;
  quality:string; execution:string; action:string; action_label:string; input_digest:string; input_ids:string[];
  kind:string; superseded_by?:string; supersedes_id?:string; review?:{action:string;reason:string;reviewed_at:string};
  observation?:Record<string,string|number|boolean>; reason_codes?:string[];
  check_advice?:{version:string;reason:string;check:string;cost:number;used:string[];remaining:string[];forecast?:string};
  revisit_when?:Recheck[];
  previous?:{summary:string;required_information:string;action:string};
  evidence?:{source:string;source_version:string;input_id:string;role?:string}[];
  alternatives?:{action?:string;when?:string;check?:string;prediction?:string;cost?:string;rejected?:string}[];
  proposal?:{actions:{action:string;reason:string;refs:string[]}[]}; proposal_conflict?:boolean;
  model_exits?:{outlet:string;delivered:boolean;invalid:boolean;method:string}[];
};
export type Evaluation = {revision:number;preview_digest:string;decision:RouteDecision};
export type Analysis = {request_id:string;decision_id:string;question_id:string;model:string;created_at:string;
  comparison?:{status:'agreed'|'insufficient'|'truncated'|'invalid'|'disagreed';model_status:'answer'|'stop'|'invalid';
    model_rows:number[]|null;rule_rows:number[];rule_can_predict:boolean;action_matches:boolean|null;forecast_matches:boolean|null};
  summary:string;status:string;input_ids:string[]};
export const sourceVersion = (value:string)=>value==='original'?'原始批次':'版本 '+value;
export const ruleVersion = (value?:string)=>value?.replace(/^research-(\d+)$/,'规则 v$1').replace(/^minimum-discriminating-evidence\/(\d+)$/,'最小证据 v$1') || '';
export const choices: Record<string,string> = {
  VERIFY:'独立复核', BRANCH:'转向备选假说', REPLICATE:'补重复', CONTINUE:'继续检查', REQUEST_INPUT:'补充材料',
  CHECK_DATA:'核对口径', ADD_CONTROL:'补充对照', REVIEW:'人工复核', REVISE_HYPOTHESIS:'修订假说',
  CONCLUDE:'限定结论', STOP:'停止路线', CHECK_STATUS:'核查运行', WAIT_EXISTING:'等待已提交任务',
};
export const roles: Record<string,string> = {observation:'判断批次',baseline:'基线',independent:'独立复核',sampling_times:'采样时间'};
export const phases: Record<string,string> = {tracking:'跟踪中',snoozed:'已暂缓',resolved:'已解决',stopped:'已停止',
  plan_ready:'计划已确认',user_paused:'已人工暂停',user_stopped:'已停止',route_closed:'路线已关闭',waiting_input:'等待材料',
  dispatching:'已确认，准备中',executing:'运行中',waiting_goal:'等待目标交接',awaiting_approval:'待你确认',
  review_required:'等待复核',budget_exhausted:'已达上限',concluded:'已形成限定结论',reconciling:'待核对'};
export const reviewLabels: Record<string,string> = {accept:'采纳建议',reject:'不采纳',revise:'要求修订',close_route:'关闭路线'};
export const checks: Record<string,string> = {field_available:'指定字段补齐',source_changed:'来源发生变化',independent_batch:'取得独立实测批次',
  prediction_failed:'出现不符合预测的材料',paired_count:'核对配对计数',discriminate:'区分不同解释',manual:'手动复查'};
// A user-defined field may share a name with an Object property.
export const needs: Record<string,string> = Object.assign(Object.create(null),{paired_count:'同批样本上 A 错且 B 对的个数', independent_batch:'独立复核批次',
  sample_details:'逐样本明细',sample_count:'样本数',prediction_failed:'不符合预测的材料', manual:'新材料',
  baseline_missing:'相同条件下的实测基线',baseline_insufficient:'补齐基线读数',readings_missing:'补齐同一条件下的读数',
  independent_batch_missing:'独立复核批次',sampling_times_missing:'采样时段分布',evidence_invalidated:'重新核对原材料',
  sampling_distribution_required:'按时段拆分的观测分布',source_not_independent:'新的独立来源',unit_mismatch:'核对两份材料的单位',
  metric_mismatch:'同一指标的读数',conditions_mismatch:'相同实验条件下的材料',method_mismatch:'相同测量方法的数据',
  not_measurement:'实测记录',threshold_mismatch:'确认判定阈值',invalid_delta:'核对原始读数与基线',
  sampling_times:'采样时段', evidence:'新的相关材料', missing:'补充相关依据',execution_unknown:'核对任务最新状态',execution_running:'等待已提交的任务完成'});
export const stageNames: Record<string,string> = {delivered:'已看到方法', adopt:'已采用',not_adopted:'未采用',
  validation_passed:'实际验证通过',validation_failed:'实际验证未通过'};
export const textValue = (form:FormData,key:string) => String(form.get(key) || '').trim();
