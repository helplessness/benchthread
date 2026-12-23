import { For, Show, createSignal, onCleanup, onMount } from 'solid-js';
import { Portal } from 'solid-js/web';
import { desktop } from './bridge';
import { confirmAction } from '../components/FeedbackDialog';
import '../components/SiteAccount.css';

export type Connection = {
  id: string; name: string; origin: string; registration: 'invite' | 'admin'; alias: string;
  status: 'authorizing' | 'offline' | 'online' | 'reauth' | 'review' | 'checking';
  validUntil?: number; retryable?: boolean;
  instance?: string; binding?: string; subject?: { email: string; tenant: string; userId?: string }; remember: boolean; warning: boolean; official: boolean;
};
export type SiteAction = {
  action: 'list' | 'discover' | 'cancel' | 'save' | 'login' | 'logout' | 'remove' | 'check' | 'workspace' | 'alias' | 'browser' | 'mount' | 'release';
  page?: string;
  command?: Record<string, unknown>; binding?: string;
  id?: string; origin?: string; alias?: string; remember?: boolean; invite?: boolean;
};
export type SiteResult = { sites: Connection[]; secure: boolean; official: string;
  page?: string; workspace?: unknown; status?: number; retryable?: boolean; candidate?: Connection; unconfirmed?: boolean; error?: string };
const statuses = { authorizing: '等待浏览器确认', offline: '暂时离线', online: '已连接',
  reauth: '未登录', review: '请核对服务器', checking: '正在验证' };
const warning = '本机已退出，服务器撤销未确认。请登录该站点，在「账号与空间」核对并撤销原设备。';

// Site results contain display data only. Keep an open dialog in sync with
// the main process when a device has been revoked in another browser.
const [checked, setChecked] = createSignal<SiteResult>();

export function knownSite(id: string, origin: string) {
  return checked()?.sites.find(item => item.id === id && item.origin === origin);
}

// Resume an existing connection only. Authorization, origin checks and
// account-change confirmation are identical to the account sheet.
export async function loginAgain(id: string, origin: string) {
  const site = knownSite(id, origin);
  if (!site || site.status !== 'reauth') return false;
  const result = await desktop?.siteAccount?.({ action: 'login', id, remember: site.remember });
  const next = result?.sites ? result : await desktop?.siteAccount?.({ action: 'list' });
  if (next?.sites) {
    setChecked(next);
    window.dispatchEvent(new Event('tcode:site-connections'));
  }
  if (!result || result.error) throw Error(result?.error || '登录未完成');
  return true;
}

export async function cancelLogin(id: string) {
  await desktop?.siteAccount?.({ action: 'cancel', id });
}

export function monitorConnections() {
  onMount(() => {
    if (!desktop?.siteAccount) return;
    let pending = false, last = 0;
    const check = () => {
      if (document.hidden || pending || Date.now() - last < 12000) return;
      last = Date.now(); pending = true;
      void desktop?.siteAccount?.({ action: 'check' }).then(result => {
        if (result?.sites && !result.error) {
          const changed = JSON.stringify(checked()?.sites) !== JSON.stringify(result.sites);
          setChecked(result);
          if (changed) {
            // A cold status check may arrive after a picker has already pinned this device.
            const only = result.sites.length === 1 ? result.sites[0] : undefined;
            const verifiedBinding = only?.status === 'online' ? only.binding : undefined;
            window.dispatchEvent(new CustomEvent('tcode:site-connections', { detail: { verifiedBinding } }));
          }
        }
      }).catch(() => {}).finally(() => { pending = false; });
    };
    check();
    window.addEventListener('focus', check);
    const timer = window.setInterval(check, 60000);
    onCleanup(() => { window.removeEventListener('focus', check); window.clearInterval(timer); });
  });
}

export default function SiteConnections(props: { onClose: () => void }) {
  const data = checked, setData = setChecked;
  const [target, setTarget] = createSignal<Connection>();
  const [remember, setRemember] = createSignal(false);
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [message, setMessage] = createSignal('');
  const [url, setUrl] = createSignal('');
  const [alias, setAlias] = createSignal('');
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
      const changed = JSON.stringify(data()?.sites) !== JSON.stringify(result.sites);
      setData(result);
      if ((payload.action === 'list' && changed) ||
          ['login', 'logout', 'remove', 'check', 'alias', 'save'].includes(payload.action)) {
        window.dispatchEvent(new Event('tcode:site-connections'));
      }
      setTarget(result.candidate);
      if (result.candidate) setRemember(result.secure);
      if (payload.action === 'login' || payload.action === 'save') {
        setAlias('');
        setUrl('');
        setMessage(payload.action === 'save' ? '仅保存了站点地址。' : '已核对站点身份。本机任务仍在这里运行。');
      }
      if (result.unconfirmed) setMessage(warning);
    } catch (cause) {
      if (request === number) {
        setError(cause instanceof Error ? cause.message : '站点操作未完成');
        const next = await desktop?.siteAccount?.({ action: 'list' }).catch(() => undefined);
        if (next?.sites && number === request) setData(next);
      }
    } finally { if (request === number) setBusy(false); }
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
    void act({ action: 'list' });
    onCleanup(() => {
      number++;
      if (target()) void desktop?.siteAccount?.({ action: 'cancel', id: target()!.id }).catch(() => {});
    });
  });

  return <Portal><dialog class="site-dialog site-pane" ref={dialog} aria-labelledby="sites-heading"
    onCancel={event => { event.preventDefault(); close(); }}>
    <header class="site-row">
      <h2 id="sites-heading">{target() ? '连接服务器' : '服务器连接'}</h2>
      <button type="button" onClick={close} disabled={!target() && busy()}>{target() ? '取消' : '关闭'}</button>
    </header>
    <Show when={target()} keyed fallback={<>
      <p class="site-subtle">登录后，本站项目会出现在侧栏。本机文件不会自动上传。</p>
      <form class="site-stack" onSubmit={e => { e.preventDefault(); void act({ action: 'discover', origin: url(), alias: alias() }); }}>
        <label>服务器地址<input placeholder="https://lab.example.org" type="url" required value={url()}
          onInput={e => setUrl(e.currentTarget.value)} /></label>
        <div class="site-row">
          <input aria-label="本机别名" maxlength={50} placeholder="本机别名（可选）" value={alias()} onInput={e => setAlias(e.currentTarget.value)} />
          <button class="site-primary" type="submit" disabled={busy()}>添加服务器</button>
        </div>
      </form>
      <Show when={data()?.official && !data()?.sites.some(s => s.official)}>
        <button disabled={busy()} onClick={() => void act({ action: 'discover', origin: data()?.official })}>连接官方站点</button>
      </Show>
      <For each={data()?.sites}>{item => <article class="site-block">
        <div class="site-row">
          <strong>{item.alias || item.name} · {item.official ? '官方' : '自建'}</strong>
          <span class="site-status" data-active={item.status === 'online'}>{statuses[item.status]}</span>
        </div>
        <bdi class="site-origin">{item.origin}</bdi>
        <Show when={item.subject}>{user => <p>{item.status === 'online' ? '' : '上次登录 · '}
          {user().email} · {user().tenant}{item.status === 'online' && !item.remember ? ' · 仅本次' : ''}</p>}</Show>
        <Show when={item.warning}><p class="site-error">原设备撤销未确认，请在该站点核对。</p></Show>
        <Show when={item.status === 'review'}><p>服务器身份已变化，已停止连接。核实新地址后再移除并重新添加。</p></Show>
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
    </>}>{item => <>
      <section class="site-stack">
        <strong>{item.name} · {item.official ? '官方' : '自建'}</strong>
        <bdi class="site-origin">{item.origin}</bdi>
        <p>在系统浏览器核对域名并登录。密码和邀请码只在该站点填写，其他连接保持不变。</p>
        <Show when={item.registration === 'admin'}><p>没有账号？请联系本站管理员开户。</p></Show>
        <Show when={data()?.secure} fallback={<p>系统凭据存储不可用，本次登录仅保持到应用关闭。</p>}>
          <label class="site-check"><input type="checkbox" checked={remember()} disabled={busy()}
            onChange={e => setRemember(e.currentTarget.checked)} />在这台设备保持本站登录</label>
        </Show>
        <Show when={busy()} fallback={<div class="site-actions">
          <button class="site-primary" onClick={() => void act({ action: 'login', id: item.id, remember: remember() })}>登录已有账号</button>
          <Show when={item.registration === 'invite'}>
            <button onClick={() => void act({ action: 'login', id: item.id, remember: remember(), invite: true })}>使用邀请注册</button>
          </Show>
          <Show when={!data()?.sites.some(row => row.id === item.id)}>
            <button onClick={() => void act({ action: 'save', id: item.id })}>仅保存地址</button>
          </Show>
        </div>}><p role="status">等待浏览器确认。已注册但未连上时，可重新使用已有账号登录。</p></Show>
      </section>
    </>}</Show>
    <Show when={error()}><p class="site-error" role="alert">{error()}</p></Show>
    <Show when={message()}><p role="status">{message()}</p></Show>
  </dialog></Portal>;
}
