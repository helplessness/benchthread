import { createMemo, createSignal, For, onCleanup, onMount, Show, type JSX } from 'solid-js';
import { namedSite, siteName, siteScope } from '../siteSession';
import { composerIdentity } from '../stores/composer';
import { purgeWorkdir, type DeletedWorkdirItem } from '../api/workdirs';
import { confirmAction } from './FeedbackDialog';
import { confirmPurge } from './WorkspaceMenu';
import StorageChats from './StorageChats';
import './StorageSettings.css';

type Row = Omit<DeletedWorkdirItem, 'status'> & {
  generation: number; display_name: string; files: number; history: number;
  status: 'active' | DeletedWorkdirItem['status'];
};
type Report = {
  workspaces: Row[]; partial: boolean; warning_bytes: number; retired_bytes: number;
  batch_bytes: number; count: number; confirmation_token: string;
  runtime_bytes?: number; database_bytes?: number;
};
export type StorageSource = {
  name: string;
  request?: <T>(body: Record<string, unknown>) => Promise<T>;
  changed?: (project?: Row) => void;
  removed?: (project: {workspace_id:string; generation:number}, ids:string[]) => void;
};

export function bytes(value: number) {
  const unit = Math.min(4, Math.floor(Math.log(Math.max(1, value)) / Math.log(1024)));
  return Number((value / 1024 ** unit).toFixed(unit ? 1 : 0)) + ' ' + ['B','KB','MB','GB','TB'][unit];
}

async function webRequest<T>(body: Record<string, unknown>): Promise<T> {
  const read = !namedSite && body.action === 'storage';
  const response = await fetch(namedSite ? '/api/v1/workbench' : '/api/workdirs/storage', {
    cache: 'no-store', redirect: 'error',
    ...(!read && {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
  });
  if (response.status === 423) throw Error('工作区还有任务未结束，请稍后再试。');
  if (response.status === 409) throw Error('清理范围已变化，请刷新后重新确认。');
  if (!response.ok) throw Error('暂时无法管理空间，请检查连接、权限和服务版本。');
  const data = await response.json();
  return namedSite ? data.result : data;
}

const size = (row: Row) => row.files + row.history;
const bySize = (a: Row, b: Row) => size(b) - size(a);
const sum = (rows: Row[]) => rows.reduce((total, row) => total + size(row), 0);
const statusLabel = { active: '', deleted: '已删除', deleting: '移入中', purging: '清理中', purge_failed: '清理失败', purged: '残留文件' };

export type DeviceStorage = (refreshId: () => number, report: () => Report | undefined) =>
  { overview: JSX.Element; actions: JSX.Element };

export function WorkspaceUsage(props: { source: StorageSource; device?: DeviceStorage }) {
  const source = props.source;
  const remote = namedSite || !!source.request;
  const request = source.request || webRequest;
  const [report, setReport] = createSignal<Report>();
  const [updated, setUpdated] = createSignal('');
  const [busy, setBusy] = createSignal('');
  const [error, setError] = createSignal('');
  const [message, setMessage] = createSignal('');
  const [expanded, setExpanded] = createSignal(false);
  let disposed = false;
  const owner = siteScope(), account = composerIdentity();
  const current = () => !disposed && owner === siteScope() && account === composerIdentity();
  onCleanup(() => { disposed = true; });
  const active = createMemo(() => (report()?.workspaces || []).filter(r => r.status === 'active').sort(bySize));
  const trash = createMemo(() => (report()?.workspaces || []).filter(r => r.status !== 'active').sort(bySize));
  const total = () => sum(active()) + sum(trash()) + (report()?.retired_bytes || 0);
  const load = async () => {
    const result = await request<Report>({action: 'storage'});
    if (!Array.isArray(result?.workspaces)) throw Error('请升级服务端后再查看空间。');
    if (current()) {
      setReport(result);
      setUpdated(new Date().toLocaleTimeString());
    }
    return result;
  };
  async function run(label: string, action: () => Promise<unknown>) {
    if (busy() || !current()) return;
    setBusy(label); setMessage(''); setError('');
    try { await action(); }
    catch (e) {
      if (current()) {
        setError(e instanceof Error ? e.message : '操作未完成，请刷新后核对。');
        setReport(undefined);
      }
    } finally { if (current()) setBusy(''); }
  }
  const [refreshId, setRefreshId] = createSignal(0);
  const device = props.device?.(refreshId, report);
  const refresh = () => {
    setRefreshId(n => n + 1);
    void run('正在统计…', load);
  };
  onMount(refresh);

  function clean(data: Report) {
    void run('正在处理已删除会话…', async () => {
      if (!await confirmAction(source.name + ' · 将永久清理 ' + data.count + ' 个已删除会话的历史和旧版本（约 '
        + bytes(data.batch_bytes) + '），仅保留删除标记。现有会话、归档会话和工作区文件会保留。此操作无法撤销。',
        {title: '清理已删除会话？', tone: 'danger', confirmLabel: '确认清理'}) || !current()) return;
      const result = await request<{cleaned: number; failed: number; freed?: number}>({
        action: 'clean_history', confirmation_token: data.confirmation_token,
      });
      if (!current()) return;
      await load();
      setMessage('已清理 ' + result.cleaned + ' 个会话的残留。'
        + (result.freed != null ? '记录占用减少约 ' + bytes(result.freed) + '。' : '')
        + (result.failed ? result.failed + ' 个未完成，请稍后重试。' : ''));
    });
  }

  function purge(row: Row) {
    void run('正在核对工作区…', async () => {
      const target = {workspace_id: row.workspace_id, generation: row.generation, operation: 'purge'};
      const review = remote ? await request<{confirmation_token: string}>({action: 'review_project', ...target}) : undefined;
      if (!current() || !await confirmPurge(source.name, row.display_name, row.list_alias, row.status === 'purged') || !current()) return;
      setBusy('正在清理工作区…');
      const result = review
        ? await request<{status: string}>({action: 'change_project', ...target, confirmed_name: row.display_name,
            confirmation_token: review.confirmation_token})
        : await purgeWorkdir(row.workspace_id, row.updated_at);
      if (!current()) return;
      const notify = (item?: Row) => source.changed ? source.changed(item)
        : window.dispatchEvent(new CustomEvent('tcode:storage-purge', {detail: item}));
      if (result.status === 'purging') notify(row.status === 'deleted' ? row : undefined);
      for (const delay of [400, 1200, 2500]) {
        await new Promise(resolve => setTimeout(resolve, delay));
        if (!current()) return;
        const data = await load();
        if (!current()) return;
        const item = data.workspaces.find(r => r.workspace_id === row.workspace_id);
        if (!item || item.status !== 'purging') {
          notify();
          setMessage(item?.status === 'purge_failed' ? '清理未完成，请重试。'
            : item || data.partial ? '请刷新后核对工作区状态。' : '已清理「' + row.display_name + '」。');
          return;
        }
      }
      setMessage('仍在后台清理，请稍后刷新。');
    });
  }

  const entry = (row: Row) => <div class="space-row">
    <div><bdi>{row.list_alias || row.display_name}</bdi>
      <small>{statusLabel[row.status] && statusLabel[row.status] + ' · '}文件 {bytes(row.files)} · 会话 {bytes(row.history)}</small>
    </div>
    <strong>{bytes(size(row))}</strong>
    <Show when={['deleted','purge_failed'].includes(row.status) || !remote && row.status === 'purged'}>
      <button type="button" class="space-danger" disabled={!!busy()} onClick={() => purge(row)}>
        {row.status === 'deleted' ? '永久删除' : row.status === 'purged' ? '清理残留' : '重试清理'}
      </button>
    </Show>
  </div>;

  return <div class="space-usage">
    <div class="space-heading"><h3>{device ? '本机已统计用量' : source.name + ' · 工作区用量'}</h3>
      <div><Show when={updated()}><small>上次更新 {updated()}　</small></Show>
        <button type="button" disabled={!!busy()} onClick={refresh}>刷新</button></div>
    </div>
    <Show when={busy() || message()}><p role="status">{busy() || message()}</p></Show>
    <Show when={error()}><p role="alert">{error()}</p></Show>
    {device?.overview}
    <Show when={report()}>{data => <>
      <div class="space-total" classList={{'space-subtotal': !!device}}>
        {device && '工作区用量 · '}{data().partial ? '已统计 ' : ''}{bytes(total())}
        <Show when={data().warning_bytes}><small>提醒值 {bytes(data().warning_bytes)}</small></Show>
      </div>
      <Show when={data().warning_bytes && total() >= data().warning_bytes}><p role="alert">已达到空间提醒值，建议清理不再需要的数据。</p></Show>
      <div class="space-bar" aria-hidden="true">
        <span style={{width: (100 * sum(active()) / Math.max(total(), data().warning_bytes, 1)) + '%'}}/>
        <span style={{width: (100 * sum(trash()) / Math.max(total(), data().warning_bytes, 1)) + '%'}}/>
        <span style={{width: (100 * data().retired_bytes / Math.max(total(), data().warning_bytes, 1)) + '%'}}/>
      </div>
      <div class="space-legend"><span>使用中 {bytes(sum(active()))}</span><span>回收站 {bytes(sum(trash()))}</span>
        <span>已删除会话残留 {bytes(data().retired_bytes)}</span></div>
      <p>使用中的工作区文件 {bytes(active().reduce((n,r) => n+r.files, 0))} · 会话记录 {bytes(active().reduce((n,r) => n+r.history, 0))}</p>
      <p>按文件大小估算，包含会话记录与旧版本，不含外部文件夹、独立个人文件和共享数据库。实际释放空间可能不同。</p>
      <Show when={data().partial}><p role="alert">部分目录暂时无法统计，当前用量可能偏低。</p></Show>
    </>}</Show>
    <Show when={report() || device}>
      <section><h3>清理空间</h3>
        <Show when={report()}>
          <Show when={refreshId()} keyed>{_revision => <StorageChats source={source} request={request} current={current}
            bytes={bytes} busy={!!busy()} run={run} progress={setBusy} reload={load} note={setMessage}
            projectName={id => active().find(r => r.workspace_id === id)?.display_name || id}/>}</Show>
        </Show>
        <Show when={report()}>{data => <div class="space-row"><div>已删除会话残留<small>保留使用中和已归档的会话。每次最多清理 20 个。</small></div>
          <strong>{bytes(data().batch_bytes)}</strong><button type="button" disabled={!!busy() || !data().count}
            onClick={() => clean(data())}>清理{data().count ? ' ' + data().count + ' 个' : ''}</button></div>}</Show>
        {device?.actions}
      </section>
    </Show>
    <Show when={report()}>
      <section><h3>回收站 · {trash().length}</h3>
        <For each={trash()} fallback={<p>没有待清理的工作区。</p>}>{entry}</For>
      </section>
      <section><h3>使用中的工作区 · {active().length}</h3>
        <p>按占用从大到小排列。要删除工作区，请先在侧栏将它移入回收站。</p>
        <For each={expanded() ? active() : active().slice(0, 5)}>{entry}</For>
        <Show when={active().length > 5}><button type="button" onClick={() => setExpanded(!expanded())}>
          {expanded() ? '收起' : '查看全部 ' + active().length + ' 个工作区'}</button></Show>
      </section>
    </Show>
  </div>;
}

export default function WebStorageSettings() {
  return <div class="settings-page space-page"><h2>存储空间</h2>
    <WorkspaceUsage source={{name: siteName() || '当前服务器'}}/>
  </div>;
}
