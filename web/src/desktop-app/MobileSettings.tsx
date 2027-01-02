import { createMemo, createSignal, For, onCleanup, onMount, Show } from 'solid-js';
import { renderSVG } from 'uqr';
import { confirmAction } from '../components/FeedbackDialog';
import { StudioGlyph } from '../components/StudioGlyph';
import { desktop } from './bridge';
import MobileDirectory, { type DirectoryAction, type DirectoryMode } from './MobileDirectory';
import { phoneGrant, phoneLevels, baseOptions, scopes, grantLabel, type PhoneOptions, type PhoneAccess } from '../mobile/access';
import './MobileSettings.css';

type Choice = { session: string; workspace: string; workspace_name?: string; generation: number; created: number; title: string };
type Pending = { id: string; code: string; expires: number; name: string; session: string; approved: boolean; access: PhoneAccess; options?: PhoneOptions; android?:boolean };
type Device = { id: string; name: string; session: string; workspace: string; expires: number; access: PhoneAccess; options?: PhoneOptions; remembered?:boolean };
type Channel = 'lan' | 'quick';
const officialStates = { starting:'申请待重试', pending:'等待账号确认', provisioning:'正在分配', active:'已开通',
  expired:'已过期', suspended:'已停用', revoked:'已撤销', conflict:'地址冲突', inactive:'连接凭据已失效' };
type Preparing = { phase: 'prepare' | 'download' | 'connect' | 'verify'; percent: number };
export type MobileStatus = {
  routeMode?: DirectoryMode; routeExternal?: boolean; supportsComputer?: boolean;
  configRevision?: number; officialAvailable?: boolean;
  official?: { state:'starting'|'pending'|'provisioning'|'active'|'expired'|'suspended'|'revoked'|'conflict'|'inactive';
    issuer:string; code?:string; operation?:string; ready:boolean; verified:boolean; canRotate:boolean };
  fixed?: string; directory?: string; launchAtLogin?: boolean; recovering?: boolean; change?: number;
  enabled: boolean; keepAwake?: boolean; paused?: boolean; origin?: string; devices: Device[]; pending?: Pending;
  connected?: string[]; addresses: string[]; choices?: Choice[]; invitation?: string;
  activeChannels?: Channel[]; progress?: Preparing; problem?: string;
};
export type MobileAction = { channel?: Channel; options?: PhoneOptions } & (
  | DirectoryAction
  | { action: 'awake' | 'launch-at-login'; enabled: boolean }
  | { action: 'choices' | 'status' | 'stop' }
  | { action: 'start'; channel: 'quick'; selection: Choice; access: PhoneAccess; consent: true }
  | { action: 'start'; address: string; hostname: string; port: number; dedicated: boolean;
      selection?: Choice; restore?: string[]; access?: PhoneAccess; channel?: 'lan' }
  | { action: 'invite'; selection: Choice; access: PhoneAccess }
  | { action: 'decide'; id: string; approve: boolean; access?: PhoneAccess; remember?:boolean }
  | { action: 'remove'; id: string });
export type MobileResult = MobileStatus | { error: string } | { cancelled: true } | { locked: true }
  | { accounts: {id:string;name:string}[] };

export default function MobileSettings(props: { sessionId?: string }) {
  const [channel, setChannel] = createSignal<Channel>('quick');
  const remote = () => channel() === 'quick';
  const [preparing, setPreparing] = createSignal<Preparing>();
  const [startedAt, setStartedAt] = createSignal(0);
  const waiting = () => Math.max(0, Math.floor((clock() - startedAt()) / 1000));
  const waitLabel = () => waiting() < 60 ? `${waiting()} 秒` : `${Math.floor(waiting()/60)} 分 ${waiting()%60} 秒`;
  const [cancelling, setCancelling] = createSignal(false);
  const [status, setStatus] = createSignal<MobileStatus>();
  const [address, setAddress] = createSignal('');
  const [hostname, setHostname] = createSignal('');
  const [port, setPort] = createSignal(18443);
  const [dedicated, setDedicated] = createSignal(false);
  const [locked, setLocked] = createSignal(false);
  const [query, setQuery] = createSignal('');
  const [choices, setChoices] = createSignal<Choice[]>([]);
  const [session, setSession] = createSignal(props.sessionId ?? '');
  const [access, grant] = createSignal<PhoneAccess>('view');
  const [options, setOptions] = createSignal<PhoneOptions>(baseOptions);
  const [remember, setRemember] = createSignal(true);
  const [expired, setExpired] = createSignal(false);
  function setAccess(next: PhoneAccess) {
    grant(next);
    setOptions(current => ({ ...baseOptions, scope: current.scope }));
  }
  function resetGrant() { setExpired(false); grant('view'); setOptions(baseOptions); }
  const [invitation, setInvitation] = createSignal('');
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [editingDirectory, setEditingDirectory] = createSignal(false);
  const [directoryBusy, setDirectoryBusy] = createSignal(false);
  const [clock, setClock] = createSignal(Date.now());
  const [copied, setCopied] = createSignal('');
  async function copyAddress() {
    const url=status()?.origin;
    if (!url) return;
    try { await navigator.clipboard.writeText(url); setCopied(url); }
    catch { setError('请手动复制上方网址。'); }
  }
  let closed = false, serial = 0, reading = false;
  const choice = () => choices().find(row => row.session === session());
  const pending = createMemo(() => status()?.pending, undefined, {
    equals: (a, b) => a?.id === b?.id && a?.code === b?.code && a?.approved === b?.approved,
  });
  const matches = createMemo(() => {
    const filter = query().trim().toLowerCase();
    return !filter || pending() ? choices()
      : choices().filter(c => ((c.workspace_name || c.workspace) + ' ' + c.title).toLowerCase().includes(filter));
  });
  const restore = () => !remote() && !status()?.enabled && !!status()?.devices.length;
  // An automatic reconnect belongs to the desktop, not this settings page.
  const recovering = () => remote() && !preparing() && !status()?.enabled && !!status()?.recovering;
  const label = (id: string) => {
    const item = choices().find(row => row.session === id);
    return item ? (item.workspace_name || item.workspace) + ' · ' + item.title : '原会话暂不可用';
  };
  const portValid = () => Number.isInteger(port()) && port() >= 1024 && port() <= 65535;
  const left = () => Math.max(0, Math.ceil((pending()?.expires || 0) - clock() / 1000));
  const qr = createMemo(() => invitation() ? 'data:image/svg+xml;charset=utf-8,' +
    encodeURIComponent(renderSVG(invitation(), { ecc: 'M', border: 4 })) : '');

  const preparingLabel = () => {
    switch (preparing()?.phase) {
      case 'download': return '首次下载连接组件 · ' + preparing()!.percent + '%';
      case 'connect': return status()?.official ? '正在连接托管测试入口…' : '正在连接 Cloudflare…';
      case 'verify': return status()?.official ? '正在验证托管地址…' : status()?.fixed ? '正在验证自建地址…' : '正在验证临时地址…';
      default: return '正在准备远程访问…';
    }
  };
  function selectChannel(next: Channel) {
    if (next === channel() || busy() || directoryBusy() || pending()) return;
    setChannel(next);
    resetGrant(); setError(''); setStatus(undefined); setInvitation('');
    setQuery(''); setDedicated(false);
    void run({ action: 'choices' });
  }
  async function cancelStart() {
    if (cancelling() || !preparing()) return;
    setCancelling(true);
    ++serial;
    let uncertain = false;
    try {
      const result = await desktop!.mobileAccess!({ action: 'stop', channel: 'quick' });
      uncertain = 'error' in result;
    } catch {
      uncertain = true;
    } finally {
      setPreparing(); setBusy(false); setCancelling(false);
      if (!closed) {
        await run({ action: 'choices' });
        if (!closed && uncertain && status()?.enabled) setError('远程访问仍然开启，请点击「关闭访问」。');
      }
    }
  }
  async function progress() {
    if (reading || closed || cancelling()) return;
    const id = serial;
    reading = true;
    try {
      const result = await desktop!.mobileAccess!({ action: 'status', channel: 'quick' });
      if (!closed && serial === id && 'progress' in result && result.progress) setPreparing(result.progress);
    } catch { /* The start request carries the final result. */ }
    finally { reading = false; }
  }

  async function run(payload: MobileAction, polling = false) {
    if (busy() || directoryBusy() || closed || (polling && reading)) return;
    if (polling) reading = true;
    else { setBusy(true); setError(''); }
    const current = ++serial;
    const mode = channel();
    if (payload.action === 'start' && remote()) {
      setStartedAt(Date.now());
      setPreparing({ phase: 'prepare', percent: 0 });
    }
    try {
      const data = await desktop!.mobileAccess!({ channel: mode, ...payload } as MobileAction);
      if (closed || current !== serial || 'cancelled' in data || 'accounts' in data) return;
      if ('locked' in data) {
        setLocked(true); setStatus(undefined); setInvitation(''); setQuery(''); setChoices([]);
        setError(''); setDedicated(false); resetGrant();
        return;
      }
      setLocked(false);
      if ('error' in data) { setError(data.error); return; }
      if (data.choices) {
        setChoices(data.choices);
        if (!choice()) setSession('');
      }
      const previousInvite = pending();
      if (previousInvite?.id !== data.pending?.id) setRemember(true);
      if (data.pending) {
        setExpired(false);
        setSession(data.pending.session);
        grant(data.pending.access || 'view');
        setOptions(data.pending.options ?? baseOptions);
      } else if (previousInvite || expired()) {
        // Keep only the form for an unscanned QR that expired in this open panel.
        // Never renew a token or recycle a claim, approval or device binding.
        const timedOut = previousInvite && !previousInvite.code && !previousInvite.approved &&
          !!invitation() && previousInvite.expires * 1000 <= Date.now() &&
          previousInvite.session === choice()?.session;
        if (payload.action === 'status' && data.enabled && !data.paused && !data.problem &&
            status()?.origin === data.origin && choice() && (timedOut || expired())) {
          setExpired(true);
        } else resetGrant();
      }
      if (data.invitation || data.pending?.id !== pending()?.id || data.pending?.code || !data.pending) {
        setInvitation(data.invitation ?? '');
      }
      if (!remote() && data.origin && !data.enabled && !status()) {
        const previous = new URL(data.origin);
        setPort(Number(previous.port));
        if (data.addresses.includes(previous.hostname)) setAddress(previous.hostname);
        else if (!/^[0-9.]+$/.test(previous.hostname)) setHostname(previous.hostname);
      }
      if (!remote() && !data.addresses.includes(address())) {
        setDedicated(false);
        setAddress(data.addresses[0] ?? '');
      }
      const refresh = payload.action === 'status' && !data.pending && !expired()
        && (recovering() && data.enabled || status()?.change !== data.change);
      setClock(Date.now());
      setStatus(data);
      if (refresh) queueMicrotask(() => { if (serial === current) void run({action:'choices'}, true); });
      if (payload.action === 'start') setDedicated(false);
    } catch {
      if (!closed && current === serial) setError('本机暂时无法响应，请稍后重试');
    } finally {
      if (polling) reading = false;
      else if (current === serial) { setBusy(false); setPreparing(); }
    }
  }

  onMount(() => {
    void run({ action: 'choices' });
    let tick = 0;
    const timer = window.setInterval(() => {
      setClock(Date.now());
      tick++;
      if (preparing()) {
        void progress();
      } else if (locked()) {
        if (tick % 2 === 0) void run({ action: 'choices' }, true);
      } else if (pending() || (recovering() && tick % 2 === 0) || tick % 5 === 0) {
        if (status()) void run({ action: 'status' }, true);
      }
    }, 1000);
    onCleanup(() => {
      closed = true;
      clearInterval(timer);
      if (preparing() && !cancelling()) void desktop?.mobileAccess?.({ action:'stop', channel:'quick' }).catch(() => {});
      const request = pending();
      if (request && !request.approved) void desktop?.mobileAccess?.({
        action: 'decide', channel:channel(), id: request.id, approve: false,
      }).catch(() => {});
    });
  });

  const invite = () => { const selection = choice(); if (selection) void run({ action: 'invite', selection, access: access(), options: options() }); };
  const startQuick = () => {
    const selection = choice();
    if (selection) void run({ action:'start', channel:'quick', consent:true, selection, access:access(), options:options() });
  };
  const start = () => void run({ action:'start', address:address(), port:port(), hostname:hostname(),
    dedicated:dedicated(), selection:restore() ? undefined : choice(), restore:status()?.devices.map(d => d.id),
    access: restore() ? undefined : access(), options: restore() ? undefined : options() });
  async function stop() {
    if (await confirmAction('已连接的手机将断开，下次需要重新扫码。电脑上的会话和任务会保留。',
      { title: remote() ? '关闭远程访问？' : '关闭局域网访问？', confirmLabel: '关闭并解绑' })) void run({ action: 'stop' });
  }
  async function remove(device: Device) {
    if (await confirmAction('这台设备以后需要重新扫码。已下载的内容无法远程删除。',
      { title: '移除 ' + device.name + '？', confirmLabel: '移除设备' })) void run({ action: 'remove', id: device.id });
  }

  return <div class="settings-page phone-settings">
    <h2>移动访问</h2>
    <p>选择会话和权限，用手机扫码后在这里确认。</p>
    <Show when={!locked()}>
      <div class="pair-modes" role="group" aria-label="连接方式">
        <For each={['quick', 'lan'] as const}>{mode =>
          <button type="button" aria-pressed={channel() === mode} disabled={busy() || directoryBusy() || !!pending()}
            onClick={() => selectChannel(mode)}>
            <StudioGlyph name={mode === 'quick' ? 'cloud' : 'computer'} size={17}/>
            {mode === 'quick' ? '远程访问' : '局域网'}
            <Show when={status()?.activeChannels?.includes(mode)}><i aria-label="已开启"/></Show>
          </button>}
        </For>
      </div>
    </Show>
    <Show when={locked()}>
      <section class="pair-block"><div class="pair-heading">
        <StudioGlyph name="computer" size={22}/>
        <div role="status"><strong>等待电脑解锁</strong>
          <small>解锁后会自动显示连接选项。锁屏期间无法添加新设备。</small></div>
      </div></section>
    </Show>
    <Show when={status()} fallback={!locked() && !error() && <p role="status">正在检查本机状态…</p>}>
      <section class="pair-block">
        <div class="pair-heading">
          <div><strong>{recovering() ? '正在恢复手机连接…' : status()?.enabled ? (remote() ? '远程访问已开启' : '局域网已开启')
            : remote() ? '手机远程访问' : '在同一局域网内连接'}</strong>
            <Show when={status()?.official}>{item =>
              <small role="status">测试服务{officialStates[item().state]} · {item().verified ? '本机网关已验证' : '本机网关未验证'}</small>
            }</Show>
            <Show when={recovering()}>
              <small>{status()?.progress?.phase === 'verify' && !status()?.fixed
                ? '正在验证新地址。配对已保留，可以先收起设置。'
                : '已保留配对，关闭设置后会继续连接。'}</small>
            </Show>
            <Show when={status()?.enabled || !remote() || status()?.fixed}>
              <small>{status()?.enabled ? status()?.origin : status()?.fixed || '电脑和手机需连接同一个网络'}</small>
              <Show when={remote() && status()?.enabled && !status()?.fixed && status()?.devices.some(d=>d.remembered)}>
                <button type="button" class="pair-link" onClick={copyAddress}>
                  {copied() === status()?.origin ? '已复制当前地址' : '复制当前地址'}
                </button>
              </Show>
            </Show>
          </div>
          <Show when={status()?.enabled || recovering() || (status()?.official && status()?.devices.length)}>
            <button type="button" class="pair-link" disabled={busy()} onClick={stop}>关闭访问</button>
          </Show>
        </div>
        <Show when={remote() && !status()?.routeExternal && !pending() && !preparing() && !expired() && !recovering()}>
          <MobileDirectory state={status()!} disabled={busy()} onEdit={setEditingDirectory}
            onBusy={active => { if (active) { ++serial; setError(''); } setDirectoryBusy(active); }}
            onChange={data => { setStatus(data); resetGrant(); }}/>
        </Show>
        <Show when={!editingDirectory() && !restore() && !recovering() && !status()?.paused && !pending() && !expired() && !preparing()}>
          <Show when={choices().length > 8 && !pending()}>
            <input type="search" aria-label="搜索本机会话" placeholder="搜索项目或会话" value={query()}
              onInput={e => { setQuery(e.currentTarget.value); if (!matches().some(item => item.session === session())) setSession(''); }}/>
          </Show>
          <div class="pair-row">
            <label>授权会话<select aria-label="授权会话" value={session()} disabled={!!pending() || busy()}
              onChange={e => { setSession(e.currentTarget.value); resetGrant(); }}>
              <option value="">{query() && !matches().length ? '没有匹配的会话' : '选择本机会话'}</option>
              <For each={matches()}>{item => <option value={item.session} selected={session() === item.session}>{item.workspace_name || item.workspace} · {item.title}</option>}</For>
            </select></label>
            <Show when={!pending()}><button type="button" class="pair-link" onClick={() => void run({ action: 'choices' })}>刷新</button></Show>
          </div>
          <Show when={choice()} fallback={<small>{choices().length ? '选择要在手机上打开的会话。' : '请先在这台电脑上创建一个会话。'}</small>}>
            <div class="pair-range">
              <label>可访问的范围<select aria-label="可访问的范围" value={options().scope} disabled={busy()}
                onChange={e => setOptions(o => ({...o, scope:e.currentTarget.value as PhoneOptions['scope']}))}>
                <For each={Object.entries(scopes)}>{([key, value]) =>
                  <option value={key} selected={key === options().scope}>{value}</option>}
                </For>
              </select></label>
              <small>{options().scope === 'all' ? '包含此后新建的本机项目和会话' :
                options().scope === 'workspace' ? '可切换此项目内的会话' : '仅打开上面选中的会话'}</small>
            </div>
            <div class="pair-rights" role="group" aria-label="手机权限">
              <For each={Object.entries(phoneLevels)}>{([level, label]) =>
                <button type="button" disabled={busy() || !!pending()} aria-pressed={access() === level}
                  onClick={() => setAccess(level as PhoneAccess)}>{label}</button>}
              </For>
            </div>
            <Show when={access() === 'agent'} fallback={
              <small>{access() === 'view' ? '只读查看消息和任务进度。' :
                '可用电脑的模型发送、追加、排队和停止文字回复。' +
                (access() === 'continue' ? '可继续处理已核实的结果。' : '')}</small>}>
              <small>可切换模型、访问所在项目的文件、调用已配置工具、提交和取消计算。沿用电脑的权限设置，可能产生费用。</small>
              <div class="pair-extra">
                <label class="pair-check"><input type="checkbox" checked={options().approvals} disabled={busy()}
                  onChange={e => setOptions(o => ({...o, approvals:e.currentTarget.checked}))}/>手机处理工具审批</label>
                <label class="pair-check"><input type="checkbox" checked={!!options().delete_sessions} disabled={busy()}
                  onChange={e => setOptions(o => ({...o, delete_sessions:e.currentTarget.checked}))}/>允许删除会话（逐次确认）</label>
                <Show when={status()?.supportsComputer !== false}>
                  <label class="pair-check"><input type="checkbox" checked={options().computer} disabled={busy()}
                    onChange={e => setOptions(o => ({...o, computer:e.currentTarget.checked, screen:false}))}/>请求智能体操作电脑</label>
                </Show>
                <Show when={options().computer}>
                  <label class="pair-check"><input type="checkbox" checked={options().screen} disabled={busy()}
                    onChange={e => setOptions(o => ({...o, screen:e.currentTarget.checked}))}/>查看已批准的窗口画面</label>
                  <small>须在电脑上开启电脑控制并批准对应应用。锁屏后停止操作。</small>
                </Show>
              </div>
            </Show>
          </Show>
        </Show>
        <Show when={restore()}><small>将恢复下方 {status()?.devices.length} 台手机的原有权限。请使用原地址 {status()?.origin} 和证书，不需要的设备可先移除。</small></Show>
        <Show when={remote() && !editingDirectory() && !status()?.enabled && !recovering()}>
          <Show when={!preparing()} fallback={
            <div class="pair-heading">
              <div class="pair-wait">
                <strong role="status">{cancelling() ? '正在取消…' : preparingLabel()}</strong>
                <Show when={!cancelling() && waiting() >= 10}>
                  <span class="pair-elapsed">{waitLabel()}</span>
                </Show>
                  <Show when={preparing()?.phase === 'download'} fallback={<progress aria-label="开启远程访问"/>}>
                    <progress aria-label="下载连接组件" max={100} value={preparing()?.percent ?? 0}/>
                  </Show>
                  <Show when={!cancelling()}><small>{status()?.fixed ? '正在检查代理是否指向这台电脑的移动访问入口。' : preparing()?.phase === 'verify'
                    ? waiting() < 25 ? '已连上 Cloudflare。验证通过后会自动显示二维码。'
                      : 'Cloudflare 的新网址尚未就绪，可能需要几分钟。请保持此页打开，无需重复申请。'
                    : '请保持此页面打开，准备好后会自动显示二维码。'}</small></Show>
              </div>
              <button type="button" class="pair-link" disabled={cancelling()} onClick={cancelStart}>取消</button>
            </div>}>
            <div class="pair-disclosure">
              <Show when={!status()?.official} fallback={<small>仅供测试。托管测试代理将转发手机凭据和会话内容，请使用测试数据。通过本机验证后仍需在电脑上批准手机配对。</small>}>
              <Show when={!status()?.fixed} fallback={<small>通过自建 HTTPS 代理连接。代理将转发手机凭据和会话内容。</small>}>
                <small>Cloudflare 将转发会话内容和手机连接凭据。请勿分享敏感资料。</small>
                <small>首次开启会下载连接组件。安卓 App 可记住配对，主动关闭访问会解绑。</small>
              </Show>
              </Show>
              <Show when={status()?.directory && status()?.routeExternal}><small>通过 {status()?.directory} 获取新地址。</small></Show>
            </div>
            <button type="button" class="pair-primary" disabled={busy() || directoryBusy() || !choice()
              || (status()?.routeMode === 'official' && !status()?.official?.ready)} onClick={startQuick}>
              开启远程访问
            </button>
          </Show>
        </Show>
        <Show when={!remote() && !status()?.enabled}>
          <Show when={address()} fallback={<div class="pair-row"><span>未发现可用的局域网地址</span>
            <button type="button" class="pair-link" onClick={() => void run({ action: 'choices' })}>重新检查</button></div>}>
            <details class="pair-address" open={(status()?.addresses.length ?? 0) > 1 || restore()}>
              <summary>连接地址　<bdi>{hostname() || address()}{portValid() ? ':' + port() : ''}</bdi></summary>
              <div class="pair-row">
                <label>本机地址<select value={address()} disabled={busy()}
                  onChange={e => { setAddress(e.currentTarget.value); setDedicated(false); }}>
                  <For each={status()?.addresses}>{item => <option value={item} selected={item === address()}>{item}</option>}</For>
                </select></label>
                <label>端口<input type="number" min="1024" max="65535" value={port()} disabled={busy()}
                  onInput={e => { setPort(e.currentTarget.valueAsNumber); setDedicated(false); }}/></label>
              </div>
              <Show when={!portValid()}><small role="alert">端口范围为 1024 至 65535。</small></Show>
              <label>专用域名（可选）<input placeholder="证书使用 IP 时留空" value={hostname()} disabled={busy()}
                onInput={e => { setHostname(e.currentTarget.value.trim()); setDedicated(false); }}/></label>
            </details>
            <div><small>需要与上方地址匹配、手机已信任的 HTTPS 证书。选择证书和私钥后会在这里显示二维码。</small>
              <details class="pair-help"><summary>没有证书怎么办？</summary>
                <small>可请网络管理员准备该地址的专用证书链与 PEM 私钥。私钥只留在电脑，勿发给他人。手机提示证书风险时，请先停止连接。</small>
              </details>
            </div>
            <label class="pair-check"><input type="checkbox" checked={dedicated()} onChange={e => setDedicated(e.currentTarget.checked)}/>
              这个域名或 IP 仅用于移动访问，不与其他网站共用</label>
            <button type="button" class="pair-primary" disabled={busy() || !dedicated() || !portValid() || (!restore() && !choice())}
              onClick={start}>{restore() ? '选择证书并恢复访问' : '选择证书并生成二维码'}</button>
          </Show>
        </Show>
        <Show when={status()?.enabled && status()?.paused}><small>{remote()
          ? '访问已暂停，请检查电脑和网络状态。' : '连接已暂停，请检查电脑和证书状态。'}</small></Show>
        <Show when={status()?.enabled && !status()?.paused}>
          <Show when={!pending() && !expired()}>
            <button type="button" class="pair-primary" disabled={!choice() || busy()} onClick={invite}>扫码连接手机</button>
          </Show>
          <Show when={expired()}>
            <div class="pair-scope"><span>{label(session())}</span><b>{phoneGrant(access())}</b></div>
            <small>{grantLabel(options())}</small>
            <div class="pair-request">
              <div role="status"><strong>二维码已过期</strong><small>刷新后重新扫码，仍需在电脑确认。</small></div>
              <button type="button" class="pair-primary" disabled={!choice() || busy()} onClick={invite}>刷新二维码</button>
              <button type="button" class="pair-link" disabled={busy()} onClick={resetGrant}>重新选择</button>
            </div>
          </Show>
          <Show when={pending()} keyed>{item =>
            <>
            <div class="pair-scope"><span>{label(item.session)}</span><b>{phoneGrant(item.access)}</b></div>
            <small>{grantLabel(item.options)}{item.access === 'agent' ? ' · 可用项目文件和工具' : ''}</small>
            <div class="pair-request">
              <Show when={left() && (item.code || qr())} fallback={<div>
                <p>{left() ? '请重新生成二维码' : '二维码已过期'}</p>
                <button type="button" class="pair-link" onClick={invite}>刷新二维码</button>
              </div>}>
                <Show when={item.code} fallback={<>
                  <img src={qr()} width="200" height="200" draggable={false} alt="手机配对二维码"/>
                  <div><strong>{remote() ? '用 App 或手机相机扫码' : '用手机相机扫码'}</strong><small>轻触「请求连接」，再核对六位数字。</small>
                    <small>{left()} 秒内有效</small>
                    <button type="button" class="pair-link" disabled={busy()} onClick={invite}>刷新二维码</button></div>
                </>}>
                  <div><strong>{item.name} · {phoneGrant(item.access)}</strong>
                    <div class="pair-code" role="status">{item.code}</div>
                    <small>{item.approved ? '等待手机完成连接…' : '请核对手机上的六位数字'}</small>
                    <Show when={item.android && !item.approved}>
                      <label class="pair-check"><input type="checkbox" checked={remember()} disabled={busy()}
                        onChange={e=>setRemember(e.currentTarget.checked)}/>记住手机 30 天</label>
                      <Show when={remember()}><small>桌面启动后自动恢复远程访问。{status()?.fixed ? '保留原地址。' :
                        status()?.directory ? '通过同网发现和自建寻址服务公布连接地址。' : '仅在同一网络公布新地址，跨网找回需固定入口或寻址服务。'}关闭访问即撤销。</small></Show>
                    </Show></div>
                  <Show when={!item.approved}><button type="button" class="pair-primary" disabled={busy()}
                    onClick={() => void run({action:'decide', id:item.id, approve:true, access:item.access, options:item.options, remember:!!item.android && remember()})}>
                    {item.access === 'agent' ? '确认授权智能体' : item.access === 'continue' ? '允许对话和继续任务' : item.access === 'chat' ? '允许对话' : '一致，允许查看'}</button></Show>
                </Show>
              </Show>
              <button type="button" class="pair-link" disabled={busy()}
                onClick={() => void run({action:'decide', id:item.id, approve:false})}>{item.code && !item.approved ? '拒绝' : '取消'}</button>
            </div></>}
          </Show>
        </Show>
      </section>
      <Show when={status()?.devices.length}>
        <Show when={status()?.enabled}>
          <label class="pair-check"><input type="checkbox" disabled={busy()} checked={!!status()?.keepAwake}
            onChange={e => void run({ action:'awake', enabled:e.currentTarget.checked })}/>
            有已配对设备时防止电脑自动休眠</label>
          <small>不影响熄屏和锁屏。关闭访问或移除最后一台设备后自动结束。</small>
          <Show when={typeof status()?.launchAtLogin==='boolean'}>
            <label class="pair-check"><input type="checkbox" disabled={busy()} checked={status()?.launchAtLogin}
              onChange={e=>void run({action:'launch-at-login',enabled:e.currentTarget.checked})}/>登录 Mac 后自动启动桌面端</label>
            <small>这是系统登录项，关闭手机访问后仍可在系统设置里关闭。</small>
          </Show>
        </Show>
        <h3>已配对设备</h3>
        <For each={status()?.devices}>{device =>
          <div class="pair-heading pair-device">
            <div><strong>{device.name}</strong> · {status()?.connected?.includes(device.id) ? '在线' : '离线'}
              <small>{label(device.session)} · {phoneGrant(device.access)} · {grantLabel(device.options)} · {remote() && !device.remembered
                ? '本次连接有效' : new Date(device.expires * 1000).toLocaleDateString() + ' 到期'}</small></div>
            <button type="button" class="pair-link" disabled={busy()} onClick={() => void remove(device)}>移除</button>
          </div>}
        </For>
      </Show>
    </Show>
    <Show when={error() || (!preparing() && status()?.problem)}><div class="pair-error" role="alert">{error() || status()?.problem}
      <Show when={!status()}><button type="button" class="pair-link" onClick={() => void run({action:'choices'})}>重新检查</button></Show>
    </div></Show>
  </div>;
}
