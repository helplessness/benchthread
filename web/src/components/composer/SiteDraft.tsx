import { Show, createEffect, createMemo, createSignal, on, onCleanup, onMount } from 'solid-js';
import { namedSite, siteScope } from '../../siteSession';

type Snapshot = { revision: number; draft_id: string; text: string };
type Reference = { session_id: string; workspace_id: string; generation: number };
type Response = Snapshot & { operation?: string; current?: number; status?: string };

// Drafts are opt-in, plain text only. None of this state goes into the shared
// browser profile, chat history, or the agent's model context.
export function createSiteDraft(ref: () => Reference, text: () => string, write: (value: string) => void) {
  const context = createMemo(() => {
    if (!namedSite || !siteScope()) return '';
    const item = ref();
    return item.session_id && item.workspace_id && Number.isSafeInteger(item.generation) && item.generation > 0
      ? JSON.stringify([siteScope(), item]) : '';
  });
  let epoch = 0;
  let reading: AbortController | undefined;
  let lastRead = -Infinity;
  const [saved, setSaved] = createSignal<Snapshot>();
  const [busy, setBusy] = createSignal(false);
  const [hint, setHint] = createSignal('');
  const [conflict, setConflict] = createSignal(false);
  const matching = () => saved()?.text === text();

  async function call(target: Reference, action: string, params = {}, read?: AbortSignal): Promise<Response> {
    const deadline = AbortSignal.timeout(9000);
    const response = await fetch('/api/v1/workbench', {
      method: 'POST', cache: 'no-store', redirect: 'error', signal: read ? AbortSignal.any([deadline, read]) : deadline,
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, ...target, ...params })
    });
    if (!response.ok) throw Error('未确认');
    return (await response.json()).result;
  }

  async function refresh() {
    if (!context() || busy()) return;
    const seq = ++epoch;
    reading?.abort();
    const request = new AbortController();
    reading = request;
    try {
      const data = await call(ref(), 'draft', {}, request.signal);
      if (seq !== epoch) return;
      lastRead = performance.now();
      if (saved() && data.revision !== saved()!.revision && text() && data.text !== text()) setConflict(true);
      setSaved(data);
    } catch {
      if (seq === epoch) { lastRead = -Infinity; setSaved(); }
    } finally {
      if (reading === request) reading = undefined;
    }
  }

  createEffect(on(context, () => {
    ++epoch;
    reading?.abort();
    lastRead = -Infinity;
    setBusy(false); setSaved(); setConflict(false); setHint('');
    void refresh();
  }));
  createEffect(on(text, () => setHint('')));
  onMount(() => {
    if (namedSite) {
      // Clicking inside the installed Web frame also fires focus. Avoid a
      // second read on selection. Opening the draft box always refreshes.
      const focus = () => {
        if (!reading && performance.now() - lastRead >= 1500) void refresh();
      };
      window.addEventListener('focus', focus);
      onCleanup(() => { ++epoch; reading?.abort(); window.removeEventListener('focus', focus); });
    }
  });

  async function save(clear: boolean) {
    const prev = saved();
    if (!context() || busy() || !prev || conflict()) return;
    const seq = ++epoch;
    const target = ref(), original = text();
    const value = clear ? '' : original;
    const operation_id = crypto.randomUUID().replace(/-/g, '');
    setBusy(true); setHint('');
    try {
      let result: Response;
      try {
        result = await call(target, clear ? 'clear' : 'save', { revision: prev.revision, draft_id: prev.draft_id,
          operation_id, ...(clear ? {} : { text: value }) });
      } catch {
        if (seq !== epoch) return;
        result = await call(target, 'decision', { operation_id });
        if (result.status !== 'saved') throw Error();
      }
      if (seq !== epoch) return;
      if (result.revision !== prev.revision + 1) throw Error();
      setSaved({ revision: result.revision, text: value, draft_id: prev.draft_id });
      // Removing the saved copy leaves the text in the editor.
      setHint(clear ? '本站草稿已清除' : '文字已存到本站');
    } catch {
      if (seq === epoch) setHint('未确认保存，已保留输入。请核对本站草稿。');
    } finally {
      if (seq === epoch) { setBusy(false); void refresh(); }
    }
  }

  function Controls(props: { id: string; close: () => void }) {
    return <section id={props.id} class="draft-box" aria-label="本站文字草稿">
      <div class="draft-box-row">
        <strong>会话草稿</strong>
        <span role="status" class="draft-box-state">{conflict() ? '另一端已更新，输入已保留' :
          hint() || (!saved() ? '尚未读取' : saved()?.text ? '已保存到本站' : '本会话还没有已存草稿')}</span>
        <button type="button" onClick={props.close}>收起</button>
      </div>
      <Show when={saved()?.text}><p class="station-draft-preview">{saved()!.text}</p></Show>
      <div class="draft-box-row">
        <Show when={saved()} fallback={<button type="button" onClick={() => void refresh()}>重新读取</button>}>
          <Show when={saved()?.text && !matching()}>
            <button type="button" disabled={busy()} onClick={() => {
              write(text() ? text() + '\n\n' + saved()!.text : saved()!.text);
              setConflict(false); props.close();
            }}>{text() ? '追加到输入框' : '复制到输入框'}</button>
          </Show>
          <Show when={conflict()}><button type="button" onClick={() => setConflict(false)}>继续编辑</button></Show>
          <Show when={!conflict() && matching() && saved()?.text}>
            <button type="button" disabled={busy()} onClick={() => void save(true)}>清除本站草稿</button>
          </Show>
          <Show when={!conflict()}>
            <button type="button" disabled={busy() || matching() || !text().trim() || text().length > 128000}
              title="只保存输入框中的文字" onClick={() => void save(false)}>
              {busy() ? '保存中' : matching() && saved()?.text ? '已保存' : saved()?.text ? '更新草稿' : '保存文字'}
            </button>
          </Show>
        </Show>
      </div>
    </section>;
  }
  return { Controls, refresh, available: () => !!context(), count: () => saved()?.text ? 1 : 0, revision: (value: string) =>
    context() && value && saved()?.text === value ? saved()!.revision : undefined };
}
