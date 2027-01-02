import { createEffect, createSignal, onCleanup, Show } from 'solid-js';
import type { PageSection } from '../api/intelligentPage';
import type { CanvasStyle } from '../api/canvas';
import { parseViewUpdate, type ChoiceReader, type Interaction, type ViewUpdate } from '../utils/visualize';
import HtmlPage from './HtmlPage';

export default function VisualizePage(props: {
  section: Extract<PageSection, { type: 'visualize' }>;
  style: CanvasStyle;
  active: boolean;
  onEscape: () => void;
  onChoiceReader: (read?: ChoiceReader) => void;
}) {
  const [failed, setFailed] = createSignal(false);
  const [busy, setBusy] = createSignal(false);
  let worker: Worker | undefined;
  let timer: ReturnType<typeof setTimeout>;
  let state: ViewUpdate['state'] = {};
  let latest: Interaction | undefined;
  let apply: (update: ViewUpdate) => void;
  const queue: Interaction[] = [];
  const release = () => {
    clearTimeout(timer);
    worker?.terminate();
    worker = undefined;
    setBusy(false);
  };
  const fail = () => {
    queue.length = 0;
    setFailed(true);
    release();
  };
  const run = () => {
    if (!props.active || failed() || busy() || !queue.length) return;
    const input = queue.shift()!;
    const cold = !worker;
    try {
      if (!worker) {
        worker = new Worker(new URL('../utils/visualize.worker.ts', import.meta.url), { type: 'module' });
        worker.onerror = fail;
        worker.onmessageerror = fail;
        worker.onmessage = message => {
          if (message.target !== worker) return;
          clearTimeout(timer);
          try {
            const update = parseViewUpdate(message.data);
            state = update.state ?? state;
            apply({ text: update.text, hidden: update.hidden, attrs: update.attrs });
          } catch { fail(); return; }
          setBusy(false);
          run();
        };
      }
      setBusy(true);
      // The watchdog also covers module loading and a stalled engine.
      timer = setTimeout(fail, cold ? 8000 : 1000);
      worker.postMessage({ script: props.section.script, input: { values: input.values, event: input.event, state } });
    } catch { fail(); }
  };
  const receive = (input: Interaction, send: typeof apply) => {
    latest = input;
    apply = send;
    if (input.event.type === 'init') {
      queue.length = 0;
      release();
    }
    if (failed()) return;
    const previous = queue[queue.length-1];
    if (input.event.type === 'input' && previous?.event.type === 'input' && previous.event.id === input.event.id) queue.pop();
    if (queue.length >= 32) return fail();
    queue.push(input);
    run();
  };
  const reset = () => {
    setFailed(false);
    state = {};
    if (latest) receive({ ...latest, event: {type: 'init', id: ''} }, apply);
  };
  createEffect(() => {
    if (props.active) run();
    else if (!busy()) release();
  });
  onCleanup(release);
  return <div class="visualize-page" aria-busy={busy()}>
    <HtmlPage html={props.section.html} css={props.section.css} title={props.section.title}
      style={props.style} onEscape={props.onEscape} onInteraction={receive} onChoiceReader={props.onChoiceReader}/>
    <Show when={failed()}><p role="alert">交互计算已停止。请检查脚本或重试。
      <button type="button" onClick={reset}>重新初始化</button></p></Show>
  </div>;
}
