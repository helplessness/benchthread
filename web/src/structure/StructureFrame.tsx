import { type JSX, Show, createSignal, onCleanup, onMount } from 'solid-js';
import { structureRecords } from '../structure/files';
import type { ViewerApi, ViewerWindow } from '../structure/types';


type StructurePreviewProps = { path: string; text: string; sha256: string; source: () => JSX.Element; touch?: boolean };

// A file preview never registers an Agent viewer or changes the working scene.
// The caller owns the verified bytes and replaces this component on file change.
export default function StructureFrame(props: StructurePreviewProps) {
  const [attempt, setAttempt] = createSignal(1);
  return <Show keyed when={attempt()}>{_ => <Preview {...props} retry={() => setAttempt(n => n + 1)}/>}</Show>;
}

function Preview(props: StructurePreviewProps & { retry: () => void }) {
  const records = structureRecords(props.path, props.text);
  const [index, setIndex] = createSignal(0);
  const [raw, setRaw] = createSignal(false);
  const [atoms, setAtoms] = createSignal(0);
  const [issue, setIssue] = createSignal('');
  const [loading, setLoading] = createSignal(true);
  const [slow, setSlow] = createSignal(false);
  let api: ViewerApi | undefined;
  let frame!: HTMLIFrameElement;
  let closed = false;
  let timer: number;
  const button = 'shrink-0 rounded-md px-2 py-1 text-xs hover:bg-[var(--tcode-surface-muted)] disabled:opacity-40';
  const active = ' bg-[var(--tcode-surface)] font-semibold shadow-sm';

  const fail = () => {
    if (closed) return;
    setLoading(false);
    setAtoms(0);
    setIssue(api ? '三维结构暂时无法显示，请检查文件或查看原文。' : '未能启动三维查看器。请检查网络和浏览器的 WebGL 支持。');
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
        setAtoms(count); api.resize(); setIssue(''); setLoading(false);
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
    // A first visit over cellular can take longer than a file read. The
    // original text and download remain usable while the viewer loads.
    const hint = window.setTimeout(() => setSlow(true), 6000);
    timer = window.setTimeout(fail, 120000);
    onCleanup(() => {
      observer.disconnect(); closed = true; clearTimeout(hint); clearTimeout(timer); api?.dispose();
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
          <div class="max-w-xs text-center">
            <Show when={issue()} fallback={<>
              <span>正在加载三维结构…</span>
              <Show when={slow() && !api}><p class="mt-2">首次加载需要一点时间，可以先查看原文。</p></Show>
            </>}>
              <p>{issue()}</p>
              <button class={button + active + ' mt-2'} type="button" onClick={props.retry}>重新加载</button>
            </Show>
          </div>
        </div>
      </Show>
    </div>
    <Show when={!raw() && atoms() > 0}>
      <div class="flex justify-between text-xs text-[var(--tcode-text-muted)]">
        <span>{atoms()} 个原子</span><span>拖动旋转 · {props.touch ? '双指缩放' : '滚轮缩放'}</span>
      </div>
    </Show>
    <Show when={raw()}>
      <div class="tcode-scrollbar min-h-0 flex-1 overflow-auto">
        {props.source()}
      </div>
    </Show>
  </section>;
}
