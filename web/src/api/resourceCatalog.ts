export type Quota = { percent: number; low: boolean; settling: boolean };
export type Balances = Partial<Record<'model' | 'compute', Quota>>;
export type Price = { ceiling: number } & (
  { basis: 'execution'; cost: number } | { basis: 'specification'; cost: number; specification: string } |
  { basis: 'quantity' | 'cpu_ms' | 'gpu_ms'; unit_rate: number; unit_size: number }
);
export type ResourceTerms = { balance?: Quota; quote?: Price };
export type SiteReasoning = { efforts: string[]; default: string };
export type ResourceMark = ResourceTerms & {
  reasoning?: SiteReasoning;
  ref: string; label: string; product: string; version: number; revision: number;
  payer: string; expires_at: number; remaining?: number;
};
export type ResourceDevice = { id: string; created: number; enabled: boolean };
export type ResourceDirectory = {
  balances?: Balances;
  payer: { kind: 'organization' | 'account'; name: string };
  catalog_version: number; session_expires_at: number; devices: ResourceDevice[];
  resources: (ResourceTerms & {
    kind: 'model' | 'compute'; resource: string; label: string; version: number;
    available: boolean; reason?: string | null; expires_at?: number; remaining?: number;
  })[];
};

const reasons: Record<string, string> = {
  not_entitled: '尚未开通', expired: '权益已到期', revoked: '权益已撤销', pending: '尚未生效',
  site_paused: '站点已暂停', version_changed: '当前权益不含此版本', contract_changed: '站点版本已变更',
  insufficient_credit: '可用额度不足', usage_pending: '用量结算中', credit_disabled: '模拟额度未启用', credit_review: '用量待核对，已暂停新请求', token_limit: '模型额度已用完',
  shared_credit_required: '请核对套餐授权', price_missing: '服务暂未开放',
  model_unavailable: '模型已暂停或尚未配置', model_busy: '模型繁忙，请稍后重试',
  model_disconnected: '未能连接模型服务，请刷新重试',
  limit_reached: '已达次数上限', site_denied: '本站未开放此资源',
  deployment_changed: '站点版本已变化，正在等待核验', capacity_unavailable: '执行端暂时离线',
  station_disabled: '站点已暂停', method_disabled: '服务暂未开放', station_not_assigned: '尚未分配执行站点',
};
export const resourceReason = (code?: string | null) =>
  code && Object.prototype.hasOwnProperty.call(reasons, code) ? reasons[code] : '暂不可用';
export const resourceDate = (value: number) => new Date(value * 1000).toLocaleString('zh-CN',
  { month: 'numeric', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
export const deviceDate = (created: number) =>
  new Date(created * 1000).toLocaleString('zh-CN', { hour12: false });
export const quotaLabel = (quota: Pick<Quota, 'low' | 'percent'>) =>
  '剩余 ' + (quota.low ? '不足 1' : quota.percent) + '%';
const number = (n: number) => n.toLocaleString('zh-CN');
export const priceLabel = (q: Price) => {
  const unit = q.basis === 'execution' ? '每次 ' + number(q.cost)
    : q.basis === 'specification' ? q.specification + ' · 每次 ' + number(q.cost)
    : '每 ' + number(q.unit_size) + (q.basis === 'quantity' ? ' 项' : q.basis === 'cpu_ms' ? ' CPU 毫秒' : ' GPU 毫秒')
      + ' ' + number(q.unit_rate);
  return '模拟额度 · ' + unit + ' 单位，最多预留 ' + number(q.ceiling) + ' 单位';
};
export const computeBalance = (item: ResourceTerms & { remaining?: number | null }) =>
  item.balance ? '共享额度 · ' + quotaLabel(item.balance)
  : item.remaining == null ? '可用' : '剩余 ' + item.remaining + ' 次';
export const resourceSummary = (item: ResourceMark, kind: 'model'|'compute' = 'compute') =>
  '权益归属 · ' + item.payer + (kind === 'model' ? '' : ' · ' + computeBalance(item))
  + ' · ' + resourceDate(item.expires_at) + ' 到期'
  + (kind === 'model' ? '' : item.quote ? ' · ' + priceLabel(item.quote) : ' · 目录第 ' + item.revision + ' 版');
