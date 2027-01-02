import { useClientPlatform } from '../clientPlatform';
import { For, Show, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import { getInlineFileUrl } from '../api/client';
import { sessionStore } from '../stores/session';
import { accessLost, watchSiteView } from '../api/viewAccess';
import { namedSite } from '../siteSession';
import { readSitePreview, type BundleMember, type SiteFileSource, type SitePreview } from '../api/sitePreview';
import { siteFileLabel } from '../api/computeFiles';
import { displayWorkspacePath, isHtmlFile, isImageFile, isOfficeFile, isPdfFile, isZipFile } from '../utils/filePreview';
import { ZoomableImage } from './ImageLightbox';
import OfficeFilePreview from './OfficeFilePreview';
import SitePdfPreview from './SitePdfPreview';
import TextFilePreview from './TextFilePreview';
import StructurePreview from './StructurePreview';
import { isStructurePath, readStructure } from '../structure/files';
import { normalizeInlineFilePath } from '../utils/inlineFiles';
import type { SessionReading } from '../stores/sessionPlaces';

interface FilePreviewPanelProps {
  path?: string;
  sideSessionId?: string;
  siteFile?: SiteFileSource;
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
  const [personal, setPersonal] = createSignal<SitePreview>();
  const [saving, setSaving] = createSignal(false);
  const [retry, refresh] = createSignal(0);
  const [saveError, setSaveError] = createSignal('');
  async function save(item: SitePreview) {
    if (saving()) return;
    setSaving(true); setSaveError('');
    try { await item.save?.(); }
    catch { if (personal() === item) setSaveError('文件未保存，请核对站点连接和文件权限后重试。'); }
    finally { if (personal() === item) setSaving(false); }
  }
  const desktop = useClientPlatform().surface === 'desktop';
  // An attachment name is a lookup key. Only workspace files use sandbox path aliases.
  const [member, openMember] = createSignal<BundleMember>();
  const parentPath = () => props.siteFile ? String(props.path || '').trim()
    : normalizeInlineFilePath(props.path || '', desktop);
  const path = () => member()?.path ?? parentPath();
  const displayPath = () => personal() || (props.siteFile && (loading() || error()))
    ? member() ? path() : '本站文件 · ' + siteFileLabel(path(), personal()?.members ? 'artifact_bundle' : undefined)
    : displayWorkspacePath(path(), desktop);
  const isRichPreview = () => isImageFile(path()) || isHtmlFile(path()) || isPdfFile(path()) || isOfficeFile(path());
  const previewUrl = () => {
    if (isHtmlFile(path())) {
      const params = new URLSearchParams({ path: path() });
      if (props.sideSessionId) params.set('side_session_id', props.sideSessionId);
      if (props.workspaceId) params.set('workspace_id', props.workspaceId);
      if (props.workdir) params.set('workdir', props.workdir);
      return `/api/files/html-preview?${params}`;
    }
    return getInlineFileUrl(path(), props.workdir, props.workspaceId, props.sideSessionId);
  };

  // Session polling can replace the session object without changing these values.
  // Memoize primitives so that an unchanged file does not reload and lose its view.
  const selectedPath = createMemo(path);
  const workspace = createMemo(() => props.workspaceId);
  const workdir = createMemo(() => props.workdir);
  const side = createMemo(() => props.sideSessionId);
  const source = createMemo(() => props.siteFile);
  const origin = props.siteFile && 'message_id' in props.siteFile ? sessionStore.currentSessionId() : undefined;
  const session = createMemo(() => source() && namedSite ? sessionStore.currentSessionId() : '');
  const generation = createMemo(() => session() ? sessionStore.currentSession()?.metadata?.workspace_generation : 0);
  const folder = createMemo(parentPath);
  createEffect(on([folder, workspace, workdir, source, session, generation, side], () => openMember()));
  createEffect(on([folder, workspace, workdir, source, session, generation, side, retry, member],
    async ([selected, workspaceId, workdir, target, sessionId, generation, sideId, , child]) => {
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    setContent(''); setError(''); setVersion('');
    setTruncated(false);
    setLoading(false);
    setPersonal(); setSaving(false); setSaveError('');
    if (!selected || (origin && origin !== sessionId)) return;
    setLoading(true);
    try {
      if (target) {
        if (!namedSite || !workspaceId || !sessionId || !generation) throw Error('请先打开原会话。');
        const item = await readSitePreview(target, {session_id: sessionId, workspace_id: workspaceId, generation},
          selected, controller.signal, child);
        if (controller.signal.aborted) return;
        if (item) {
          setPersonal(item);
          setVersion(item.version);
          const stop = watchSiteView(item.visible, () => {
            controller.abort();
            setError(accessLost);
            setPersonal(); setVersion(''); setSaveError(''); setSaving(false);
          });
          controller.signal.addEventListener('abort', stop, {once:true});
          return;
        }
      }
      if (isStructurePath(selected)) {
        const structure = await readStructure(getInlineFileUrl(selected, workdir, workspaceId, sideId), controller.signal);
        if (!controller.signal.aborted) { setContent(structure.text); setVersion(structure.sha256); }
        return;
      }
      if (isRichPreview() || isZipFile(selected)) return;
      const params = new URLSearchParams({ path: selected });
      if (sideId) params.set('side_session_id', sideId);
      if (workspaceId) params.set('workspace_id', workspaceId);
      if (workdir) params.set('workdir', workdir);
      const response = await fetch(`/api/files/content?${params}`, { signal: controller.signal });
      const data = await response.json();
      if (!response.ok) throw Error(response.status === 404 ? '项目里找不到这个文件，可能已移动或删除。' : '无法读取文件，请检查访问权限。');
      if (!controller.signal.aborted) {
        setContent(String(data.content || ''));
        setTruncated(data.truncated === true);
        setVersion(String(data.sha256 || ''));
      }
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error && /[\u4e00-\u9fff]/.test(reason.message)
        ? reason.message : '文件暂时无法预览，请检查连接后重试。');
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
      <Show when={member()}>
        <button type="button" class="mr-2 shrink-0 py-2 text-sm" onClick={() => openMember()}>‹ 返回文件夹</button>
      </Show>
      <span class="truncate text-xs text-[#b6c2c9]" title={path()}>{displayPath() || '尚未选择文件'}</span>
      <Show when={personal()?.save && personal()}>{item =>
        <button type="button" class="ml-auto shrink-0 px-3 py-2 text-sm" disabled={saving()} onClick={() => void save(item())}>
          {saving() ? '正在准备…' : '下载'}
        </button>}
      </Show>
      <Show when={path() && !personal() && !loading() && !error()}>
        <a class="ml-auto shrink-0 rounded px-3 py-2 text-sm text-[#b6c2c9]" download=""
          href={`/api/files/download?${new URLSearchParams({
            path: path(), ...(props.workspaceId ? { workspace_id: props.workspaceId } : {}),
            ...(props.sideSessionId ? { side_session_id: props.sideSessionId } : {}),
            ...(props.workdir ? { workdir: props.workdir } : {}),
          })}`}>下载</a>
      </Show>
    </header>
    <div ref={pane} class="tcode-scrollbar h-[calc(100%-3rem)] overflow-auto p-3" onScroll={() => {
      if (props.reading && version() && pane.clientHeight) props.reading.file = {path: path(), version: version(), top: pane.scrollTop};
    }}>
      <Show when={loading()}><div class="tcode-loading-state" role="status" aria-live="polite">正在加载文件预览…</div></Show>
      <Show when={error() || saveError()}><div role="alert" class="p-3 text-sm">{error() || saveError()}
        <Show when={error()}><button type="button" class="ml-2 underline" onClick={() => refresh(n=>n+1)}>重试</button></Show>
      </div></Show>
      <Show when={!path()}><div class="p-3 text-sm">从聊天或文件列表中选择一个文件。</div></Show>
      <Show when={!loading() && !error() && isStructurePath(path()) && version() && (!personal() || personal()?.text !== undefined)}>
        <StructurePreview path={path()} text={personal()?.text ?? content()} sha256={version()} />
      </Show>
      <Show when={personal()}>{item => <>
        <Show when={item().members}>{members => <>
          <p class="mb-3 text-sm">文件夹 · {members().length} 个文件</p>
          <ul class="text-sm"><For each={members()}>{(name, index) => <li>
            <button type="button" class="flex w-full items-center gap-2 rounded-md px-2 py-2 text-left hover:bg-current/5"
              onClick={() => openMember({version: item().version, index: index(), path: name})}>
              <bdi class="grow break-all">{name}</bdi><span aria-hidden="true">›</span>
            </button>
          </li>}</For></ul>
        </>}</Show>
        <Show when={item().note}><p class="p-3 text-sm">{item().note}</p></Show>
        <Show keyed when={item().pdf}>{file => <SitePdfPreview file={file}/>}</Show>
        <Show when={item().image}>{url => <ZoomableImage src={url()} alt={path()} downloadName={path()} class="mx-auto max-h-[calc(100vh-10rem)] max-w-full rounded" />}</Show>
        <Show when={item().text !== undefined && !isStructurePath(path())}><TextFilePreview path={path()} content={item().text || ''} /></Show>
      </>}</Show>
      <Show when={!loading() && !personal() && !error() && path()}>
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
        <Show when={!isRichPreview() && !isZipFile(path()) && !isStructurePath(path())}>
          {/* The excerpt picker currently uses the active main session as its source. */}
          <TextFilePreview path={path()} content={content()} truncated={truncated()} sha256={version()}
            workspaceId={side() ? undefined : workspace()} />
        </Show>
      </Show>
    </div>
  </section>;
}
