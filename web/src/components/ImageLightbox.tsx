import { Show, createSignal, onCleanup, onMount } from 'solid-js';
import { Portal } from 'solid-js/web';
import { useClientPlatform } from '../clientPlatform';
import { StudioGlyph } from './StudioGlyph';
import './ImageLightbox.css';

export type LightboxImageSource = {
  src: string;
  alt?: string;
  downloadName?: string;
};

type Selection = { images: LightboxImageSource[]; index: number };

type ZoomableImageProps = LightboxImageSource & {
  class?: string;
  loading?: 'eager' | 'lazy';
  title?: string;
};

const MIN_SCALE = 0.25;
const MAX_SCALE = 8;
const ZOOM_STEP = 0.25;

export const clampImageScale = (value: number) => (
  Math.min(MAX_SCALE, Math.max(MIN_SCALE, Number.isFinite(value) ? value : 1))
);

export const lightboxDownloadName = (image: LightboxImageSource | null) => {
  const explicit = String(image?.downloadName || '').trim();
  if (explicit) return explicit.split('/').pop() || 'image';
  const source = String(image?.src || '').split(/[?#]/, 1)[0];
  if (/^(?:data|blob):/i.test(source)) return 'image';
  try {
    return decodeURIComponent(source.split('/').pop() || '') || 'image';
  } catch {
    return source.split('/').pop() || 'image';
  }
};

export const usesSingleTapImagePreview = () => (
  typeof window !== 'undefined'
  && typeof window.matchMedia === 'function'
  && window.matchMedia('(hover: none), (pointer: coarse)').matches
);

// Snapshot only this message's rendered pictures, in reading order. Do not
// prefetch full-resolution files or mix adjacent turns into the gallery.
export function imageSelection(target: HTMLImageElement): Selection {
  const scope = target.closest('[data-chat-gallery]') || target.closest('.markdown-content');
  const nodes = scope ? Array.from(scope.querySelectorAll<HTMLImageElement>(
    'img[data-zoomable],img.markdown-inline-image',
  )).filter(img => img.hasAttribute('src') && (img.closest('[data-chat-gallery]') || img.closest('.markdown-content')) === scope) : [];
  if (!nodes.includes(target)) nodes.push(target);
  return {
    index: nodes.indexOf(target),
    images: nodes.map(img => ({
      src: img.currentSrc || img.src,
      alt: img.alt,
      downloadName: img.dataset.downloadName || img.closest<HTMLElement>('[data-local-path]')?.dataset.localPath,
    })),
  };
}

export function imageDownloadUrl(src: string, origin: string) {
  if (!src) return '';
  let url: URL;
  try { url = new URL(src, origin); } catch { return ''; }
  if (url.protocol === 'blob:' || /^data:image\//i.test(src)) return src;
  if (url.origin !== origin || !/^https?:$/.test(url.protocol)) return '';
  if (url.pathname === '/api/files/inline') url.pathname = '/api/files/download';
  return url.href;
}

export default function ImageLightbox(props: {
  image: LightboxImageSource | Selection | null;
  onClose: () => void;
}) {
  return <Show when={props.image} keyed>{source =>
    <Portal>
      <ImageViewer selection={'images' in source ? source : { images: [source], index: 0 }} onClose={props.onClose}/>
    </Portal>
  }</Show>;
}

function ImageViewer(props: { selection: Selection; onClose: () => void }) {
  const platform = useClientPlatform();
  const images = props.selection.images;
  const [index, setIndex] = createSignal(props.selection.index);
  const image = () => images[index()];
  const [scale, setScale] = createSignal(1);
  const [offset, setOffset] = createSignal({x: 0, y: 0});
  const [original, setOriginal] = createSignal(false);
  const [dragging, setDragging] = createSignal(false);
  const [state, setState] = createSignal<'loading' | 'ready' | 'error'>('loading');
  const [status, setStatus] = createSignal('');
  let dialog!: HTMLDialogElement;
  let picture!: HTMLImageElement;
  let drag: { id: number; x: number; y: number } | undefined;
  let noticeTimer: ReturnType<typeof setTimeout> | undefined;

  function reset(actualSize = false) {
    setOriginal(actualSize);
    setScale(1);
    setOffset({x: 0, y: 0});
    stopDrag();
  }

  function zoom(delta: number) {
    setScale(value => clampImageScale(value + delta));
    if (!original() && scale() <= 1) setOffset({x: 0, y: 0});
  }

  function step(delta: number) {
    if (images.length < 2) return;
    reset();
    setState('loading');
    setStatus('');
    setIndex(i => (i + delta + images.length) % images.length);
  }

  function stopDrag() {
    if (drag && picture.hasPointerCapture(drag.id)) picture.releasePointerCapture(drag.id);
    drag = undefined;
    setDragging(false);
  }

  function handleKeyDown(event: KeyboardEvent) {
    if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
    switch (event.key) {
      case 'Escape': props.onClose(); break;
      case '+': case '=': zoom(ZOOM_STEP); break;
      case '-': zoom(-ZOOM_STEP); break;
      case '0': reset(); break;
      case 'ArrowLeft': step(-1); break;
      case 'ArrowRight': step(1); break;
      default: return;
    }
    event.preventDefault();
    event.stopPropagation();
  }

  onMount(() => {
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    window.addEventListener('keydown', handleKeyDown, true);
    queueMicrotask(() => { if (dialog.isConnected) dialog.showModal(); });
    onCleanup(() => {
      window.removeEventListener('keydown', handleKeyDown, true);
      clearTimeout(noticeTimer);
      document.body.style.overflow = previousOverflow;
      dialog.close();
    });
  });

  function notify(message: string) {
    clearTimeout(noticeTimer);
    setStatus(message);
    noticeTimer = setTimeout(() => setStatus(''), 3000);
  }

  async function copyImage() {
    const current = picture;
    const {naturalWidth: width, naturalHeight: height} = current;
    // Check before allocating the canvas, using the desktop bridge limits.
    if (width * height > 32_000_000 || Math.max(width, height) > 32768) {
      notify('图片过大，请直接下载');
      return;
    }
    try {
      if (!platform.copyImage && (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined')) throw Error();
      const canvas = document.createElement('canvas');
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw Error();
      ctx.drawImage(current, 0, 0);
      const png = new Promise<Blob>((resolve, reject) =>
        canvas.toBlob(blob => blob ? resolve(blob) : reject(), 'image/png'));
      if (platform.copyImage) {
        const blob = await png;
        if (blob.size > 32 * 1024 * 1024) {
          if (current === picture) notify('图片过大，请直接下载');
          return;
        }
        await platform.copyImage(new Uint8Array(await blob.arrayBuffer()));
      } else {
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': png })]);
      }
      if (current === picture) notify('已复制图片');
    } catch {
      if (current === picture) notify('无法复制，请下载后使用');
    }
  }

  const downloadUrl = () => imageDownloadUrl(image().src, location.origin);
  async function downloadExternal() {
    const source = image();
    try {
      if (!/^https?:$/.test(new URL(source.src, location.origin).protocol)) throw Error();
      const response = await fetch(source.src, { credentials: 'omit' });
      if (!response.ok || !response.headers.get('content-type')?.startsWith('image/')) throw Error();
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url;
      link.download = lightboxDownloadName(source);
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch {
      if (source === image()) notify('无法下载，请在原站查看');
    }
  }

  return <dialog ref={dialog} class="image-viewer" role="dialog" aria-modal="true" aria-label="图片大图预览"
    onCancel={event => { event.preventDefault(); props.onClose(); }}>
    <header>
      <div class="image-viewer-name" aria-live="polite">
        <Show when={images.length > 1}><span>{index() + 1} / {images.length}</span></Show>
        <bdi>{image().alt || lightboxDownloadName(image())}</bdi>
      </div>
      <div class="image-viewer-controls">
        <button type="button" aria-label="缩小图片" title="缩小图片 (-)" disabled={scale() <= MIN_SCALE} onClick={() => zoom(-ZOOM_STEP)}>−</button>
        <span>{Math.round(scale() * 100)}%</span>
        <button type="button" aria-label="放大图片" title="放大图片 (+)" disabled={scale() >= MAX_SCALE} onClick={() => zoom(ZOOM_STEP)}>＋</button>
        <button type="button" aria-pressed={!original() && scale() === 1} onClick={() => reset()}>适应窗口</button>
        <button type="button" aria-pressed={original() && scale() === 1} onClick={() => reset(true)}>原始尺寸</button>
      </div>
      <div class="image-viewer-actions">
        <button type="button" disabled={state() !== 'ready'} aria-label="复制图片" onClick={copyImage}>复制</button>
        <Show when={downloadUrl()} fallback={<button type="button" onClick={downloadExternal}>下载</button>}>
          {url => <a href={url()} download={lightboxDownloadName(image())}>下载</a>}
        </Show>
        <button type="button" aria-label="关闭图片预览" title="关闭 (Esc)" onClick={props.onClose}><StudioGlyph name="close" size={20}/></button>
      </div>
    </header>
    <div class="image-viewer-stage" onClick={event => { if (event.target === event.currentTarget) props.onClose(); }}
      onWheel={event => {
        event.preventDefault();
        if (event.deltaY) zoom(event.deltaY < 0 ? ZOOM_STEP : -ZOOM_STEP);
      }}>
      <Show when={state() !== 'error'} fallback={
        <div class="image-viewer-error" role="status">
          图片加载失败
          <button type="button" onClick={() => setState('loading')}>重新加载</button>
        </div>
      }>
        <Show when={image()} keyed>{source =>
          <img ref={picture} src={source.src} alt={source.alt || '大图预览'} draggable={false}
            title="滚轮缩放，拖动移动，双击复原"
            classList={{original: original(), dragging: dragging()}}
            style={{ transform: `translate3d(${offset().x}px, ${offset().y}px, 0) scale(${scale()})` }}
            onLoad={event => { if (event.currentTarget === picture) setState('ready'); }}
            onError={event => { if (event.currentTarget === picture) setState('error'); }}
            onDblClick={e => { e.preventDefault(); reset(); }}
            onPointerDown={e => {
              if (e.button !== 0 || !e.isPrimary) return;
              e.preventDefault();
              drag = { id: e.pointerId, x: e.clientX - offset().x, y: e.clientY - offset().y };
              e.currentTarget.setPointerCapture(e.pointerId);
              setDragging(true);
            }}
            onPointerMove={e => {
              if (drag && e.pointerId === drag.id) setOffset({ x: e.clientX - drag.x, y: e.clientY - drag.y });
            }}
            onPointerUp={stopDrag} onPointerCancel={stopDrag} onLostPointerCapture={stopDrag}
          />
        }</Show>
        <Show when={state() === 'loading'}><span class="image-viewer-loading" role="status">正在加载…</span></Show>
      </Show>
      <Show when={images.length > 1}>
        <button type="button" class="image-prev" aria-label="上一张" title="上一张 (←)" onClick={() => step(-1)}><StudioGlyph name="next" size={24}/></button>
        <button type="button" class="image-next" aria-label="下一张" title="下一张 (→)" onClick={() => step(1)}><StudioGlyph name="next" size={24}/></button>
      </Show>
      <Show when={status()}><div class="image-viewer-notice" role="status">{status()}</div></Show>
    </div>
  </dialog>;
}

export function ZoomableImage(props: ZoomableImageProps) {
  const [open, setOpen] = createSignal<Selection>();
  const [failed, setFailed] = createSignal('');
  const openPreview = (event: MouseEvent | KeyboardEvent) => {
    if (!(event.currentTarget instanceof HTMLImageElement)) return;
    event.preventDefault();
    event.stopPropagation();
    setOpen(imageSelection(event.currentTarget));
  };

  return <>
    <Show when={failed() !== props.src} fallback={
      <button type="button" class="chat-image-retry" aria-label={`重新加载图片：${props.alt || '图片'}`}
        onClick={() => setFailed('')}><span>加载失败</span>重试</button>
    }>
      <img
        src={props.src} alt={props.alt || '图片'}
        class={`${props.class || ''} cursor-zoom-in select-none`.trim()}
        loading={props.loading || 'lazy'} data-zoomable="" data-download-name={props.downloadName}
        role="button" tabindex="0" aria-label={`查看大图：${props.alt || '图片'}`}
        title={props.title || '双击查看大图'}
        onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') openPreview(event); }}
        draggable={false}
        onError={() => setFailed(props.src)}
        onClick={(event) => {
          if (usesSingleTapImagePreview() || event.detail === 0) openPreview(event);
        }}
        onDblClick={openPreview}
      />
    </Show>
    <ImageLightbox image={open() || null} onClose={() => setOpen(undefined)}/>
  </>;
}
