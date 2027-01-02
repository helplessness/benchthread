import { createMemo, createSignal, For, Show } from 'solid-js';
import { composerDrafts } from '../stores/composer';
import { sessionStore } from '../stores/session';
import { tellShell } from '../siteSession';
import { confirmAction } from './FeedbackDialog';
import type { StorageSource } from './StorageSettings';

type Chat = {
  session_id: string; workspace_id: string; generation: number; title: string; archived: boolean;
  updated: number; size: number; children: number; confirmation_token: string; protected: boolean;
};
type Result = {status: 'skipped'} | {status: 'deleted' | 'partial'; deleted: string[]; freed: number};
const pageSize = 10;

export default function StorageChats(props: {
  source: StorageSource; request: NonNullable<StorageSource['request']>; current: () => boolean;
  bytes: (n: number) => string; projectName: (id: string) => string;
  busy: boolean; run: (label: string, action: () => Promise<void>) => Promise<void>;
  progress: (label: string) => void; reload: () => Promise<unknown>; note: (label: string) => void;
}) {
  const [chats, show] = createSignal<Chat[]>();
  const [archived, onlyArchived] = createSignal(true);
  const [days, setDays] = createSignal(30);
  const [order, sort] = createSignal('size');
  const [limit, setLimit] = createSignal(pageSize);
  const [selected, select] = createSignal<string[]>([]);
  const clear = () => { select([]); setLimit(pageSize); };
  const filtered = createMemo(() => {
    const cutoff = Date.now() / 1000 - days() * 86400;
    return (chats() || []).filter(item => (!archived() || item.archived) && (!days() || item.updated < cutoff))
      .sort((a,b) => order() === 'size' ? b.size - a.size : a.updated - b.updated);
  });
  const visible = () => filtered().slice(0, limit());
  const chosen = () => visible().filter(item => selected().includes(item.session_id) && !item.protected);
  const children = () => chosen().reduce((n,c) => n + c.children, 0);
  const amount = () => props.bytes(chosen().reduce((n,c) => n + c.size, 0));
  const review = async () => {
    clear();
    const data = await props.request<{chats: Chat[]}>({action:'review_chats'});
    if (props.current()) show(data.chats);
  };

  async function remove() {
    const batch = chosen();
    if (!batch.length) return;
    const prompt = props.source.name + ' · 将永久删除 ' + batch.length + ' 个会话及 ' + children()
      + ' 个子会话的历史、旧版本和检查点，无法恢复。预计清理 ' + amount() + '。工作区文件保留。\n\n'
      + batch.slice(0,5).map(row => props.projectName(row.workspace_id) + ' · ' + row.title).join('\n')
      + (batch.length > 5 ? '\n另有 ' + (batch.length - 5) + ' 个会话' : '');
    if (!await confirmAction(prompt, {title:'删除选中的会话？', tone:'danger', confirmLabel:'确认永久删除'}) || !props.current()) return;
    let deleted = 0, skipped = 0, partial = 0, freed = 0;
    for (const [index, item] of batch.entries()) {
      if (!props.current()) return;
      props.progress('正在清理会话 ' + (index + 1) + ' / ' + batch.length);
      const {workspace_id, generation, session_id, confirmation_token} = item;
      let result: Result;
      try {
        result = await props.request<Result>({action: 'remove_chat', workspace_id, generation, session_id, confirmation_token});
      } catch {
        // A lost response is not proof of failure. Never retry an irreversible request.
        partial++;
        break;
      }
      if (!props.current()) return;
      if (result.status === 'skipped') { skipped++; continue; }
      if (result.status === 'deleted') deleted++;
      else partial++;
      freed += result.freed;
      if (props.source.removed) props.source.removed(item, result.deleted);
      else {
        composerDrafts.forgetSessions(result.deleted);
        sessionStore.deleteSessions(result.deleted);
        if (result.deleted.includes(session_id)) tellShell({kind:'removed', session_id});
      }
    }
    const remaining = batch.length - deleted - skipped - partial;
    props.note('已删除 ' + deleted + ' 个会话，记录占用减少约 ' + props.bytes(freed) + '。'
      + (skipped ? '已变化或受保护，跳过 ' + skipped + ' 个。' : '')
      + (partial ? partial + ' 个未完全清理或结果待核实，请刷新检查。' : '')
      + (remaining ? remaining + ' 个尚未处理。' : ''));
    clear();
    await props.reload();
    if (props.current()) await review();
  }

  return <div class="space-chats">
    <div class="space-row">
      <div>清理旧会话<small>按更新时间和归档状态筛选。会话大小包含子会话。</small></div>
      <button type="button" disabled={props.busy} aria-expanded={!!chats()}
        onClick={() => chats() ? (show(undefined), clear()) : void props.run('正在核对会话…', review)}>
        {chats() ? '收起会话' : '查看旧会话'}
      </button>
    </div>
    <Show when={chats()}>
      <fieldset disabled={props.busy}>
        <div class="space-filters">
          <select aria-label="会话范围" value={archived() ? 'archived' : 'all'}
            onChange={e => { onlyArchived(e.currentTarget.value === 'archived'); clear(); }}>
            <option value="archived">仅已归档</option><option value="all">全部会话</option>
          </select>
          <select aria-label="上次更新时间" value={days()} onChange={e => { setDays(Number(e.currentTarget.value)); clear(); }}>
            <For each={[7,30,90,180,0]}>{n => <option value={n} selected={days() === n}>{n ? '早于 ' + n + ' 天前' : '不限时间'}</option>}</For>
          </select>
          <select aria-label="会话排序" value={order()} onChange={e => { sort(e.currentTarget.value); clear(); }}>
            <option value="size">占用最大优先</option><option value="oldest">最早更新优先</option>
          </select>
        </div>
        <p>按整组会话最近的更新时间筛选。运行中、锁定、状态待核实或带独立工作树的会话受保护。</p>
        <For each={visible()} fallback={<p>没有符合条件的会话。</p>}>{item =>
          <label class="space-row">
            <input type="checkbox" disabled={item.protected} checked={selected().includes(item.session_id)}
              onChange={e => select(e.currentTarget.checked ? [...selected(), item.session_id] : selected().filter(id => id !== item.session_id))}/>
            <div><bdi>{item.title}</bdi><small>{props.projectName(item.workspace_id)} · {new Date(item.updated * 1000).toLocaleDateString()}
              {item.archived && ' · 已归档'}{item.children > 0 && ' · ' + item.children + ' 个子会话'}{item.protected && ' · 受保护'}</small></div>
            <strong>{props.bytes(item.size)}</strong>
          </label>
        }</For>
        <Show when={filtered().length > limit()}><button type="button" onClick={() => setLimit(n => n + pageSize)}>显示更多（共 {filtered().length} 个）</button></Show>
        <Show when={filtered().length}>
          <div class="space-heading">
            <small>已选 {chosen().length} 个会话 · {children()} 个子会话 · {amount()}</small>
            <button type="button" class="space-danger" disabled={!chosen().length} onClick={() => void props.run('正在确认所选会话…', remove)}>删除所选项</button>
          </div>
        </Show>
      </fieldset>
    </Show>
  </div>;
}
