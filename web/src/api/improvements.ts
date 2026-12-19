export type ImprovementMode = 'off' | 'local' | 'model';

export type Trial = {
  state: string;
  round: number;
  kind: string;
  calls: number;
  signals: string[];
  phase?: 'discover' | 'validate' | 'reuse' | 'local' | 'experience';
  result?: 'win' | 'loss' | 'tie' | 'expensive' | 'unknown' | 'reused' | 'local';
  probes?: Array<{role: string; passed: number; total: number}>;
};

export type Delta = {
  before: number; after: number; total: number;
  wins: string[]; losses: string[];
};

type Comparison = Delta & {components: Record<string, Delta>};
type ComparisonReport = {
  mode: 'parallel' | 'sequential'; budget: number; fingerprint: string;
  dataset: string; reason: string; eligible: boolean;
  policy: Record<string, string>; base: Record<string, string>; changes: Record<string, string>;
  train: Comparison; holdout: Comparison;
  steps: Array<{
    accepted: boolean;
    probes: Array<{family: string; edits: Record<string, string>; contrast: Comparison}>;
    contrast: Comparison;
  }>;
};

export type ImprovementState = {
  revision: number; enabled: boolean; effective_active: string;
  learning_enabled: boolean; adaptive_enabled: boolean; editable: boolean;
  measured?: {
    compared:number; reused:number; verified:number; unresolved:number; pending?:number; unrated?:number; calls:number;
    write_bound?:number; corroborated?:number;
    semantic_calls?:number; semantic_credits?:number; semantic_tokens?:number; semantic_ms?:number; semantic_unknown?:number;
  };
  reasoning?: {
    trial:number; verified:number; reduced:number; retired:number; from_failure:number;
    helpful:number; harmful:number; shared_reviews:number; shared_tokens:number; unknown:number; shared_ms:number;
    jev?: {calls:number; skipped:number; fallback:number; filtered:number; tokens:number; ms:number;
      recall?:number; review?:number; abstained?:number; off_topic?:number;
      unknown:number; cost:number; unknown_cost:number};
    proposals?: Partial<Record<'accepted'|'omitted'|'declined'|'rejected'|'incompatible'|'ineligible'|'unavailable'|'legacy',number>>;
    recent: Array<{when:string; checks:string[]; status:'trial'|'verified'|'reduced'|'retired';
      helpful:number; harmful:number; origin:'verified'|'unresolved'; draft_path?:string}>;
  };
  shadow?: {
    turns: number; verified: number; changed: number; comparable: number;
    native: number; candidate: number; differences: Record<string, number>;
  } | null;
};

export type RsiMode = 'off' | 'auto' | 'observe';
export const rsiLabels: Record<RsiMode, string> = {off:'关闭', auto:'自动改进', observe:'仅观察'};
export type RsiPreference = {
  revision: number; mode: RsiMode; release: string;
  paused?: string; report?: ComparisonReport; descriptions?: Record<string,string>;
  history: Array<{mode: RsiMode; at: number; release: string}>;
};

export async function rsiPreference(change?: Pick<RsiPreference, 'mode' | 'revision'>): Promise<RsiPreference> {
  const response = await fetch('/api/config/rsi', change ? {
    method: 'PUT', headers: {'Content-Type':'application/json'}, body: JSON.stringify(change),
  } : {cache:'no-store'});
  const data = await response.json().catch(() => null);
  if (!response.ok || !data || !Number.isInteger(data.revision) || !Object.prototype.hasOwnProperty.call(rsiLabels, data.mode)
      || !Array.isArray(data.history) || (change && (data.revision !== change.revision + 1 || data.mode !== change.mode))) {
    throw new Error(typeof data?.detail === 'string' ? data.detail : '未能确认 RSI 设置，请刷新后再试');
  }
  return data;
}

export async function improvements(session: string, workspace: string, revision: number): Promise<ImprovementState> {
  const params = new URLSearchParams({session_id: session, workspace_id: workspace});
  const response = await fetch('/api/config/learning/improvements?' + params, {method: 'GET', cache: 'no-store'});
  const data = await response.json().catch(() => null);
  if (!response.ok || !data || !Number.isInteger(data.revision) || typeof data.effective_active !== 'string'
      || !['enabled','learning_enabled','adaptive_enabled','editable'].every(key => typeof data[key] === 'boolean')) {
    throw new Error(typeof data?.detail === 'string' ? data.detail : '未确认策略状态，请刷新查看');
  }
  if (data.revision !== revision) throw new Error('账号设置已更新，请刷新。');
  return data;
}

const trialStates: Record<string, string> = {
  reserved: '已预留本次对照，尚无完整回执',
  selected: '已选出组合建议，尚未确认本轮使用情况',
  adopted: '本轮采用组合建议',
  covered: '当前策略已覆盖检查项或没有不同建议，跳过对照',
  unchanged: '组合未改善，沿用原策略',
  unavailable: '对照未完成，沿用原策略',
  withdrawn: '策略或设置已变化，未采用对照结果',
  unused: '本轮未使用组合建议',
  timeout: '对照超时，沿用原策略',
  budget: '剩余预算不足，未对照',
  shadow: '仅观察，未改变实际执行',
};
const reasons: Record<string, string> = {
  repeat: '重复调用', stalled: '缺少新进展', failed_tool: '工具失败', evidence: '证据核对',
  aggregate: '数据汇总', compare: '材料比对', reason: '条件判断', artifact: '文件交付', handoff: '聊天交付',
  experience: '相似任务经验',
};
export const probeNames: Record<string,string> = {
  reference: '原策略', general: '工具恢复', domain: '证据核对', composed: '组合',
};
export function trialSummary(trial: Trial, requested?: ImprovementMode) {
  const trigger = trial.signals.map(signal => reasons[signal]).filter(Boolean).join('、');
  if (trial.phase) {
    const detail = trial.state === 'adopted'
      ? ({discover:'本轮采用新建议，仍需在新材料上复验',validate:'本轮采用复验建议',reuse:'已复用通过复验的做法',
          local:'已使用本地建议',experience:'已向模型提供历史核对问题'})[trial.phase]
      : trial.state === 'unchanged'
        ? (trial.result === 'tie' ? '两份答案未分出优劣，沿用原流程'
          : trial.result === 'expensive' ? '新做法成本过高，沿用原流程' : '沿用原流程')
        : trialStates[trial.state] || '状态未确认';
    const cost = trial.state === 'reserved' ? '' : trial.calls ? '，额外调用模型 '+trial.calls+' 次' : '，未额外调用主模型';
    return '第 '+trial.round+' 轮（'+trigger+'）'+detail+cost+'。';
  }
  const calls = trial.kind === 'model' && trial.state !== 'reserved' ? '，模型规划 ' + trial.calls + ' 次'
    : requested === 'model' && trial.kind === 'local' ? '，本次改用本地对照，未调用模型' : '';
  return '第 ' + trial.round + ' 轮（' + trigger + '）' + (trialStates[trial.state] || '状态未确认') + calls + '。';
}
