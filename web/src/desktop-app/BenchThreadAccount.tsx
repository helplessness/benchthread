import { createEffect, createSignal, For, on, onCleanup, onMount, Show } from 'solid-js';
import { resourceDate, resourceReason, quotaLabel, type Quota, priceLabel } from '../api/resourceCatalog';
import { sessionStore } from '../stores/session';
import ResourceList from '../components/ResourceList';
import {
  accountBusy, benchAccount, changeAccount, membership, refreshAccount, remainingUses, officialName, officialStatus,
  type Benefit, type Membership,
} from './benchThread';
import './BenchThreadAccount.css';

const planState = {active: '使用中', pending: '待生效', expired: '已到期', revoked: '已撤销'};
const displayName = (email?: string) => email?.split('@')[0] || 'BenchThread';

function Portrait(props: { email?: string }) {
  return <span class="bt-avatar" aria-hidden="true">
    <Show when={props.email} fallback={
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" width="18" height="18" stroke-linecap="round">
        <circle cx="12" cy="8" r="3.5"/><path d="M5 20a7 7 0 0 1 14 0"/>
      </svg>
    }>{displayName(props.email).slice(0, 1).toUpperCase()}</Show>
  </span>;
}

function BenefitList(props: { title: string; pool: string; items: Benefit[]; quota?: Quota }) {
  return <section class="bt-section">
    <div class="bt-row"><h3>{props.title}</h3>
      <Show when={props.quota}>{q => <span class="bt-balance">{props.pool} · {quotaLabel(q())}</span>}</Show>
    </div>
    <Show when={props.quota}>{q => <>
      <progress max="100" aria-label={props.pool} value={q().percent}/>
      <Show when={q().settling}><small>用量结算中</small></Show>
    </>}</Show>
    <ResourceList label={props.title} each={props.items} fallback={<p class="bt-muted">暂无{props.title}</p>}>{item =>
      <div class="bt-benefit">
        <div class="bt-row">
          <div><strong>{item.name}</strong><Show when={item.end}>{end =>
            <small>{resourceDate(end())} 到期</small>
          }</Show></div>
          <div class="bt-balance" classList={{'bt-denied': !item.available}}>
            <strong>{!item.available ? resourceReason(item.reason) :
              item.kind === 'compute' && item.remaining != null ? remainingUses(item.remaining) : '可用'}</strong>
            <Show when={!item.available && item.kind === 'compute' && item.remaining != null}>
              <small>{remainingUses(item.remaining)}</small>
            </Show>
          </div>
        </div>
        <Show when={item.kind === 'compute' && item.quote}>{price => <details class="bt-pricing">
          <summary>查看计量规则</summary>
          <small>{priceLabel(price())}。按核实的实际用量结算，未用预留自动退回。无真实扣款。</small>
        </details>}</Show>
      </div>
    }</ResourceList>
  </section>;
}

function Rights(props: { member: Membership }) {
  const m = () => props.member;
  const selected = () => m().groups.find(group => group.selected)?.key || '';
  return <>
    <div class="bt-person">
      <Portrait email={m().email}/>
      <div><strong>{displayName(m().email)}</strong><small><bdi>{m().email}</bdi></small></div>
    </div>
    <section class="bt-section">
      <div class="bt-row bt-payer">
        <h3>权益归属</h3>
        <Show when={m().groups.length} fallback={<strong>个人</strong>}>
          <select aria-label="权益归属" disabled={accountBusy() || sessionStore.isRunning()}
            value={selected()} onChange={e => void changeAccount({ action: 'select', key: e.currentTarget.value || null })}>
            <option value="" selected={!selected()}>个人</option>
            <For each={m().groups}>{group =>
              <option value={group.key} selected={group.selected}>组织 · {group.name}</option>
            }</For>
          </select>
        </Show>
      </div>
      <Show when={sessionStore.isRunning() && m().groups.length}><p class="bt-muted">会话结束后可切换权益归属</p></Show>
      <ResourceList label="套餐" each={m().plans} fallback={<p class="bt-muted">当前没有套餐</p>}>{plan =>
        <div class="bt-row">
          <div><strong>{plan.name}</strong><small>{resourceDate(plan.start)} 至 {resourceDate(plan.end)}</small></div>
          <span classList={{'bt-balance': plan.status === 'active'}}>{planState[plan.status]}</span>
        </div>
      }</ResourceList>
    </section>
    <BenefitList title="官方模型" pool="模型额度" quota={m().balances?.model} items={m().resources.filter(r => r.kind === 'model')}/>
    <BenefitList title="计算服务" pool="计算额度" quota={m().balances?.compute} items={m().resources.filter(r => r.kind === 'compute')}/>
    <section class="bt-section bt-access">
      <p>{officialName()} · {officialStatus()}</p>
      <p>此电脑授权至 {resourceDate(m().expiresAt)}</p>
      <Show when={m().temporary}><p>当前环境无法安全保存授权，关闭应用后需重新登录。</p></Show>
      <Show when={m().renew}><p>授权即将到期，请退出后重新登录。</p></Show>
    </section>
    <footer>
      <button type="button" class="bt-secondary" disabled={accountBusy()} onClick={() => void refreshAccount()}>刷新权益</button>
      <button type="button" class="bt-leave" disabled={accountBusy()} onClick={() => void changeAccount({ action: 'logout' })}>
        退出并撤销此设备
      </button>
    </footer>
  </>;
}

function Login(props: { link: boolean }) {
  let email!: HTMLInputElement, password!: HTMLInputElement, consent!: HTMLInputElement;
  let space: HTMLSelectElement | undefined;
  const submit = async (event: SubmitEvent) => {
    event.preventDefault();
    if (accountBusy()) return;
    const done = changeAccount({ action: props.link ? 'link' : 'login', approved: consent.checked,
      email: email.value.trim(), password: password.value, space: space?.value });
    password.value = '';
    const result = await done;
    if ((result?.error || result?.spaces) && password.isConnected) password.focus();
  };
  onMount(() => email.focus());
  onCleanup(() => { password.value = ''; });
  return <form onSubmit={submit}>
    <p class="bt-intro">
      <Show when={props.link} fallback="登录不会上传工作区。使用官方模型时，会向所选模型发送相关对话和任务所需的记忆、知识库片段及工具结果。">
        首次使用，请验证「{benchAccount().station}」已有的站点成员身份。站点密码只发给该站点。
      </Show>
    </p>
    <label>{props.link ? '站点邮箱' : '账号邮箱'}
      <input type="email" ref={email} required maxLength={254} autocomplete="username" placeholder="请输入邮箱" disabled={accountBusy()}/>
    </label>
    <label>{props.link ? '站点密码' : '密码'}
      <input type="password" ref={password} required maxLength={props.link ? 1024 : 256} autocomplete="current-password"
        placeholder={props.link ? '请输入站点密码' : '请输入密码'} disabled={accountBusy()}/>
    </label>
    <Show when={benchAccount().spaces}>{spaces =>
      <label>站点空间
        <select aria-label="站点空间" required ref={space}>
          <option value="">请选择站点空间</option>
          <For each={spaces()}>{item => <option value={item.key}>{item.name}</option>}</For>
        </select>
      </label>
    }</Show>
    <label class="bt-consent">
      <input type="checkbox" ref={consent} required disabled={accountBusy()}/>
      <span>{props.link ? '确认将此站点账号关联到 ' + benchAccount().email :
        '授权这台电脑查看权益、使用官方模型并连接已开通的云端工作区。本机项目不会自动上传，授权可随时撤销。'}</span>
    </label>
    <button class="bt-primary" type="submit" disabled={accountBusy()}>
      {accountBusy() ? '正在验证…' : props.link ? '关联并继续' : '登录并授权'}
    </button>
  </form>;
}

function AccountDialog(props: { close: () => void }) {
  let panel!: HTMLDialogElement;
  const close = () => {
    if (accountBusy()) return;
    if (benchAccount().needsLink) void changeAccount({ action: 'cancel' });
    props.close();
  };
  onMount(() => panel.showModal());
  onCleanup(() => panel.close());
  return <dialog class="bt-dialog" ref={panel} aria-labelledby="bt-account-title"
    onCancel={e => { e.preventDefault(); close(); }}
    onClick={e => { if (e.target === panel) close(); }}>
    <div class="bt-dialog-body">
      <header>
        <h2 id="bt-account-title">{membership() || benchAccount().offline ? '账号与权益' :
          benchAccount().needsLink ? '关联站点账号' : '登录 BenchThread'}</h2>
        <Show when={benchAccount().trial}><span class="bt-trial">本地试用</span></Show>
        <button type="button" class="bt-close" aria-label="关闭账号窗口" onClick={close} disabled={accountBusy()}>
          <svg width="16" height="16" viewBox="0 0 16 16" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M3 3l10 10M3 13L13 3"/></svg>
        </button>
      </header>
      <Show when={benchAccount().error || benchAccount().notice}>{text =>
        <p class="bt-warning" role="alert">{text()}</p>
      }</Show>
      <Show when={benchAccount().offline}>
        <footer>
          <button class="bt-secondary" disabled={accountBusy()} onClick={() => void refreshAccount()}>重新连接</button>
          <button class="bt-leave" disabled={accountBusy()} onClick={() => void changeAccount({ action: 'logout' })}>在本机退出</button>
        </footer>
      </Show>
      <Show when={membership()}>{member => <Rights member={member()}/>}</Show>
      <Show when={!membership() && !benchAccount().offline}>
        <Show when={benchAccount().needsLink} fallback={<Login link={false}/>}><Login link={true}/></Show>
      </Show>
    </div>
  </dialog>;
}

export default function BenchThreadAccount() {
  const [open, setOpen] = createSignal(false);
  const show = () => { setOpen(true); void refreshAccount(); };
  onMount(() => {
    void changeAccount({ action: 'status' });
    window.addEventListener('tcode:benchthread-account', show);
    const visible = () => { if (!document.hidden && !open()) void refreshAccount(); };
    document.addEventListener('visibilitychange', visible);
    window.addEventListener('online', visible);
    onCleanup(() => {
      window.removeEventListener('tcode:benchthread-account', show);
      document.removeEventListener('visibilitychange', visible);
      window.removeEventListener('online', visible);
    });
  });
  createEffect(on(sessionStore.isRunning, (running, previous) => {
    if (!running && previous) void refreshAccount();
  }));
  let retryAfter = 1500;
  createEffect(() => {
    const signed = membership();
    if (!signed) return;
    const next = [signed.expiresAt, signed.expiresAt - 210, ...signed.resources.map(r => r.end || 0)]
      .map(s => s * 1000 - Date.now()).filter(ms => ms > 0);
    const settling = signed.resources.some(item => signed.balances?.[item.kind]?.settling && item.reason !== 'credit_review');
    const interval = settling ? retryAfter : 300000;
    retryAfter = settling ? Math.min(60000, retryAfter * 2) : 1500;
    const timer = window.setTimeout(() => { if (!document.hidden) void refreshAccount(); }, Math.min(interval, ...next) + 250);
    onCleanup(() => clearTimeout(timer));
  });
  const title = () => membership() ? '账号与权益' : benchAccount().offline ? '重新连接 BenchThread' : '登录 BenchThread';
  return <Show when={benchAccount().configured}>
    <div class="bt-entry">
      <button type="button" class="bt-profile" aria-label={title()} title={title()} aria-haspopup="dialog" onClick={show}>
        <Portrait email={membership()?.email}/>
        <span class="bt-caption">
          <bdi>{membership() ? displayName(membership()?.email) : title()}</bdi>
          <Show when={membership()}>{member => <small>{member().payer.name} · {member().plans.find(p => p.status === 'active')?.name || '查看权益'}</small>}</Show>
        </span>
      </button>
      <Show when={open()}><AccountDialog close={() => setOpen(false)}/></Show>
    </div>
  </Show>;
}
