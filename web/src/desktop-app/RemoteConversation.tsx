import { For, Show, createEffect, createSignal, on } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import { request, target, uid, where, type View, type Workbench } from './workbench';

type Decision = { revision: number; status?: string };
type Receipt = { status: string; request_id: string };

export default function RemoteConversation(props: { hub: Workbench }) {
  const h = props.hub;
  const view = () => h.view()!;
  const detail = () => view().detail;
  const editor = () => h.editor()!;
  const [loading, setLoading] = createSignal(false);
  const locked = () => !!(editor().pending || editor().saving || editor().sending || h.navigating());
  const blocked = () => !!(locked() || detail().running || editor().conflict || !editor().model || !editor().text.trim());
  let history!: HTMLDivElement;
  let input!: HTMLTextAreaElement;

  createEffect(on(() => detail().messages[detail().messages.length-1]?.id, () => {
    if (history) queueMicrotask(() => { history.scrollTop = history.scrollHeight; });
  }));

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
        h.replace(v, { text: '', dirty: false, pending: undefined, waiting: true, hint: '消息已送达' });
      } else {
        h.replace(v, { hint: result.status === 'not_found' ? '本站尚未查到回执，原文已保留。' : '发送待核实，原文已保留。' });
      }
    } catch { if (pending()) h.replace(v, { hint: '暂时无法查回执，原文已保留。' }); }
    await h.read(v);
  }

  async function send() {
    if (blocked()) return;
    const v = view(), e = editor(), rid = uid();
    h.replace(v, { sending: rid, hint: '' });
    try {
      const result = await request<Receipt>(v.site, { action: 'send', ...target(v.detail), request_id: rid,
        message: e.text, chat_version: e.version, model: e.model,
        ...(e.text === e.base.text && e.base.revision ? { saved_draft_revision: e.base.revision } : {}) });
      if (result.status !== 'accepted' || result.request_id !== rid) throw Error();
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
    <div class="wb-history tcode-scrollbar" ref={history} role="log" aria-label="本站对话">
      <Show when={detail().before}><button class="wb-link" disabled={loading()} onClick={() => void older()}>查看更早的消息</button></Show>
      <Show when={detail().messages.length} fallback={
        <div class="wb-welcome">
          <StudioGlyph name="chat" size={26}/>
          <h2>在「<bdi>{view().project.name}</bdi>」开始对话</h2>
          <p>会话保存在<bdi>{where(view().site)}</bdi>。使用本机文件前，请先在“文件”中确认上传。</p>
        </div>
      }>
        <For each={detail().messages}>{m => <article class="wb-message" data-role={m.role}>
          <p dir="auto">{m.text}</p>
          <Show when={m.truncated}><small>内容较长，请在本站浏览器中查看全文。</small></Show>
        </article>}</For>
      </Show>
      <Show when={detail().running || editor().waiting}><p class="wb-running" role="status">本站正在回复…</p></Show>
      <Show when={!detail().running && !editor().pending && !editor().sending && detail().latest?.status === 'unknown'}>
        <p class="wb-running">上一条发送待核实，请先查阅历史。未自动重发。</p>
      </Show>
    </div>
    <div class="wb-compose-area">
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
      <div class="wb-editor">
        <textarea ref={input} rows={2} maxlength={128000} placeholder={'发消息给' + where(view().site)}
          aria-label="本站消息" value={editor().text} readOnly={locked()}
          onInput={event => h.replace(view(), { text: event.currentTarget.value, dirty: event.currentTarget.value !== editor().base.text, hint: '' })}
          onKeyDown={event => {
            if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); void send(); }
          }}
          onDrop={e => { e.preventDefault(); h.replace(view(), { hint: '请在“文件”中选择并确认上传。' }); }}
          onDragOver={e => e.preventDefault()}
          onPaste={e => { if (e.clipboardData?.files.length) { e.preventDefault(); h.replace(view(), { hint: '请在“文件”中选择并确认上传。' }); } }}
        />
        <div class="wb-composer-actions">
          <select aria-label="本站模型" disabled={locked() || !detail().models.length} value={editor().model}
            onChange={e => h.replace(view(), { model: e.currentTarget.value })}>
            <Show when={!editor().model}><option value="">{detail().models.length ? '选择模型' : '本站未配置模型'}</option></Show>
            <For each={detail().models}>{m => <option value={m.id} selected={editor().model === m.id}>{m.name}</option>}</For>
          </select>
          <span class="wb-fill"/>
          <Show when={editor().base.text}>
            <button class="wb-link" title="清除本站草稿" disabled={locked() || !!editor().conflict || editor().dirty}
              onClick={() => void save(true)}>清除</button>
          </Show>
          <button class="wb-link" disabled={locked() || !editor().dirty || !editor().text.trim() || !!editor().conflict}
            onClick={() => void save(false)}>{editor().saving ? '保存中' : editor().base.text && !editor().dirty ? '已保存' : '保存到本站'}</button>
          <button class="wb-send" aria-label="发送到本站" title={'发送到' + where(view().site)} disabled={blocked()}
            onClick={() => void send()}><svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor" stroke-linecap="round" stroke-width="1.8"><path d="M10 16V4m-5 5 5-5 5 5"/></svg></button>
        </div>
      </div>
      <p class="wb-caption" aria-live="polite">{editor().pending ? '未自动重发' : editor().hint ||
          (editor().dirty ? '草稿仅留在此窗口' : '会话保存在本站')} · 由<bdi>{where(view().site)}</bdi>处理</p>
    </div>
  </div>;
}
