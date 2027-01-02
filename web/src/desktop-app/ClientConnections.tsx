import { For, Show, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import { confirmAction } from '../components/FeedbackDialog';
import ResourceList from '../components/ResourceList';
import { GoRecovery } from '../components/GoRecovery';
import { accountLabel, allowanceNotice, CODEX, displayTime, GO, subscriptionModelLabel, type ClientSource, type SourceGrant, type SourceReview,
  type SubscriptionState } from './clientSources';
import { Capabilities, GoReceipts, Quotas, SourceMark, UsageHelp } from './SourceDetails';
import { subscriptionsPerPage } from './subscriptionPages';
import SourceConsent from './SourceConsent';
import GoAuxiliary from './GoAuxiliary';
import { canChooseModel, currentGrant, pauseReason } from './subscriptionSnapshot';
import './ClientConnections.css';

type Result = { canceled?:boolean; subscriptions?: SubscriptionState; review?: SourceReview };
type Props = {
  state: SubscriptionState;
  defaultChat: string;
  disabled: boolean;
  request: (payload: Record<string, unknown>) => Promise<Result>;
  update: (value: Result, changed: boolean) => void;
  setBusy: (busy: boolean) => void;
};
const intro = (c: ClientSource) => c.id === GO ? '使用 OpenCode 工作区的 Go 套餐'
  : c.id === CODEX ? '使用 Codex CLI 登录的 ChatGPT 套餐'
  : c.mode === 'local' ? c.address + ' · 只连接已加载的模型' : c.note || '需要安装适配器';

export default function ClientConnections(props: Props) {
  const [client, setClient] = createSignal<ClientSource>();
  const [issue, setIssue] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const [query, setQuery] = createSignal('');
  const [now, setNow] = createSignal(Date.now());
  const [pending, setPending] = createSignal('');
  const selected = () => props.state.selected;
  const grant = (id: string) => props.state.grants[id];
  const active = () => {
    const saved = grant(selected());
    const live = currentGrant(props.state.revision);
    return live && saved && live.tag === saved.tag && live.id === saved.id && live.model === saved.model &&
      live.checked_at > saved.checked_at ? live : saved;
  };
  const row = (id: string) => props.state.clients.find(c => c.id === id);
  const searching = () => !!query().trim();
  const matches = (c: ClientSource) => [c.id,c.name,c.command,c.requires,c.transport,...(c.commands || [])]
    .filter(Boolean).join(' ').toLowerCase().includes(query().trim().toLowerCase());
  const available = createMemo(() => props.state.clients.filter(c => c.mode !== 'local' && c.id !== selected() && matches(c)
    && (grant(c.id) || (c.detected && c.mode !== 'detected')))
    .sort((a,b) => Number(!!grant(b.id)) - Number(!!grant(a.id))));
  const others = createMemo(() => props.state.clients.filter(c => c.mode === 'detected' && c.detected && !grant(c.id) && matches(c)));
  const localServices = createMemo(() => props.state.clients.filter(c => c.mode === 'local' && c.id !== selected() && matches(c)));
  const catalog = createMemo(() => props.state.clients.filter(c => c.mode !== 'local' && !c.detected && !grant(c.id) && matches(c)));
  const expired = (value: SourceGrant) => Boolean(value.expires && value.expires * 1000 <= now());
  const suspended = (value: SourceGrant) => !!pauseReason(value, now());
  const change = async (field: HTMLSelectElement, previous: string) => {
    const model = field.value;
    field.value = '';
    if (!model || previous === model) return;
    await run(selected(), { action:'subscription_switch', model, confirm:true });
  };
  onMount(() => {
    const interval = setInterval(() => setNow(Date.now()), 30_000);
    onCleanup(() => clearInterval(interval));
  });

  const open = (item: ClientSource) => { setIssue(''); setNotice(''); setClient(item); };
  const close = () => { if (!props.disabled) { setClient(undefined); setIssue(''); } };
  const run = async (source: string, payload: Record<string, unknown>) => {
    if (props.disabled || pending()) return;
    const action = String(payload.action);
    setIssue(''); setNotice(''); setPending(action); props.setBusy(true);
    try {
      const result = await props.request({ source, revision: props.state.revision, ...payload });
      if (result.canceled) return;
      if (action === 'subscription_inspect') {
        if (!result.review?.models.chat.length) throw new Error('没有符合要求的模型，请检查客户端登录状态。');
        return result.review;
      }
      if (!result.subscriptions) throw new Error('未能确认本机模型状态，请刷新。');
      const changed = ['subscription_authorize','subscription_select','subscription_revoke','subscription_switch'].includes(action);
      props.update(result, changed);
      setClient(undefined); setNow(Date.now());
      if (action === 'subscription_switch') setNotice(payload.model ? '已切换至 ' + payload.model + '，后续请求使用该模型。' : '已更新辅助模型，任务模型和授权期限不变。');
      else if (action === 'subscription_revoke') setNotice('已解除本机绑定，客户端登录保持不变。');
      else if (action === 'subscription_go_retire') {
        const source = result.subscriptions.grants[GO];
        setNotice(source?.audit?.pending.length ? '已隔离此会话，请继续核对其余请求。'
          : source && !suspended(source) ? '核对已记录。请新建任务继续。' : '已隔离此会话，当前订阅仍暂停。');
      }
      else if (action === 'subscription_choose_adapter') setNotice('已选择程序，尚未运行。请点击“查看并授权”核对来源。');
      else if (action === 'subscription_forget_adapter') setNotice('已移除适配器关联，本机文件和登录保持不变。');
      else if (action === 'list') setNotice('已重新检测本机客户端。');
      else if (action === 'subscription_refresh') setNotice([GO,CODEX].includes(source) ? '已更新额度。' : '已核对客户端和模型。');
    } catch (error) {
      setIssue(error instanceof Error ? error.message : '操作未完成，请重试。');
    } finally { setPending(''); props.setBusy(false); }
  };
  const use = async (id: string) => {
    const target = grant(id);
    const label = target ? row(id)?.name + ' · ' + target.model : '我的模型';
    if (!await confirmAction(target
      ? '将使用已授权的 ' + label + ' 处理主对话、子任务和适用的辅助请求。继续原任务时，历史消息与工具结果也可能发给该来源。'
      : '恢复原有工作区的模型设置。已保存的服务可能按量计费，已授权的订阅仍可切回。',
      { title: '切换到' + label, confirmLabel: '确认切换' })) return;
    await run(id, { action: 'subscription_select', confirm: true });
  };
  const revoke = async (id: string) => {
    const current = selected() === id;
    if (!await confirmAction('只解除 BenchThread 对此来源的使用权限，保留客户端的登录。' +
      (current ? '新请求将暂停，直到你重新选择来源。已经发出的请求无法撤回。' : ''),
      {title: '解除 ' + row(id)?.name + ' 绑定', confirmLabel: '解除绑定'})) return;
    await run(id, { action: 'subscription_revoke', confirm: true });
  };

  function AdapterAction(item: ClientSource) {
    const forget = async () => {
      if (await confirmAction('仅移除 ' + item.name + ' 的程序关联，不会删除本机文件或退出登录。',
          {title:'移除适配器', confirmLabel:'移除关联'}))
        await run(item.id, {action:'subscription_forget_adapter', confirm:true});
    };
    return <Show when={!grant(item.id)}>
      <Show when={item.adapter_pick}>
        <button type="button" class="source-link" disabled={props.disabled}
          aria-label={'为 ' + item.name + ' 选择 ACP 适配器'}
          onClick={()=>void run(item.id, {action:'subscription_choose_adapter'})}>选择适配器</button>
      </Show>
      <Show when={item.adapter_selected}>
        <button type="button" class="source-link" disabled={props.disabled}
          aria-label={'移除 ' + item.name + ' 的适配器关联'} onClick={()=>void forget()}>移除关联</button>
      </Show>
    </Show>;
  }

  function ClientRow(item: ClientSource) {
    const saved = () => grant(item.id);
    return <div class="source-row">
      <SourceMark id={item.id}/>
      <div class="source-name">
        <strong>{item.name}</strong>
        <span>{saved() ? (!item.launch_id && saved()!.protection === 'client' ? '程序不可用' : expired(saved()!) ? '需重新授权' : '已授权') : item.transport || '已检测'}</span>
        <small>{saved() ? saved()!.model + ' · ' + accountLabel(saved()!) : intro(item)}</small>
      </div>
      <div class="source-actions">
        {AdapterAction(item)}
        <Show when={saved()}>
          <button type="button" class="source-link" disabled={props.disabled} onClick={() => void revoke(item.id)}>解绑</button>
        </Show>
        <Show when={saved() && !expired(saved()!) && (saved()!.protection !== 'client' || !!item.launch_id)} fallback={
          <button type="button" class="source-connect" disabled={props.disabled || (saved()?.protection === 'client' && !item.launch_id)} onClick={() => open(item)}>
            {saved()?.protection === 'client' && !item.launch_id ? '请重新检测' : saved() ? '重新授权' : '查看并授权'}
          </button>}>
          <button type="button" disabled={props.disabled} onClick={() => open(item)}>管理</button>
          <button type="button" class="source-connect" disabled={props.disabled} onClick={() => void use(item.id)}>切换使用</button>
        </Show>
      </div>
    </div>;
  }

  return <div class="client-sources">
    <Show when={active()} fallback={
      <div class="source-current source-idle">
        <SourceMark id="settings"/>
        <div class="source-name">
          <strong>{selected() === 'paused' ? '模型调用已暂停' : props.defaultChat ? '我的模型' : '尚未选择模型'}</strong>
          <small>{selected() === 'paused' ? '请选择下一个来源。已保存的服务不会自动接管任务。'
            : !props.defaultChat ? '选择一个来源，授权后才能开始任务。'
            : subscriptionModelLabel(props.defaultChat)}</small>
        </div>
        <Show when={selected() === 'paused'}>
          <button type="button" disabled={props.disabled} onClick={() => void use('')}>切回我的模型</button>
        </Show>
      </div>
    }>{value =>
      <div class="source-current" data-warning={suspended(value())}>
        <div class="source-row">
          <SourceMark id={selected()}/>
          <div class="source-name">
            <strong>{row(selected())?.name}</strong><span class="source-live">{suspended(value()) ? '已暂停' : '当前使用'}</span>
            <small>{accountLabel(value())}</small>
          </div>
          <button type="button" disabled={props.disabled || expired(value())} class="source-link source-refresh"
            onClick={() => void run(selected(), {action: 'subscription_refresh'})}>
            {pending() === 'subscription_refresh' ? '正在核对…' : ['local','client'].includes(value().protection) ? '核对模型' : '刷新额度'}
          </button>
        </div>
        <div class="source-choice">
          <strong>{value().model}</strong>
          <div class="source-actions">
            <Show when={canChooseModel(value(), now()) && value().choices?.some(c=>c.id !== value().model)}>
              <select class="source-switch" aria-label="切换任务模型" disabled={props.disabled}
                value="" onChange={e => void change(e.currentTarget, value().model)}>
                <option value="" disabled selected>切换模型</option>
                <For each={value().choices}>{choice =>
                  <option value={choice.id} disabled={choice.id === value().model}>
                    {choice.id === value().model ? '当前 · ' : ''}{choice.id}{choice.vision ? ' · 图片与文本' : ' · 仅文本'}
                  </option>}
                </For>
              </select>
            </Show>
            <button type="button" class="source-link" disabled={props.disabled || (value().protection === 'client' && !row(selected())?.launch_id)}
              onClick={() => open(row(selected())!)}>
              {expired(value()) ? '重新授权' : '管理授权'}
            </button>
          </div>
        </div>
        <Show when={value().protection === 'client' && !row(selected())?.launch_id}>
          <p class="source-alert" role="status">找不到已授权的客户端。请恢复安装并重新检测，或解除绑定。</p>
        </Show>
        <Show when={pending() === 'subscription_switch'}><small role="status">正在核对 {selected() === GO ? 'Go 套餐与模型' : '可用模型'}…</small></Show>
        <Capabilities translated={value().protection==='client'} vision={value().vision} tools={value().tools === true} window={value().window}/>
        <Show when={selected() === GO}>
          <GoAuxiliary grant={value()} disabled={props.disabled || suspended(value())} busy={!!pending()}
            refresh={()=>void run(GO,{action:'subscription_refresh'})}
            apply={async choice=>{await run(GO,{action:'subscription_switch', ...choice, confirm:true});}}/>
        </Show>
        <Quotas data={value()}/>
        <Show when={value().protection === 'client'}>
          <UsageHelp id={value().id} reported={Object.keys(value().meters).length > 0}/>
        </Show>
        <Show when={value().blocked || expired(value())}>
          <p class="source-alert" role="status">{expired(value()) ? '授权已到期，请核对后重新授权。' : allowanceNotice(value())}</p>
        </Show>
        <Show when={value().audit}>{audit => <>
          <GoRecovery pending={audit().pending} disabled={props.disabled}
            review={async payload => { await run(GO, payload); }}/>
          <Show when={audit().resume_at && audit().resume_at! * 1000 > now()}>
            <p class="source-alert">已限流，最早可于 {displayTime(audit().resume_at!)} 继续。</p>
          </Show>
          <GoReceipts audit={audit()}/>
        </>}</Show>
        <div class="source-foot">
          <small>{displayTime(value().checked_at)} 核对{value().expires ? ' · ' + displayTime(value().expires!) + ' 前重新确认' : ''}</small>
          <div class="source-actions">
            <button type="button" disabled={props.disabled} class="source-link" onClick={() => void use('')}>切回我的模型</button>
            <button type="button" disabled={props.disabled} class="source-link source-disconnect" onClick={() => void revoke(selected())}>解除绑定</button>
          </div>
        </div>
      </div>
    }</Show>

    <div class="source-heading">
      <h3>本机可连接</h3>
      <button type="button" class="source-link" disabled={props.disabled} onClick={() => void run('', {action: 'list'})}>
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M20 10a8 8 0 1 0-.6 6M20 4v6h-6"/></svg>
        {pending() === 'list' ? '检测中…' : '重新检测'}
      </button>
    </div>
    <input class="source-search" type="search" aria-label="查找客户端" placeholder="搜索名称、命令或适配器" value={query()} onInput={e=>setQuery(e.currentTarget.value)}/>
    <div class="source-list">
      <ResourceList label="本机可连接" each={available()} filter={JSON.stringify([selected(),query()])}
        pageSize={subscriptionsPerPage - (active() && active()?.protection !== 'local' ? 1 : 0)}
        fallback={<Show when={!searching()}><p>{active() ? '暂无其他可直接连接的客户端。' : '未检测到可连接的客户端。安装并登录后可重新检测，也可在下方手动选择。'}</p></Show>}>
        {ClientRow}
      </ResourceList>
    </div>
    <Show when={searching() && !(available().length || others().length || localServices().length || catalog().length)}>
      <p role="status">{active() && row(selected()) && matches(row(selected())!) ? '该客户端正在上方使用。' : '未找到匹配的客户端或命令。'}</p>
    </Show>
    <Show when={!searching()}><p class="source-hint">检测只查看客户端是否存在。读取账号和使用模型需要分别授权。</p></Show>
    <Show when={localServices().length}>
      <details class="source-more source-local" open={searching()}>
        <summary>管理本机服务</summary>
        <p>如果服务已经运行，可手动连接。不会扫描端口、下载或启动模型。</p>
        <ResourceList label="本机服务" each={localServices()} filter={query()} pageSize={subscriptionsPerPage}>{item =>
          grant(item.id) || item.detected ? ClientRow(item) :
          <div class="source-row">
            <SourceMark id={item.id}/>
            <div class="source-name"><strong>{item.name}</strong><small>{item.address}</small></div>
            <button type="button" disabled={props.disabled} onClick={() => open(item)}>手动连接</button>
          </div>
        }</ResourceList>
      </details>
    </Show>
    <Show when={issue() && !client()}><p class="source-alert" role="alert">{issue()}</p></Show>
    <Show when={notice()}><p class="source-notice" role="status">{notice()}</p></Show>
    <Show when={others().length}>
      <details class="source-more" open={searching()}>
        <summary>需要接入组件 · {others().length}</summary>
        <p>选择可信的独立 ACP 程序，或安装所列组件后重新检测。选择文件不会启动程序或授权。</p>
        <ResourceList label="已检测的其他客户端" each={others()} filter={query()} pageSize={subscriptionsPerPage}>{item => <div class="source-row"><div class="source-name"><strong>{item.name}</strong>
          <small>{intro(item)}</small>
          <Show when={item.adapter_path}><details><summary>手动安装位置</summary><code>{item.adapter_path}</code></details></Show></div>
          {AdapterAction(item)}</div>}</ResourceList>
      </details>
    </Show>
    <Show when={catalog().length}>
    <details class="source-more" open={searching()}>
      <summary>其他客户端 · {catalog().length}</summary>
      <p>安装客户端后可重新检测。已有独立 ACP 适配器的来源，也可以手动选择程序。</p>
      <div class="source-index">
        <ResourceList label="客户端目录" each={catalog()} filter={query()} pageSize={subscriptionsPerPage} fallback={<p>没有匹配的客户端</p>}>{item =>
          <div class="source-row"><div class="source-name"><strong>{item.name}</strong><small>{item.requires ? item.note : (item.commands || [item.command]).join(' / ')}</small></div>
            <Show when={item.mode === 'subscription'} fallback={<Show when={item.adapter_pick} fallback={<small>{item.transport || '需适配器'}</small>}>
              {AdapterAction(item)}
            </Show>}>
              <button type="button" disabled={props.disabled} onClick={() => open(item)}>手动连接</button>
            </Show>
          </div>
        }</ResourceList>
      </div>
    </details>
    </Show>
    <Show when={client()}>{source =>
      <SourceConsent client={source()} grant={grant(source().id)} issue={issue()} busy={props.disabled} close={close} run={run}/>
    }</Show>
  </div>;
}
