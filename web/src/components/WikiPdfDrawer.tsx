import { createEffect, createSignal, onCleanup, Show } from 'solid-js';
import { highlightedPaperPdf, paperLibraryPdfUrl } from '../api/paperLibrary';

export type WikiPdfTarget = {
  docId: string;
  title?: string | null;
  pageNumber?: number;
  pageRange?: readonly [number, number];
  quote?: string;
  column?: number;
};

export default function WikiPdfPreview(props: { target: WikiPdfTarget; workspaceId: string }) {
  const [annotated, setAnnotated] = createSignal('');
  const [pending, setPending] = createSignal(false);
  const [showHighlight, setShowHighlight] = createSignal(true);
  const canLocate = () => Boolean(props.target.pageNumber && props.target.quote?.trim());
  const src = () => {
    const url = (showHighlight() && annotated()) || paperLibraryPdfUrl(props.workspaceId, props.target.docId);
    const view = new URLSearchParams({ pagemode: 'none', navpanes: '0', view: 'FitH' });
    const firstPage = props.target.pageNumber || props.target.pageRange?.[0];
    if (firstPage) view.set('page', String(firstPage));
    return `${url}#${view}`;
  };
  createEffect(() => {
    const { docId, pageNumber, quote, column } = props.target;
    const workspace = props.workspaceId;
    setAnnotated('');
    setShowHighlight(true);
    setPending(false);
    if (!pageNumber || !quote?.trim() || quote.length > 2000) return;
    const controller = new AbortController();
    let live = true, url = '';
    setPending(true);
    const timeout = window.setTimeout(() => controller.abort(), 4000);
    onCleanup(() => {
      live = false;
      clearTimeout(timeout);
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    });
    void highlightedPaperPdf(workspace, docId, pageNumber, quote, controller.signal, column).then(blob => {
      if (live && blob && !controller.signal.aborted) {
        url = URL.createObjectURL(blob);
        setAnnotated(url);
      }
    }).catch(() => { /* Use the regular library viewer on timeout or unsupported sources. */ })
      .finally(() => {
        clearTimeout(timeout);
        if (live) setPending(false);
      });
  });
  return <section class="wiki-pdf-preview" aria-label="原文 PDF">
    <header class="wiki-pdf-preview-header">
      <Show when={props.target.title}><p title={props.target.title || undefined}>{props.target.title}</p></Show>
      <Show when={!props.target.pageNumber && props.target.pageRange}>{range =>
        <span class="wiki-pdf-preview-page" role="status">第 {range()[0]}–{range()[1]} 页 · 仅定位到范围</span>
      }</Show>
      <Show when={props.target.pageNumber}>
        <span class="wiki-pdf-preview-page" role="status">
          第 {props.target.pageNumber} 页{pending() ? showHighlight() ? ' · 正在定位摘录…' : ' · 原始文件' :
            annotated() ? showHighlight() ? ' · 已高亮原文' : ' · 原始文件' : canLocate() ? ' · 仅定位到页' : ''}
        </span>
      </Show>
      <Show when={annotated()}>
        <button type="button" onClick={() => setShowHighlight(value => !value)}>
          {showHighlight() ? '查看原件' : '显示高亮'}
        </button>
      </Show>
    </header>
    <Show when={!pending() || !showHighlight()} fallback={<div class="wk-pdf-wait">
      <button class="wiki-inline-link" type="button" onClick={() => setShowHighlight(false)}>直接打开原件</button>
    </div>}>
      <iframe class="wiki-pdf-preview-document" title="论文原文 PDF" src={src()} />
    </Show>
  </section>;
}
