import {requestJson, workspaceQuery} from './research';
import {composerIdentity} from '../stores/composer';

export type Limits = {
  min_minutes: number; max_rounds: number; max_requests: number; max_tokens: number;
  monthly_micros: number | null; daily_micros: number | null; per_request_micros: number | null;
};
export type Scope = {workspace_id: string; research_id: string} & {
  [K in keyof Limits]?: Limits[K] | null
};
export type Frequency = 'never' | 'low' | 'normal' | 'frequent' | 'custom';
export type HistorySource = 'project' | 'chat' | 'knowledge';
export type HistoryGrant = Pick<Scope,'research_id'|'workspace_id'> & {
  inquiry?: boolean;
  sources:HistorySource[]; model_sources:HistorySource[]; digest?:boolean; grant_revision?:string; confirmation?:string;
};
export type Autonomy = Limits & {
  frequency: Frequency; projects: Scope[]; model: string; timezone: string;
  window_start: string; window_end: string; paused_until: number; currency: string;
  allow_unpriced: boolean; include_existing: boolean; per_request_tokens: number; output_tokens: number;
};
export type Reminder = {
  mode: 'silent' | 'digest' | 'smart' | 'involved'; projects: Scope[]; timezone: string;
  desktop: boolean; feishu: boolean; feishu_revision: string; preferred: 'desktop' | 'feishu';
  daily_digest: boolean; digest_time: string; daily_limit: number; urgent_exception: boolean;
  quiet_start: string; quiet_end: string;
};
export type ModelOption = {
  model: string; revision: string; endpoint: string;
  tariff: null | {version: string; currency: string; bounded: boolean;
    input_micros_per_million: number; output_micros_per_million: number};
};
export type Capabilities = {
  history?: Record<HistorySource|'available', boolean> & {inquiry?: boolean; challenge?: boolean; summary?: boolean;
    literature?:boolean;parallel?:boolean;analysis?:boolean;report?:boolean};
  enabled: boolean; service: boolean; manual_desktop?: boolean; mode: string; suggestions_permitted: boolean; revision: number;
  reason: string; models: ModelOption[]; controlled_available?:boolean;
};
export type ProjectUsage = Scope & {
  next_check: number|null; remaining: {rounds:number;requests:number;tokens:number};
  last_limit: {reason:string; created:number; tokens:number; micros:number|null}|null;
};
export type ProjectBudget = Partial<ProjectUsage> & {
  paused?:boolean; frequency?:Frequency; timezone?:string; currency?:string; blocked:string; server_time?:number;
};
export type AccountView = {
  history?:HistoryGrant[]; history_preview?:HistoryGrant[];
  project_usage:ProjectUsage[];
  settings: Autonomy; preview: Autonomy; revision: number; capabilities: Capabilities;
  paused: boolean; enabled: boolean; active: boolean; blocked: string;
  next_check: Record<string,number|null>; manual_tasks: string; server_time: number;
  usage: {rounds: number; requests: number; tokens: number; reserved_tokens: number; in_flight: number;
    available_micros: number|null; spent_micros: number|null; reserved_micros: number|null;
    daily_available_micros: number|null; daily_spent_micros: number|null; daily_reserved_micros: number|null;
    daily_unknown_costs: number; warning: string; unknown_requests: number; unknown_costs: number};
  entries: {request_id: string; research_id: string; workspace_id: string; state: string; created: number;
    reason: string; tokens: number|null; reserved_tokens: number; reserved_micros: number|null;
    micros: number|null; currency: string}[];
};
export type HistoryRecipient = Pick<HistoryGrant,'research_id'|'workspace_id'|'grant_revision'>;
export type ReminderView = {
  settings: Reminder; revision: number; capabilities: Capabilities; blocked?:string;
  history_projects?:HistoryRecipient[];
  feishu: {hint: string; workspace_id: string; revision: string};
  entries: {channel: string; purpose: string; updated: number; state: string; delivery_id: string}[];
};
export type Page<T> = {items: T[]; next_cursor: number|null};
export type Notice = {
  finding_id?:string; scientific_status?:'unverified';
  notice_id: string; research_id: string; question_id: string; decision_id: string; action_id: string;
  question_revision: number|null; state_revision: number; version: number; watermark: number; level: number;
  unread: boolean; pending: boolean; muted: boolean; urgent: boolean; title: string; reason: string;
  summary: string; previous?: string; refs?: string[]; deadline?: number; session_id?: string;
  until_change?:boolean; has_analysis?:boolean; feedback?: string; updated_at: string; snoozed_until?: string; original_channel?: string; kind: string;
  history?: {version: number; summary: string; created_at: string; reason: string}[];
};
export type Inbox = Page<Notice> & {
  bell: number; pending_actions:string[]; watermark: number; pending: number; unread: number; snoozed: number;
  today: {count: number; items: Notice[]};
};
export type NoticeTarget = {notice_id:string; version:number; research_id:string; workspace_id:string};
export type ResearchPopup = {delivery_id:string; title:string; body:string} & (
  {purpose:'digest'} | ({purpose:'instant'} & NoticeTarget)
);
export type NativeAccess = 'allowed'|'denied'|'quiet'|'not_determined'|'unknown'|'system';
export type PopupReceipt = 'displayed'|'suppressed'|'unsupported'|'failed'|'unknown';
export const operationId = () => 'ui-' + Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8,'0')).join('');
export const projectPath = (id: string) => '/projects/' + encodeURIComponent(id);
export function readResearch<T>(path: string, ws?: string, query: Record<string, string|number> = {}) {
  const params = workspaceQuery(ws);
  for (const [k, v] of Object.entries(query)) if (v !== '') params.set(k, String(v));
  return requestJson<T>('/api/research' + path + '?' + params);
}
export function postResearch<T>(path: string, body: unknown, ws?: string, method='POST') {
  return requestJson<T>('/api/research' + path + '?' + workspaceQuery(ws), {
    method, headers: {'Content-Type':'application/json'}, body: JSON.stringify(body),
  });
}

// Reuse the same operation after an uncertain network response. Never share a
// pending command across components or identities, or serialize it to storage.
export function researchWriter(ws?: string) {
  const identity = composerIdentity();
  let last = '', op = '';
  return async <T,>(path: string, data: object, revision: number, method = 'POST') => {
    if (identity !== composerIdentity()) throw new Error('账号已变化，请重新打开。');
    const key = JSON.stringify([path, method, data, revision]);
    if (key !== last) { op = operationId(); last = key; }
    const value = await postResearch<T>(path, {...data, expected_revision: revision, operation_id: op}, ws, method);
    if (identity !== composerIdentity()) throw new Error('账号已变化，请重新打开。');
    if (key === last) last = '';
    signalResearchChange(path==='/suggestions'?'suggestions':path==='/autonomy'?'autonomy':path.includes('/execution/')?'execution':'record');
    return value;
  };
}
const topic = 'tcode:research-changed';
export function signalResearchChange(kind='record') {
  const identity = composerIdentity();
  const message = {identity,kind};
  window.dispatchEvent(new CustomEvent(topic, {detail:message}));
  if (typeof BroadcastChannel !== 'undefined') {
    const channel = new BroadcastChannel(topic);
    channel.postMessage(message);
    channel.close();
  }
}
export function listenResearchChanges(onChange: (kind:string) => void) {
  const identity = composerIdentity();
  const accept = (value?:{identity:string;kind:string}) => {
    if (value?.identity===identity && composerIdentity()===identity) onChange(value.kind);
  };
  const local = (event:Event) => accept((event as CustomEvent).detail);
  window.addEventListener(topic, local);
  const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(topic);
  if (channel) channel.onmessage = e => accept(e.data);
  return () => {window.removeEventListener(topic, local); channel?.close();};
}

const reasons: Record<string, string> = {
  price_conflict:'实际用量超出预留，已暂停本账号的新请求。请在共享账本中核对。',
  price_unknown:'价格未知，无法保证费用上限。请核对模型计价。', currency_mismatch:'计价币种不符，请重新选择模型。',
  unbounded_request:'无法锁定调用上限，请核对模型与单次 token 限额。', service_disabled:'服务未开放后台能力或正在维护。',
  model_changed:'模型或费率已变化，请重新确认。', model_unavailable:'模型不可用，请检查模型设置。',
  grant_changed:'课题授权有变化，请重新选择。', workspace_changed:'工作区已变化，请重新确认课题。',
  account_unavailable:'账号不可用。', site_changed:'站点已变化，请重新登录。', project_inactive:'请先恢复课题。',
  request_limit:'已达请求上限。', token_limit:'剩余 token 不足。', round_limit:'已达轮数上限。',
  daily_cost_limit:'今日可用费用不足。', per_request_cost_limit:'本次预留超过单次费用上限。',
  price_catalog_invalid:'价目暂不可用，请管理员检查站点计价。', cost_limit:'月度可用费用不足。', receipt_unknown:'尚未取得可核对的回执。', overrun:'用量超出预留，请核对计价。',
};
export const explain = (value: unknown) => {
  const reason = value instanceof Error ? value.message : String(value || '');
  if (reason.includes('[object Object]')) return '请核对填写的范围、日期和数值。';
  return reasons[reason] || reason;
};
export const localTime = (n: number | string | null | undefined, zone?: string) => n
  ? new Date(typeof n === 'number' ? n * 1000 : n).toLocaleString('zh-CN', {timeZone:zone, hour12:false})
  : '暂无安排';

// An eligible account has no scheduled appointment until a project has work.
export function modelAvailability(next?:number|null, now?:number, zone?:string) {
  if (next==null) return '暂无可用额度';
  if (now!=null && next<=now) return '有合适的材料才调用模型';
  return '常规分析最早 '+localTime(next,zone);
}
