import { useClientPlatform } from '../clientPlatform';
import { Show, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import { getInlineFileUrl } from '../api/client';
import { displayWorkspacePath, isHtmlFile, isImageFile, isOfficeFile, isPdfFile, isZipFile } from '../utils/filePreview';
import { ZoomableImage } from './ImageLightbox';
import OfficeFilePreview from './OfficeFilePreview';
import TextFilePreview from './TextFilePreview';
import type { SessionReading } from '../stores/sessionPlaces';

interface FilePreviewPanelProps {
  path?: string;
  reading?: SessionReading;
  workspaceId?: string;
  workdir?: string;
}

export default function FilePreviewPanel(props: FilePreviewPanelProps) {
  const [content, setContent] = createSignal('');
  const [version, setVersion] = createSignal('');
  let pane!: HTMLDivElement;
  const [truncated, setTruncated] = createSignal(false);
  const [error, setError] = createSignal('');
  const [loading, setLoading] = createSignal(false);
  const path = () => String(props.path || '').trim();
  const desktop = useClientPlatform().surface === 'desktop';
  const displayPath = () => displayWorkspacePath(path(), desktop);
  const isRichPreview = () => isImageFile(path()) || isHtmlFile(path()) || isPdfFile(path()) || isOfficeFile(path());
  const previewUrl = () => {
    if (isHtmlFile(path())) {
      const params = new URLSearchParams({ path: path() });
      if (props.workspaceId) params.set('workspace_id', props.workspaceId);
      if (props.workdir) params.set('workdir', props.workdir);
      return `/api/files/html-preview?${params}`;
    }
    return getInlineFileUrl(path(), props.workdir, props.workspaceId);
  };

  // Session polling can replace the session object without changing these values.
  // Memoize primitives so that an unchanged file does not reload and lose its view.
  const selectedPath = createMemo(path);
  const workspace = createMemo(() => props.workspaceId);
  const workdir = createMemo(() => props.workdir);
  createEffect(on([selectedPath, workspace, workdir], async ([selected, workspaceId, workdir]) => {
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    setContent(''); setError(''); setVersion('');
    setTruncated(false);
    setLoading(false);
    if (!selected || isRichPreview() || isZipFile(selected)) return;
    setLoading(true);
    try {
      const params = new URLSearchParams({ path: selected });
      if (workspaceId) params.set('workspace_id', workspaceId);
      if (workdir) params.set('workdir', workdir);
      const response = await fetch(`/api/files/content?${params}`, { signal: controller.signal });
      const data = await response.json();
      if (!response.ok) throw new Error(String(data.detail || `读取失败 (${response.status})`));
      if (!controller.signal.aborted) {
        setContent(String(data.content || ''));
        setTruncated(data.truncated === true);
        setVersion(String(data.sha256 || ''));
      }
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '文件预览失败');
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }));

  createEffect(on([selectedPath, version, loading, () => props.reading], ([selected, hash, busy, reading]) => {
    if (!reading || busy || !hash) return;
    const saved = reading.file;
    const top = saved?.path === selected && saved.version === hash ? saved.top : 0;
    const frame = requestAnimationFrame(() => { pane.scrollTop = top; });
    onCleanup(() => cancelAnimationFrame(frame));
  }));
  return <section class="file-preview-panel h-full min-h-0 bg-[#171c20]" aria-label="文件预览">
    <header class="flex h-12 items-center border-b border-[#2a3136] px-4">
      <span class="truncate text-xs text-[#b6c2c9]" title={displayPath()}>{displayPath() || '尚未选择文件'}</span>
      <Show when={path()}>
        <a class="ml-auto shrink-0 rounded px-3 py-2 text-sm text-[#b6c2c9]" download=""
          href={`/api/files/download?${new URLSearchParams({
            path: path(), ...(props.workspaceId ? { workspace_id: props.workspaceId } : {}),
            ...(props.workdir ? { workdir: props.workdir } : {}),
          })}`}>下载</a>
      </Show>
    </header>
    <div ref={pane} class="tcode-scrollbar h-[calc(100%-3rem)] overflow-auto p-3" onScroll={() => {
      if (props.reading && version() && pane.clientHeight) props.reading.file = {path: path(), version: version(), top: pane.scrollTop};
    }}>
      <Show when={loading()}><div class="tcode-loading-state" role="status" aria-live="polite">正在加载文件预览…</div></Show>
      <Show when={error()}><div role="alert" class="rounded border border-[#f85149]/35 bg-[#f85149]/10 p-4 text-sm text-[#ffb4ae]">{error()}</div></Show>
      <Show when={!loading() && !error() && path()} fallback={<div class="p-3 text-sm text-[#8b949e]">从聊天或文件列表中选择一个文件。</div>}>
        <Show when={isImageFile(path())}>
          <ZoomableImage src={previewUrl()} alt={path()} downloadName={path()} class="mx-auto max-h-[calc(100vh-10rem)] max-w-full rounded" />
        </Show>
        <Show when={isHtmlFile(path()) || isPdfFile(path())}>
          <iframe src={previewUrl()} title={`预览 ${path()}`} sandbox={isHtmlFile(path()) ? 'allow-scripts' : undefined} class="h-[calc(100vh-10rem)] min-h-[560px] w-full rounded border border-[#2a3136] bg-white" />
        </Show>
        <Show when={isOfficeFile(path())}>
          <OfficeFilePreview src={previewUrl()} fileName={path()} onError={setError} />
        </Show>
        <Show when={isZipFile(path())}><p class="text-sm">ZIP 压缩包可下载后查看。</p></Show>
        <Show when={!isRichPreview() && !isZipFile(path())}>
          <TextFilePreview path={path()} content={content()} truncated={truncated()} sha256={version()} workspaceId={workspace()} />
        </Show>
      </Show>
    </div>
  </section>;
}
