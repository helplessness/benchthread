import { createSignal, For, onCleanup, Show } from 'solid-js';
import { externalIdentity, siteRequest } from '../siteSession';
import { deviceDate, resourceDate, resourceReason, quotaLabel, computeBalance, priceLabel, type ResourceDevice, type ResourceDirectory } from '../api/resourceCatalog';
import { confirmAction } from '../components/FeedbackDialog';
import './SiteResources.css';

export default function SiteResources(props: { compact?: boolean; disabled?: boolean }) {
  const source = externalIdentity();
  if (!source?.resources) return null;
  const [busy, setBusy] = createSignal(false);
  const [problem, setProblem] = createSignal('');
  const [view, setView] = createSignal<ResourceDirectory>();
  const path = 'auth/external/resources';
  let alive = true;
  onCleanup(() => { alive = false; });

  async function load(change?: ResourceDevice, position = 1) {
    if (busy() || props.disabled || !source?.external_session) return;
    setBusy(true);
    setProblem('');
    try {
      if (change) {
        const name = '桌面端 ' + position + ' · ' + deviceDate(change.created) + ' 登录';
        const warning = change.enabled ? '将停止此设备使用账号资源，本站登录仍然有效。'
          : '这台设备将使用“' + view()?.payer.name + '”的模型流量和计算额度。退出本次网页登录后授权失效。';
        if (!await confirmAction(warning, { title: name, confirmLabel: change.enabled ? '停止授权' : '允许使用' })
            || !alive) return;
        await siteRequest(path + '/device', { device: change.id, enabled: !change.enabled });
      }
      const result = await siteRequest<ResourceDirectory>(path);
      if (alive) setView(result);
    } catch (err) {
      setView();
      setProblem(err instanceof Error ? err.message : '暂时无法读取资源，请重试。');
    } finally {
      setBusy(false);
    }
  }

  return <details class="site-block resource-directory" onToggle={e => {
    if (e.currentTarget.open) void load();
  }}>
    <summary>资源与权益</summary>
    <Show when={source.external_session} fallback={
      <small>先关联外部账号，再用该账号登录本站，即可查看可用资源。</small>
    }>
      <div class="resource-pair">
        <div class="resource-owner">
          <Show when={view()} fallback={<strong>账号权益</strong>}>{data =>
            <strong>{data().payer.kind === 'account' ? '个人权益' : '组织权益 · ' + data().payer.name}</strong>
          }</Show>
          <small>仅供测试，不扣款</small>
        </div>
        <button type="button" class="settings-link" disabled={busy() || props.disabled}
          onClick={() => void load()}>{busy() ? '正在核对…' : '刷新资源'}</button>
      </div>
      <Show when={problem()}><p role="alert" class="site-error">{problem()}</p></Show>
      <Show when={view()}>{data => <>
        <For each={['model', 'compute'] as const}>{kind =>
          <Show when={data().balances?.[kind]}>{q => <div class="resource-pair">
            <span>{kind === 'model' ? '模型额度' : '计算额度'}</span>
            <span>{quotaLabel(q())}{q().settling ? ' · 用量结算中' : ''}</span>
          </div>}</Show>
        }</For>
        <For each={data().resources} fallback={<small>本站暂无已发布资源。</small>}>{entry =>
          <div class="resource-pair resource-line">
            <div><bdi>{entry.label}</bdi>
              <small>{entry.kind === 'compute' ? '计算服务' : '桌面模型'}</small>
            </div>
            <div class="resource-state">
              {entry.available ? entry.kind === 'model' || entry.balance ? '可用' : '可用 · ' + computeBalance(entry) : resourceReason(entry.reason)}
              <Show when={entry.kind === 'compute' && entry.quote}>{price =>
                <small>{priceLabel(price())}</small>}</Show>
              <Show when={entry.expires_at}>{date => <small>{resourceDate(date())} 到期</small>}</Show>
            </div>
          </div>
        }</For>
        <small>提交时会再次核对权限。自带服务沿用本站设置。</small>
        <Show when={!props.compact && data().devices.length}>
          <strong class="resource-line">桌面设备授权</strong>
          <small>仅在本次网页登录期间有效，最迟于 {resourceDate(data().session_expires_at)} 到期。</small>
          <For each={data().devices}>{(device, index) =>
            <div class="resource-pair">
              <span>桌面端 {index() + 1} · {device.enabled ? '已授权' : '未授权'}
                <small>{deviceDate(device.created)} 登录</small>
              </span>
              <button type="button" disabled={busy() || props.disabled} onClick={() => void load(device, index() + 1)}>
                {device.enabled ? '停止授权' : '允许使用'}
              </button>
            </div>
          }</For>
        </Show>
        <div class="resource-pair resource-line">
          <a href={source.issuer + '/account'} target="_blank" rel="noopener noreferrer">查看关联账号与套餐</a>
          <small>目录第 {data().catalog_version} 版</small>
        </div>
      </>}</Show>
    </Show>
  </details>;
}
