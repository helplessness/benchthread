import { createMemo, createSignal, createEffect, onMount, onCleanup } from 'solid-js';
import type { CanvasStyle } from '../api/canvas';
import { htmlPageDocument } from '../utils/htmlPage';
import { validChoices, validInteraction, type ChoiceReader, type Interaction, type ViewUpdate } from '../utils/visualize';

export default function HtmlPage(props: {
  html: string; css: string; title: string; style: CanvasStyle; onEscape: () => void;
  onChoiceReader?: (read?: ChoiceReader) => void;
  onInteraction?: (input: Interaction, apply: (update: ViewUpdate) => void) => void;
}) {
  let frame!: HTMLIFrameElement;
  const [height, setHeight] = createSignal(320);
  createEffect(() => { props.html; props.css; setHeight(320); });
  const source = createMemo(() => {
    const key = crypto.randomUUID();
    return { key, html: htmlPageDocument(props.html, props.css, props.style, key, !!props.onInteraction) };
  });
  const theme = () => frame.contentWindow?.postMessage({
    type: 'tcode:html-theme', key: source().key, dark: !!frame.closest('[data-tone="dark"]'),
  }, '*');
  onMount(() => {
    const receive = (event: MessageEvent) => {
      if (event.source !== frame.contentWindow || event.origin !== 'null') return;
      const message = event.data;
      if (message?.type === 'tcode:html-close') props.onEscape();
      if (message?.type === 'tcode:html-size' && Number.isFinite(message.height)) {
        setHeight(Math.max(120, Math.min(720, message.height)));
      }
      if (message?.type !== 'tcode:visualize-input' || message.key !== source().key || !validInteraction(message.interaction)) return;
      const key = source().key;
      props.onInteraction?.(message.interaction, update => {
        if (key === source().key) frame.contentWindow?.postMessage({ type: 'tcode:visualize-update', key, update }, '*');
      });
    };
    // Take a one-shot snapshot only when the user asks to quote this view.
    // The program never gets a reference to the response port.
    props.onChoiceReader?.(() => new Promise((resolve, reject) => {
      const key = source().key;
      const { port1, port2 } = new MessageChannel();
      const finish = (choices?: unknown) => {
        clearTimeout(timeout);
        port1.close();
        if (key === source().key && validChoices(choices)) resolve(choices);
        else reject(Error('无法读取当前选项，请重试。'));
      };
      const timeout = setTimeout(finish, 1500);
      port1.onmessage = e => finish(e.data);
      frame.contentWindow?.postMessage({ type: 'tcode:visualize-choices', key }, '*', [port2]);
    }));
    onCleanup(() => props.onChoiceReader?.());
    const shell = frame.closest('[data-tone]');
    const observer = new MutationObserver(theme);
    if (shell) observer.observe(shell, { attributes: true, attributeFilter: ['data-tone'] });
    window.addEventListener('message', receive);
    onCleanup(() => { observer.disconnect(); window.removeEventListener('message', receive); });
  });
  return <iframe ref={frame} class="intelligent-page-html-frame" style={{'--html-page-height': height()+'px'}}
    title={props.title} sandbox="allow-scripts" referrerpolicy="no-referrer" srcdoc={source().html} onLoad={theme}/>;
}
