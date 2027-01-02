import { createSignal, untrack } from 'solid-js';
import { desktop } from './bridge';
import { CODEX, GO, meterSummary, type SourceGrant, type SubscriptionState } from './clientSources';

// Desktop-only projection. Never put account or allowance info in the session,
// shared API, event details, localStorage or the worktree.
export type UsageAccount = {id:string; name:string; grant:SourceGrant};
type Projection = {revision:string; grant?:SourceGrant; accounts:UsageAccount[]; issue?:string};
const [projection, setProjection] = createSignal<Projection>();
export const subscriptionUsage = projection;

// Only actual grants belong here. Detected clients and local weights have no plan allowance.
function usageAccounts(state:SubscriptionState, active?:SourceGrant) {
  const names = new Map(state.clients.map(c => [c.id, c.name]));
  const accounts:UsageAccount[] = [];
  for (const [id, saved] of Object.entries(state.grants)) {
    const grant = id === active?.id ? active : saved;
    if (!grant || grant.protection === 'local' || grant.id !== id) continue;
    const account = {id, name:names.get(id) || id, grant};
    if (id === state.selected) accounts.unshift(account);
    else accounts.push(account);
  }
  return accounts;
}
export function currentGrant(revision?: string) {
  const current = projection();
  return revision === undefined || current?.revision === revision ? current?.grant : undefined;
}
export const [grantClock, setGrantClock] = createSignal(Date.now());

export function boundPause(model: string) {
  const grant = currentGrant();
  if (!grant) return '';
  const source = grant.protection === 'client' ? 'client-' + grant.id : grant.id;
  return model === source + '/' + grant.model ? pauseReason(grant, grantClock()) : '';
}
let generation = 0;
let flight: {key: string; promise: Promise<SourceGrant>} | undefined;

export const hasAllowance = (source: string) => source === GO || source === CODEX;
export const expired = (grant: SourceGrant, now = Date.now()) => !!grant.expires && now >= grant.expires * 1000;

function restriction(grant: SourceGrant, now: number) {
  if (expired(grant, now)) return '授权已过期';
  if (grant.audit?.pending.length) return '有未核对的回执';
  if (grant.audit?.resume_at && now < grant.audit.resume_at * 1000) return '暂时限流';
  if (meterSummary(grant).some(m => m.value === 0)) return '额度已用完';
  return grant.blocked && !grant.unavailable ? '需重新核对' : '';
}

export function pauseReason(grant: SourceGrant, now = Date.now()) {
  return restriction(grant, now) || (grant.unavailable ? '模型已下架或变更' : '');
}

export function canChooseModel(grant: SourceGrant, now = Date.now()) {
  return !restriction(grant, now);
}

export function due(grant: SourceGrant, now = Date.now()) {
  return !expired(grant, now) && hasAllowance(grant.id) &&
    (now - grant.checked_at * 1000 >= 60_000 || Object.values(grant.meters).some(m => {
      const reset = Date.parse(m.resetsAt);
      return reset <= now && reset > grant.checked_at * 1000;
    }));
}

export function rememberSubscriptions(state: SubscriptionState) {
  const saved = untrack(projection);
  setGrantClock(Date.now());
  const active = state.grants[state.selected];
  if (saved?.revision !== state.revision || saved?.grant?.id !== active?.id) {
    generation++;
    flight = undefined;
  }
  if (!active) {
    setProjection({revision:state.revision, accounts:usageAccounts(state)});
    return state;
  }
  // The audit on disk may be newer than the allowance in memory.
  const grant = saved?.grant && saved.revision === state.revision && saved.grant.id === active.id &&
    saved.grant.tag === active.tag &&
    saved.grant.model === active.model && saved.grant.checked_at > active.checked_at
    ? {...saved.grant, audit:active.audit} : active;
  const issue = saved?.grant && saved.revision === state.revision && saved.grant.checked_at >= grant.checked_at
    ? saved.issue : undefined;
  setProjection({revision:state.revision, grant, accounts:usageAccounts(state, grant), issue});
  return grant === active ? state : {...state, grants:{...state.grants,[state.selected]:grant}};
}

export async function modelRequest(payload: Record<string,unknown>) {
  if (!desktop?.modelSettings) throw new Error('请在桌面端管理本机模型。');
  const start = generation;
  const result = await desktop.modelSettings(payload);
  if (result.ok === false) throw new Error(result.message || '无法核对本机授权。');
  if (payload.action === 'list' && start !== generation && result.subscriptions?.revision !== untrack(projection)?.revision)
    throw new Error('授权已变化，请刷新。');
  return result.subscriptions ? {...result, subscriptions:rememberSubscriptions(result.subscriptions)} : result;
}

export async function readLive(state: SubscriptionState) {
  const {revision, selected} = state;
  const key = revision + '/' + selected;
  if (flight?.key === key) return flight.promise;
  const start = generation;
  const promise = modelRequest({action:'subscription_live', source:selected, revision}).then(result => {
    const grant = result.active_grant;
    if (!grant || result.revision !== revision || grant.id !== selected || start !== generation)
      throw new Error('授权已变化，请刷新。');
    const previous = untrack(projection);
    if (!previous?.grant || previous.revision !== revision || previous.grant.tag !== grant.tag ||
        previous.grant.model !== grant.model) throw new Error('授权已变化，请刷新。');
    setProjection({revision, grant, accounts:usageAccounts(state, grant)});
    return grant;
  }).catch(error => {
    setProjection(previous => previous && start === generation && previous.revision === revision &&
      previous.grant?.id === selected ? {...previous, issue:'暂时无法核对额度，显示上次记录。'} : previous);
    throw error;
  });
  flight = {key, promise};
  try { return await promise; }
  finally { if (flight?.promise === promise) flight = undefined; }
}
