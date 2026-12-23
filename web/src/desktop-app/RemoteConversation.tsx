import { For, Show, createMemo, createEffect, createSignal, on, createUniqueId, onMount, onCleanup } from 'solid-js';
import { ComposerInputCard, ComposerTextArea, ComposerAttachmentButton, ComposerSendButton } from '../components/composer/ComposerInput';
import { bindModelSlot } from '../components/composer/ExecutionSettings';
import { DraftBoxButton } from '../components/composer/LocalDrafts';
import { computeClient, handoff, handoffText, jobStatus, terminal, type Job } from '../api/compute';
import { fileSession, type Entry } from '../api/space';
import { StudioGlyph } from '../components/StudioGlyph';
import StationTranscript, { stationTurns } from './StationTranscript';
import { createStationControls } from './StationControls';
import { request, target, uid, where, type View, type Workbench } from './workbench';

type Decision = { revision: number; status?: string };
type Receipt = { status: string; request_id: string };

export default function RemoteConversation(props: { hub: Workbench; workspace: string }) {
  const h = props.hub;
  const view = () => h.view()!;
  const detail = () => view().detail;
  const editor = () => h.editor()!;
  const [loading, setLoading] = createSignal(false);
  const locked = () => !!(h.reconnecting() || uploading() || editor().pending || editor().saving || editor().sending || h.navigating());
  const blocked = () => !!(locked() || detail().running || editor().conflict || !editor().model || !editor().text.trim());
  const [uploading, setUploading] = createSignal(false);
  const [tray, setTray] = createSignal<'drafts' | 'files'>();
  const [files, setFiles] = createSignal<File[]>([]);
  const [selected, setSelected] = createSignal<Entry[]>([]);
  const [available, setAvailable] = createSignal<Entry[]>([]);
  const [pendingFiles, listPending] = createSignal(false);
  const [confirming, confirm] = createSignal(false);
  const [feedback, notify] = createSignal('');
  const box = createUniqueId(), picker = createUniqueId();
  const controller = new AbortController();
  const guide = '仅本机会话可用';
  const policy = '由当前站点管理';
  const noPredictions = { text: () => '', isGenerating: () => false, dismiss() {} };
  const availableFiles = () => h.selected()?.data?.files === true;
  const count = () => selected().length + files().length;
  const live = () => detail().running || !!editor().waiting;
  const controls = createStationControls(h, locked, count);
  const turns = createMemo(() => stationTurns(detail().messages, live()));
  let modelSlot!: HTMLDetailsElement;
  onMount(() => bindModelSlot(modelSlot));
  let choose!: HTMLInputElement;
  let history!: HTMLDivElement;
  let input!: HTMLTextAreaElement;

  let pinned = true;
  createEffect(on(() => detail().messages[detail().messages.length-1]?.id, () => {
    if (pinned && !loading()) queueMicrotask(() => { if (history) history.scrollTop = history.scrollHeight; });
  }));

  createEffect(on(h.reconnecting, paused => {
    if (paused) { setTray(); confirm(false); listing?.close(); setAvailable([]); }
  }));

  let listing: ReturnType<typeof fileSession> | undefined;
  let composing = false;
  const clearFiles = () => { setFiles([]); setSelected([]); confirm(false); setTray(); };
  onCleanup(() => { controller.abort(); listing?.close(); });
  createEffect(on(availableFiles, enabled => {
    if (!enabled) { clearFiles(); setAvailable([]); listing?.close(); }
  }));
  createEffect(on(() => editor().text, () => {
    confirm(false);
    if (input) { input.style.height = 'auto'; input.style.height = input.scrollHeight + 'px'; }
  }));
  function addFiles(items: FileList | null) {
    if (live() || !items?.length || !availableFiles() || locked()) return;
    const next = [...files(), ...Array.from(items)];
    if (next.length + selected().length > 8 || next.some(f => !f.size || f.size > 64 * 1024 ** 2)) {
      notify('最多 8 个非空文件，每个不超过 64 MB。');
      return;
    }
    if (new Set([...next, ...selected()].map(f => f.name.normalize('NFC'))).size !== next.length + selected().length) {
      notify('有同名附件，请移除重复项或重命名。');
      return;
    }
    setFiles(next); confirm(false); setTray(); notify('');
  }
  function attach(entry: Entry) {
    if (!availableFiles() || locked()) return;
    if (count() >= 8 || [...files(), ...selected()].some(f => f.name === entry.name)) {
      notify('请检查附件数量或同名文件。');
      return;
    }
    setSelected(prev => [...prev, entry]); confirm(false); setTray(); notify('');
  }
  async function browse() {
    if (locked() || !availableFiles()) return;
    if (tray() === 'files') { setTray(); return; }
    setTray('files'); confirm(false); notify(''); listPending(true);
    const original = view();
    listing?.close();
    const client = listing = fileSession(props.workspace, original.station, true);
    try {
      await client.open();
      const page = await client.list();
      if (!client.signal.aborted && h.isView(original)) {
        setAvailable(page.entries.filter(e => e.ref.kind === 'artifact'));
      }
    } catch {
      if (!client.signal.aborted) notify('本站文件列表暂不可用，请稍后再试。');
    } finally { if (!client.signal.aborted) listPending(false); }
  }
  async function selectedInputs(v: View) {
    const entries = [...selected()];
    const { signal } = controller;
    for (const file of files()) {
      signal.throwIfAborted();
      if (!h.isView(v) || !availableFiles()) throw Error();
      const body = new FormData();
      body.append('target', JSON.stringify({ site: v.station.site, binding: v.station.binding }));
      body.append('file', file, file.name.normalize('NFC'));
      const response = await fetch('/api/desktop/space/picked', {
        method: 'POST', body, signal, cache: 'no-store', redirect: 'error',
      });
      if (!response.ok) throw Error();
      const entry: Entry = await response.json();
      if (entry.name !== file.name.normalize('NFC') || entry.size !== file.size || entry.ref.kind !== 'artifact') throw Error();
      entries.push(entry);
    }
    return entries;
  }

  function adopt(stored: boolean) {
    const v = view(), draft = detail().draft;
    h.replace(v, { text: stored ? draft.text : editor().text, base: draft, version: detail().chat_version,
      dirty: !stored && draft.text !== editor().text, conflict: '', hint: '' });
  }

  async function save(clear: boolean) {
    if (locked() || editor().conflict) return;
    const v = view(), e = editor(), operation_id = uid(), text = clear ? '' : e.text;
    const identity = target(v.detail);
    h.replace(v, { saving: operation_id, hint: '' });
    try {
      let result: Decision;
      try {
        result = await request<Decision>(v.site, { action: clear ? 'clear' : 'save', ...identity, operation_id,
          draft_id: e.base.draft_id, revision: e.base.revision, ...(clear ? {} : { text }) });
      } catch {
        result = await request<Decision>(v.site, { action: 'decision', ...identity, operation_id });
        if (result.status !== 'saved') throw Error();
      }
      if (h.editOf(v)?.saving !== operation_id || result.revision !== e.base.revision + 1) return;
      h.replace(v, { text, dirty: false, base: { ...e.base, revision: result.revision, text },
        hint: clear ? '本站草稿已清除' : '草稿已保存到本站' });
    } catch {
      h.replace(v, { hint: '保存未确认，已保留原文。请刷新核对。' });
    } finally {
      h.replace(v, { saving: undefined });
      await h.read(v);
    }
  }

  async function check(v: View, rid: string) {
    const pending = () => h.editOf(v)?.pending === rid;
    try {
      const result = await request<Receipt>(v.site, { action: 'receipt', ...target(v.detail), operation_id: rid });
      if (!pending()) return;
      if (result.status === 'accepted') {
        if (h.isView(v)) clearFiles();
        h.replace(v, { text: '', dirty: false, pending: undefined, waiting: true, hint: '消息已送达' });
      } else {
        h.replace(v, { hint: result.status === 'not_found' ? '本站尚未查到回执，原文已保留。' : '发送待核实，原文已保留。' });
      }
    } catch { if (pending()) h.replace(v, { hint: '暂时无法查回执，原文已保留。' }); }
    await h.read(v);
  }

  async function send() {
    if (live()) { controls.stage(); return; }
    if (blocked()) return;
    const v = view(), e = editor(), rid = uid();
    if (count() && !availableFiles()) return;
    if (files().length && !confirming()) { setTray(); confirm(true); return; }
    setTray(); confirm(false); notify('');
    let entries: Entry[] = [];
    if (count()) {
      setUploading(true);
      try {
        entries = await selectedInputs(v);
        if (!h.isView(v) || h.reconnecting() || controller.signal.aborted || !availableFiles() || e.version !== editor().version
            || e.text !== editor().text || e.model !== editor().model || editor().conflict || detail().running) {
          notify('会话已变化，请核对本站文件和原稿。');
          return;
        }
      } catch {
        notify('请核对本站文件，消息尚未发送。');
        return;
      } finally { setUploading(false); }
    }
    h.replace(v, { sending: rid, hint: '' });
    try {
      const result = await request<Receipt>(v.site, { action: 'send', ...target(v.detail), request_id: rid,
        message: e.text, chat_version: e.version, model: e.model,
        ...(entries.length ? { attachments: entries.map(item => item.ref) } : {}),
        ...(e.text === e.base.text && e.base.revision ? { saved_draft_revision: e.base.revision } : {}) });
      if (result.status !== 'accepted' || result.request_id !== rid) throw Error();
      if (h.isView(v)) clearFiles();
      h.replace(v, { text: '', dirty: false, waiting: true, hint: '消息已送达' });
    } catch (error) {
      if ((error as { status?: number })?.status === 409) {
        h.replace(v, { conflict: '会话或草稿已变化，请核对后继续。' });
      } else {
        h.replace(v, { pending: rid, hint: '正在核对发送结果…' });
        await check(v, rid);
      }
    } finally {
      h.replace(v, { sending: undefined });
      await h.read(v);
      if (h.isView(v)) { void h.refresh(v.site.id, true); input?.focus(); }
    }
  }

  async function older() {
    setLoading(true);
    const top = history.scrollTop, height = history.scrollHeight;
    try {
      await h.read(view(), true);
      history.scrollTop = top + (history.scrollHeight - height);
    } finally { setLoading(false); }
  }

  return <div class="wb-conversation">
    <div class="wb-history tcode-scrollbar" ref={history} role="log" aria-label="本站对话"
      onScroll={() => { pinned = history.scrollHeight - history.clientHeight - history.scrollTop < 72; }}>
      <Show when={detail().before}><button class="wb-link" disabled={loading()} onClick={() => void older()}>查看更早的消息</button></Show>
      <Show when={detail().messages.length} fallback={
        <div class="wb-welcome">
          <StudioGlyph name="chat" size={26}/>
          <h2>在「<bdi>{view().project.name}</bdi>」开始对话</h2>
          <p>会话保存在<bdi>{where(view().site)}</bdi>。附件可从本机或本站选择。</p>
        </div>
      }>
        <StationTranscript hub={h} turns={turns()} messages={detail().messages}/>
      </Show>
      <Show keyed when={h.selected()?.data?.compute && detail().job}>{id =>
        <StationProgress hub={h} view={view()} workspace={props.workspace} id={id}/>
      }</Show>
      <Show when={live() && !h.reconnecting()}>
        <div class="chat-running-dock wb-running" role="status">
          <div class="chat-running-card mx-auto flex max-w-6xl items-center gap-2">
            <span class="wb-active-dot"/>{editor().stopping ? '正在停止当前回合' : '正在运行'}
          </div>
        </div>
      </Show>
      <Show when={!detail().running && !editor().pending && !editor().sending && detail().latest?.status === 'unknown'}>
        <p class="wb-running">上一条发送待核实，请先查阅历史。未自动重发。</p>
      </Show>
    </div>
    <div class="wb-compose-area" data-composer data-running={live()}
      onKeyDown={e => { if (e.key === 'Escape') { confirm(false); setTray(); notify(''); } }}
      onDrop={e => { e.preventDefault(); if (availableFiles()) addFiles(e.dataTransfer?.files || null); }}
      onDragOver={e => e.preventDefault()}
      onPaste={e => { if (e.clipboardData?.files.length) { e.preventDefault(); addFiles(e.clipboardData.files); } }}>
      <form onSubmit={e => { e.preventDefault(); void send(); }}>

      <controls.Staged/>
      <Show when={editor().conflict}>
        <div class="wb-feedback" role="alert">{editor().conflict}
          <button type="button" onClick={() => adopt(false)}>继续编辑原文</button>
          <button type="button" onClick={() => adopt(true)}>使用本站草稿</button>
        </div>
      </Show>
      <Show when={editor().pending}>{id =>
        <div class="wb-feedback" role="status">{editor().hint}
          <button type="button" onClick={() => void check(view(), id())}>查原回执</button>
          <button type="button" onClick={() => h.replace(view(), { pending: undefined, hint: '已解除暂停，请核对历史再发送。' })}>保留原文并编辑</button>
        </div>}
      </Show>
      <Show when={tray() === 'drafts'}>
        <section id={box} class="wb-popover" aria-label="草稿箱">
          <div class="wb-row">
            <strong>本会话草稿</strong><span class="wb-fill"/>
            <Show when={editor().base.text}>
              <button class="wb-link" type="button" disabled={locked() || editor().dirty || !!editor().conflict}
                onClick={() => void save(true)}>清除</button>
            </Show>
            <button class="wb-link" type="button" disabled={locked() || !editor().dirty || !editor().text.trim() || !!editor().conflict}
              onClick={() => void save(false)}>{editor().saving ? '保存中' : editor().base.text && !editor().dirty ? '已保存' : '保存到本站'}</button>
            <button type="button" class="wb-icon" aria-label="收起草稿箱" onClick={() => setTray()}><StudioGlyph name="close" size={14}/></button>
          </div>
          <Show when={editor().base.text} fallback={<small>只保存文字，附件需重新选择。</small>}>
            <p dir="auto">{editor().base.text}</p>
            <button type="button" class="wb-link" disabled={locked() || !!editor().conflict ||
              (editor().dirty && !!editor().text.trim())} onClick={() => { adopt(true); setTray(); input.focus(); }}>复制到输入框</button>
          </Show>
        </section>
      </Show>
      <input type="file" hidden multiple ref={choose} aria-label="选择本机附件" disabled={!availableFiles() || locked()}
        onChange={e => { addFiles(e.currentTarget.files); e.currentTarget.value = ''; }}/>
      <Show when={tray() === 'files'}>
        <section class="wb-popover" id={picker} aria-label="添加附件">
          <div class="wb-row"><button type="button" class="wb-link" disabled={locked()}
            onClick={() => choose.click()}><StudioGlyph name="upload" size={16}/>选择本机文件</button>
            <small>发送前确认上传</small><span class="wb-fill"/>
            <button class="wb-icon" type="button" aria-label="关闭附件" onClick={() => setTray()}><StudioGlyph name="close" size={14}/></button>
          </div>
          <small>{pendingFiles() ? '正在读取本站文件…' : '本站文件'}</small>
          <div class="wb-file-list tcode-scrollbar">
            <For each={available()} fallback={<Show when={!pendingFiles()}><small>暂无可选文件</small></Show>}>{file =>
              <button type="button" class="wb-link" title={file.name} onClick={() => attach(file)}>
                <StudioGlyph name="file" size={14}/><bdi>{file.name}</bdi>
              </button>
            }</For>
          </div>
        </section>
      </Show>
      <Show when={count()}>
        <div class="wb-chips tcode-scrollbar">
          <For each={[...selected(), ...files()]}>{file =>
            <button type="button" title={'移除 ' + file.name} class="wb-link" disabled={locked()} onClick={() => {
              confirm(false); setSelected(rows => rows.filter(f => f !== file)); setFiles(rows => rows.filter(f => f !== file));
            }}><StudioGlyph name="file" size={14}/><bdi>{file.name}</bdi>
              <small>{'ref' in file ? '本站' : '待上传'}</small><StudioGlyph name="close" size={12}/></button>
          }</For>
        </div>
      </Show>
      <Show when={confirming()}>
        <div class="wb-review wb-row" role="group" aria-label="确认上传">
          <span>将 {files().length} 个文件上传到 <bdi>{where(view().site)}</bdi>？</span>
          <span class="wb-fill"/>
          <button type="button" class="wb-link" onClick={() => confirm(false)}>取消</button>
          <button type="button" class="wb-confirm" disabled={blocked()} onClick={() => void send()}>上传并发送</button>
        </div>
      </Show>
      <Show when={!editor().pending && (feedback() || editor().hint || uploading())}>
        <div class="wb-caption" role="status">{uploading() ? '正在上传，请保持电脑运行' : feedback() || editor().hint}</div>
      </Show>
      <ComposerInputCard>
        <div class="relative">
          <ComposerTextArea label="本站消息" placeholder={live() ? '输入补充内容，回车暂存…' : '发消息给' + where(view().site)}
            ref={element => { input = element; }} value={editor().text} readOnly={locked()} maxLength={128000}
            onComposition={active => { composing = active; }} prediction={noPredictions} onAccept={() => {}}
            onInput={event => {
              const text = event.currentTarget.value;
              h.replace(view(), {text, dirty: text !== editor().base.text, hint: ''}); notify('');
            }}
            onKeyDown={event => {
              if (event.key !== 'Enter' || event.shiftKey || event.isComposing || composing || event.keyCode === 229) return;
              event.preventDefault();
              if (!event.repeat && !confirming()) void send();
            }}/>
        </div>
        <div class="composer-config-row">
          <div class="wb-config-left">
            <button type="button" aria-disabled="true" data-hint="本站会话暂未开放目标模式" aria-description="本站会话暂未开放目标模式">
              目标模式<span class="wb-switch" aria-hidden="true"/>
            </button>
            <button type="button" aria-disabled="true" data-hint="由当前站点管理目标设置" aria-description={policy}>设置</button>
            <button type="button" aria-disabled="true" data-hint={guide} aria-description={guide}>指南</button>
          </div>
          <div class="composer-execution-settings">
            <div class="composer-execution-controls">
              <details class="composer-model-slot" ref={modelSlot}>
                <summary aria-label="展开模型选择">模型</summary>
                <div class="composer-model-fields">
                  <select aria-label="本站模型" disabled={live() || locked() || !detail().models.length} value={editor().model}
                    title={detail().models.find(m => m.id === editor().model)?.name || '本站模型'}
                    class="select select-sm h-8 w-[190px] min-w-0 shrink px-2 text-[11px] sm:w-[220px]"
                    onChange={e => { confirm(false); h.replace(view(), { model: e.currentTarget.value }); }}>
                    <Show when={!editor().model}><option value="">{detail().models.length ? '选择模型' : '本站未配置模型'}</option></Show>
                    <For each={detail().models}>{m => <option value={m.id} selected={editor().model === m.id}>{m.name}</option>}</For>
                  </select>
                </div>
              </details>
              <button type="button" class="wb-config" aria-disabled="true" data-hint={policy} aria-description={policy}>配置</button>
            </div>
          </div>
        </div>
        <div class="composer-toolbar">
          <div class="composer-tools-left">
            <ComposerAttachmentButton open={tray() === 'files'} controls={picker} onClick={() => void browse()}
              disabled={live() || locked() || !availableFiles()} label={live() ? '本轮追加只支持文字' : availableFiles() ? '添加附件' : '本站未提供文件服务'}/>
            <DraftBoxButton id={box} open={tray() === 'drafts'} count={editor().base.text ? 1 : 0}
              toggle={() => { setTray(v => v === 'drafts' ? undefined : 'drafts'); confirm(false); }}/>
            <button type="button" aria-disabled="true" class="wb-sketch" aria-label="绘制草图" aria-description={guide} data-hint={guide}>
              <svg width="19" height="19" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M3 17Q14 -3 10 11T16 11T21 15"/></svg>
            </button>
            <span class="composer-key-hint">{live() ? "回车暂存" : "回车发送"}</span><span class="composer-inline-hint">Shift+回车换行</span>
          </div>
          <div class="composer-tools-right">
            <button type="button" class="wb-policy" aria-label="权限模式" aria-disabled="true"
              data-hint="本站权限独立于本机的完全访问" aria-description="本站权限独立于本机的完全访问">本站权限</button>
            <Show when={live()} fallback={<ComposerSendButton disabled={blocked() || confirming()} sending={!!editor().sending}/>}>
              <controls.Actions/>
            </Show>
          </div>
        </div>
      </ComposerInputCard>
      </form>
    </div>
  </div>;
}

function StationProgress(props: { hub: Workbench; view: View; workspace: string; id: string }) {
  const v = props.view;
  const client = computeClient(v.station, true, props.workspace, v.detail.session_id);
  const [job, update] = createSignal<Job>();
  const [seen, mark] = createSignal(0);
  const [now, tick] = createSignal(Date.now());
  const status = () => seen() && now() >= seen() && now() - seen() <= 9000;
  const hint = () => handoffText(handoff(job(), { stale: !status() }, now()));
  onMount(() => {
    let active = false;
    async function poll() {
      if (active || client.signal.aborted || props.hub.reconnecting()) return;
      active = true;
      try {
        const row = await client.request(props.id);
        if (!client.signal.aborted && props.hub.isView(v)) {
          update(row); const at = Date.now(); mark(at); tick(at);
        }
      } catch { mark(0); }
      finally { active = false; }
    }
    void poll();
    const timer = window.setInterval(() => {
      tick(Date.now());
      if (!job() || !terminal(job()!) || job()?.publication_state === 'pending') void poll();
    }, 2000);
    onCleanup(() => { clearInterval(timer); client.close(); });
  });
  return <button type="button" class="wb-progress" aria-label="查看本站任务进度"
    onClick={() => { if (props.hub.isView(v)) props.hub.setPanel('jobs'); }}>
    <StudioGlyph name="jobs" size={17}/>
    <span><strong><bdi>{job()?.target_label || '本站计算'}</bdi></strong>
      <span role="status">{job() && (status() || terminal(job()!)) ? jobStatus(job()!) : '核实中'}</span>
      <Show when={job() && hint()}><small>{hint()}</small></Show>
    </span>
    <StudioGlyph name="next" size={14}/>
  </button>;
}
