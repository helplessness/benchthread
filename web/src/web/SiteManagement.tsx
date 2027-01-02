import { For, Show, createSignal, onCleanup, onMount } from 'solid-js';
import { Portal } from 'solid-js/web';
import { createTenant, listTenantMembers, removeTenantMember, renameTenant, setTenantEnabled,
  updateTenantMemberRole, type TenantMember } from '../api/auth';
import { confirmAction } from '../components/FeedbackDialog';
import { deviceDate } from '../api/resourceCatalog';
import { capabilities, externalIdentity, leavePage, siteRegistration, siteRequest, siteUser } from '../siteSession';
import ExternalAccount from './ExternalAccount';
import SiteResources from './SiteResources';
import IntegrationAccess from './IntegrationAccess';
import SharedReading from './SharedReading';
import { JoinForm, Spaces, roleLabel } from './SiteAccess';

type Device = { id: string; active: boolean; created: number };
type Invite = { id: string; email: string; expires: number };

export default function SiteManagement(props: { close: () => void }) {
  const user = siteUser()!;
  const tenant = user.tenant_id;
  const local = !externalIdentity()?.external_session;
  const owner = local && user.role === 'owner';
  const manager = local && (owner || user.role === 'admin');
  const invites = siteRegistration() === 'invite';
  const path = 'tenants/' + encodeURIComponent(tenant) + '/invitations';
  const [joining, setJoining] = createSignal(false);
  const [devices, setDevices] = createSignal<Device[]>([]);
  const [members, setMembers] = createSignal<TenantMember[]>([]);
  const [pending, setPending] = createSignal<Invite[]>([]);
  const [issued, setIssued] = createSignal<{ id: string; invitation: string }>();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  let dialog!: HTMLDialogElement;

  async function refresh() {
    if (local) setDevices((await siteRequest<{devices: Device[]}>('devices')).devices.filter(d => d.active));
    if (manager) {
      setMembers(await listTenantMembers(tenant));
      if (invites) setPending((await siteRequest<{invitations: Invite[]}>(path)).invitations);
    }
  }
  async function run(job: () => Promise<unknown>, reboot = false) {
    if (busy()) return;
    setBusy(true);
    setError('');
    try {
      await job();
      if (reboot) leavePage();
      else await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '未收到确认，请刷新核对');
    } finally { setBusy(false); }
  }
  onMount(() => {
    dialog.showModal();
    void run(async () => {});
    onCleanup(() => dialog.close());
  });
  function issue(event: SubmitEvent, invite: boolean) {
    event.preventDefault();
    const form = event.currentTarget as HTMLFormElement;
    const data = new FormData(form);
    const account = { email: String(data.get('email')).trim(), role: data.get('role') };
    void run(async () => {
      if (invite) setIssued(await siteRequest<{id: string; invitation: string}>(path, {
        ...account, recover_private: data.has('recover'),
      }));
      else await siteRequest('admin/users', { ...account, password: data.get('password') });
      form.reset();
    });
  }
  function memberForm(invite: boolean) {
    return <form class="site-stack" onSubmit={event => issue(event, invite)}>
      <label>邮箱<input type="email" name="email" autocomplete="off" required /></label>
      <Show when={!invite}><label>初始密码<input type="password" name="password" autocomplete="new-password" required minlength={12} /></label></Show>
      <label>角色<select name="role"><option value="member">成员</option>
        <Show when={owner}><option value="admin">空间管理员</option></Show>
      </select></label>
      <Show when={owner && invite}><label class="site-check"><input type="checkbox" name="recover" />
        邀请已移除成员重新加入，允许本人确认恢复私有资料</label></Show>
      <button disabled={busy()} class="site-primary" type="submit">{invite ? '生成一次性邀请码' : '创建本站账号'}</button>
    </form>;
  }

  return <Portal><dialog ref={dialog} class="site-pane site-dialog site-management" aria-labelledby="account-heading"
    onCancel={event => { event.preventDefault(); if (!busy()) props.close(); }}>
    <header class="site-row"><div><h2 id="account-heading">账号与空间</h2><bdi class="site-origin">{location.host}</bdi></div>
      <button disabled={busy()} onClick={props.close}>关闭</button></header>
    <p>{user.email} · {roleLabel(user.role)}</p>
    <Show when={error()}><p class="site-error" role="alert">{error()}</p></Show>
    <ExternalAccount disabled={busy()} />
    <SiteResources disabled={busy()} />
    <Show when={local} fallback={
      <p class="site-subtle">当前授权仅限此空间。切换空间或管理本站成员，请先退出并用本站密码登录。</p>
    }>
      <Show when={joining()} fallback={<Spaces manage join={() => setJoining(true)} />}>
        <JoinForm onCancel={() => setJoining(false)} />
      </Show>
    </Show>
    <Show when={!capabilities()?.execution}><p class="site-subtle">
      本站未开放命令执行。{capabilities()?.compute ? '在会话中描述计算需求，到“远程计算”查看进度和结果。' : ''}
    </p></Show>
    <Show when={capabilities()?.wiki}><SharedReading /></Show>
    <Show when={local}><details class="site-block" open><summary>当前空间的桌面设备</summary>
      <For each={devices()} fallback={<small>没有已授权的桌面设备。</small>}>{(item, index) =>
        <div class="site-row"><span>桌面端 {index() + 1}<small>{deviceDate(item.created)} 登录</small></span>
          <button disabled={busy()} onClick={async () => {
            if (await confirmAction('桌面端 ' + (index() + 1) + '（' + deviceDate(item.created) + ' 登录）将无法继续访问本站。', { title: '撤销设备授权', confirmLabel: '撤销' })) {
              void run(() => siteRequest('devices/' + item.id, undefined, 'DELETE'));
            }
          }}>撤销设备</button></div>}
      </For>
    </details></Show>
    <Show when={local && capabilities()?.compute}><IntegrationAccess/></Show>
    <Show when={manager && invites}><details class="site-block">
      <summary>邀请成员</summary>
      {memberForm(true)}
      <Show when={issued()}>{value => <label>邀请码只显示一次，请私下交给受邀人。有效期为 24 小时。
        <input readonly value={value().invitation} onFocus={e => e.currentTarget.select()} /></label>}</Show>
      <For each={pending()}>{item => <div class="site-row"><span>{item.email}</span>
        <button disabled={busy()} onClick={() => void run(async () => {
          await siteRequest(path + '/' + item.id, undefined, 'DELETE');
          if (issued()?.id === item.id) setIssued(undefined);
        })}>撤销邀请</button>
      </div>}</For>
    </details></Show>
    <Show when={manager && user.site_admin}>
      <details class="site-block"><summary>管理员开户</summary>{memberForm(false)}</details>
    </Show>
    <Show when={manager}><details class="site-block">
      <summary>管理当前空间</summary>
      <For each={members()}>{item => <div class="site-row site-member">
        <span>{item.email}</span>
        <Show when={owner && item.user_id !== user.user_id} fallback={<span>{roleLabel(item.role)}</span>}>
          <select aria-label={'更改 ' + item.email + ' 的角色'} disabled={busy()} value={item.role} onChange={async event => {
            const role = event.currentTarget.value;
            event.currentTarget.value = item.role;
            if (await confirmAction('将 ' + item.email + ' 改为' + roleLabel(role) + '？该成员需要重新登录。')) {
              void run(() => updateTenantMemberRole(tenant, item.user_id, role));
            }
          }}><option value="member">成员</option><option value="admin">管理员</option><option value="owner">所有者</option></select>
        </Show>
        <Show when={item.user_id !== user.user_id && (owner || item.role === 'member')}>
          <button disabled={busy()} onClick={async () => {
            if (await confirmAction('将 ' + item.email + ' 移出当前空间？私有资料会隔离保留。')) {
              void run(() => removeTenantMember(tenant, item.user_id));
            }
          }}>移除</button>
        </Show>
      </div>}</For>
      <form class="site-row" onSubmit={e => {
        e.preventDefault();
        const name = String(new FormData(e.currentTarget).get('name')).trim();
        void run(() => renameTenant(tenant, name), true);
      }}>
        <input name="name" required aria-label="空间新名称" placeholder="空间新名称" maxlength={120} />
        <button disabled={busy()} type="submit">重命名</button>
      </form>
      <Show when={owner}><button class="site-danger" disabled={busy()} onClick={async () => {
        if (await confirmAction('所有成员将退出当前空间，已停用的计划不会自动恢复。', { title: '暂停空间', confirmLabel: '暂停' })) {
          void run(() => setTenantEnabled(tenant, false), true);
        }
      }}>暂停当前空间</button></Show>
    </details></Show>
    <Show when={user.site_admin}><details class="site-block">
      <summary>创建空间</summary>
      <form class="site-stack" onSubmit={event => {
        event.preventDefault();
        const values = new FormData(event.currentTarget);
        void run(() => createTenant(String(values.get('slug')).trim(), String(values.get('name')).trim()), true);
      }}>
        <label>名称<input name="name" required maxlength={120} /></label>
        <label>短名称<input name="slug" required placeholder="英文字母、数字、下划线或连字符" /></label>
        <button class="site-primary" disabled={busy()} type="submit">创建空间</button>
      </form>
    </details></Show>
  </dialog></Portal>;
}
