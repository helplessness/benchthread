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
  const [saved, setSaved] = createSignal<Snapshot>();
  const [busy, setBusy] = createSignal(false);
  const [hint, setHint] = createSignal('');
  const [conflict, setConflict] = createSignal(false);
  const matching = () => saved()?.text === text();

  async function call(target: Reference, action: string, params = {}): Promise<Response> {
    const response = await fetch('/api/v1/workbench', {
      method: 'POST', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(9000),
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, ...target, ...params })
    });
    if (!response.ok) throw Error('未确认');
    return (await response.json()).result;
  }

  async function refresh() {
    if (!context() || busy()) return;
    const seq = ++epoch;
    try {
      const data = await call(ref(), 'draft');
      if (seq !== epoch) return;
      if (saved() && data.revision !== saved()!.revision && text() && data.text !== text()) setConflict(true);
      setSaved(data);
    } catch {
      if (seq === epoch) setSaved();
    }
  }

  createEffect(on(context, () => {
    ++epoch;
    setBusy(false); setSaved(); setConflict(false); setHint('');
    void refresh();
  }));
  createEffect(on(text, () => setHint('')));
  onMount(() => {
    if (namedSite) {
      window.addEventListener('focus', refresh);
      onCleanup(() => { ++epoch; window.removeEventListener('focus', refresh); });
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
      if (clear && original === prev.text && text() === original) write('');
      setHint(clear ? '本站草稿已清除' : '文字已存到本站');
    } catch {
      if (seq === epoch) setHint('未确认保存，已保留输入。请核对本站草稿。');
    } finally {
      if (seq === epoch) { setBusy(false); void refresh(); }
    }
  }

  function Controls() {
    return <Show when={context() && (hint() || saved()?.text || text().trim())}>
      <div class="site-draft" aria-label="本站文字草稿">
        <span role="status">{conflict() ? '另一端改了草稿，输入已保留' : hint() || (saved()?.text && !matching() ? '本站有已存文字' : '')}</span>
        <Show when={saved()} fallback={<button type="button" onClick={() => void refresh()}>刷新草稿</button>}>
          <Show when={saved()?.text && !matching()}>
            <button type="button" disabled={busy()} onClick={() => { write(saved()!.text); setConflict(false); }}>
              {text() ? '改用已存文字' : '取回本站草稿'}
            </button>
          </Show>
          <Show when={conflict()}><button type="button" onClick={() => setConflict(false)}>继续编辑原文</button></Show>
          <Show when={!conflict() && matching() && saved()?.text}>
            <button type="button" disabled={busy()} onClick={() => void save(true)}>清除本站草稿</button>
          </Show>
          <Show when={text().trim() && !conflict()}>
            <button type="button" disabled={busy() || matching() || text().length > 128000} title="仅保存文字，不含附件和工具选择"
              onClick={() => void save(false)}>{busy() ? '保存中' : matching() ? '已保存' : saved()?.text ? '更新本站草稿' : '保存到本站'}</button>
          </Show>
        </Show>
      </div>
    </Show>;
  }
  return { Controls, refresh, revision: (value: string) =>
    context() && value && saved()?.text === value ? saved()!.revision : undefined };
}
