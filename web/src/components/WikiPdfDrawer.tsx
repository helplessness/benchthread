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

export default function WikiPdfPreview(props: {
  target: WikiPdfTarget;
  workspaceId: string;
  readVerified?: (mark: boolean, signal: AbortSignal) => Promise<{ pdf: Blob; marked: boolean }>;
}) {
  const [annotated, setAnnotated] = createSignal('');
  const [verified, setVerified] = createSignal('');
  const [invalid, setInvalid] = createSignal(false);
  const [available, setAvailable] = createSignal(false);
  const [pending, setPending] = createSignal(false);
  const [showHighlight, setShowHighlight] = createSignal(true);
  const canLocate = () => Boolean(props.target.pageNumber && props.target.quote?.trim());
  const src = () => {
    const url = props.readVerified ? verified() :
      (showHighlight() && annotated()) || paperLibraryPdfUrl(props.workspaceId, props.target.docId);
    const view = new URLSearchParams({ pagemode: 'none', navpanes: '0', view: 'FitH' });
    const firstPage = props.target.pageNumber || props.target.pageRange?.[0];
    if (firstPage) view.set('page', String(firstPage));
    return `${url}#${view}`;
  };
  createEffect(() => {
    if (props.readVerified) return;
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
  // Signed citations must recheck the exact source even when switching to the original.
  // Never fall back to an unrestricted library URL on expiry or withdrawal.
  createEffect(() => {
    const read = props.readVerified;
    if (!read) return;
    const mark = showHighlight();
    const controller = new AbortController();
    let url = '';
    setVerified('');
    setInvalid(false);
    setPending(true);
    onCleanup(() => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    });
    void read(mark, controller.signal).then(({pdf, marked}) => {
      if (controller.signal.aborted) return;
      url = URL.createObjectURL(pdf);
      if (mark) setAvailable(marked);
      setVerified(url);
    }).catch(() => {
      if (!controller.signal.aborted) setInvalid(true);
    }).finally(() => {
      if (!controller.signal.aborted) setPending(false);
    });
  });
  const highlighted = () => props.readVerified ? available() : Boolean(annotated());
  return <section class="wiki-pdf-preview" aria-label="原文 PDF">
    <header class="wiki-pdf-preview-header">
      <Show when={props.target.title}><p title={props.target.title || undefined}>{props.target.title}</p></Show>
      <Show when={!props.target.pageNumber && props.target.pageRange}>{range =>
        <span class="wiki-pdf-preview-page" role="status">第 {range()[0]}–{range()[1]} 页 · 仅定位到范围</span>
      }</Show>
      <Show when={props.target.pageNumber && !invalid()}>
        <span class="wiki-pdf-preview-page" role="status">
          第 {props.target.pageNumber} 页{pending() ? showHighlight() ? ' · 正在定位摘录…' : ' · 原始文件' :
            highlighted() ? showHighlight() ? ' · 已高亮原文' : ' · 原始文件' : canLocate() ? ' · 仅定位到页' : ''}
        </span>
      </Show>
      <Show when={highlighted() && !invalid() && !pending()}>
        <button type="button" onClick={() => setShowHighlight(value => !value)}>
          {showHighlight() ? '查看原件' : '显示高亮'}
        </button>
      </Show>
    </header>
    <Show when={props.readVerified ? verified() : !pending() || !showHighlight()} fallback={<div class="wk-pdf-wait">
      <Show when={!props.readVerified} fallback={
        <Show when={invalid()}><p role="alert">原文不可用，请返回核对最新依据。</p></Show>
      }>
        <button class="wiki-inline-link" type="button" onClick={() => setShowHighlight(false)}>直接打开原件</button>
      </Show>
    </div>}>
      <iframe class="wiki-pdf-preview-document" title="论文原文 PDF" src={src()} />
    </Show>
  </section>;
}
