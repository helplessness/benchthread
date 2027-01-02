import type { PendingGoRequest } from '../components/GoRecovery';
import { modelDisplayLabel } from '../components/composer/modelSelection';

export function subscriptionModelLabel(id: string) {
  if (id.startsWith('site:')) return '站点模型';
  return modelDisplayLabel({ id, name: id });
}

export type ClientSource = {
  id: string;
  name: string;
  command: string;
  commands?: string[];
  address?: string;
  mode: 'subscription' | 'local' | 'client' | 'detected';
  transport?: string;
  executable?: string;
  argv?: string[];
  launch_id?: string;
  requires?: string;
  profile?: string;
  adapter_path?: string;
  adapter_pick?: boolean;
  adapter_selected?: boolean;
  detected: boolean;
  note: string;
};

export type Meter = { checked_at?: number; percent: number; resetsAt: string; status?: string; minutes?: number };
export type Identity = {
  id: string;
  label: string;
  plan: string;
  tag: string;
  checked_at: number;
  meters: Record<string, Meter>;
  blocked: string;
};
export type SourceReview = Identity & {
  ticket: string;
  changed: boolean;
  models: { chat: string[]; embedding: string[]; decision: string[] };
  vision: string[];
  tools?: string[];
  windows?: Record<string,number>;
  recommended: string;
};
export type Auxiliary = {embedding: string; decision: string};
export type AuxiliaryCatalog = {embedding: string[]; decision: string[]};
export type SourceGrant = Identity & {
  auxiliary?: AuxiliaryCatalog | null;
  unavailable?: boolean;
  model: string;
  vision: boolean;
  tools?: boolean;
  efforts?: string[];
  window?: number | null;
  decision?: string;
  embedding?: string;
  protection: 'budget' | 'confirmation' | 'local' | 'included' | 'client';
  choices?: {id:string; vision:boolean; window?:number | null}[];
  transport?: string;
  expires?: number | null;
  audit?: { verified: number; reported_charge: number; allowance?: number; retired: number;
    models?: {kind:string;model:string;verified:number;tokens:number|null;allowance:number}[];
    sending: number; resume_at?: number | null; pending: PendingGoRequest[] };
};
export type SubscriptionState = {
  selected: string;
  revision: string;
  clients: ClientSource[];
  grants: Record<string, SourceGrant | undefined>;
};

export const GO = 'opencode-go';
export const CODEX = 'codex-chatgpt';

export function meterSummary(data: Identity) {
  return Object.entries(data.meters).map(([key, value]) => ({
    label: meterLabel(key, value), value: remaining(value.percent), resets: value.resetsAt,
  })).sort((a,b) => a.value - b.value);
}

export function remaining(value: number) {
  // Gate requests on the unrounded meter. A tiny positive allowance is still usable.
  return Math.max(0, Math.min(100, 100 - value));
}

export function quotaText(value: number) {
  if (value > 0 && value < 0.1) return '< 0.1%';
  if (value < 100 && value > 99.9) return '> 99.9%';
  return Math.round(value * 10) / 10 + '%';
}

export function meterLabel(key: string, meter: Meter) {
  const minutes = meter.minutes;
  if (minutes) {
    if (minutes % 1440 === 0) return minutes / 1440 + ' 天';
    return minutes % 60 === 0 ? minutes / 60 + ' 小时' : minutes + ' 分钟';
  }
  return ({rolling: '5 小时', weekly: '本周', monthly: '本账期', five_hour:'5 小时', seven_day:'7 天',
    seven_day_sonnet:'Sonnet · 7 天', seven_day_opus:'Opus · 7 天'} as Record<string, string>)[key] || '额度';
}

export function allowanceNotice(data: Identity) {
  const empty = meterSummary(data).find(window => window.value === 0);
  if (!empty) return data.blocked;
  const reset = displayTime(empty.resets);
  return empty.label + '额度已用完。' + (Date.parse(empty.resets) > Date.now() ? reset + ' 重置。' : '请刷新额度以核对恢复状态。');
}

export function displayTime(value: number | string) {
  const when = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isFinite(when.getTime()) ? when.toLocaleString('zh-CN', {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
  }) : '时间暂不可用';
}

export function accountLabel(data: Identity) {
  if (data.id.startsWith('local-')) return data.label;
  if (data.id !== GO && data.id !== CODEX) return [data.plan, data.label].filter(Boolean).join(' · ');
  const plan = data.plan.charAt(0).toUpperCase() + data.plan.slice(1);
  return [data.id === GO ? 'Go 订阅' : 'ChatGPT ' + plan, data.label].filter(Boolean).join(' · ');
}
