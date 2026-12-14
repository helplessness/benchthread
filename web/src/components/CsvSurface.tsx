import { For, createMemo, createSignal } from 'solid-js';
import { scaledValue, type CsvGrid, type CsvMetric } from '../utils/csvSeries';

const palette = [[24,134,139], [106,197,168], [229,226,132], [252,158,83], [221,85,48]];
function color(level: number) {
  const t = level * (palette.length - 1), i = Math.min(palette.length - 2, Math.floor(t));
  return `rgb(${palette[i].map((v,c) => Math.round(v + (t-i) * (palette[i+1][c]-v))).join(',')})`;
}

/** Project only complete grids. Faces join measured samples and never fill a missing cell. */
export default function CsvSurface(props: {
  grid: CsvGrid; metric: CsvMetric; active: number; select: (i: number) => void; hover: (i?: number) => void;
}) {
  const [angle, setAngle] = createSignal(.56);
  const [flat, setFlat] = createSignal(false);
  const [zoom, setZoom] = createSignal(1);
  let drag: { start: number; angle: number; id: number } | undefined;
  const mesh = createMemo(() => {
    const {x, y, indices} = props.grid;
    const cos = Math.cos(angle()), sin = Math.sin(angle());
    const points = props.metric.values.map((value,i) => {
      const a = 2*scaledValue(x.values[i]!, x)-1, b = 2*scaledValue(y.values[i]!, y)-1;
      const depth = a*sin - b*cos, level = scaledValue(value!,props.metric);
      const px = 220 + (flat() ? a*146 : 136*(a*cos+b*sin));
      const base = flat() ? 130-b*103 : 164 + 51*depth;
      const py = flat() ? base : base - 86*level;
      return {i,px,py,base,depth,level};
    });
    const lastRow = indices.length-1, lastColumn = indices[0].length-1;
    const lines = [
      ...indices.map(row => [points[row[0]],points[row[lastColumn]]]),
      ...indices[0].map((index,c) => [points[index],points[indices[lastRow][c]]]),
    ];
    const faces = indices.slice(1).flatMap((row,r) => row.slice(1).map((index,c) => {
      const vertices = [points[indices[r][c]],points[indices[r][c+1]],points[index],points[row[c]]];
      const depth = vertices.reduce((n,v)=>n+v.depth,0);
      const fill = color(vertices.reduce((n,v)=>n+v.level,0) / 4);
      return {depth,fill,path:vertices.map(v=>`${v.px},${v.py}`).join(' ')};
    })).sort((a,b)=>a.depth-b.depth);
    return {points, faces, lines};
  });
  const rotate = (delta: number) => { setFlat(false); setAngle(v=>v+delta); };
  return <div class="csv-surface">
    <div class="csv-viewport"><svg viewBox="0 0 440 260" role="img" tabindex="0"
      style={{width:`${zoom()*100}%`,'max-height':`min(${zoom()*38}vh,${zoom()*360}px)`}}
      aria-label={`${props.grid.x.label}、${props.grid.y.label} 上的 ${props.metric.label}，左右键旋转，原始数值见表格`}
      onKeyDown={event => {
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
          event.preventDefault(); rotate(event.key === 'ArrowLeft' ? -.15 : .15);
        }
      }}
      onPointerDown={event => {
        if (event.button !== 0 || flat()) return;
        drag = { start:event.clientX, angle:angle(), id:event.pointerId };
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={event => {
        if (drag?.id === event.pointerId) setAngle(drag.angle+(event.clientX-drag.start)*.012);
      }}
      onLostPointerCapture={() => {drag=undefined;}}
      onPointerLeave={() => props.hover()}>
      <g stroke="var(--bench-edge)" stroke-width=".7" opacity=".75">
        <For each={mesh().lines}>{([a,b]) => <line x1={a.px} x2={b.px} y1={a.base} y2={b.base}/>}</For>
      </g>
      <For each={mesh().faces}>{face =>
        <polygon points={face.path} fill={face.fill} stroke="#165f52" stroke-opacity=".45" stroke-width=".7"/>
      }</For>
      <For each={mesh().points}>{point =>
        <g transform={`translate(${point.px} ${point.py})`}
          onPointerEnter={() => { if (!drag) props.hover(point.i); }}
          onPointerDown={() => props.select(point.i)}>
          <circle r="7" fill="transparent"/>
          <circle r={props.active===point.i ? 5 : mesh().points.length>64 ? 1 : 2.3}
            fill={color(point.level)} stroke="white" stroke-width={props.active===point.i ? 2 : .5}/>
          <title>{props.grid.x.label} {props.grid.x.values[point.i]} · {props.grid.y.label} {props.grid.y.values[point.i]} · {props.metric.label} {props.metric.values[point.i]}</title>
        </g>
      }</For>
    </svg></div>
    <div class="csv-scale"><span>{props.metric.min}</span><i/><span>{props.metric.max}</span></div>
    <div class="csv-surface-tools">
      <button type="button" aria-pressed={flat()} onClick={() => setFlat(v=>!v)}>{flat() ? '立体' : '平面'}</button>
      <button type="button" aria-label="缩小曲面" disabled={zoom()<=.75} onClick={()=>setZoom(z=>z-.25)}>−</button>
      <button type="button" aria-label="放大曲面" disabled={zoom()>=2} onClick={()=>setZoom(z=>z+.25)}>+</button>
      <button type="button" onClick={() => {setAngle(.56);setFlat(false);setZoom(1);}}>复位</button>
      <span>{flat() ? '平面视图' : '拖动或用方向键旋转'}</span>
    </div>
  </div>;
}
