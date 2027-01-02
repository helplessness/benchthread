import { createEffect, createSignal, For, Match, on, onCleanup, onMount, Show, Switch } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import { decodeStructure, isStructurePath } from '../structure/files';
import StructureFrame from '../structure/StructureFrame';
import { issue, PhoneError, requestId, type PhoneFile, type PhoneLink } from './connection';
import type { PhoneEditor } from './phoneEditor';
import { Sheet } from './PhonePanels';
import { android, saveAndroidFile } from './android';

const max = 25 * 1024 ** 2;
export const size = (n: number) => n < 1024 ? n + ' B' : n < 1024 ** 2 ?
  Math.ceil(n / 1024) + ' KB' : (n / 1024 ** 2).toFixed(1) + ' MB';
type Preview = { item: PhoneFile; url: string; text?: string; image?: boolean; sha256?:string; partial?:boolean };

export function PhoneFiles(props: { link:PhoneLink; editor:PhoneEditor; close:()=>void; active:boolean;
  initial?: PhoneFile; computer?: boolean; showComputer:()=>void }) {
  const [path, setPath] = createSignal<PhoneFile[]>([]);
  const [browse, setBrowse] = createSignal(false);
  const [items, setItems] = createSignal<PhoneFile[]>([]);
  const [next, setNext] = createSignal('');
  const [busy, setBusy] = createSignal('');
  const [error, setError] = createSignal('');
  const [saved, setSaved] = createSignal(false);
  const [preview, setPreview] = createSignal<Preview>();
  let picker!: HTMLInputElement, closed = false;

  function clear() {
    if (preview()) URL.revokeObjectURL(preview()!.url);
    setPreview(); setError(''); setSaved(false);
  }
  onCleanup(() => { closed = true; clear(); });
  function add(item: PhoneFile) {
    if (!props.editor.attach(item)) { setError('附件总共不能超过 6 个或 50 MB'); return; }
    props.close();
  }
  async function list(folder: PhoneFile[], offset = '') {
    if (busy()) return;
    setError(''); setBusy('正在读取文件…');
    if (!offset) { setPath(folder); setBrowse(true); setNext(''); setItems([]); }
    try {
      const result = await props.link.resource<{items:PhoneFile[]; next:string}>('files',
        {key:folder[folder.length - 1]?.key || '', offset:offset || '0'});
      setItems(previous => [...previous, ...result.items]); setNext(result.next);
    } catch (e) { setError(issue(e, '读取失败，请返回后重试')); }
    finally { setBusy(''); }
  }
  // Android can suspend the page while the native picker is open. Hold
  // File objects in this sheet, never in persistent storage or across a
  // change of conversation. A lost upload response is a read-only lookup.
  const [remaining, setRemaining] = createSignal<{file:File; request:string; sent:boolean}[]>([]);
  const owner = props.link.view();
  const connected = () => !closed && !document.hidden && props.link.phase() === 'connected' &&
    owner?.device === props.link.view()?.device && owner?.focus === props.link.view()?.focus;
  let total = 0;
  function upload(files: File[]) {
    if (busy() || !files.length) return;
    const chosen = props.editor.files();
    if (chosen.length + files.length > 6 || files.some(f => f.size > max) ||
        [...chosen, ...files].reduce((n,f) => n+f.size, 0) > max*2) {
      setError('最多 6 个文件，每个不超过 25 MB，合计不超过 50 MB'); return;
    }
    total = files.length;
    setRemaining(files.map(file => ({file, request:requestId(), sent:false})));
    void transfer(false);
  }
  async function verify(file:File, request:string) {
    const bytes = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
    const sha256 = Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2,'0')).join('');
    if (!connected()) throw new Error('offline');
    return props.link.resource<PhoneFile>('uploaded', {request, name:file.name, sha256});
  }
  async function transfer(explicitRetry:boolean) {
    if (!connected() || busy() || !remaining().length) return;
    setError('');
    try {
      while (connected() && remaining().length) {
        const entry = remaining()[0];
        const {file, request} = entry;
        const label = (total - remaining().length + 1) + '/' + total + ' · ' + file.name;
        let item: PhoneFile | undefined;
        if (entry.sent) {
          setBusy('正在核对 ' + label);
          try { item = await verify(file, request); }
          catch (e) {
            if (!explicitRetry || !(e instanceof PhoneError && e.status === 404)) throw e;
          }
        }
        if (!item) {
          if (!connected()) return;
          setBusy('正在上传 ' + label);
          entry.sent = true;
          try { item = await props.link.resource<PhoneFile>('upload', {request}, file); }
          catch (e) {
            if (e instanceof PhoneError || !connected()) throw e;
            setBusy('正在核对 ' + label);
            item = await verify(file, request);
          }
        }
        if (closed) return;
        if (!props.editor.attach(item)) { setError('附件超过数量或大小限制，请先移除其他附件。'); return; }
        setRemaining(remaining().slice(1));
        explicitRetry = false;
      }
      if (!closed && !remaining().length) props.close();
    } catch (e) {
      if (e instanceof PhoneError && e.status !== 404) setError(issue(e));
      else setError('上传未确认，点重试会先核对电脑上的文件。');
    } finally { setBusy(''); }
  }
  createEffect(on(() => props.link.phase(), phase => {
    if (phase === 'connected') void transfer(false);
  }, {defer:true}));
  onMount(() => {
    const resume = () => { if (!document.hidden && !error()) void transfer(false); };
    document.addEventListener('visibilitychange', resume);
    onCleanup(() => document.removeEventListener('visibilitychange', resume));
  });
  async function open(item: PhoneFile) {
    if (busy()) return;
    if (item.folder) return list([...path(),item]);
    if (item.size > max) { setError('文件超过 25 MB，请在电脑端查看。'); return; }
    setBusy('正在打开 ' + item.name); clear();
    try {
      const blob = await props.link.resource<Blob>('file', {key:item.key});
      if (closed) return;
      const image = /\.(png|jpe?g|gif|webp)$/i.exec(item.name)?.[1]?.toLowerCase();
      const data:Preview = {item, url:''};
      if (image) data.image = true;
      else if (isStructurePath(item.name)) Object.assign(data, await decodeStructure(await blob.arrayBuffer()));
      else if (/\.(md|log|text|txt|csv|tsv|pdbqt|fasta|fa|json|jsonl|yaml|yml|xml|py|ts|js|html|css|toml|mol|xyz)$/i.test(item.name)) {
        data.text = await blob.slice(0, 512 * 1024).text(); data.partial = item.size > 512 * 1024;
      }
      if (closed) return;
      data.url = URL.createObjectURL(image ? new Blob([blob], {type:'image/' + (image === 'jpg' ? 'jpeg' : image)}) : blob);
      setPreview(data);
    } catch (e) { setError(issue(e, '文件暂时无法打开，请重试')); }
    finally { setBusy(''); }
  }
  onMount(() => { if (props.initial) void open(props.initial); });
  function back() {
    if (busy()) return;
    if (preview()) return clear();
    if (path().length) return void list(path().slice(0,-1));
    setBrowse(false); setError('');
  }
  return <Sheet title={preview()?.item.name || (browse() ? path()[path().length - 1]?.name || '电脑文件' : '添加到对话')}
    wide={!!preview() || browse()} close={props.close} back={browse() && !busy() ? back : undefined}>
    <div class="pm-sheet-body" classList={{'pm-preview':!!preview()}}>
      <Switch>
        <Match when={preview()}>{file => <>
          <Switch fallback={<p class="pm-empty">此格式支持下载后查看。</p>}>
            <Match when={file().sha256}>
              <div class="pm-structure"><StructureFrame path={file().item.name} text={file().text!} sha256={file().sha256!}
                touch source={() => <pre class="pm-source-text">{file().text!.slice(0,512*1024)}</pre>}/></div>
            </Match>
            <Match when={file().image}><img class="pm-photo" src={file().url} alt={file().item.name}/></Match>
            <Match when={file().text !== undefined}><pre class="pm-source-text">{file().text}{file().partial ? '\n…仅预览前 512 KB' : ''}</pre></Match>
          </Switch>
          <div class="pm-confirm-row">
            <Show when={android} fallback={
              <a href={file().url} download={file().item.name} class="pm-action">下载 · {size(file().item.size)}</a>}>
              <button class="pm-action" disabled={!!busy()} onClick={async()=>{
                setBusy('正在准备文件…'); setError('');
                try {
                  const result=await saveAndroidFile(file().item.name,file().url,props.link.systemPicker);
                  if (result?.saved && !closed) setSaved(true);
                }
                catch { setError('保存失败，请重新打开文件再试'); } finally { setBusy(''); }
              }}>{saved() ? '已保存 · 再次保存' : '保存到手机 · ' + size(file().item.size)}</button>
            </Show>
            <Show when={!props.active && !props.editor.files().some(f => f.key === file().item.key)}>
              <button class="pm-primary" onClick={() => add(file().item)}>添加到消息</button>
            </Show>
          </div>
        </>}</Match>
        <Match when={browse()}>
          <For each={items()} fallback={!busy() && !error() && !next() && <p class="pm-empty">这个目录还没有文件</p>}>{item =>
            <button class="pm-option" disabled={!!busy()} onClick={() => void open(item)}>
              <StudioGlyph name={item.folder ? 'assets' : isStructurePath(item.name) ? 'structure' : 'file'} size={21}/>
              <span><b>{item.name}</b><Show when={!item.folder}><small>{size(item.size)}</small></Show></span>
              <StudioGlyph name="next" size={17}/>
            </button>}
          </For>
          <Show when={next()}><button class="pm-action" disabled={!!busy()} onClick={() => void list(path(),next())}>查看更多</button></Show>
        </Match>
        <Match when={!props.initial || error()}>
          <input type="file" hidden multiple ref={picker} aria-label="从手机上传" onChange={e => {
            const selected = Array.from(e.currentTarget.files || []);
            e.currentTarget.value = ''; void upload(selected);
          }}/>
          <Show when={!props.active}>
            <button class="pm-option" disabled={!!busy()} onClick={() => {props.link.systemPicker(); picker.click();}}>
              <StudioGlyph name="upload"/><span><b>从手机上传</b><small>保存到当前工作区，单个文件最多 25 MB</small></span>
            </button>
          </Show>
          <button class="pm-option" disabled={!!busy()} onClick={() => void list([])}>
            <StudioGlyph name="assets"/><span><b>浏览电脑文件</b><small>查看、下载或引用当前项目文件</small></span>
            <StudioGlyph name="next" size={17}/>
          </button>
          <Show when={props.computer}>
            <button class="pm-option" onClick={props.showComputer}><StudioGlyph name="computer"/>
              <span><b>电脑操作</b><small>说出想完成的事，查看智能体的操作进度</small></span>
              <StudioGlyph name="next" size={17}/>
            </button>
          </Show>
        </Match>
      </Switch>
      <Show when={busy()}><p class="pm-muted" role="status">{busy()}</p></Show>
      <Show when={error()}><p class="pm-warning" role="alert">{error()}</p>
        <Show when={remaining().length && !busy()}>
          <button class="pm-action" onClick={() => void transfer(true)}>重试上传</button>
        </Show>
      </Show>
    </div>
  </Sheet>;
}
