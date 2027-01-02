import { createSignal, For, Show } from 'solid-js';
import { getInlineFileUrl } from '../../utils/inlineFiles';

export type Crop = { x: number; y: number; width: number; height: number };
type Point = { x: number; y: number };

export function selectedPixels(a: Point, b: Point, bounds: Pick<DOMRect, 'left' | 'top' | 'width' | 'height'>,
  size: { width: number; height: number }): Crop {
  const coordinate = (n: number, edge: number, display: number, pixels: number) =>
    display > 0 ? Math.round(Math.max(0, Math.min(1, (n - edge) / display)) * pixels) : 0;
  const x = (p: Point) => coordinate(p.x, bounds.left, bounds.width, size.width);
  const y = (p: Point) => coordinate(p.y, bounds.top, bounds.height, size.height);
  return { x: Math.min(x(a), x(b)), y: Math.min(y(a), y(b)), width: Math.abs(x(a) - x(b)), height: Math.abs(y(a) - y(b)) };
}

// Only the local file is used for pointing. The right-hand preview is
// rebuilt from the exact metadata-free pixels in the approved request.
export default function SiteImageSelection(props: {
  path: string; workspace: string; sideSessionId?: string; box: Crop; image?: string; busy: boolean;
  change: (box: Crop) => void; preview: () => void; rendered: (image: string) => void;
}) {
  const [size, setSize] = createSignal<{ width: number; height: number }>();
  const [exact, setExact] = createSignal(false);
  const [failed, setFailed] = createSignal(false);
  let anchor: (Point & { pointerId: number }) | undefined;
  const valid = () => {
    const s = size(), b = props.box;
    return s && Object.values(b).every(Number.isInteger) && b.x >= 0 && b.y >= 0 && b.width > 0 && b.height > 0
      && b.x + b.width <= s.width && b.y + b.height <= s.height;
  };
  function drag(e: PointerEvent & { currentTarget: HTMLImageElement }) {
    const dimensions = size();
    if (!dimensions || !e.isPrimary) return;
    if (e.type === 'pointerdown') {
      if (e.button !== 0) return;
      e.currentTarget.setPointerCapture(e.pointerId);
      anchor = { x: e.clientX, y: e.clientY, pointerId: e.pointerId };
      setExact(false);
    }
    if (anchor?.pointerId !== e.pointerId) return;
    props.change(selectedPixels(anchor, { x: e.clientX, y: e.clientY }, e.currentTarget.getBoundingClientRect(), dimensions));
    if (e.type === 'pointerup') {
      anchor = undefined;
      if (valid()) props.preview();
    }
  }
  return <div class="site-crop" role="group" aria-label="仅发送图片选区">
    <div class="site-crop-source">
      <img alt="本机原图，拖动框选要发送的区域" draggable={false}
        src={getInlineFileUrl(props.path, props.workspace, true, props.sideSessionId)}
        onLoad={e => setSize({ width: e.currentTarget.naturalWidth, height: e.currentTarget.naturalHeight })}
        onError={() => { setFailed(true); setSize(undefined); }}
        onPointerDown={drag} onPointerMove={drag} onPointerUp={drag}
        onLostPointerCapture={() => { anchor = undefined; }}/>
      <Show when={valid()}><span class="site-crop-mark" style={{
        left: props.box.x / size()!.width * 100 + '%', top: props.box.y / size()!.height * 100 + '%',
        width: props.box.width / size()!.width * 100 + '%', height: props.box.height / size()!.height * 100 + '%',
      }}/></Show>
    </div>
    <div class="site-crop-tools">
      <Show when={!failed()} fallback={<p role="alert">原图无法打开，请取消后重新添加 PNG。</p>}>
        <Show when={exact()} fallback={
          <p>{props.image ? '选区预览 · ' + props.box.width + ' × ' + props.box.height + ' 像素' : '在左图上拖动，框选要发送的部分。'}</p>}>
          <div class="site-crop-numbers">
            <For each={['x', 'y', 'width', 'height'] as const}>{(axis, i) =>
              <label>{['左', '上', '宽', '高'][i()]}
                <input type="number" min={i() < 2 ? 0 : 1} value={Number.isFinite(props.box[axis]) ? props.box[axis] : ''}
                  onInput={e => props.change({ ...props.box, [axis]: e.currentTarget.valueAsNumber })}/>
              </label>}
            </For>
          </div>
          <button type="button" class="btn btn-sm" disabled={props.busy || !valid()}
            onClick={() => { setExact(false); props.preview(); }}>预览选区</button>
        </Show>
        <button type="button" class="site-link" aria-expanded={exact()}
          onClick={() => setExact(!exact())}>{exact() ? '返回框选' : '按像素选择'}</button>
      </Show>
    </div>
    <Show when={props.image} keyed>{image =>
      <img class="site-crop-preview" alt="将发送的图片区域" src={'data:image/png;base64,' + image}
        onLoad={() => props.rendered(image)}/>}
    </Show>
  </div>;
}
