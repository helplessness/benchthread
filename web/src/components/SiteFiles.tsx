import { For, Show, createEffect, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import { fileSession, networkFailure, type Entry, type Page, type Receipt, type Selection,
  type Space, type Station, type Ticket } from '../api/space';
import { accessLost, watchSiteView } from '../api/viewAccess';
import { installedOwner, tellShell } from '../siteSession';
import { StudioGlyph } from './StudioGlyph';
import { isStructurePath } from '../structure/files';
import { decodeSiteText, memberPreviewLabel } from '../api/sitePreview';
import SitePdfPreview from './SitePdfPreview';
import { noteResultSaved, openFileView, sameSiteObject, siteFileLabel } from '../api/computeFiles';
import StructurePreview from './StructurePreview';
import FilePageBar, { directoryParams, filePage, manifestPage } from './FilePageBar';
import './SiteFiles.css';

type Panel = {
  workspace: string; desktop: boolean; sites: Station[]; leave: () => void;
  returnToChat?: boolean; fromJob?: boolean; result?: Entry['ref']; executionId?: string;
};
type Item = { path: string; name: string; type: 'directory' | 'file'; size?: number };
type Review = Selection & { size: number; source: string; blob?: File; item?: Receipt };

const size = (n: number) => n < 1024 ? n + ' B' : n < 1048576
  ? +(n / 1024).toFixed(1) + ' KiB' : +(n / 1048576).toFixed(1) + ' MiB';
const fileName = (path: string) => path.split('/').pop()!;
const actionName = { upload: '上传', save: '保存到本机', delete: '删除' };

export default function SiteFiles(props: Panel) {
  const [id, select] = createSignal(props.sites.length === 1 ? props.sites[0].site : undefined);
  const [cycle, restart] = createSignal(0);
  const current = createMemo(() => {
    const station = props.sites.find(s => s.site === id());
    return station && { station, cycle: cycle() };
  });
  return (
    <section class="site-files" aria-label="个人文件">
      <header class="sf-line">
        <button type="button" class="bench-action sf-back" onClick={props.leave}>
          <StudioGlyph name="next" size={14}/>{props.fromJob ? '返回任务' : props.returnToChat ? '返回会话' : '工作区文件'}
        </button>
        <strong>个人文件</strong>
        <Show when={props.sites.length > 1}>
          <select aria-label="选择文件站点" value={id() ?? ''} onChange={e => { select(e.currentTarget.value); restart(0); }}>
            <option disabled value="">选择站点</option>
            <For each={props.sites}>{s => <option value={s.site}>{s.label}{props.sites.some(o => o.site !== s.site && o.label === s.label) ? ' · ' + new URL(s.origin).host : ''}</option>}</For>
          </select>
        </Show>
      </header>
      <Show keyed when={current()} fallback={<p class="sf-note">选择站点后查看该账号的文件。</p>}>
        {item => <SpaceBrowser station={item.station} desktop={props.desktop} workspace={props.workspace}
          multiple={props.sites.length > 1} result={props.result} executionId={props.executionId}
          stopped={item.cycle > 0} stop={() => restart(n => n + 1)} />}
      </Show>
    </section>
  );
}

function SpaceBrowser(props: Pick<Panel, 'workspace' | 'desktop' | 'result' | 'executionId'> & { station: Station; multiple: boolean; stopped: boolean; stop: () => void }) {
  const station = props.station;
  const client = fileSession(props.workspace, station, props.desktop);
  const [space, setSpace] = createSignal<Space>();
  const [page, setPage] = createSignal<Page & { offset?: number }>();
  const [bundle, setBundle] = createSignal<Receipt>();
  const [memberOffset, setMemberOffset] = createSignal(0);
  const members = createMemo(() => manifestPage(bundle()?.manifest.files || [], memberOffset()));
  const [requested, setRequested] = createSignal(props.stopped ? undefined : props.result);
  const [folder, setFolder] = createSignal<ReturnType<typeof filePage<Item>> & {
    path: string; root_labels?: Record<string, string>;
  }>();
  const [review, setReview] = createSignal<Review>();
  const [preview, setPreview] = createSignal<{path: string; text: string; pdf?: Blob; sha256: string; ref: Entry['ref']}>();
  const [ticket, setTicket] = createSignal<Ticket>();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const [sending, setSending] = createSignal(false);
  const [sent, setSent] = createSignal(0);
  let fileInput!: HTMLInputElement;
  let panel!: HTMLDivElement;
  const allowed = (action: string) => !!space()?.actions.includes(action);
  const roots = () => space()?.roots || [];
  const saveLabel = props.desktop ? '保存到本机' : '下载';
  const namedRoot = (path: string) => path.replace(/^@roots\/([^/]+)/,
    (_, key) => folder()?.root_labels?.[key] || '项目文件夹');

  function discard() {
    const token = ticket()?.ticket;
    setTicket();
    if (token) void client.cancel(token).catch(() => {});
  }
  onCleanup(() => { discard(); client.close(); });
  createEffect(() => {
    const ref = preview()?.ref ?? review()?.ref ?? bundle()?.ref;
    if (props.desktop || !ref || busy()) return;
    onCleanup(watchSiteView(signal => client.visible(ref, signal), () => {
      back();
      setPreview();
      setBundle();
      setPage();
      setError(accessLost);
    }));
  });
  async function run(task: () => Promise<void>) {
    if (busy()) return;
    setBusy(true);
    setNotice('');
    setError('');
    try {
      await task();
    } catch (e) {
      if (client.signal.aborted) return;
      const msg = e instanceof Error && /[\u4e00-\u9fff]/.test(e.message)
        ? e.message : '连接中断，刷新后可重试';
      if (networkFailure(e) && !bundle() && !page() && !review()) {
        setError(requested() ? '暂时无法读取这项结果，请检查连接后重试。' : '暂时无法读取文件列表，请检查连接后重试。');
      } else setError(msg);
    } finally { setBusy(false); setSending(false); }
  }
  async function refresh() {
    setPage();
    setSpace();
    setBundle();
    const view = await openFileView(client, requested());
    setSpace(view.space);
    setPage(view.page);
    setMemberOffset(0);
    setBundle(view.bundle);
  }
  onMount(() => void run(async () => {
    await refresh();
    if (props.stopped) setNotice('已请求停止，请核对文件。未完成的上传可重新选择原文件继续。');
  }));

  function back() {
    discard();
    setReview();
    setError('');
    setNotice('');
    setSent(0);
  }
  async function browse(path = '', offset = 0, prefix = '') {
    const params = directoryParams(path, offset, prefix);
    params.set('workspace_id', props.workspace);
    const res = await fetch('/api/files?' + params, { signal: client.signal });
    if (!res.ok) throw Error('本机目录暂不可用，请重新选择');
    const data = await res.json();
    const visible = data.items.filter((i: Item) => !i.name.startsWith('.'));
    setFolder({ path, root_labels: data.root_labels, ...filePage<Item>(visible, offset, prefix, data.next_offset) });
    panel.scrollTop = 0;
  }
  const exceedsLimit = (choice: Review) => choice.action !== 'delete'
    && choice.size > Math.min(space()?.limit ?? 0, 64 * 1024**2);
  async function prepare(choice: Review) {
    discard();
    setSent(0);
    setReview(choice);
    panel.scrollTop = 0;
    if (exceedsLimit(choice)) {
      throw Error('单个文件最大 ' + size(Math.min(space()!.limit, 64 * 1024**2)) + '，请选择较小的文件');
    }
    if (props.desktop) {
      const { source, size: _, blob, item, ...selection } = choice;
      const next = await client.choose(selection);
      if (client.signal.aborted) { void client.cancel(next.ticket).catch(() => {}); return; }
      setTicket(next);
      setReview({ ...choice, size: next.size, label: next.label });
    }
  }
  function change(patch: Partial<Review>) {
    discard();
    setError('');
    const changed = { ...review()!, ...patch };
    if (exceedsLimit(changed)) setError('文件超过单文件限制，请重新选择');
    setReview(changed);
  }
  // Use the selected station version and member, never a workspace path or a filename search.
  const previewLabel = (name: string, bytes: number) =>
    !props.desktop && allowed('read') ? memberPreviewLabel(name, bytes) : '';
  async function showPreview(entry: Entry, index = 0) {
    const expected = bundle()?.manifest.files[index]?.relative_path ?? entry.name;
    const info = await client.info(entry.ref);
    const item = info.manifest.files[index];
    if (!item || item.relative_path !== expected || !sameSiteObject(info.ref, entry.ref) ||
        !previewLabel(item.relative_path, item.size)) throw new Error('文件已变化，请刷新后重新选择。');
    const bytes = await client.readBlob(info, index, () => {});
    const pdf = /\.pdf$/i.test(expected) ? bytes : undefined;
    const text = pdf ? '' : await decodeSiteText(bytes);
    if (text === undefined) throw new Error('文件不是 UTF-8 文本，请下载后查看。');
    client.signal.throwIfAborted();
    setPreview({path: expected, text, pdf, sha256: item.sha256, ref: info.ref});
    panel.scrollTop = 0;
  }
  async function pick(entry: Entry, index = 0, remove = false) {
    const info = bundle() || await client.info(entry.ref);
    if (remove) {
      await prepare({ action: 'delete', ref: info.ref, source: info.name, label: info.name, size: info.size });
    } else if (info.ref.kind === 'artifact_bundle' && !bundle()) {
      setMemberOffset(0);
      setBundle(info);
      panel.scrollTop = 0;
    } else {
      const item = info.manifest.files[index];
      await prepare({ action: 'save', ref: info.ref, member: index, item: info,
        root: roots()[0]?.id, source: item.relative_path, label: fileName(item.relative_path), size: item.size });
    }
  }
  async function confirm(choice: Review) {
    let reused = false;
    if (props.desktop) {
      const token = ticket()?.ticket;
      if (!token) return prepare(choice);
      setSending(true);
      const timer = window.setInterval(() => void client.progress(token).then(result => {
        if (ticket()?.ticket === token) setSent(result.transferred);
      }).catch(() => {}), 700);
      try {
        const result = await client.confirm(token);
        client.signal.throwIfAborted();
        if (choice.action === 'save' && choice.item && choice.member != null) {
          reused = !!result.reused;
          noteResultSaved(station, choice.item, choice.member, result);
        }
      } finally {
        clearInterval(timer);
        setTicket();
      }
    } else if (choice.action === 'upload') {
      setSending(true);
      await client.upload(choice.blob!, choice.label, setSent);
    } else if (choice.action === 'save') {
      setSending(true);
      const job = props.executionId, version = choice.item!.ref.version;
      await client.download(choice.item!, choice.member!, setSent, url => {
        if (installedOwner && job && version && version === props.result?.version && job === props.executionId)
          tellShell({ kind: 'job-download', job, version, member: choice.member, url });
      });
    } else await client.remove(choice.ref!);
    setSending(false);
    back();
    setFolder();
    const status = choice.action === 'upload' ? '已上传' : choice.action === 'delete' ? '已从本站删除'
      : reused ? '已核对本机副本，无需下载' : props.desktop ? '已保存到本机' : installedOwner ? '已打开保存窗口' : '已交给浏览器下载';
    setNotice(status + ' · ' + choice.label);
    if (choice.action === 'save' && bundle() && props.desktop) {
      setBundle(await client.info(choice.ref!));
    }
    if (choice.action !== 'save') {
      setBundle();
      setPage();
      setPage(await client.list());
    }
  }
  const canSave = () => allowed('read') && (!props.desktop || roots().length > 0);
  const confirmText = (choice: Review) => choice.action === 'save' ? saveLabel : actionName[choice.action];
  const start = (task: () => Promise<void>) => { void run(task); };

  return (
    <>
      <div class="sf-owner">
        <div class="sf-line">
          <StudioGlyph name="cloud" size={16}/>
          <Show when={!props.multiple}><strong>{station.label}</strong></Show>
          <span>{station.account} · {station.tenant}</span>
        </div>
        <small>{station.origin}{space() && space()!.service_id !== station.tenant ? ' · ' + space()!.service_id : ''}</small>
      </div>
      <div class="sf-body" ref={panel} aria-busy={busy()}>
        <Show when={notice()}><p role="status" class="sf-notice">{notice()}</p></Show>
        <Show when={error()}><p role="alert" class="sf-error">{error()}</p></Show>
        <Show keyed when={preview()}>{file => <>
          <div class="sf-line sf-tools">
            <button class="bench-action" onClick={() => setPreview()}>返回清单</button>
            <strong>{file.path}</strong>
          </div>
          <Show when={file.pdf} keyed fallback={
            <Show when={isStructurePath(file.path)} fallback={<pre class="sf-report" tabIndex={0}>{file.text}</pre>}>
              <div class="sf-structure"><StructurePreview {...file}/></div>
            </Show>
          }>{pdf => <SitePdfPreview file={pdf}/>}</Show>
        </>}</Show>
        <Show when={!preview() && busy() && !review()}><span role="status" class="sf-note">正在读取…</span></Show>
        <Show when={!preview()}>
        <Show when={review()} fallback={
          <Show when={folder()} fallback={
            <Show when={bundle()} fallback={
              <Show when={!requested()} fallback={
                <Show when={!busy()}>
                  <button type="button" class="bench-action" onClick={() => start(refresh)}>重新读取结果</button>
                </Show>
              }>
                <div class="sf-line sf-tools">
                  <span>{page() ? (page()!.entries.length ? '仅显示清单，按需下载' : '仅自己可见') : busy() ? '正在连接…' : ''}</span>
                  <Show when={allowed('reserve')}>
                    <input ref={fileInput} type="file" hidden aria-label="选择个人文件" onChange={e => {
                      const file = e.currentTarget.files?.[0];
                      e.currentTarget.value = '';
                      if (file) start(() => prepare({ action: 'upload', blob: file, source: file.name,
                        label: file.name.normalize('NFC'), size: file.size }));
                    }}/>
                    <button type="button" class="bench-action bench-primary" disabled={busy()}
                      onClick={() => props.desktop ? start(() => browse()) : fileInput.click()}>
                      <StudioGlyph name="upload" size={15}/>{props.desktop ? '上传项目文件' : '上传'}
                    </button>
                  </Show>
                  <button type="button" aria-label="刷新个人文件" class="bench-action" disabled={busy()}
                    onClick={() => start(refresh)}><StudioGlyph name="refresh" size={15}/>{error() && !page() ? '重新加载列表' : ''}</button>
                </div>
                <Show when={page()}>{current =>
                  <FilePageBar label="个人文件分页" busy={busy()} offset={current().offset ?? 0}
                    next={current().next} count={current().entries.length} change={offset => start(async () => {
                      const result = await client.list(offset);
                      setPage({ ...result, offset });
                      panel.scrollTop = 0;
                    })}/>
                }</Show>
                <Show when={page() && !page()!.entries.length}>
                  <p class="sf-note">{page()?.offset || page()?.next ? '本页没有可见文件' : '暂无个人文件'}</p>
                </Show>
                <For each={page()?.entries}>{entry =>
                  <div class="sf-row">
                    <div class="sf-name"><bdi title={entry.name}>{siteFileLabel(entry.name, entry.ref.kind)}</bdi>
                      <small>{size(entry.size)}{entry.ref.kind === 'artifact_bundle' ? ' · ' + entry.count + ' 项' : ''}</small>
                    </div>
                    <Show when={entry.ref.kind === 'artifact' && previewLabel(entry.name, entry.size)}>
                      <button class="bench-action" disabled={busy()} onClick={() => start(() => showPreview(entry))}>{previewLabel(entry.name, entry.size)}</button>
                    </Show>
                    <Show when={entry.ref.kind === 'artifact_bundle' || canSave()} fallback={<small>仅清单</small>}>
                      <button class="bench-action" disabled={busy()} onClick={() => start(() => pick(entry))}>
                        {entry.ref.kind === 'artifact_bundle' ? '查看清单' : saveLabel}
                      </button>
                    </Show>
                    <Show when={allowed('delete')}>
                      <button class="sf-quiet" disabled={busy()} onClick={() => start(() => pick(entry, 0, true))}>删除</button>
                    </Show>
                  </div>
                }</For>
              </Show>
            }>{info => <>
              <div class="sf-line sf-tools"><button type="button" class="bench-action" disabled={busy()} onClick={() => {
                if (!requested()) return setBundle();
                // The result already has a verified binding. Only read its
                // directory when the user explicitly leaves the manifest.
                start(async () => {
                  setBundle();
                  setRequested(undefined);
                  setPage(await client.list());
                });
              }}>{requested() ? '全部文件' : '返回'}</button>
                <strong title={info().name}>{siteFileLabel(info().name, info().ref.kind)}</strong><small>{info().count} 项</small>
              </div>
              <FilePageBar label="文件清单分页" busy={busy()} offset={memberOffset()} next={members().next}
                count={members().items.length} change={offset => { setMemberOffset(offset); panel.scrollTop = 0; }}/>
              <For each={members().items}>{({ file, member }) =>
                <div class="sf-row">
                  <div class="sf-name">{file.relative_path}
                    <small>{size(file.size)}{info().copies?.[member] === 'delivered' ? ' · 已保存过'
                      : info().copies?.[member] === 'interrupted' ? ' · 上次未完成' : ''}</small>
                  </div>
                  <Show when={previewLabel(file.relative_path, file.size)}>
                    <button class="bench-action" disabled={busy()} onClick={() => start(() => showPreview(info(), member))}>{previewLabel(file.relative_path, file.size)}</button>
                  </Show>
                  <Show when={canSave()} fallback={<small>仅清单</small>}>
                    <button class="bench-action" disabled={busy()} onClick={() => start(() => pick(info(), member))}>{saveLabel}</button>
                  </Show>
                </div>
              }</For>
            </>}</Show>
          }>{local => <>
            <div class="sf-line sf-tools">
              <button class="bench-action" disabled={busy()} onClick={() => { setFolder(); setError(''); }}>取消</button>
              <Show when={local().path}><button class="sf-quiet" disabled={busy()} onClick={() => start(() => {
                const parent = local().path.split('/').slice(0, -1).join('/');
                return browse(parent === '@roots' ? '' : parent);
              })}>上一级</button></Show>
              <strong>本机 · {namedRoot(local().path) || props.workspace}</strong>
            </div>
            <FilePageBar label="本机文件分页" busy={busy()} offset={local().offset} next={local().next}
              count={local().items.length} prefix={local().prefix}
              change={(offset, prefix) => start(() => browse(local().path, offset, prefix))}/>
            <Show when={!local().items.length}><p class="sf-note">
              {local().offset ? '本页没有可选文件' : local().prefix ? '没有匹配的文件或目录' : '这个目录里没有可选文件'}
            </p></Show>
            <For each={local().items}>{item =>
              <button class="sf-row sf-pick" disabled={busy()} onClick={() => start(() => item.type === 'directory'
                ? browse(item.path) : prepare({ action: 'upload', file: item.path, label: item.name.normalize('NFC'),
                  source: namedRoot(item.path), size: item.size ?? 0 }))}>
                <div class="sf-name">{item.name}</div>
                {item.type === 'directory' ? <StudioGlyph name="next" size={14}/> : <small>{size(item.size || 0)}</small>}
              </button>
            }</For>
          </>}</Show>
        }>{choice =>
          <div class="sf-review">
            <strong>{choice().action === 'upload' ? '上传到本站个人文件' :
              choice().action === 'delete' ? '从本站删除此项？' : props.desktop ? '保存到本机项目' : '下载到此设备'}</strong>
            <p>{choice().source}</p>
            <small>{choice().size.toLocaleString()} 字节 · {choice().action === 'delete'
              ? '本机副本会保留' : ticket()?.reuse ? '本机已有相同版本，无需下载' : '预计传输 ' + size(choice().size) + (choice().action === 'upload' ? '，用于个人存储' : '')}</small>
            <Show when={props.desktop && choice().action === 'save'}>
              <label>保存位置
                <select disabled={busy()} value={choice().root} onChange={e => change({ root: e.currentTarget.value })}>
                  <For each={roots()}>{r => <option value={r.id}>{r.label}</option>}</For>
                </select>
              </label>
            </Show>
            <Show when={choice().action === 'upload' || (props.desktop && choice().action === 'save')}>
              <label>保存名称<input value={choice().label} maxlength="255" disabled={busy()}
                onInput={e => change({ label: e.currentTarget.value })}/></label>
            </Show>
            <div class="sf-line">
              <Show when={sending() && choice().action !== 'delete'}>
                <progress max={choice().size || 1} value={sent()} aria-label="传输进度"/>
              </Show>
              <button class="bench-action" disabled={busy() && !sending()} onClick={() => sending() ? props.stop() : back()}>
                {sending() ? '停止传输' : '取消'}
              </button>
              <button class="bench-action" classList={{ 'bench-primary': choice().action !== 'delete', 'sf-danger': choice().action === 'delete' }}
                disabled={busy() || exceedsLimit(choice()) || !choice().label.trim()} onClick={() => start(() => confirm(choice()))}>
                {busy() ? '处理中…' : props.desktop && !ticket() ? '核对文件' : ticket()?.reuse ? '使用本机副本' : '确认' + confirmText(choice())}
              </button>
            </div>
          </div>
        }</Show>
        </Show>
      </div>
    </>
  );
}
