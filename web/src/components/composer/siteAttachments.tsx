import { createEffect, createMemo, createSignal, For, on, onCleanup, Show } from 'solid-js';
import { handoffText, siteTargets } from '../../api/compute';
import { acceptsGenericFile, copyName, inputTypes, MAX_STATION_ATTACHMENTS, siteFileLabel, uploadDestinations, type UploadDestination } from '../../api/computeFiles';
import { FileNameConflict, folderSelection, fileSession, listSiteFiles, readSite, stations, type Entry, type Page } from '../../api/space';
import { capabilities, namedSite, siteName, siteOrigin, siteScope } from '../../siteSession';
import { sessionStore } from '../../stores/session';
import { composerDrafts } from '../../stores/composer';

export type SiteAttachment = Pick<Entry, 'name' | 'ref'>;

type Review = { files: File[]; personal: File[]; project: File[]; generic?: boolean; folder?: ReturnType<typeof folderSelection> };
type Upload = (files: File[], signal: AbortSignal) => Promise<void>;

export function createSiteAttachments(attach: () => ((entries: SiteAttachment[], complete: boolean) => void) | undefined, projectUpload: Upload) {
  const enabled = () => !!(namedSite && attach() && capabilities()?.compute && capabilities()?.files);
  const session = () => sessionStore.currentSessionId() || '';
  const workspace = () => sessionStore.currentSession()?.workspace_id || sessionStore.currentSession()?.workdir_name || '';
  const [review, setReview] = createSignal<Review>();
  const [unverified, setUnverified] = createSignal<File[]>();
  const [started, setStarted] = createSignal(false);
  const [copies, setCopies] = createSignal(new Map<File, string>());
  const label = (file: File) => copies().get(file) ?? file.name;
  const [library, setLibrary] = createSignal<Page>();
  const [message, setMessage] = createSignal('');
  const [busy, setBusy] = createSignal('');
  const [destination, setDestination] = createSignal<UploadDestination>('auto');
  const isPersonal = (item: Review, file: File) =>
    destination() === 'personal' || (destination() === 'auto' && item.personal.includes(file));
  const destinations = createMemo(() => {
    const r = review();
    return r && !r.folder ? uploadDestinations(r.personal.length, r.project.length, !!r.generic) : [];
  });
  const [previous, setPrevious] = createSignal<number[]>([]);
  let current: AbortController | undefined;
  const close = () => {
    current?.abort(); current = undefined;
    setStarted(false); setUnverified(); setCopies(new Map());
    setReview(); setLibrary(); setBusy(''); setMessage(''); setDestination('auto'); setPrevious([]);
  };
  const selection = createMemo(() => JSON.stringify([siteScope(), session(), workspace()]));
  createEffect(on(selection, close, { defer: true }));
  // A file chooser can already contain work before the first upload.
  createEffect(() => composerDrafts.setPendingFiles(!!(review()?.files.length || unverified() || started())));
  onCleanup(() => { composerDrafts.setPendingFiles(false); close(); });

  async function run(label: string, work: (signal: AbortSignal) => Promise<void>) {
    if (!enabled() || !session() || !workspace() || busy()) return;
    current?.abort();
    current = new AbortController();
    const { signal } = current;
    const scope = siteScope();
    setBusy(label); setMessage('');
    try { await work(signal); }
    catch (e) {
      if (!signal.aborted && scope === siteScope()) setMessage(e instanceof Error && /[\u4e00-\u9fff]/.test(e.message)
        ? e.message : '无法确认本站文件，请重试。');
    } finally { if (!signal.aborted) setBusy(''); }
  }

  async function reviewFiles(files: File[]) {
    if (!files.length || !enabled()) return;
    close();
    if (files.some(f => !!f.webkitRelativePath)) {
      try {
        const folder = folderSelection(files);
        setReview({ files: folder.files, personal: folder.files, project: [], folder });
      } catch (e) { setMessage((e as Error).message); }
      return;
    }
    if (files.length > MAX_STATION_ATTACHMENTS || files.some(f => f.size > 100 * 1024**2 || f.webkitRelativePath ||
        /[\/\\\u0000-\u001f]/.test(f.name)) || new Set(files.map(f => f.name)).size !== files.length) {
      setMessage(`请选择至多 ${MAX_STATION_ATTACHMENTS} 个名称不同、单个不超过 100 MB 的文件。`); return;
    }
    setUnverified(files);
    await run('正在核对本站支持的文件类型…', async signal => {
      const targets = await readSite(signal, siteTargets);
      const types = inputTypes(targets);
      signal.throwIfAborted();
      const personal = files.filter(f => types.some(ext => f.name.toLowerCase().endsWith(ext)));
      setReview({ files, personal, project: files.filter(f => !personal.includes(f)), generic: acceptsGenericFile(targets) });
      setUnverified();
    });
  }

  async function openSpace(signal: AbortSignal) {
    const [site] = await stations(workspace(), false);
    signal.throwIfAborted();
    if (!site) throw Error('站点文件服务不可用');
    const client = fileSession(workspace(), site, false);
    signal.addEventListener('abort', client.close, { once: true });
    try { await client.open(); signal.throwIfAborted(); return client; }
    catch (e) { client.close(); throw e; }
  }

  function browse(offset = 0, trail: number[] = []) {
    void run('正在读取文件列表…', async signal => {
      const scope = siteScope();
      const [site] = await stations(workspace(), false);
      signal.throwIfAborted();
      if (!site) throw Error('站点文件服务不可用');
      const page = await listSiteFiles(workspace(), site, offset, signal, () => setBusy('正在恢复文件列表…'));
      signal.throwIfAborted();
      if (scope !== siteScope()) return;
      setLibrary(page); setPrevious(trail);
    });
  }

  function confirm(item: Review) {
    const personal = item.files.filter(f => isPersonal(item, f));
    const project = item.files.filter(f => !isPersonal(item, f));
    void run('正在上传…', async signal => {
      if (personal.some(file => file.size > 64 * 1024**2)) throw Error('个人文件单个上限为 64 MB。');
      setStarted(true);
      const entries: SiteAttachment[] = [];
      if (personal.length) {
        const client = await openSpace(signal);
        try {
          for (const file of item.folder ? personal.slice(0, 1) : personal) {
            signal.throwIfAborted();
            const name = copies().get(file) || item.folder?.root || file.name;
            setBusy('正在上传 ' + name);
            const ref = await client.upload(item.folder ? personal : file, name, size => {
              if (!signal.aborted) setBusy(name + ' · ' + Math.round(100 * size / Math.max(item.folder?.total ?? file.size, 1)) + '%');
            }, true).catch(error => {
              signal.throwIfAborted();
              if (!(error instanceof FileNameConflict)) throw error;
              const next = copyName(name, item.files.map(label));
              setCopies(old => new Map(old).set(file, next));
              throw Error('“' + name + '”已被使用。另存为“' + next + '”将保留原文件。');
            });
            signal.throwIfAborted();
            if (ref?.kind !== (item.folder ? 'artifact_bundle' : 'artifact') || !ref.version) throw Error('上传尚未确认，请核对本站文件。');
            entries.push({ name, ref });
          }
        } finally { client.close(); }
      }
      signal.throwIfAborted();
      if (entries.length) attach()?.(entries, !project.length);
      if (project.length) await projectUpload(project, signal);
      if (!signal.aborted) close();
    });
  }

  const pending = () => !!(unverified() || review() || library() || busy());
  function Panel() {
    return <Show when={enabled()}>
      <div class="station-pick">
        <Show when={!pending()}><button type="button" onClick={() => browse()}>从本站文件选择</button></Show>
        <Show when={!busy() && unverified()} keyed>{files =>
          <div class="station-pick-line">
            <bdi>{files.length === 1 ? files[0].name : `已选 ${files.length} 个文件`}</bdi>
            <button type="button" onClick={close}>取消</button>
            <button type="button" onClick={() => reviewFiles(files)}>重新核对</button>
          </div>}
        </Show>
        <Show when={review()} keyed>{r => <>
          <div class="station-pick-line">
            <strong title={siteOrigin()}>上传到 {siteName()}</strong>
            <span>{r.folder ? (copies().get(r.files[0]) || r.folder.root) + ' · ' : ''}{r.files.length} 个文件</span>
          </div>
          <div class="station-pick-files">
            <For each={r.files}>{(file, i) => <div><bdi title={r.folder?.paths[i()] || label(file)}>{r.folder?.paths[i()] || label(file)}</bdi>
              <span>{isPersonal(r, file) ? (r.folder ? '个人文件夹' : '个人文件 · 可用于计算') : '项目文件'}</span>
            </div>}</For>
          </div>
          <Show when={!busy()}>
            <div class="station-pick-line">
              <Show when={!copies().size}><small class="station-pick-hint">{started() ? '已保留选择，继续时核对进度' : '待本机确认 · 尚未上传'}</small></Show>
              <Show when={!started() && destinations().length > 1}>
                <div class="station-destination" role="group" aria-label="附件用途">
                  <For each={destinations()}>{option =>
                    <button type="button" aria-pressed={(destination() === 'auto' ? destinations()[0] : destination()) === option}
                      onClick={() => setDestination(option)}>
                      {option === 'auto' ? '按类型' : option === 'project' ? '仅存项目' : '用于计算'}
                    </button>
                  }</For>
                </div>
              </Show>
              <button type="button" onClick={close}>取消上传</button>
              <button type="button" class="station-confirm" onClick={() => confirm(r)}>
                {copies().size ? '另存并添加' : started() ? '继续上传' : '上传并添加'}
              </button>
            </div>
          </Show>
        </>}</Show>
        <Show when={library()} keyed>{page => <>
          <div class="station-pick-line"><strong>本站个人文件</strong>
            <button type="button" onClick={close}>返回</button>
          </div>
          <div class="station-pick-files">
            <For each={page.entries.filter(e => ['artifact', 'artifact_bundle'].includes(e.ref.kind))} fallback={<span>本页暂无可添加的文件</span>}>
              {e => <button type="button" disabled={!!busy()} onClick={() => { attach()?.([e], true); close(); }}>
                <bdi title={e.name}>{siteFileLabel(e.name, e.ref.kind)}</bdi><span>{e.ref.kind === 'artifact_bundle' ? '文件夹 · ' + e.count + ' 项 · ' : ''}添加</span>
              </button>}
            </For>
          </div>
          <div class="station-pick-line">
            <Show when={previous().length}><button type="button" onClick={() => {
              const trail = previous().slice(0,-1); browse(trail[trail.length - 1] || 0, trail);
            }}>上一页</button></Show>
            <Show when={page.next !== null}><button type="button" onClick={() => browse(page.next!, [...previous(), page.next!])}>下一页</button></Show>
          </div>
        </>}</Show>
        <Show when={busy()}><div class="station-pick-line"><span role="status">{busy()}<Show when={review()}> · {handoffText('uploading')}</Show></span>
          <Show when={!review() && !library()}><button type="button" onClick={close}>取消</button></Show>
        </div></Show>
        <Show when={message()}><span role="alert">{message()}</span></Show>
      </div>
    </Show>;
  }
  return { enabled, reviewFiles, pending, Panel };
}
