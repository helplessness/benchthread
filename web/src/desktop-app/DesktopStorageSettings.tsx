import { createEffect, createMemo, createSignal, For, onCleanup, untrack, Show } from 'solid-js';
import { bytes, WorkspaceUsage, type DeviceStorage, type StorageSource } from '../components/StorageSettings';
import { confirmAction } from '../components/FeedbackDialog';
import { desktop } from './bridge';
import { connectedSites } from './SiteConnections';
import { request, usable, where, type Site } from './workbench';

const deviceStorage: DeviceStorage = (refreshId, report) => {
  const storage = desktop!.storage!;
  const [stats, setStats] = createSignal<Awaited<ReturnType<typeof storage>>>({});
  const [busy, wait] = createSignal(false);
  const [counted, done] = createSignal(false);
  const all = () => (report()?.runtime_bytes || 0) + (stats().legacy || 0) + (stats().cache || 0) + (stats().logs || 0);
  const [message, note] = createSignal('');
  const [error, fail] = createSignal('');
  let disposed = false;
  onCleanup(() => { disposed = true; });
  async function run(action: 'summary' | 'cache' | 'logs' | 'reveal') {
    if (busy()) return;
    wait(true); note(''); fail('');
    try {
      const before = stats();
      if (action === 'logs' || action === 'cache') {
        const logs = action === 'logs';
        if (!await confirmAction(logs ? '将清空本机后端日志，之前的排错信息无法恢复。新日志会继续写入。'
          : '清除本机应用界面的网络缓存，下次加载可能稍慢。登录状态和工作区文件会保留。',
          {title: logs ? '清空运行日志？' : '清除界面缓存？', confirmLabel: '确认清理', tone: logs ? 'danger' : 'warning'}) || disposed) return;
      }
      const result = await storage(action);
      setStats(old => ({...old, ...result}));
      if (action === 'logs' || action === 'cache') {
        const delta = (before[action] ?? 0) - (result[action] ?? 0);
        note(delta > 0 ? '占用减少约 ' + bytes(delta) + '。' : '已完成清理，新数据可能已写入。');
      }
    } catch { fail('无法完成本机操作，请刷新后重试。'); }
    finally { wait(false); }
  }
  createEffect(() => {
    const id = refreshId();
    if (!id) return;
    untrack(() => void run('summary'));
    done(false);
    void storage('legacy').catch(() => ({legacy: undefined, partial: true})).then(result => {
      if (!disposed && id === refreshId()) {
        setStats(old => ({...old, legacy: result.legacy, partial: result.partial}));
        done(true);
      }
    });
  });
  const overview = <Show when={report()?.runtime_bytes != null}>
    <div class="space-total">{bytes(all())}
      <Show when={!counted() || busy()}><small>正在更新…</small></Show>
    </div>
    <p>当前运行目录 {bytes(report()!.runtime_bytes!)}，含工作区和共享历史数据库（{bytes(report()!.database_bytes || 0)}）。
      数据库空闲页会复用。</p>
    <p>另计界面缓存 {stats().cache != null ? bytes(stats().cache!) : '—'} · 运行日志 {stats().logs != null ? bytes(stats().logs!) : '—'}
      <Show when={stats().legacy}> · 旧版运行目录 {bytes(stats().legacy!)}</Show>
      {stats().partial && ' · 部分文件未计入'}</p>
  </Show>;
  const actions = <>
    <Show when={error()}><p role="alert">{error()}</p></Show>
    <Show when={message()}><p role="status">{message()}</p></Show>
    <For each={['cache', 'logs'] as const}>{key =>
      <Show when={stats()[key] != null}>
        <div class="space-row"><div>{key === 'cache' ? '界面缓存' : '运行日志'}
          <small>{key === 'cache' ? '清理后按需重新下载，不会退出登录。' : '用于排查本机后端问题，清空后无法恢复。'}</small>
        </div><strong>{bytes(stats()[key]!)}</strong>
          <button type="button" disabled={busy() || !stats()[key]} onClick={() => void run(key)}>
            {key === 'cache' ? '清除缓存' : '清空日志'}
          </button>
        </div>
      </Show>
    }</For>
    <Show when={stats().legacy}><div class="space-row">
      <div>旧版运行目录<small>可能包含历史会话和项目。请先核对并备份，应用不会自动删除。</small></div>
      <strong>{stats().partial && '至少 '}{bytes(stats().legacy!)}</strong>
      <button type="button" disabled={busy()} onClick={() => void run('reveal')}>查看位置</button>
    </div></Show>
  </>;
  return {overview, actions};
};

function remote(site: Site): StorageSource {
  return {name: where(site), request: body => request(site, body),
    removed: (project, sessions) => window.dispatchEvent(new CustomEvent('tcode:site-purge', {detail: {site, project, sessions}})),
    changed: project => window.dispatchEvent(new CustomEvent('tcode:site-purge', {detail: {site, project}}))};
}

export default function DesktopStorageSettings() {
  const [selected, select] = createSignal('');
  const sites = createMemo(() => connectedSites().filter(usable));
  const source = createMemo(() => sites().find(s => s.binding === selected()), undefined,
    {equals: (a, b) => a?.binding === b?.binding});
  return <div class="settings-page space-page"><h2>存储空间</h2>
    <Show when={sites().length || selected()}>
      <label class="space-location">存储位置
        <select value={selected()} onChange={event => select(event.currentTarget.value)}>
          <option value="">本机</option>
          <Show when={selected() && !source()}><option value={selected()} disabled>连接已失效</option></Show>
          <For each={sites()}>{s => <option value={s.binding} selected={s.binding === selected()}>
            {where(s)} · {s.subject.email} · {s.subject.tenant}
          </option>}</For>
        </select>
      </label>
    </Show>
    <Show when={!selected()} fallback={
      <Show when={source()} keyed fallback={<p role="alert">服务器连接已变化，请重新选择存储位置。</p>}>
        {site => <WorkspaceUsage source={remote(site)}/>}
      </Show>
    }>
      <WorkspaceUsage source={{name: '本机'}} device={desktop?.storage ? deviceStorage : undefined}/>
    </Show>
  </div>;
}
