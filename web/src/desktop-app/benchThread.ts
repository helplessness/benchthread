import { createSignal } from 'solid-js';
import { desktop } from './bridge';
import type { Balances, ResourceTerms } from '../api/resourceCatalog';

export type ResourceKind = 'skill'|'plugin'|'workflow';
export type ResourcePackage = {
  name:string; tag:string; source:string; summary:string; license:string; previous?:string; key?:string;
  state:'new'|'installed'|'update'|'conflict'|'cloud';
  unavailable?:string;
};
export type ResourceAction = { kind:ResourceKind; workspaceId:string } & (
  { action:'resources' } | { action:'install-resource'; key:string; confirmed:true }
);
export type BenchAction =
  | { action: 'status' | 'refresh' | 'logout' | 'cancel' }
  | { action: 'login' | 'link'; approved: boolean; email: string; password: string; space?: string }
  | { action: 'select'; key: string | null };

export type Benefit = ResourceTerms & {
  kind: 'model' | 'compute'; name: string; available: boolean; reason: string | null;
  end: number | null; remaining: number | null;
};
export type Membership = {
  connected?: boolean; cloud?: boolean; resourceCatalog?: boolean;
  email: string; expiresAt: number; temporary: boolean; renew: boolean;
  payer: {kind: 'account' | 'organization'; name: string};
  groups: {key: string; name: string; selected: boolean}[];
  plans: {name: string; start: number; end: number; status: 'active' | 'pending' | 'revoked' | 'expired'}[];
  balances?: Balances;
  resources: Benefit[];
};
export type BenchResult = {
  configured?: boolean; trial?: boolean; error?: string; notice?: string; offline?: boolean;
  needsLink?: boolean; station?: string; email?: string; spaces?: {key: string; name: string}[];
} & ({ signedIn: true } & Membership | { signedIn?: false });

const [account, setAccount] = createSignal<BenchResult>({});
export const benchAccount = account;
export const membership = () => {
  const value = benchAccount();
  return value.signedIn ? value : undefined;
};
const [working, setWorking] = createSignal(false);
export const accountBusy = working;
export async function resourceAction(input:ResourceAction) {
  if (!desktop?.benchThread || working()) throw new Error('请稍后再试');
  setWorking(true);
  try {
    const result = await desktop.benchThread(input);
    if (result.error) throw new Error(result.error);
    return result;
  } finally { setWorking(false); }
}
export const officialStatus = () => {
  const state = account();
  if (state.offline) return '连接中断';
  if (state.signedIn && state.connected) {
    if (state.resources.some(item => item.reason === 'model_disconnected')) return '模型连接异常';
    return '已连接';
  }
  if (working()) return '正在核对';
  return state.needsLink ? '待关联账号' : '未登录';
};
export const officialName = () => account().trial ? '官方服务（本机试用）' : '官方服务';
export const openBenchAccount = () => window.dispatchEvent(new Event('tcode:benchthread-account'));

// Never put a login, challenge or member identity in browser storage. The
// main process restores the profile and checks both services after restart.
export async function changeAccount(input: BenchAction) {
  if (!desktop?.benchThread || working()) return;
  setWorking(true);
  try {
    const before = membership();
    const result = await desktop.benchThread(input);
    if (!result || result.configured === undefined) throw new Error();
    setAccount(result);
    const after = membership();
    if (before?.email !== after?.email || before?.payer.kind !== after?.payer.kind ||
        before?.payer.name !== after?.payer.name || input.action === 'select' ||
        before?.renew !== after?.renew || before?.cloud !== after?.cloud) {
      window.dispatchEvent(new Event('tcode:site-connections'));
    } else if (JSON.stringify(before?.resources) !== JSON.stringify(after?.resources)) {
      // A balance change alone does not invalidate an ongoing approval.
      // The station still checks the authorization, quote and payer on send.
      window.dispatchEvent(new Event('tcode:benchthread-balance'));
    }
    return result;
  } catch {
    setAccount(previous => ({ ...previous, error: '操作未完成，请稍后重试' }));
  } finally { setWorking(false); }
}

export const refreshAccount = () => {
  if (benchAccount().offline || membership()) return changeAccount({ action: 'refresh' });
};
export const remainingUses = (remaining: number | null) => remaining == null ? '' : '剩余 ' + remaining + ' 次';
