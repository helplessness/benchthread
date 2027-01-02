import { createMemo, createSignal, onCleanup, Show, type Accessor } from 'solid-js';
import ResourceList from '../ResourceList';
import { hasOfficialSite } from '../../desktop-app/SiteConnections';
import {
  accountBusy, benchAccount, membership, openBenchAccount, refreshAccount,
} from '../../desktop-app/benchThread';
import { resourceDate, resourceReason, quotaLabel, type Quota, type ResourceMark } from '../../api/resourceCatalog';
import type { ModelOption } from '../../api/catalog';
import { modelDisplayLabel } from './modelSelection';
import './BenchModelPicker.css';

export type Source = 'official' | 'mine' | 'station';
export type StationGroup = {
  label: string; origin: string; error?: string; official?: boolean; balance?: Quota;
  models: { ref: string; name: string; official: boolean; catalog?: ResourceMark }[];
};
type Model = StationGroup['models'][number];
const official = (group: StationGroup) => group.official || group.models.some(m => m.official);
const markLabel = (model: Model) => model.catalog?.label || model.name;
const detail = (model: Model) => model.catalog ?
  resourceDate(model.catalog.expires_at) + ' 到期' : '';

export function BenchModelOptions(props: {
  selected: Accessor<string>; available: Accessor<ModelOption[]>; sites?: Accessor<StationGroup[]>;
  disabled: boolean; empty: string; source: Source; close: () => void;
  choose: (key: string, name: string) => void; onManage?: () => void; onPermissions?: () => void;
}) {
  const source = () => props.source;
  const groups = createMemo(() => props.sites?.() || []);
  const personal = createMemo(() => props.available().filter(m => !m.id.startsWith('site:')));
  const stations = createMemo(() => groups().filter(g => !official(g)));
  const models = createMemo(() => groups().filter(official).flatMap(g => g.models));
  const stationRows = createMemo(() => stations().flatMap(group => {
    const counts = new Map<string,number>();
    for (const item of group.models) counts.set(markLabel(item), (counts.get(markLabel(item)) ?? 0) + 1);
    return (group.models.length ? group.models : [undefined]).map((item,index) => ({
      group, item, index, label: item ? markLabel(item) +
        (counts.get(markLabel(item))! > 1 ? ' · ' + (index+1) : '') : '',
    }));
  }));
  // Desktop account refreshes cover both chats. The catalog can predate settlement.
  const balance = () => benchAccount().configured
    ? membership()?.balances?.model
    : groups().find(official)?.balance;
  const owner = () => membership()?.payer.name || models()[0]?.catalog?.payer;
  const denied = () => membership()?.resources.filter(item => item.kind === 'model' && !item.available) || [];
  const officialRows = createMemo(() => [...models(), ...denied()]);
  const current = () => groups().flatMap(g => g.models).find(m => m.ref === props.selected());
  const account = () => {
    props.close();
    if (benchAccount().configured) openBenchAccount();
    else window.dispatchEvent(new Event('tcode:manage-sites'));
  };
  const active = (key: string) => props.selected() === key;
  const option = (key: string, name: string, info: string, blocked?: Accessor<boolean>) =>
    <button type="button" class="bt-model-item" disabled={blocked?.() || props.disabled}
      aria-current={active(key) ? 'true' : undefined} onClick={() => props.choose(key, name)}>
      <span><strong>{name}</strong><Show when={info}><small>{info}</small></Show></span>
      <Show when={active(key)}><svg viewBox="0 0 20 20" width="17" height="17" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="m4 10 4 4 8-8"/></svg></Show>
    </button>;
  return <>
    <Show when={source() === 'official'}>
      <Show when={membership() || balance() || models().length} fallback={
        <>
          <Show when={benchAccount().configured || hasOfficialSite()} fallback={<>
            <p>当前版本未配置 BenchThread 官方服务。请在已配置官方服务的桌面版登录后使用。</p>
            <p>有自己的服务器？添加后可在「自建站点」中选择模型。</p>
          </>}>
            <p>{benchAccount().notice || '登录后可查看可用模型和剩余额度。'}</p>
          </Show>
          <button class="bt-model-more" type="button" onClick={account}>{!benchAccount().configured ? '管理服务器连接' : benchAccount().offline ? '重新连接' : '登录 BenchThread'}</button>
        </>
      }>
        <Show when={balance()}>{q =>
          <p class="bt-model-quota"><span>{owner() ? owner() + ' · ' : ''}模型额度</span><strong>{quotaLabel(q())}</strong></p>
        }</Show>
        <Show when={membership()?.renew}><p>设备授权即将到期，请重新登录。</p></Show>
        <ResourceList label="官方模型" each={officialRows()} selected={item=>'ref' in item && active(item.ref)}>
          {item => 'ref' in item ?
          option(item.ref, markLabel(item), detail(item), () => !!membership()?.renew || accountBusy()) :
          <div class="bt-model-item bt-model-denied" aria-disabled="true">
            <span><strong>{item.name}</strong>
              <small>{[resourceReason(item.reason),
                item.end && resourceDate(item.end) + ' 到期'].filter(Boolean).join(' · ')}</small>
            </span>
          </div>
        }</ResourceList>
        <Show when={!officialRows().length}>
          <p>{accountBusy() ? '正在核对权益…' : '暂无可用的官方模型。'}</p>
        </Show>
        <Show when={membership()}><button class="bt-model-more" type="button" onClick={account}>查看账号与权益</button></Show>
      </Show>
    </Show>
    <Show when={source() === 'mine'}>
      <ResourceList label="我的模型" each={personal()} selected={item=>active(item.id)} fallback={<p>{props.empty}</p>}>
        {item => option(item.id, modelDisplayLabel(item), '')}
      </ResourceList>
      <Show when={props.onManage}>
        <button type="button" class="bt-model-more" onClick={() => { props.close(); props.onManage?.(); }}>管理我的模型</button>
      </Show>
    </Show>
    <Show when={source() === 'station'}>
      <Show when={current() && props.onPermissions}>
        <button class="bt-model-more" type="button" onClick={() => { props.close(); props.onPermissions?.(); }}>模型权限</button>
      </Show>
      <ResourceList label="自建站点" each={stationRows()} selected={row=>!!row.item && active(row.item.ref)}
        fallback={<p>暂无可用站点</p>}>{(row,index) => <>
        <Show when={!index() || !row.index}><p>{row.group.label} · {new URL(row.group.origin).host}</p></Show>
        {row.item ? option(row.item.ref, row.label, detail(row.item)) :
          <p>{row.group.error ? '模型暂不可用' : '暂无授权模型'}</p>}
      </>}</ResourceList>
    </Show>
  </>;
}

export default function BenchModelPicker(props: {
  selected: Accessor<string>; available: Accessor<ModelOption[]>; sites?: Accessor<StationGroup[]>;
  disabled: boolean; empty: string; onChange: (id: string) => Promise<void>; onRefresh?: () => void;
  onManage?: () => void; ready: (open: () => void) => void;
  onPermissions?: () => void;
}) {
  let button!: HTMLButtonElement, panel!: HTMLDialogElement;
  const [source, setSource] = createSignal<Source>('mine');
  const [opened, setOpened] = createSignal(false);
  const groups = createMemo(() => props.sites?.() || []);
  const personal = createMemo(() => props.available().filter(m => !m.id.startsWith('site:')));
  const stations = createMemo(() => groups().filter(g => !official(g)));
  const models = createMemo(() => groups().filter(official).flatMap(g => g.models));
  const current = () => groups().flatMap(g => g.models).find(m => m.ref === props.selected());
  const display = () => {
    const model = current();
    if (model) return markLabel(model);
    if (props.selected().startsWith('site:')) return '请重新选择模型';
    const own = personal().find(m => m.id === props.selected());
    return own ? modelDisplayLabel(own) : '选择模型';
  };
  const position = () => {
    if (!panel.open) return;
    const rect = button.getBoundingClientRect();
    const gap = 9;
    const above = rect.top > window.innerHeight - rect.bottom;
    panel.style.maxHeight = Math.max(120, (above ? rect.top : window.innerHeight - rect.bottom) - 2 * gap) + 'px';
    panel.style.left = Math.max(gap, Math.min(rect.left, window.innerWidth - panel.offsetWidth - gap)) + 'px';
    panel.style.top = above ? 'auto' : (rect.bottom + gap) + 'px';
    panel.style.bottom = above ? (window.innerHeight - rect.top + gap) + 'px' : 'auto';
  };
  const close = () => { if (panel.open) panel.close(); setOpened(false); };
  const open = () => {
    if (props.disabled || panel.open) return;
    const chosen = current();
    setSource(chosen ? (models().some(item=>item.ref===chosen.ref) ? 'official' : 'station') :
      props.selected().startsWith('site:') || !personal().length ? 'official' : 'mine');
    setOpened(true);
    panel.showModal();
    panel.scrollTop = 0;
    position();
    window.addEventListener('resize', position);
    const selected = panel.querySelector<HTMLButtonElement>('button[aria-current=true]:enabled');
    (selected || panel.querySelector<HTMLButtonElement>('button[aria-pressed=true]'))?.focus();
    selected?.scrollIntoView({block:'nearest'});
    props.onRefresh?.();
    void refreshAccount();
  };
  props.ready(open);
  onCleanup(() => { window.removeEventListener('resize', position); close(); props.ready(() => {}); });
  function choose(key: string) {
    if (props.disabled) return;
    close();
    void props.onChange(key);
  }
  return <>
    <button ref={button} class="bt-model-toggle" type="button" aria-label="模型" aria-haspopup="dialog"
      aria-expanded={opened()} title={display()} disabled={props.disabled} onClick={open}>
      <span>{display()}</span>
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </button>
    <dialog ref={panel} class="bt-model-dialog" aria-label="选择模型" onClose={() => {
      if (!panel.open) { window.removeEventListener('resize', position); setOpened(false); }
    }}
      onClick={e => { if (e.target === panel) close(); }}>
      <div class="bt-model-body">
        <div class="bt-model-switch" role="group" aria-label="模型来源">
          <button type="button" aria-pressed={source() === 'official'} onClick={() => setSource('official')}>官方模型</button>
          <Show when={benchAccount().configured || personal().length}>
            <button type="button" aria-pressed={source() === 'mine'} onClick={() => setSource('mine')}>我的模型</button>
          </Show>
          <Show when={stations().length}><button type="button" aria-pressed={source() === 'station'} onClick={() => setSource('station')}>自建站点</button></Show>
        </div>
        <Show when={opened()}>
          <BenchModelOptions {...props} source={source()} close={close} choose={choose}/>
        </Show>
      </div>
    </dialog>
  </>;
}
