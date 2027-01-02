import { For, Show, createSignal, onCleanup, onMount } from 'solid-js';
import { Portal } from 'solid-js/web';
import { desktop } from './bridge';
import { confirmAction } from '../components/FeedbackDialog';
import { accountBusy, benchAccount, membership, officialName, officialStatus, openBenchAccount, refreshAccount } from './benchThread';
import { resourceReason } from '../api/resourceCatalog';
import '../components/SiteAccount.css';

export type Connection = {
  id: string; name: string; origin: string; registration: 'invite' | 'admin'; alias: string;
  status: 'authorizing' | 'offline' | 'online' | 'reauth' | 'review' | 'checking';
  validUntil?: number; retryable?: boolean;
  instance?: string; binding?: string; subject?: { email: string; tenant: string; userId?: string }; remember: boolean; warning: boolean; official: boolean; cloud?: boolean;
};
export type SiteAction = {
  action: 'list' | 'discover' | 'cancel' | 'save' | 'login' | 'logout' | 'remove' | 'check' | 'workspace' | 'alias' | 'browser' | 'mount' | 'release';
  page?: string; background?: boolean;
  command?: Record<string, unknown>; binding?: string;
  id?: string; origin?: string; alias?: string; remember?: boolean; invite?: boolean;
  email?: string; password?: string; invitation?: string; tenant?: string;
};
export type SiteResult = { sites: Connection[]; secure: boolean; official: string;
  spaces?: { id: string; name: string }[];
  page?: string; workspace?: unknown; status?: number; retryable?: boolean; candidate?: Connection; unconfirmed?: boolean; error?: string };
const statuses = { authorizing: '正在登录', offline: '暂时离线', online: '已连接',
  reauth: '未登录', review: '请核对服务器', checking: '正在验证' };
const warning = '本机已退出，服务器撤销未确认。请登录该站点，在「账号与空间」核对并撤销原设备。';

// Site results contain display data only. Keep an open dialog in sync with
// the main process when a device has been revoked in another browser.
const [checked, setChecked] = createSignal<SiteResult>();

export const connectedSites = () => checked()?.sites ?? [];
export const hasOfficialSite = () => !!checked()?.official || connectedSites().some(site => site.official);

export function knownSite(id: string, origin: string) {
  return checked()?.sites.find(item => item.id === id && item.origin === origin);
}

// Only open the trusted local account sheet, never send saved input automatically.
export async function loginAgain(id: string, origin: string) {
  // A workspace can detect revocation before the periodic connection monitor.
  // Read the current main-process snapshot locally before opening the sheet.
  const snapshot = await desktop?.siteAccount?.({ action: 'list' }).catch(() => undefined);
  const site = snapshot?.sites?.find(item => item.id === id && item.origin === origin);
  if (snapshot?.error || site?.status !== 'reauth') return false;
  window.dispatchEvent(new CustomEvent('tcode:manage-sites', { detail: { origin } }));
  return true;
}

export async function cancelLogin(id: string) {
  await desktop?.siteAccount?.({ action: 'cancel', id });
}

export function monitorConnections() {
  onMount(() => {
    if (!desktop?.siteAccount) return;
    const pending = new Set<string>();
    let stopped = false, last = 0;
    const publish = (result?: SiteResult) => {
      if (stopped || !result?.sites || result.error) return;
      const changed = JSON.stringify(checked()?.sites) !== JSON.stringify(result.sites);
      setChecked(result);
      if (!changed) return;
      const only = result.sites.length === 1 ? result.sites[0] : undefined;
      const verifiedBinding = only?.status === 'online' ? only.binding : undefined;
      window.dispatchEvent(new CustomEvent('tcode:site-connections', { detail: { verifiedBinding } }));
    };
    const check = () => {
      if (document.hidden || Date.now() - last < 12000) return;
      last = Date.now();
      // Publish each site's current snapshot independently. An offline server
      // must not delay another server's login, revocation or token refresh.
      void desktop?.siteAccount?.({ action: 'list' }).then(result => {
        if (stopped || !result?.sites) return;
        publish(result);
        for (const { id, status } of result.sites) {
          if (pending.has(id) || ['authorizing', 'review', 'reauth'].includes(status)) continue;
          pending.add(id);
          void desktop?.siteAccount?.({ action: 'check', id, background: true }).then(publish)
            .catch(() => {}).finally(() => pending.delete(id));
        }
      }).catch(() => {});
    };
    check();
    window.addEventListener('focus', check);
    const timer = window.setInterval(check, 60000);
    onCleanup(() => { stopped = true; window.removeEventListener('focus', check); window.clearInterval(timer); });
  });
}

export default function SiteConnections(props: { origin?: string; onClose: () => void }) {
  const data = checked, setData = setChecked;
  const [target, setTarget] = createSignal<Connection>();
  const [remember, setRemember] = createSignal(false);
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [message, setMessage] = createSignal('');
  const [url, setUrl] = createSignal('');
  const [register, setRegister] = createSignal(false);
  const [spaces, setSpaces] = createSignal<SiteResult['spaces']>();
  let credentials: HTMLFormElement | undefined;
  function clearLogin() {
    credentials?.reset();
    setSpaces(undefined);
    setRegister(false);
  }
  let dialog!: HTMLDialogElement;
  let number = 0;

  async function act(payload: SiteAction) {
    const request = ++number;
    setError('');
    setMessage('');
    setBusy(true);
    try {
      const result = await desktop?.siteAccount?.(payload);
      if (request !== number) return;
      if (!result || result.error) throw Error(result?.error || '请从本机桌面连接站点');
      if (result.spaces?.length) {
        setSpaces(result.spaces);
        return;
      }
      const changed = JSON.stringify(data()?.sites) !== JSON.stringify(result.sites);
      setData(result);
      if ((payload.action === 'list' && changed) ||
          ['logout', 'remove', 'check', 'alias', 'save'].includes(payload.action)) {
        window.dispatchEvent(new Event('tcode:site-connections'));
      }
      if (payload.action === 'cancel' || payload.action === 'login' || result.candidate) clearLogin();
      setTarget(result.candidate);
      if (result.candidate) setRemember(result.secure);
      if (payload.action === 'login' || payload.action === 'save') {
        setUrl('');
        if (payload.action === 'login' && !result.unconfirmed) { props.onClose(); return; }
        setMessage('已保存服务器地址');
      }
      if (result.unconfirmed) setMessage(warning);
    } catch (cause) {
      if (request === number) {
        setError(cause instanceof Error ? cause.message : '站点操作未完成');
        const next = await desktop?.siteAccount?.({ action: 'list' }).catch(() => undefined);
        if (next?.sites && number === request) setData(next);
      }
    } finally {
      // A failed or cancelled replacement also ends the authorizing state.
      // Refresh the shell even if its login dialog has already closed.
      if (payload.action === 'login') window.dispatchEvent(new Event('tcode:site-connections'));
      if (request === number) setBusy(false);
    }
  }
  function close() {
    if (target()) {
      void act({ action: 'cancel', id: target()!.id });
      setTarget(undefined);
    } else if (!busy()) props.onClose();
  }
  async function remove(item: Connection) {
    if (await confirmAction('移除 ' + item.origin + ' 的本机连接？站点账号与文件会保留，远程任务可能仍在运行。',
      { title: '移除站点', confirmLabel: '移除' })) {
      void act({ action: 'remove', id: item.id });
    }
  }
  onMount(() => {
    dialog.showModal();
    void act(props.origin ? { action: 'discover', origin: props.origin } : { action: 'list' });
    onCleanup(() => {
      number++;
      clearLogin();
      if (target()) void desktop?.siteAccount?.({ action: 'cancel', id: target()!.id }).catch(() => {});
    });
  });

  return <Portal><dialog class="site-dialog site-pane" ref={dialog} aria-labelledby="sites-heading"
    onCancel={event => { event.preventDefault(); close(); }}>
    <header class="site-row">
      <h2 id="sites-heading">{target() ? register() ? '使用邀请注册' : '登录服务器' : '服务器连接'}</h2>
      <button type="button" onClick={close} disabled={!target() && busy()}>{target() ? '取消' : '关闭'}</button>
    </header>
    <Show when={target()} keyed fallback={<>
      <Show when={benchAccount().configured}>
        <article aria-label="官方服务连接状态" class="site-block bt-official">
          <div class="site-row">
            <strong>{officialName()}</strong>
            <span class="site-status" data-active={officialStatus() === '已连接'}>{officialStatus()}</span>
          </div>
          <Show when={membership()} fallback={<p>{benchAccount().error || benchAccount().notice ||
            (benchAccount().offline ? '暂时无法验证账号和站点连接。' : '登录后自动连接已授权的服务。')}</p>}>{member => <>
            <For each={member().resources} fallback={<p>暂未开通服务</p>}>{item =>
              <div class="site-row"><span>{item.name}</span>
                <span>{item.available ? item.kind === 'model' ? '可在对话中选择' : '已连接计算权益' : resourceReason(item.reason)}</span>
              </div>}
            </For>
            <p class="site-subtle">{member().cloud
              ? '在官方云端新建的项目和任务保存在云端。本机项目不会自动上传。'
              : '会话和文件保留在本机。使用服务器工作区或提交计算任务需要单独授权。'}</p>
          </>}</Show>
          <div class="site-row">
            <Show when={membership() || benchAccount().offline}>
              <button type="button" disabled={accountBusy()} onClick={() => void refreshAccount()}>重新检查连接</button>
            </Show>
            <button type="button" disabled={accountBusy()} onClick={() => { close(); openBenchAccount(); }}>
              {membership() ? '查看账号与权益' : '登录 BenchThread'}
            </button>
          </div>
        </article>
      </Show>
      <form class="site-row site-add" onSubmit={e => {
        e.preventDefault();
        if (!busy()) void act({ action: 'discover', origin: url() });
      }}>
        <input aria-label="服务器地址" placeholder="IP:端口 或 HTTPS 地址" type="text" required value={url()}
          autocomplete="off" spellcheck={false} disabled={busy()} onInput={e => setUrl(e.currentTarget.value)} />
        <button class="site-primary" type="submit" disabled={busy() || !url().trim()}>{busy() ? '连接中…' : '添加服务器'}</button>
      </form>
      <Show when={!data()?.sites.length}>
        <p class="site-subtle">登录后，服务器项目会出现在侧栏。本机文件不会自动上传。</p>
      </Show>
      <Show when={data()?.official && !data()?.sites.some(s => s.official)}>
        <button disabled={busy()} onClick={() => void act({ action: 'discover', origin: data()?.official })}>连接官方工作区</button>
      </Show>
      <For each={data()?.sites.filter(s => !s.cloud)}>{item => <article class="site-block">
        <div class="site-row">
          <strong>{item.alias || item.name} · {item.official ? '官方' : '自建'}</strong>
          <span class="site-status" data-active={item.status === 'online'}>{statuses[item.status]}</span>
        </div>
        <bdi class="site-origin">{item.origin}</bdi>
        <Show when={item.subject}>{user => <p>{item.status === 'online' ? '' : '上次登录 · '}
          {user().email} · {user().tenant}{item.status === 'online' && !item.remember ? ' · 仅本次' : ''}</p>}</Show>
        <Show when={item.warning}><p class="site-error">原设备撤销未确认，请在该站点核对。</p></Show>
        <Show when={item.status === 'review'}>
          <button disabled={busy()} onClick={() => void act({ action: 'discover', origin: item.origin })}>重新核对身份</button>
        </Show>
        <div class="site-actions">
          <Show when={item.status !== 'review' && item.status !== 'authorizing'} fallback={
            <Show when={item.status === 'authorizing'}>
              <button disabled={busy()} onClick={() => void act({ action: 'cancel', id: item.id })}>取消登录</button>
            </Show>
          }>
            <button disabled={busy()} onClick={() => void act({ action: 'discover', origin: item.origin })}>
              {item.status === 'online' ? '切换账号或空间' : '登录'}</button>
            <button disabled={busy()} onClick={() => void act({ action: 'check', id: item.id })}>核对状态</button>
            <button disabled={busy()} onClick={() => void act({ action: 'browser', id: item.id })}>在浏览器中打开</button>
            <Show when={item.subject}><button disabled={busy()} onClick={() => void act({ action: 'logout', id: item.id })}>退出本站</button></Show>
          </Show>
          <Show when={!item.official}><button class="site-danger" disabled={busy()} onClick={() => void remove(item)}>移除</button></Show>
        </div>
        <Show when={!item.official}>
          <details><summary>修改本机别名</summary>
            <form class="site-row" onSubmit={e => {
              e.preventDefault();
              void act({ action: 'alias', id: item.id, alias: String(new FormData(e.currentTarget).get('name') || '').trim() });
            }}>
              <input name="name" aria-label="修改本机别名" maxlength={50} value={item.alias} placeholder={item.name}/>
              <button disabled={busy()}>保存</button>
            </form>
          </details>
        </Show>
      </article>}</For>
    </>}>{item => <form class="site-stack site-signin" ref={form => { credentials = form; }}
      onSubmit={event => {
        event.preventDefault();
        if (busy()) return;
        const fields = new FormData(event.currentTarget);
        void act({ action: 'login', id: item.id, remember: remember(), invite: register(),
          email: String(fields.get('email') || '').trim(), password: String(fields.get('password') || ''),
          invitation: String(fields.get('invitation') || '').trim(), tenant: String(fields.get('tenant') || '') });
      }}>
      <div><strong>{item.alias || item.name}</strong><bdi class="site-origin">{item.origin}</bdi></div>
      <label>邮箱<input name="email" type="email" autocomplete="username" required maxlength={254}
        disabled={busy()} value={item.subject?.email || ''} onInput={() => setSpaces(undefined)} /></label>
      <label>密码<input name="password" type="password" required maxlength={1024}
        autocomplete={register() ? 'new-password' : 'current-password'} minlength={register() ? 12 : 1}
        placeholder={register() ? '至少 12 个字符' : ''} disabled={busy()} /></label>
      <Show when={register()}>
        <label>邀请码<input name="invitation" required autocomplete="off" maxlength={256} disabled={busy()} /></label>
      </Show>
      <Show when={spaces()}>{list => <label>选择空间
        <select name="tenant" required disabled={busy()}>
          <option value="">请选择</option>
          <For each={list()}>{space => <option value={space.id}>{space.name || space.id}</option>}</For>
        </select>
      </label>}</Show>
      <Show when={data()?.secure} fallback={<small>本次登录仅保持到应用关闭。</small>}>
        <label class="site-check"><input type="checkbox" checked={remember()} disabled={busy()}
          onChange={e => setRemember(e.currentTarget.checked)} />保持登录</label>
      </Show>
      <button class="site-primary" type="submit" disabled={busy()}>
        {busy() ? '连接中…' : register() ? '注册并登录' : '登录'}
      </button>
      <div class="site-row">
        <Show when={item.registration === 'invite'} fallback={<small>需要账号请联系管理员</small>}>
          <button type="button" class="site-link" disabled={busy()} onClick={() => {
            setRegister(!register()); setSpaces(undefined); setError('');
          }}>{register() ? '已有账号，去登录' : '使用邀请注册'}</button>
        </Show>
        <Show when={!data()?.sites.some(s => s.id === item.id)}>
          <button type="button" class="site-link" disabled={busy()} onClick={() => void act({ action: 'save', id: item.id })}>
            仅保存地址
          </button>
        </Show>
      </div>
    </form>}</Show>
    <Show when={error()}><p class="site-error" role="alert">{error()}</p></Show>
    <Show when={message()}><p role="status">{message()}</p></Show>
  </dialog></Portal>;
}
