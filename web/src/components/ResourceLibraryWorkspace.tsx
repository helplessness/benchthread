import { StudioGlyph } from './StudioGlyph';
import { RefreshButton } from './PanelToolbar';
import { promptAction, confirmAction } from './FeedbackDialog';
import { openEvidenceLibrary } from '../utils/wikiNavigation';
import { For, Show, createEffect, createSignal, on, onCleanup, onMount } from 'solid-js';
import { listPaperLibrary, type PaperLibraryItem } from '../api/paperLibrary';
import { deleteWorkspaceFile, renameWorkspaceFile, searchWorkspaceFiles, type WorkspaceFileSearchItem } from '../api/files';
import { useClientPlatform } from '../clientPlatform';

type Category = 'paper' | 'file';

const formatBytes = (bytes: number) => {
  if (!bytes) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  const index = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / 1024 ** index).toFixed(index ? 1 : 0)} ${units[index]}`;
};

const formatDate = (value: string | number) => {
  const date = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString('zh-CN');
};

export default function ResourceLibraryWorkspace(props: {workspaceId?: string; active?: boolean}) {
  const { FileLocationActions } = useClientPlatform();
  const [category, setCategory] = createSignal<Category>();
  const [query, setQuery] = createSignal('');
  const [papers, setPapers] = createSignal<PaperLibraryItem[]>([]);
  const [files, setFiles] = createSignal<WorkspaceFileSearchItem[]>([]);
  const [paperEnabled, setPaperEnabled] = createSignal(true);
  const [loading, setLoading] = createSignal(false);
  const [error, setError] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const [coverage, setCoverage] = createSignal('');
  const [fileMenu, setFileMenu] = createSignal<{file: WorkspaceFileSearchItem; x: number; y: number}>();

  onMount(() => {
    const closeOnBlur = () => setFileMenu();
    const closeOutside = (event: PointerEvent) => {
      if ((event.target as HTMLElement | null)?.closest('.resource-file-menu')) return;
      setFileMenu();
    };
    window.addEventListener('blur', closeOnBlur);
    document.addEventListener('pointerdown', closeOutside);
    onCleanup(() => { window.removeEventListener('blur', closeOnBlur); document.removeEventListener('pointerdown', closeOutside); });
  });

  let generation=0;
  async function load() {
    const workspaceId = String(props.workspaceId || '').trim();
    const seq=++generation;
    const current=()=>seq===generation && workspaceId===String(props.workspaceId||'').trim();
    const kind=category();
    setLoading(true); setError('');
    try {
      // A task is not required to read the server's default Paper Library.
      // File browsing still requires an explicitly selected task workspace.
      const [paperResult, fileResult] = await Promise.allSettled([
        kind==='file'?Promise.resolve(null):listPaperLibrary(workspaceId, kind==='paper'?query():'', 0, 100),
        !workspaceId || kind==='paper'?Promise.resolve(null):searchWorkspaceFiles(
          kind==='file'?query():'',workspaceId,100,message=>{if(current())setCoverage(message);}),
      ]);
      if(!current())return;
      if (paperResult.status === 'fulfilled') {
        if(paperResult.value){setPapers(paperResult.value.items); setPaperEnabled(paperResult.value.enabled);}
      } else {
        setPapers([]);
        if(kind==='paper')throw paperResult.reason;
      }
      if (fileResult.status === 'fulfilled') {
        if(fileResult.value)setFiles(fileResult.value);
      } else {
        setFiles([]);
        if(kind==='file')throw fileResult.reason;
      }
    } catch (reason) { if(current())setError(reason instanceof Error ? reason.message : '资料库加载失败'); }
    finally { if(current())setLoading(false); }
  }

  createEffect(on(() => [props.workspaceId || '',props.active !== false] as const, ([id,active],previous) => {
    generation++;
    if(previous?.[0]!==id){
      setPapers([]);setFiles([]);setFileMenu();setCoverage('');setQuery('');setError('');
    }
    if(active)void load();
  }));
  onCleanup(()=>{generation++;});

  function openPaper(paper: PaperLibraryItem) {
    window.dispatchEvent(new CustomEvent('tcode-preview-library-paper', {detail: {docId: paper.doc_id, title: paper.title}}));
  }

  function openFile(path: string) {
    window.dispatchEvent(new CustomEvent('tcode-preview-library-file', {detail: {path}}));
  }

  function useFileInChat(file: WorkspaceFileSearchItem) {
    window.dispatchEvent(new CustomEvent('tcode-use-library-item-in-chat', {detail: {
      text: `请基于资料库文件“${file.name}”继续：`, path: file.path, name: file.name, displayPath: file.display_path,
    }}));
  }

  const enter = (next: Category) => { setCategory(next); setQuery(''); void load(); };

  async function renameFile(file: WorkspaceFileSearchItem) {
    const name = (await promptAction('输入新的文件名', file.name))?.trim();
    if (!name || name === file.name) return;
    setError('');
    try { await renameWorkspaceFile(file.path, name, String(props.workspaceId || '')); setNotice(`已重命名为 ${name}`); await load(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : '重命名失败'); }
  }

  async function deleteFile(file: WorkspaceFileSearchItem) {
    if (!await confirmAction(`永久删除“${file.name}”？此操作无法撤销。`)) return;
    setError('');
    try { await deleteWorkspaceFile(file.path, String(props.workspaceId || '')); setNotice(`已删除 ${file.name}`); await load(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : '删除失败'); }
  }

  return <section class="resource-library">
    <div class="bench-panel-head">
      <h2>资料库</h2>
      <RefreshButton loading={loading()} label="刷新资料库" onClick={() => void load()}/>
    </div>
    <Show when={!category() && error()}><div class="resource-library-error" role="alert">{error()}</div></Show>
    <Show when={category()} fallback={<div class="resource-library-categories">
      <button type="button" onClick={() => enter('paper')}>
        <span class="resource-library-category-mark"><StudioGlyph name="library" size={19}/></span>
        <div><b>文献</b><small>{loading() ? '读取中…' : `${papers().length} 篇`}</small><p>原文、摘要与结构化证据</p></div>
        <StudioGlyph name="next" size={16}/>
      </button>
      <button type="button" onClick={() => enter('file')}>
        <span class="resource-library-category-mark"><StudioGlyph name="assets" size={19}/></span>
        <div><b>其他文件</b><small>{loading() ? '读取中…' : `${files().length} 个`}</small><p>上传文件、任务产物与项目资料</p></div>
        <StudioGlyph name="next" size={16}/>
      </button>
    </div>}>
      <div class="resource-library-breadcrumb"><button onClick={()=>{setCategory();setQuery('');void load();}}>资料库</button><span>/</span><b>{category()==='paper'?'文献':'其他文件'}</b></div>
      <form class="resource-library-search" onSubmit={event=>{event.preventDefault();void load();}}>
        <input value={query()} onInput={event=>setQuery(event.currentTarget.value)} aria-label="搜索资料" placeholder={category()==='paper'?'搜索标题、作者、DOI 或关键词':'搜索文件名或路径'}/><button type="submit">搜索</button>
      </form>
      <Show when={!paperEnabled() && category()==='paper'}><div class="resource-library-note">Paper 插件当前未启用，无法读取本地文献库。</div></Show>
      <Show when={error()}><div class="resource-library-error" role="alert">{error()}</div></Show>

      <Show when={category()==='paper'}>
        <div class="resource-library-list resource-library-paper-list">
            <Show when={!loading() && papers().length===0}><div class="resource-library-empty">还没有匹配的入库文献。</div></Show>
            <For each={papers()}>{paper=><article class="resource-library-source">
              <button class="resource-library-row" onClick={()=>openPaper(paper)}>
              <span class="resource-library-type">PDF</span><span><b>{paper.title}</b>
                <small>{[paper.year, paper.authors.slice(0,3).join('、')].filter(Boolean).join(' · ')
                  || (paper.identifiers?.doi ? 'DOI ' + paper.identifiers.doi : '元数据待完善')}</small>
                <em title={paper.source_path || paper.doc_id}>{paper.passage_count} 个段落摘要 · {paper.fact_count} 条结构化事实</em>
              </span><time>{formatDate(paper.updated_at)}</time>
              </button>
              <button type="button" aria-label={'查看《'+paper.title+'》的证据'} onClick={()=>openEvidenceLibrary({
                workspace:props.workspaceId,docId:paper.doc_id,origin:'library'
              })}>证据 ↗</button>
            </article>}</For>
        </div>
      </Show>

      <Show when={category()==='file'}><div class="resource-library-file-grid">
        <Show when={coverage()}><p role="status">{coverage()}</p></Show>
        <Show when={!loading() && !coverage() && files().length===0}><div class="resource-library-empty">还没有匹配的其他文件。</div></Show>
        <For each={files()}>{file=><article onContextMenu={event=>{event.preventDefault();setFileMenu({file,x:event.clientX,y:event.clientY});}}><span>{file.name.split('.').pop()?.slice(0,4).toUpperCase() || 'FILE'}</span><div><b title={file.name}>{file.name}</b><small title={file.display_path || file.path}>{file.display_path || file.path}</small><em>{file.origin==='project'?'项目文件':file.origin==='uploaded'?'用户上传':'任务生成'} · {formatBytes(file.size)} · {formatDate(file.modified_at)}</em></div><footer><button onClick={()=>openFile(file.path)}>预览</button><button onClick={()=>useFileInChat(file)}>加入聊天</button></footer></article>}</For>
      </div></Show>
    </Show>
    <Show when={fileMenu()} keyed>{menu=><div class="session-context-menu resource-file-menu" role="menu" style={{left:`${Math.min(menu.x,window.innerWidth-206)}px`,top:`${Math.min(menu.y,Math.max(0,window.innerHeight-350))}px`}} onPointerDown={event=>event.stopPropagation()}>
      <button onClick={()=>{setFileMenu();openFile(menu.file.path);}}>预览</button>
      <button onClick={()=>{setFileMenu();useFileInChat(menu.file);}}>加入聊天</button>
      <button onClick={()=>{setFileMenu();void renameFile(menu.file);}}>重命名</button>
      {FileLocationActions && <FileLocationActions workspaceId={String(props.workspaceId || '')}
        path={menu.file.path} menu copyPath onAction={action => {
          setFileMenu();
          void action()
            .catch(reason => setError(reason instanceof Error ? reason.message : String(reason)));
        }}/>}
      <hr/><button class="danger" onClick={()=>{setFileMenu();void deleteFile(menu.file);}}>删除</button>
    </div>}</Show>
    <Show when={notice()}><div class="resource-library-toast" role="status">{notice()}<button aria-label="关闭提示" onClick={()=>setNotice('')}>×</button></div></Show>
  </section>;
}
