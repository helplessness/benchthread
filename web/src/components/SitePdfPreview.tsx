import { createEffect, createSignal, onCleanup, onMount, Show } from 'solid-js';
import type { PDFDocumentProxy, PDFDocumentLoadingTask } from 'pdfjs-dist';
import worker from 'pdfjs-dist/build/pdf.worker.min.mjs?url';

// Only render pixels. No navigation, document scripts, attachments or remote reader.
export default function SitePdfPreview(props: { file: Blob }) {
  const [doc, setDoc] = createSignal<PDFDocumentProxy>();
  const [page, setPage] = createSignal(1);
  const [width, setWidth] = createSignal(0);
  const [zoom, setZoom] = createSignal(1);
  const [error, setError] = createSignal(false);
  const [pending, setPending] = createSignal(true);
  let viewport!: HTMLDivElement, canvas!: HTMLCanvasElement;
  let task: PDFDocumentLoadingTask | undefined;
  let disposed = false;
  onMount(() => {
    const observer = new ResizeObserver(([entry]) => setWidth(Math.floor(entry.contentRect.width)));
    observer.observe(viewport);
    onCleanup(() => {
      disposed = true;
      observer.disconnect();
      void task?.destroy().catch(() => {});
    });
    void (async () => {
      const [pdf, bytes] = await Promise.all([import('pdfjs-dist'), props.file.arrayBuffer()]);
      if (disposed) return;
      pdf.GlobalWorkerOptions.workerSrc = worker;
      task = pdf.getDocument({data:new Uint8Array(bytes), useWorkerFetch:false, useWasm:false,
        maxImageSize:16_777_216, enableXfa:false, disableAutoFetch:true});
      task.onPassword = () => { setError(true); void task?.destroy().catch(() => {}); };
      const opened = await task.promise;
      if (!disposed) setDoc(opened);
    })().catch(() => { if (!disposed) setError(true); });
  });

  createEffect(() => {
    const opened = doc(), w = width(), n = page(), factor = zoom();
    if (!opened || w < 1) return;
    let live = true;
    let cancel: (() => void) | undefined;
    onCleanup(() => { live = false; cancel?.(); });
    setPending(true);
    setError(false);
    void (async () => {
      const pdfPage = await opened.getPage(n);
      if (!live) return;
      const original = pdfPage.getViewport({scale:1});
      const css = pdfPage.getViewport({scale: Math.min(1400, Math.max(120, w - 8)) * factor / original.width});
      const dpi = Math.min(window.devicePixelRatio || 1, 2, 4096 / Math.max(css.width, css.height));
      if (!Number.isFinite(dpi) || dpi <= 0 || Math.min(css.width,css.height) < 1) throw Error();
      const painted = document.createElement('canvas');
      painted.width = Math.ceil(css.width * dpi);
      painted.height = Math.ceil(css.height * dpi);
      const rendering = pdfPage.render({canvas:painted, viewport:css, transform:[dpi,0,0,dpi,0,0]});
      cancel = () => rendering.cancel();
      await rendering.promise;
      if (!live) return;
      cancel = undefined;
      canvas.width = painted.width;
      canvas.height = painted.height;
      canvas.style.width = css.width + 'px';
      canvas.style.height = css.height + 'px';
      canvas.getContext('2d')!.drawImage(painted,0,0);
      pdfPage.cleanup();
      viewport.scrollTo(0,0);
      setPending(false);
    })().catch(() => { if (live) setError(true); });
  });
  const button = 'rounded px-2 py-1 hover:bg-current/5 disabled:opacity-40 disabled:cursor-default';
  return <section class="flex flex-col min-h-[280px] h-[calc(100vh-14rem)]" aria-label="PDF 预览">
    <div class="flex flex-wrap items-center justify-center gap-1 py-2 text-xs">
      <button type="button" class={button} disabled={page() <= 1} onClick={() => setPage(n=>n-1)}>上一页</button>
      <span class="tabular-nums" aria-live="polite">{page()} / {doc()?.numPages ?? '…'}</span>
      <button type="button" class={button} disabled={page() >= (doc()?.numPages ?? 0)} onClick={() => setPage(n=>n+1)}>下一页</button>
      <span aria-hidden="true" class="mx-1 h-3 border-l opacity-40" />
      <button type="button" class={button} aria-label="缩小" disabled={zoom() <= 0.5} onClick={() => setZoom(z=>z-0.25)}>−</button>
      <button type="button" class={button} aria-label="适合宽度" onClick={() => setZoom(1)}>{zoom() === 1 ? '适宽' : Math.round(zoom()*100)+'%'}</button>
      <button type="button" class={button} aria-label="放大" disabled={zoom() >= 3} onClick={() => setZoom(z=>z+0.25)}>＋</button>
    </div>
    <div ref={viewport} class="min-h-0 flex-1 overflow-auto bg-neutral-500/10 rounded" aria-busy={pending() && !error()}>
      <Show when={error() || pending()}>
        <p class="p-3 text-sm" role="status">{error() ? '这份 PDF 暂时无法预览，请下载后查看。' : '正在加载 PDF…'}</p>
      </Show>
      <canvas ref={canvas} hidden={pending() || error()} class="mx-auto max-w-none bg-white" aria-label={'PDF 第 ' + page() + ' 页'} />
    </div>
  </section>;
}
