import { createSignal, For, onMount, Show } from 'solid-js';
import { listTenants, login, logout, setTenantEnabled, switchTenant, type TenantSummary } from '../api/auth';
import { changeSiteSession, leavePage, siteName, siteRegistration, siteRequest, siteUser } from '../siteSession';
import '../components/SiteAccount.css';

export const approving = () => location.pathname === '/desktop-authorize';
export const roleLabel = (value?: string) => value === 'owner' ? '所有者' : value === 'admin' ? '管理员' : '成员';

function submitIdentity(action: () => Promise<unknown>) {
  return changeSiteSession(async () => {
    await action();
    const url = new URL(location.href);
    url.searchParams.delete('join');
    history.replaceState(null, '', url);
  });
}

export function JoinForm(props: { onCancel: () => void }) {
  const me = siteUser();
  const request_id = crypto.randomUUID();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy()) return;
    setBusy(true);
    const data = new FormData(event.currentTarget as HTMLFormElement);
    try {
      await submitIdentity(() => siteRequest('invitations/accept', {
        request_id, invitation: String(data.get('invitation')).trim(),
        ...(me ? { recover_private: data.has('recover') } : {
          email: data.get('email'), name: data.get('name'), password: data.get('password'),
        }),
      }));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '未收到确认。若已建号，请先登录后核对空间。');
      setBusy(false);
    }
  }
  return <form class="site-stack" onSubmit={submit}>
    <Show when={!me} fallback={<p>以 {me?.email} 加入邀请指定的空间。</p>}>
      <label>受邀邮箱<input name="email" required type="email" autocomplete="username" /></label>
      <label>姓名<input name="name" maxlength={120} autocomplete="name" /></label>
      <label>本站新密码<input name="password" type="password" required minlength={12} placeholder="至少 12 个字符" autocomplete="new-password" /></label>
    </Show>
    <label>邀请码<input name="invitation" type="password" required autocomplete="off" /></label>
    <Show when={me}><label class="site-check"><input type="checkbox" name="recover" />
      重新加入时，恢复自己原有的私有资料。旧分享和任务授权保持关闭。</label></Show>
    <Show when={error()}><p class="site-error" role="alert">{error()}</p></Show>
    <div class="site-actions">
      <button class="site-primary" type="submit" disabled={busy()}>{me ? '接受邀请' : '注册并接受邀请'}</button>
      <button type="button" disabled={busy()} onClick={props.onCancel}>{me ? '取消' : '已有本站账号，去登录'}</button>
    </div>
  </form>;
}

function Login(props: { join: () => void }) {
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy()) return;
    const form = new FormData(event.currentTarget as HTMLFormElement);
    setBusy(true);
    try {
      await submitIdentity(() => login(String(form.get('email')).trim(), String(form.get('password'))));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '请检查网络后重试');
      setBusy(false);
    }
  }
  return <form class="site-stack" onSubmit={submit}>
    <label>邮箱<input name="email" required type="email" autocomplete="username" /></label>
    <label>密码<input name="password" type="password" required autocomplete="current-password" /></label>
    <Show when={error()}><p class="site-error" role="alert">{error()}</p></Show>
    <button type="submit" class="site-primary" disabled={busy()}>{busy() ? '登录中…' : '登录'}</button>
    <Show when={siteRegistration() === 'invite'} fallback={<p class="site-subtle">没有账号？请联系本站管理员开户。</p>}>
      <button type="button" disabled={busy()} onClick={props.join}>使用邀请注册</button>
    </Show>
  </form>;
}

export function Spaces(props: { manage?: boolean; join: () => void }) {
  const me = siteUser()!;
  const [spaces, setSpaces] = createSignal<TenantSummary[]>([]);
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [loaded, setLoaded] = createSignal(false);
  const selected = () => spaces().find(t => t.tenant_id === me.tenant_id && t.status === 'active');

  async function run(job: () => Promise<void>) {
    if (busy()) return;
    setBusy(true);
    setError('');
    try { await job(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '未收到确认，请重新打开站点'); }
    finally { setBusy(false); }
  }
  onMount(() => void run(async () => {
    setSpaces((await listTenants()).tenants);
    setLoaded(true);
  }));
  async function decide(allow: boolean) {
    const request_id = new URLSearchParams(location.search).get('request');
    if (!request_id || !/^[\w-]{43}$/.test(request_id)) throw Error('无效的桌面请求，请回到桌面重新连接');
    const result = await siteRequest<{redirect_uri: string; fields: Record<string, string>}>('devices/approve',
      { request_id, tenant_id: me.tenant_id, allow, workspace_access: allow, web_workspace: allow });
    if (!/^http:\/\/127\.0\.0\.1:\d{4,5}\/tcode\/return\/[\w-]{32}$/.test(result.redirect_uri) ||
        result.fields.iss !== location.origin) throw Error('无法确认桌面接收地址');
    const form = document.createElement('form');
    form.action = result.redirect_uri;
    form.method = 'post';
    for (const key of ['state', 'iss', allow ? 'code' : 'error']) {
      const item = document.createElement('input');
      item.type = 'hidden';
      item.name = key;
      item.value = result.fields[key];
      form.appendChild(item);
    }
    document.body.appendChild(form);
    form.submit();
    window.addEventListener('pagehide', () => form.remove(), { once: true });
  }
  return <section class="site-stack">
    <Show when={!props.manage}><strong>{me.email}</strong></Show>
    <Show when={loaded() && !spaces().length}><p>你还没有可用空间。请接受邀请或联系管理员。</p></Show>
    <For each={spaces()}>{item => <div class="site-row site-space" data-active={me.tenant_id === item.tenant_id}>
      <div><strong>{item.name}</strong><small>{roleLabel(item.role)} · {item.slug}</small></div>
      <Show when={me.tenant_id !== item.tenant_id} fallback={<span class="site-status" data-active>当前空间</span>}>
        <Show when={item.status === 'active'} fallback={
          <Show when={item.role === 'owner'} fallback={<span>已暂停</span>}>
            <button disabled={busy()} onClick={() => void run(async () => {
              await setTenantEnabled(item.tenant_id, true);
              leavePage();
            })}>恢复空间</button>
          </Show>}>
          <button disabled={busy()} onClick={() => void run(() =>
            submitIdentity(() => switchTenant(item.tenant_id)))}>进入此空间</button>
        </Show>
      </Show>
    </div>}</For>
    <Show when={approving() && selected()}>
      <p>仅允许你刚刚发起的连接。桌面可以用当前身份操作本站工作区，收发消息，管理项目、文件、任务和研究资料。不会自动同步本机文件或授予电脑控制权限。</p>
      <div class="site-actions">
        <button class="site-primary" disabled={busy()} onClick={() => void run(() => decide(true))}>允许连接桌面</button>
        <button disabled={busy()} onClick={() => void run(() => decide(false))}>拒绝</button>
      </div>
    </Show>
    <div class="site-actions">
      <Show when={siteRegistration() === 'invite'}><button disabled={busy()} onClick={props.join}>接受其他邀请</button></Show>
      <Show when={!props.manage}>
        <button disabled={busy()} onClick={() => void run(() => submitIdentity(logout))}>换账号</button>
      </Show>
    </div>
    <Show when={error()}><p role="alert" class="site-error">{error()}</p></Show>
  </section>;
}

export default function SiteAccess() {
  const me = siteUser();
  const [join, setJoin] = createSignal(siteRegistration() === 'invite' &&
    new URLSearchParams(location.search).get('join') === '1');
  const title = () => join() ? (me ? '接受邀请' : '使用邀请注册') : !me ? '登录站点'
    : approving() && me.tenant_id ? '确认桌面连接' : '选择空间';
  return <main class="site-access">
    <section class="site-pane site-access-form">
      <header class="site-stack">
        <div class="site-wordmark">TCode</div>
        <h1>{title()}</h1>
        <div><strong>{siteName()}</strong><bdi class="site-origin">{location.origin}</bdi></div>
      </header>
      <Show when={join()} fallback={
        <Show when={me} fallback={<Login join={() => setJoin(true)} />}>
          <Spaces join={() => setJoin(true)} />
        </Show>
      }>
        <JoinForm onCancel={() => setJoin(false)} />
      </Show>
    </section>
  </main>;
}
