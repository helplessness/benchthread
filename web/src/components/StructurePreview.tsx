import { Show, createSignal, onCleanup, onMount } from 'solid-js';
import { structureRecords } from '../structure/files';
import type { ViewerApi, ViewerWindow } from '../structure/types';
import TextFilePreview from './TextFilePreview';

type StructurePreviewProps = { path: string; text: string; sha256: string; workspaceId?: string };

// A file preview never registers an Agent viewer or changes the working scene.
// The caller owns the verified bytes and replaces this component on file change.
export default function StructurePreview(props: StructurePreviewProps) {
  const records = structureRecords(props.path, props.text);
  const [index, setIndex] = createSignal(0);
  const [raw, setRaw] = createSignal(false);
  const [atoms, setAtoms] = createSignal(0);
  const [issue, setIssue] = createSignal('');
  const [loading, setLoading] = createSignal(true);
  let api: ViewerApi | undefined;
  let frame!: HTMLIFrameElement;
  let closed = false;
  let timer: number;
  const button = 'shrink-0 rounded-md px-2 py-1 text-xs hover:bg-[var(--tcode-surface-muted)] disabled:opacity-40';
  const active = ' bg-[var(--tcode-surface)] font-semibold shadow-sm';

  const fail = () => {
    if (closed) return;
    setLoading(false);
    setIssue('暂时无法显示三维结构，可查看原文或下载文件。');
  };
  const display = async (next: number) => {
    if (!api || closed || next < 0 || next >= records.count) return;
    setIndex(next); setLoading(true); setIssue(''); setAtoms(0);
    try {
      const format = props.path.split('.').pop()!.toLowerCase();
      await api.load(records.at(next), format, props.path, props.sha256);
      if (!closed) {
        const count = api.state().atoms;
        if (!count) return fail();
        setAtoms(count); api.resize(); setLoading(false);
      }
    } catch { fail(); }
  };
  const ready = async () => {
    try {
      const viewer = await (frame.contentWindow as ViewerWindow | null)?.structureViewer;
      if (!viewer) return fail();
      if (closed) { viewer.dispose(); return; }
      api = viewer;
      await display(0);
    } catch { fail(); }
    finally { clearTimeout(timer); }
  };
  onMount(() => {
    const observer = new ResizeObserver(() => { if (!closed && !raw()) api?.resize(); });
    observer.observe(frame);
    timer = window.setTimeout(fail, 30000);
    onCleanup(() => {
      observer.disconnect(); closed = true; clearTimeout(timer); api?.dispose();
    });
  });

  return <section aria-label="结构文件" class="flex h-full min-h-64 flex-col gap-2">
    <div class="flex flex-wrap items-center gap-1 text-[var(--tcode-text)]">
      <div class="inline-flex rounded-lg bg-[var(--tcode-surface-muted)] p-0.5" role="group" aria-label="查看方式">
        <button type="button" class={button + (raw() ? '' : active)} aria-pressed={!raw()} onClick={() => setRaw(false)}>三维结构</button>
        <button type="button" class={button + (raw() ? active : '')} aria-pressed={raw()} onClick={() => setRaw(true)}>原文</button>
      </div>
      <Show when={!raw()}>
        <div class="ml-auto flex items-center gap-1">
          <Show when={records.count > 1}>
            <button type="button" aria-label="上一个构象" class={button} disabled={loading() || !index()} onClick={() => void display(index()-1)}>‹</button>
            <span class="text-xs tabular-nums">构象 {index()+1} / {records.count}</span>
            <button type="button" aria-label="下一个构象" class={button} disabled={loading() || index()+1 >= records.count} onClick={() => void display(index()+1)}>›</button>
          </Show>
          <button type="button" class={button} disabled={!atoms()} onClick={() => void api?.run({ action: 'reset', expected_sha256: props.sha256 }).catch(fail)}>复位</button>
          <button type="button" class={button} disabled={!atoms()} onClick={() => api?.controls()}>工具</button>
        </div>
      </Show>
    </div>
    <div class="relative min-h-52 flex-1 overflow-hidden rounded-xl border border-[var(--tcode-border)]" hidden={raw()}>
      <iframe ref={frame} title="三维结构预览" class="h-full w-full border-0" onLoad={() => void ready()} src="/molstar.html#preview" />
      <Show when={loading() || issue()}>
        <div class="absolute inset-0 grid place-items-center bg-[var(--tcode-surface-soft)] p-5 text-sm" role="status">
          {issue() || '正在加载三维结构…'}
        </div>
      </Show>
    </div>
    <Show when={!raw() && atoms() > 0}>
      <div class="flex justify-between text-xs text-[var(--tcode-text-muted)]">
        <span>{atoms()} 个原子</span><span>拖动旋转 · 滚轮缩放</span>
      </div>
    </Show>
    <Show when={raw()}>
      <div class="tcode-scrollbar min-h-0 flex-1 overflow-auto">
        <TextFilePreview content={props.text.slice(0, 512 * 1024)} truncated={props.text.length > 512 * 1024}
          path={props.path} workspaceId={props.workspaceId} sha256={props.sha256}/>
      </div>
    </Show>
  </section>;
}
