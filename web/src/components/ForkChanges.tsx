import { createResource, createSignal, For, onCleanup, Show } from 'solid-js';
import { confirmAction } from './FeedbackDialog';

type FileChoice = {path:string; receipt?:number; folder?:string};
type ForkStatus = { relative_to_start: boolean; changed_files: string[]; choices?:FileChoice[]; error?: string };

export default function ForkChanges(props: { sessionId: string; workspaceId: string; direct?:boolean }) {
  const endpoint = () => `/api/sessions/${encodeURIComponent(props.sessionId)}/direct-changes?workspace_id=${encodeURIComponent(props.workspaceId)}`;
  type Preview = {diff:string; conflict:boolean; confirmation:string; action:string};
  const [preview,setPreview] = createSignal<(Preview & FileChoice)>();
  const [notice,setNotice] = createSignal(''), [busy,setBusy] = createSignal(false);
  let alive = true;
  let panel!: HTMLElement, opener: HTMLButtonElement | undefined;
  const back = () => {
    setPreview(undefined);
    queueMicrotask(() => {
      if (!alive || !opener?.isConnected) return;
      opener.focus({preventScroll:true});
      opener.scrollIntoView({block:'nearest',container:'nearest'} as ScrollIntoViewOptions);
    });
  };
  onCleanup(() => {alive = false;});
  const inspectFile = async (choice:FileChoice, receipt?:Preview) => {
    const {path} = choice;
    if (busy()) return;
    setBusy(true); setNotice('');
    try {
      if (receipt && !await confirmAction(`确认在原目录${receipt.action}「${path}」？只处理这个文件。`)) return;
      if (!alive) return;
      setPreview(undefined);
      const response = await fetch(props.direct ? endpoint() : `/api/sessions/${encodeURIComponent(props.sessionId)}/agent-workspace/file?workspace_id=${encodeURIComponent(props.workspaceId)}`, {
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(props.direct ? {receipt:choice.receipt,confirmation:receipt?.confirmation} : {path,confirmation:receipt?.confirmation}),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || '无法处理此文件');
      if (!alive) return;
      if (receipt) { setNotice(props.direct ? '已撤销此次文件写入。' : '已将此文件的改动带回原目录。'); void refetch(); }
      else {
        setPreview({...choice,...result});
        panel.scrollTop = 0;
        queueMicrotask(() => { if (alive) panel.querySelector<HTMLButtonElement>('.file-change-back')?.focus({preventScroll:true}); });
      }
    } catch (error) {if (alive) setNotice(error instanceof Error ? error.message : '操作失败');}
    finally {if (alive) setBusy(false);}
  };
  const [status, { refetch }] = createResource(async (): Promise<ForkStatus> => {
    if (props.direct) {
      const response = await fetch(endpoint(), {method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
      if (!response.ok) throw new Error('无法读取写入记录');
      const items: FileChoice[] = await response.json();
      return {relative_to_start:true,changed_files:items.map(i=>i.path),choices:items};
    }
    const response = await fetch(`/api/sessions/${encodeURIComponent(props.sessionId)}/agent-workspace?workspace_id=${encodeURIComponent(props.workspaceId)}`);
    if (!response.ok) throw new Error('未能读取隔离副本，请刷新重试。');
    return response.json();
  });
  return <section ref={panel} class="file-change-review min-w-0 shrink-0 overflow-auto border-b border-[var(--tcode-border)] px-4 py-3 text-sm" aria-label="当前任务文件改动"
    onKeyDown={e => { if (e.key === 'Escape' && preview() && !busy() && !e.defaultPrevented) { e.preventDefault(); e.stopPropagation(); back(); } }}>
    <div hidden={!!preview()} class="space-y-2">
    <div class="flex flex-wrap items-center justify-between gap-2"><div class="flex items-baseline gap-2">
      <span class="text-xs text-[var(--tcode-text-muted)]">执行位置</span><strong>{props.direct?'当前文件夹':'隔离副本'}</strong></div>
      <button class="btn btn-sm" aria-label="刷新文件变化" disabled={status.loading || busy()} onClick={() => {setPreview(undefined);void refetch();}}>{status.loading?'读取中…':'刷新'}</button></div>
    <Show when={status.error}><p role="alert">未能读取文件变化，请刷新重试。</p></Show>
    <Show when={!status.error && status()}>{data => <>
      <p class="text-xs leading-relaxed text-[var(--tcode-text-muted)]">{props.direct ? '可撤销本任务记录的单次文件写入。' : data().relative_to_start ? '只列出创建副本后发生的变化。' : '相对 Git 提交的变化，可能包含创建副本前的编辑。'}</p>
      <Show when={!data().error} fallback={<p role="alert">文件差异未能完整读取。</p>}>
        <Show when={data().changed_files.length} fallback={<p>暂无变化。</p>}>
          <ul class="divide-y divide-[var(--tcode-border)] rounded-lg border border-[var(--tcode-border)] bg-[var(--tcode-surface)]"><For each={data().choices ?? data().changed_files.map((path):FileChoice=>({path}))}>{item => <li>
            <button class="flex min-h-11 w-full items-center justify-between gap-3 rounded-lg px-3 py-2 text-left hover:bg-[var(--tcode-surface-soft)] focus-visible:outline-auto" disabled={busy()} onClick={e=>{opener=e.currentTarget;void inspectFile(item);}}>
              <span class="min-w-0 [overflow-wrap:anywhere]">{item.folder ? item.folder+' / ' : ''}{item.path}</span>
              <span class="shrink-0 text-xs text-[var(--tcode-text-muted)]">预览</span>
            </button></li>}</For></ul>
        </Show>
      </Show>
    </>}</Show>
    </div>
    <Show when={preview()}>{p=><div class="file-change-diff">
      <button type="button" class="file-change-back btn btn-sm" disabled={busy()} onClick={back}>返回文件列表</button>
      <div class="flex items-baseline gap-2"><span class="shrink-0 text-xs text-[var(--tcode-text-muted)]">{p().action}</span><strong class="min-w-0 [overflow-wrap:anywhere]">{p().path}</strong></div>
      <pre tabIndex={0} aria-label="文件改动预览" class="font-mono text-xs leading-relaxed">{p().diff}</pre>
      <Show when={!p().conflict} fallback={<p role="alert">原目录已变化，不能覆盖。请手动核对差异。</p>}>
        <button class="btn btn-sm" disabled={busy()} onClick={()=>void inspectFile(p(),p())}>{props.direct?'撤销此次写入':'带回原目录'}</button>
      </Show>
    </div>}</Show>
    <Show when={notice()}><p role="status">{notice()}</p></Show>
  </section>;
}
