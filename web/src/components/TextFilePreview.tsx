import CsvPreviewTable from './CsvPreviewTable';
import { Show, createMemo, createSignal } from 'solid-js';
import DOMPurify from 'dompurify';
import { marked } from 'marked';
import { csvPreview } from '../utils/csvPreview';
import { excerptEvent, type ExcerptPreview } from '../api/sessionExcerpt';
import { sessionStore } from '../stores/session';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';

export default function TextFilePreview(props: { path: string; content: string; truncated?: boolean; sha256?: string; workspaceId?: string }) {
  let preview!: HTMLDivElement;
  const canTransfer = () => props.sha256 && !props.truncated && props.content && props.workspaceId
    && sessionStore.currentSessionId() && !sessionStore.currentSession()?.is_archived
    && sessionWorkspaceId(sessionStore.currentSession()) === props.workspaceId;
  const selectExcerpt = () => {
    const content = props.content.replace(/\r\n?/g, '\n');
    const selected = window.getSelection();
    const text = selected?.anchorNode && selected.focusNode && preview.contains(selected.anchorNode) && preview.contains(selected.focusNode)
      ? selected.toString().replace(/\r\n?/g, '\n') : '';
    const index = text ? content.indexOf(text) : -1;
    // Rendered Markdown and CSV selections may not map to the source. For
    // ambiguous matches let the user choose directly in the raw text.
    const selection: [number, number] | undefined = index >= 0 && index === content.lastIndexOf(text)
      ? [index, index + text.length] : undefined;
    window.dispatchEvent(new CustomEvent<ExcerptPreview>(excerptEvent, {detail: {
      workspaceId: props.workspaceId!, sourceId: sessionStore.currentSessionId()!,
      path: props.path, content, sha256: props.sha256!, selection,
    }}));
  };
  const [sourceFor, setSourceFor] = createSignal('');
  const markdown = () => /\.md(?:own)?$|\.markdown$/i.test(props.path);
  const csv = () => /\.csv$/i.test(props.path);
  const source = () => sourceFor() === props.path;
  const html = createMemo(() => markdown() && !source() ? DOMPurify.sanitize(
    marked.parse(props.content, { async: false }),
    { ALLOWED_TAGS: ['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'br', 'hr', 'blockquote', 'pre', 'code', 'strong', 'em', 'del', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tr', 'th', 'td'], ALLOWED_ATTR: ['start'] },
  ) : '');
  const table = createMemo(() => csv() ? csvPreview(props.content) : undefined);
  const plainText = createMemo(() => {
    const text = props.content;
    if (props.truncated || !/\.json$/i.test(props.path)) return text;
    try {
      return JSON.stringify(JSON.parse(text.replace(/^\uFEFF/, '')), null, 2);
    } catch {
      return text;
    }
  });

  return <div ref={preview}>
    <Show when={canTransfer()}>
      <button type="button" class="excerpt-trigger" onMouseDown={event => event.preventDefault()}
        onClick={selectExcerpt}>带到其他会话</button>
    </Show>
    <Show when={props.truncated}>
      <p class="mb-2 text-sm text-[#b6c2c9]" role="status">仅预览文件开头，请下载原文件查看完整内容。</p>
    </Show>
    <Show when={markdown()}>
      <button type="button" class="mb-2 min-h-11 rounded border border-[#2a3136] px-3 text-sm text-[#dee3e8]"
        onClick={() => setSourceFor(source() ? '' : props.path)}>
        {source() ? '查看排版' : '查看源码'}
      </button>
    </Show>
    <Show when={markdown() && !source()}>
      <article class="markdown-content overflow-auto rounded border border-[#2a3136] p-4 text-sm text-[#dee3e8]" innerHTML={html()} />
    </Show>
    <Show when={table()}>{data => <>
      <Show when={data().limited}><p class="mb-2 text-sm text-[#b6c2c9]">仅预览前 200 行、100 列；请下载原文件查看完整内容。</p></Show>
      <Show when={data().rows.length} fallback={<p class="text-sm text-[#b6c2c9]">没有可预览的 CSV 数据。</p>}>
        <Show when={data().rows} keyed>{rows => <CsvPreviewTable rows={rows}/>}</Show>
      </Show>
    </>}</Show>
    <Show when={!csv() && (!markdown() || source())}>
      <pre class="overflow-x-auto rounded border border-[#2a3136] bg-[#0d1216] p-4 font-mono text-xs text-[#e6edf3] whitespace-pre-wrap">{plainText()}</pre>
    </Show>
  </div>;
}
