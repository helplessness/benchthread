import { createEffect, createMemo, createSignal, For, onCleanup, onMount, Show, untrack, type Accessor } from 'solid-js';
import GoAuxiliary from '../../desktop-app/GoAuxiliary';
import { canChooseModel, currentGrant, due, setGrantClock, expired, hasAllowance, modelRequest as request, pauseReason as paused, readLive } from '../../desktop-app/subscriptionSnapshot';
import { accountLabel, GO, meterSummary, type Auxiliary, type ClientSource,
  type SubscriptionState } from '../../desktop-app/clientSources';
import { SourceMark } from '../../desktop-app/SourceDetails';
import { benchAccount, refreshAccount } from '../../desktop-app/benchThread';
import { connectedSites } from '../../desktop-app/SiteConnections';
import SourceConsent from '../../desktop-app/SourceConsent';
import { BenchThreadMark } from '../StudioGlyph';
import type { ModelOption } from '../../api/catalog';
import { BenchModelOptions, type StationGroup, type Source } from './BenchModelPicker';
import WikiReviewPager from '../WikiReviewPager';
import { createSubscriptionPages, subscriptionsPerPage } from '../../desktop-app/subscriptionPages';
import { isBoundModel } from './modelSelection';
import '../../desktop-app/ClientConnections.css';
import './SubscriptionPicker.css';

type Page = 'subscription' | Source;
type Scope = {session_id: string; workspace_id: string};
type Catalog = {epoch: string; groups: StationGroup[]; scope: Scope; revision: string; official: boolean};
const labels = {subscription: '订阅', official: '官方模型', mine: '我的模型', station: '自建站点'};

type Props = {
  available: Accessor<ModelOption[]>;
  sites?: Accessor<StationGroup[]>;
  scope?: Accessor<Scope | undefined>;
  side: boolean;
  change: (id: string) => Promise<void>;
  permissions?: () => void;
  refreshModels?: () => void;
  empty: string;
  label: string;
  selected: string;
  running: boolean;
  disabled: boolean;
  manage: () => void;
  ready: (open: () => void) => void;
  pending: (busy: boolean) => void;
  changed: (model: string) => void;
};

export default function SubscriptionPicker(props: Props) {
  let trigger!: HTMLButtonElement, panel!: HTMLDialogElement;
  let disposed = false, serial = 0;
  const [snapshot, setSnapshot] = createSignal<SubscriptionState>();
  const [open, setOpen] = createSignal(false);
  const [checking, setChecking] = createSignal(false);
  const [changing, setChanging] = createSignal('');
  const [problem, setProblem] = createSignal('');
  const [now, setNow] = createSignal(Date.now());
  const [search, setSearch] = createSignal('');
  const [other, setOther] = createSignal('');
  const [page, setPage] = createSignal<Page>('subscription');
  const [consent, setConsent] = createSignal<ClientSource>();
  const [catalog, setCatalog] = createSignal<Catalog>();
  const [loading, setLoading] = createSignal(false);
  const [issue, setIssue] = createSignal('');
  const [candidate, setCandidate] = createSignal<{ref: string; name: string}>();
  const source = () => snapshot()?.selected || '';
  const active = () => {
    const grant = snapshot()?.grants[source()];
    const cached = currentGrant(snapshot()?.revision);
    return grant && cached && grant.id === cached.id && grant.tag === cached.tag &&
      grant.model === cached.model && cached.checked_at > grant.checked_at ? cached : grant;
  };
  const client = (id: string) => snapshot()?.clients.find(c => c.id === id);
  const localService = (id: string) => id.startsWith('local-') || client(id)?.mode === 'local' ||
    snapshot()?.grants[id]?.protection === 'local';
  const pages = createMemo<Page[]>(() => {
    const choices: Page[] = ['subscription', 'official', 'mine'];
    if (!props.side && (connectedSites().some(s => !s.official) || props.sites?.().some(s => !s.official))) choices.push('station');
    return choices;
  });
  const personal = () => props.available().filter(item => !item.id.startsWith('site:') && !isBoundModel(item.id));
  const selectedPage = (): Page => {
    if (active()) return localService(source()) ? 'mine' : 'subscription';
    if (props.selected.startsWith('site:')) return !props.side && props.sites?.().some(g =>
      !g.official && g.models.some(m => !m.official && m.ref === props.selected)) ? 'station' : 'official';
    if (isBoundModel(props.selected)) return localService(props.selected.split('/')[0]) ? 'mine' : 'subscription';
    if (personal().length) return 'mine';
    if (!source() && props.sites?.().some(g => g.official && g.models.length)) return 'official';
    return 'subscription';
  };
  const target = () => snapshot()?.grants[other()];
  const targetPaused = (id: string) => {
    const grant = snapshot()?.grants[id];
    return !grant ? '已解绑' : expired(grant, now()) ? '需续期' : '';
  };
  // Count the current subscription and other clients against the same page limit.
  // Local service grants can still be managed in Settings, never offered as subscriptions.
  const subscriptions = createSubscriptionPages(() => {
    const state = snapshot();
    if (!state) return [];
    const ids = Object.keys(state.grants).filter(id => state.grants[id] && !localService(id) && id !== source());
    if (active() && !localService(source())) ids.unshift(source());
    for (const item of state.clients) {
      if (item.detected && item.mode !== 'detected' && item.mode !== 'local' && !state.grants[item.id]) ids.push(item.id);
    }
    return ids;
  });
  const visibleGrant = () => page() === 'subscription' && subscriptions.rows().includes(source()) ? active() : undefined;
  const alternatives = createMemo(() => subscriptions.rows().filter(id => id !== source() && snapshot()?.grants[id]));
  const unbound = createMemo(() => subscriptions.rows().flatMap(id => {
    const item = client(id);
    return item && !snapshot()?.grants[id] ? [item] : [];
  }));
  const measured = () => hasAllowance(source());
  const summary = createMemo(() => active() ? meterSummary(active()!) : []);
  const stop = () => active() ? paused(active()!, now()) : '';
  const choices = () => active()?.choices || [];
  const filtered = () => choices().filter(c => c.id.toLowerCase().includes(search().trim().toLowerCase()));
  const selectedSite = () => !source() && props.selected.startsWith('site:') ?
    props.sites?.().find(g => g.models.some(m => m.ref === props.selected)) : undefined;
  const display = () => {
    if (active()) return (client(source())?.name || source()) + ' · ' + active()!.model;
    const site = selectedSite();
    if (site) return (site.official ? 'BenchThread 官方模型' : site.label) + ' · ' + props.label;
    return props.label;
  };
  const position = () => {
    if (!panel?.open) return;
    const rect = trigger.getBoundingClientRect();
    const up = rect.top > window.innerHeight - rect.bottom;
    const gap = 8;
    panel.style.maxHeight = Math.max(115, (up ? rect.top : window.innerHeight - rect.bottom) - gap * 2) + 'px';
    panel.style.left = Math.max(gap, Math.min(rect.left, window.innerWidth - panel.offsetWidth - gap)) + 'px';
    panel.style.top = up ? 'auto' : (rect.bottom + gap) + 'px';
    panel.style.bottom = up ? (window.innerHeight - rect.top + gap) + 'px' : 'auto';
  };
  let previewId = 0;
  const resetPage = () => {
    ++previewId;
    setSearch(''); setOther(''); setCandidate(undefined); setCatalog(undefined); subscriptions.move(0);
    setConsent(undefined); setIssue(''); setLoading(false);
  };
  const close = () => {
    if (panel?.open) panel.close();
    setOpen(false); resetPage();
  };
  const refresh = async (live: boolean | 'due' = false) => {
    if (disposed || changing()) return;
    const token = ++serial;
    setChecking(true);
    try {
      const state = (await request({action:'list'})).subscriptions;
      if (disposed || token !== serial) return;
      if (!state || (state.selected && state.selected !== 'paused' && !state.grants[state.selected])) {
        setSnapshot(undefined); setOther('');
        throw new Error('当前授权已变化，请重新选择模型来源。');
      }
      const grant = state.grants[state.selected];
      const changed = !snapshot() || snapshot()?.revision !== state.revision;
      setSnapshot(state); setProblem(''); setNow(Date.now());
      if (changed) { resetPage(); setPage(selectedPage()); }
      if (grant && !localService(state.selected) && (live === true || (live === 'due' && due(grant))) && !expired(grant)) {
        const updated = await readLive(state);
        if (disposed || token !== serial) return;
        setSnapshot({...state, grants:{...state.grants, [state.selected]:updated}});
      }
    } catch (e) {
      if (!disposed && token === serial) setProblem(e instanceof Error ? e.message : '无法获取订阅信息');
    } finally {
      if (!disposed && token === serial) { setChecking(false); queueMicrotask(position); }
    }
  };
  const show = () => {
    if (panel.open) return;
    resetPage(); setPage(selectedPage());
    if (!source() && snapshot()) props.refreshModels?.();
    setOpen(true); setNow(Date.now()); panel.showModal(); position();
    panel.scrollTop = 0;
    const selected = panel.querySelector<HTMLButtonElement>('[aria-current=true]');
    if (selected) {
      selected.parentElement!.scrollTop = selected.offsetTop - selected.parentElement!.offsetTop - 4;
      selected.focus({preventScroll:true});
    }
    const grant = active();
    if (!checking())
      void refresh(!!grant && !expired(grant) && (due(grant) || !grant.choices?.length || !!problem()));
  };
  const sameScope = (value: Scope) => props.scope?.()?.workspace_id === value.workspace_id &&
    props.scope?.()?.session_id === value.session_id;
  const visit = async (next: Page) => {
    if (changing()) return;
    resetPage(); setPage(next); panel.scrollTop = 0;
    if (next !== 'official' && next !== 'station') return;
    if (!source()) {
      props.refreshModels?.();
      if (next === 'official' && benchAccount().configured) void refreshAccount();
      return;
    }
    const official = next === 'official', scope = props.scope?.(), revision = snapshot()?.revision;
    if (!scope || !revision) { setIssue('请先进入一个本机会话。'); return; }
    // Only a deliberate visit to a connected server tab requests metadata.
    // Subscription-only startup, model changes and typing do not read its account.
    if (!(official && benchAccount().signedIn) && !connectedSites().some(s => s.official === official && !!s.subject)) return;
    const id = previewId;
    setLoading(true);
    try {
      const result = await request({action:'subscription_site_catalog', ...scope, official, revision, allow_read:true});
      if (disposed || id !== previewId || !sameScope(scope)) return;
      if (!result.site_catalog || result.revision !== revision) throw new Error('来源已变化，请刷新。');
      setCatalog({...result.site_catalog, scope, revision, official});
      if (result.site_catalog.groups.some(g=>g.error)) setIssue('部分服务器无法连接，请检查登录和网络。');
    } catch (error) {
      if (!disposed && id === previewId) setIssue(error instanceof Error ? error.message : '无法获取模型清单。');
    } finally {
      if (!disposed && id === previewId) setLoading(false);
    }
  };
  const begin = (key: string) => {
    ++serial;
    setChanging(key); setChecking(false); setProblem(''); setIssue(''); props.pending(true);
  };
  const finish = () => { setChanging(''); props.pending(false); };
  const authorize = async (id: string, payload: Record<string, unknown>) => {
    const state = snapshot();
    if (!state || changing() || props.disabled || consent()?.id !== id) return;
    begin(id);
    try {
      const result = await request({...payload, source:id, revision:state.revision});
      if (payload.action === 'subscription_inspect') {
        if (!result.review?.models.chat.length || result.review.id !== id) throw new Error('没有可用的模型，请检查客户端。');
        return result.review;
      }
      if (result.subscriptions?.selected !== id || !result.default_chat ||
        result.subscriptions.grants[id]?.model !== payload.model) throw new Error('未能确认授权，请重新核对。');
      if (!disposed) { setSnapshot(result.subscriptions); close(); }
      props.changed(result.default_chat);
    } catch (error) {
      if (!disposed) setIssue(error instanceof Error ? error.message : '未能确认授权。');
    } finally { finish(); }
  };
  const choose = (ref: string, name: string) => {
    if (changing() || props.disabled) return;
    if (!source()) { close(); void props.change(ref); return; }
    if (catalog()?.groups.some(g => g.models.some(m => m.ref === ref))) setCandidate({ref, name});
  };
  const leaveGrant = async () => {
    const state = snapshot(), view = catalog(), item = candidate();
    if (!state?.selected || props.disabled || changing() || !item) return;
    if (item.ref && (!view || !sameScope(view.scope) || view.revision !== state.revision)) {
      setIssue('会话或模型已变化，请重新选择。'); return;
    }
    begin('switch');
    try {
      const result = await request(item.ref && view
        ? {action:'subscription_site_select', ...view.scope, revision:view.revision, official:view.official,
            epoch:view.epoch, ref:item.ref, allow_read:true, confirm:true}
        : {action:'subscription_select', source:'', ...props.scope?.(), revision:state.revision, confirm:true});
      if (result.subscriptions?.selected !== '' || (item.ref && result.site_ref !== item.ref))
        throw new Error('模型状态待核对，请刷新。');
      if (!disposed) {
        setSnapshot(result.subscriptions);
        if (item.ref) close();
        else { resetPage(); setPage('mine'); }
      }
      props.changed(result.default_chat || '');
    } catch (error) {
      if (!disposed) setIssue(error instanceof Error ? error.message : '无法切换模型，请刷新。');
    } finally { finish(); }
  };
  const switchTo = async (model: string, target = '', auxiliary?: Auxiliary) => {
    if (!snapshot() || changing() || props.disabled || (target && targetPaused(target))) return;
    if (auxiliary && (source() !== GO || target || stop() || props.running || checking())) return;
    if (!target && active()?.model === model) { close(); return; }
    begin(target || model || 'auxiliary');
    try {
      const result = await request({action:target ? 'subscription_select' : 'subscription_switch',
        source:target || source(), revision:snapshot()!.revision, confirm:true, ...(auxiliary ?? (!target ? {model} : {}))});
      const state = result.subscriptions;
      const grant = state?.grants[state.selected];
      if (!state || state.selected !== (target || source()) || !result.default_chat || !grant ||
          (auxiliary ? grant.embedding !== auxiliary.embedding || grant.decision !== auxiliary.decision ||
            grant.model !== active()?.model : !target && grant.model !== model)) throw new Error('选择状态待核对，请刷新。');
      if (!disposed) { setSnapshot(state); if (!auxiliary) close(); }
      props.changed(result.default_chat);
    } catch (e) {
      if (!disposed) setProblem(e instanceof Error ? e.message : '未能确认模型切换结果，请刷新。');
    } finally { finish(); }
  };
  const manage = () => { close(); props.manage(); };
  function arrows(event: KeyboardEvent) {
    if (event.target instanceof HTMLSelectElement) return;
    if (event.target instanceof Element && event.target.closest('.bt-model-switch')
        && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
      event.preventDefault();
      const choices = pages();
      const index = (choices.indexOf(page()) + (event.key === 'ArrowRight' ? 1 : -1) + choices.length) % choices.length;
      panel.querySelectorAll<HTMLButtonElement>('.bt-model-switch button')[index]?.focus();
      void visit(choices[index]);
      return;
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const items = Array.from(panel.querySelectorAll<HTMLButtonElement>('.bt-model-item:enabled'));
    if (!items.length) return;
    const i = items.indexOf(document.activeElement as HTMLButtonElement);
    event.preventDefault();
    items[(Math.max(i,-1) + (event.key === 'ArrowDown' ? 1 : i < 0 ? 0 : -1) + items.length) % items.length].focus();
  }
  let previousRunning = props.running;
  createEffect(() => {
    const busy = props.running;
    if (previousRunning && !busy) untrack(() => { void refresh(measured()); });
    previousRunning = busy;
  });
  createEffect(() => {
    props.selected;
    untrack(() => { void refresh('due'); });
  });
  const scopeKey = createMemo(() => JSON.stringify(props.scope?.()));
  createEffect(() => {
    scopeKey();
    untrack(() => { if (open() && !changing()) close(); });
  });
  let lastReset = 0;
  const tick = () => {
    const time = Date.now();
    setNow(time); setGrantClock(time);
    const grant = active();
    if (!grant || props.running || document.hidden || checking() || changing() || expired(grant)) return;
    const reset = Math.max(0, ...summary().map(m => Date.parse(m.resets)).filter(t => t <= time));
    if (reset > lastReset && reset > grant.checked_at * 1000) {
      lastReset = reset;
      void refresh(measured());
    }
  };
  onMount(() => {
    props.ready(show);
    const resize = new ResizeObserver(position);
    resize.observe(trigger); resize.observe(panel);
    const timer = window.setInterval(tick, 30_000);
    document.addEventListener('visibilitychange', tick);
    const sync = () => { if (!changing()) void refresh(false); };
    window.addEventListener('resize', position);
    window.addEventListener('tcode:model-source-changed', sync);
    onCleanup(() => {
      document.removeEventListener('visibilitychange',tick);
      disposed = true; ++serial; props.ready(()=>{}); resize.disconnect(); window.clearInterval(timer);
      window.removeEventListener('resize',position);
      window.removeEventListener('tcode:model-source-changed',sync);
      close();
    });
  });
  return <>
    <button type="button" ref={trigger} class="bt-model-toggle bt-sub-toggle" classList={{'bt-bound-model':!!active()}}
      aria-label={active() ? '当前模型 ' + display() + '，切换模型' : '模型'} title={display()} aria-busy={!!changing()}
      aria-expanded={open()} aria-haspopup="dialog" data-hint={display()} onClick={show}>
      <Show when={active()}><SourceMark id={source()}/></Show>
      <Show when={selectedSite()?.official}><BenchThreadMark size={16}/></Show>
      <Show when={selectedSite() && !selectedSite()?.official}>
        <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6">
          <rect x="3" y="4" width="18" height="6" rx="2"/><rect x="3" y="14" width="18" height="6" rx="2"/>
          <path d="M6 7h3m-3 10h3"/>
        </svg>
      </Show>
      <span class="bt-sub-model">{changing() ? '切换中…' : active()?.model || props.label}</span>
      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </button>
    <dialog ref={panel} class="bt-model-dialog bt-sub-dialog" aria-label="切换模型"
      onKeyDown={arrows} onCancel={e=>{e.preventDefault(); if (!changing()) { if(other() || candidate()) { setOther(''); setCandidate(undefined); } else close(); }}}
      onClick={event=>{if(event.target===panel && !changing()) close();}}>
      <div class="bt-model-body bt-sub-menu">
        <div class="bt-model-switch" role="group" aria-label="模型来源">
          <For each={pages()}>{key =>
            <button type="button" data-source={key} aria-pressed={page() === key}
              disabled={!!changing()} onClick={() => void visit(key)}>{labels[key]}</button>}
          </For>
        </div>
        <Show when={props.running}><p>任务执行中。完成或停止后可以切换。</p></Show>
        <Show when={problem() && (!active() || visibleGrant() || page() === 'mine' && localService(source()))}>
          <p class="bt-sub-warning" role="alert">{problem()} <button type="button" disabled={checking() || !!changing()}
            onClick={()=>void refresh(!!active())}>重新核对</button></p>
        </Show>
        <Show when={issue() && !consent()}><p class="bt-sub-warning" role="alert">{issue()}</p></Show>
        <Show when={snapshot()} fallback={<Show when={checking()}><p role="status">正在读取模型来源…</p></Show>}>
          <Show when={page() === 'subscription'}>
            <Show when={target()} fallback={<>
              <Show when={visibleGrant()}>{grant=><>
                <div class="bt-sub-head">
                  <SourceMark id={source()}/>
                  <div><strong>{client(source())?.name}{source()==='codex-chatgpt' ? ' · ChatGPT ' + grant().plan : ''}</strong>
                    <small title={accountLabel(grant())}>{[GO,'codex-chatgpt'].includes(source()) ? grant().label : accountLabel(grant())}</small></div>
                  <button type="button" disabled={!!changing() || checking()} onClick={()=>expired(grant())
                    ? client(source()) && !props.disabled ? setConsent(client(source())) : manage() : void refresh(true)}>
                    {expired(grant(), now()) ? '重新授权' : checking() ? '刷新中…' : '刷新模型'}
                  </button>
                </div>
                <Show when={source() === GO && open() && !target()}>
                  <GoAuxiliary grant={grant()} disabled={props.disabled || props.running || checking() || !!changing() || !!stop()}
                    busy={!!changing()} refresh={()=>void refresh(true)} apply={choice=>switchTo('','',choice)}/>
                </Show>
                <Show when={stop()}><p class="bt-sub-warning">{stop()}</p></Show>
                <div class="bt-sub-section"><strong>切换模型</strong><span>应用于此桌面的后续请求</span></div>
                <Show when={grant().protection === 'client'}><p>请选择你已核实套餐包含的模型。客户端可能另行计费。</p></Show>
                <Show when={choices().length > 6}>
                  <input type="search" aria-label="筛选模型" placeholder="搜索可用模型" value={search()} onInput={e=>setSearch(e.currentTarget.value)}/>
                </Show>
                <div class="bt-sub-options">
                  <For each={filtered()} fallback={<p>{checking()?'正在读取模型…':search()?'没有匹配的模型':'刷新后查看可用模型'}</p>}>{opt=>
                    <button type="button" class="bt-model-item" aria-current={opt.id===grant().model ? 'true' : undefined}
                      disabled={props.disabled || !!changing() || !canChooseModel(grant(),now())}
                      onClick={()=>void switchTo(opt.id)}>
                      <span><strong>{opt.id}</strong>
                        <small>{opt.vision ? '图片与文本' : '仅文本'}{opt.window ? ' · ' + opt.window.toLocaleString('zh-CN') + ' 上下文' : ''}</small>
                      </span>
                      <Show when={opt.id===grant().model}><span class="bt-sub-current">当前</span></Show>
                      <Show when={changing()===opt.id}><span class="bt-sub-current">核对中</span></Show>
                    </button>}
                  </For>
                </div>
              </>}</Show>
              <Show when={alternatives().length}>
                <div class="bt-sub-section"><strong>已授权</strong><span>确认后切换</span></div>
                <For each={alternatives()}>{key=>
                  <button class="bt-model-item bt-source-row" type="button" disabled={!!changing() || props.disabled}
                    onClick={()=>targetPaused(key) && client(key) ? setConsent(client(key)) : setOther(key)}>
                    <SourceMark id={key}/>
                    <span><strong>{client(key)?.name || key}</strong><small>{snapshot()?.grants[key]?.model} · {snapshot()?.grants[key]?.label}</small></span>
                    <span>{targetPaused(key) || '切换'} ›</span>
                  </button>}
                </For>
              </Show>
              <Show when={unbound().length}>
                <div class="bt-sub-section"><strong>可授权的客户端</strong><span>仅检测，尚未授权</span></div>
                <For each={unbound()}>{item =>
                  <button class="bt-model-item bt-source-row" type="button" disabled={!!changing() || props.disabled}
                    onClick={()=>{ setIssue(''); setConsent(item); }}>
                    <SourceMark id={item.id}/>
                    <span><strong>{item.name}</strong><small>{item.address || item.transport || item.command}</small></span>
                    <span>查看并授权 ›</span>
                  </button>}
                </For>
              </Show>
              <Show when={!visibleGrant() && !alternatives().length && !unbound().length}>
                <p>暂未检测到可授权的客户端。安装并登录后可重新检测。</p>
              </Show>
            </>}>
              <div class="bt-sub-confirm">
                <strong>切换到 {client(other())?.name || other()}？</strong>
                <p>{target()?.model} · {target() ? accountLabel(target()!) : ''}</p>
                <p>此桌面的后续任务将使用该来源。继续原任务可能发送必要的历史、图片和工具结果。</p>
                <button type="button" disabled={!!changing()} onClick={()=>setOther('')}>返回</button>
                <button type="button" disabled={props.disabled || !!changing() || !target() || !!targetPaused(other())} onClick={()=>void switchTo('',other())}>
                  {changing() ? '核对中…' : '确认切换'}
                </button>
              </div>
            </Show>
            <div class="bt-sub-footer">
              <button class="bt-model-more" type="button" disabled={!!changing()} onClick={manage}>
                {visibleGrant() && stop() ? '管理授权与用量' : '管理订阅与模型'}
              </button>
              <Show when={!target()}>
                <WikiReviewPager compact label="订阅" page={subscriptions.page()} total={subscriptions.total()}
                  size={subscriptionsPerPage} move={next => {
                    if (changing()) return;
                    setSearch(''); subscriptions.move(next); panel.scrollTop = 0;
                  }}/>
              </Show>
            </div>
          </Show>
          <Show when={page() !== 'subscription'}>
            <Show when={!candidate()} fallback={
              <div class="bt-sub-confirm">
                <strong>{candidate()?.ref ? '切换到' + (page()==='official' ? '官方模型' : '自建站点') + '「' + candidate()?.name + '」？' : '恢复使用我的模型？'}</strong>
                <p>{candidate()?.ref ? '仅当前会话使用所选模型。下次发送时会消耗服务器额度。' : '恢复已保存的服务和默认模型，可在此继续选择。'}</p>
                <p>{source()==='paused' ? '此桌面将解除暂停。' : '此桌面将停止统一使用 ' + (client(source())?.name || source()) + '，保留授权。'}
                  其他会话和后台任务会恢复原配置，可能按量计费。切换不会发送草稿。</p>
                <button type="button" disabled={!!changing()} onClick={()=>{setCandidate(undefined);setIssue('');}}>返回</button>
                <button type="button" disabled={props.disabled || !!changing()} onClick={()=>void leaveGrant()}>
                  {changing() ? '核对中…' : '确认切换'}
                </button>
              </div>}>
              <Show when={page()==='mine' && source()} fallback={<>
                <Show when={loading()} fallback={
                  <BenchModelOptions selected={()=>props.selected} available={personal}
                    sites={()=>source() ? catalog()?.groups || [] : props.sites?.() || []}
                    disabled={props.disabled || !!changing()} source={page() as Source}
                    empty={props.empty} choose={choose} close={close}
                    onPermissions={props.permissions} onManage={props.manage}/>
                }><p role="status">正在核对可用模型…</p></Show>
                <Show when={!loading() && page() !== 'mine' && (catalog() || issue() || !source() && props.sites?.()?.length)}>
                  <button class="bt-model-more" type="button" disabled={!!changing()} onClick={()=>void visit(page())}>刷新模型</button>
                </Show>
              </>}>
                <Show when={localService(source())}>
                  <p>当前使用 {display()}。</p>
                  <button class="bt-model-more" type="button" disabled={!!changing()} onClick={manage}>管理当前连接</button>
                </Show>
                <p>已保存的 API 和自定义服务当前已停用。恢复使用前请确认费用和授权范围。</p>
                <button class="bt-model-more" type="button" disabled={!!changing() || props.disabled}
                  onClick={()=>setCandidate({name:'我的模型',ref:''})}>恢复我的模型</button>
              </Show>
            </Show>
          </Show>
        </Show>
      </div>
    </dialog>
    <Show when={consent()}>{item =>
      <SourceConsent client={item()} grant={snapshot()?.grants[item().id]} issue={issue()} busy={!!changing()}
        run={authorize} close={()=>{if (!changing()) { setConsent(undefined); setIssue(''); }}}/>}
    </Show>
  </>;
}
