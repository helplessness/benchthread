import { For, Show, createMemo, createSignal } from 'solid-js';
import { csvSeries, scaledValue, sortedCsvIndices, type CsvSort, type CsvMetric } from '../utils/csvSeries';
import CsvSurface from './CsvSurface';
import { StudioGlyph } from './StudioGlyph';
import './CsvPreviewTable.css';

type View = '表格' | '趋势' | '区间' | '日历' | '曲面';
type ChartProps = {
  metric: CsvMetric; active: number; label: (i:number) => string;
  select: (i:number) => void; hover: (i?:number) => void;
};
const compact = new Intl.NumberFormat(undefined,{maximumSignificantDigits:4, notation:'compact'});

function Trend(props: ChartProps) {
  const x = (i:number) => 62 + 368*i/(props.metric.values.length-1);
  const y = (v:number) => 167 - 142*scaledValue(v,props.metric);
  const points = createMemo(() => props.metric.values.flatMap((v,i,values) =>
    v === null ? [] : [{i, x:x(i), y:y(v), start:values[i-1]==null}]));
  return <svg class="csv-trend" viewBox="0 0 448 203" role="img"
    aria-label={props.metric.label + '，按原始记录顺序绘制，详细数值见下方表格'} onPointerLeave={() => props.hover()}>
    <For each={props.metric.min===props.metric.max ? [.5] : [0,.5,1]}>{f=>{
      const value = () => props.metric.min + (props.metric.max-props.metric.min)*f;
      return <g>
        <line x1="62" x2="430" y1={y(value())} y2={y(value())} stroke="var(--bench-line)" stroke-dasharray="4 4"/>
        <text x="54" y={y(value())+4} text-anchor="end">{compact.format(value())}</text>
      </g>;
    }}</For>
    <path fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"
      d={points().map(p=>`${p.start?'M':'L'}${p.x} ${p.y}`).join(' ')}/>
    <For each={points()}>{p=>
      <circle cx={p.x} cy={p.y} r={props.active===p.i ? 5 : points().length>50 ? 1.5 : 3.5}
        fill="currentColor" stroke="var(--bench-bg)" stroke-width={props.active===p.i ? 2 : 1}/>
    }</For>
    <For each={points()}>{p=>{
      const step = () => 368/(props.metric.values.length-1);
      return <rect x={x(p.i)-step()/2} y="4" width={step()} height="173" fill="transparent"
        onPointerEnter={()=>props.hover(p.i)} onClick={()=>props.select(p.i)}>
        <title>{props.label(p.i)} · {props.metric.values[p.i]}</title>
      </rect>;
    }}</For>
    <text x="62" y="194">第 1 条</text>
    <text x="430" y="194" text-anchor="end">第 {props.metric.values.length} 条</text>
  </svg>;
}

function Calendar(props: ChartProps & {dates:string[]; selected:number}) {
  const months = createMemo(() => [...new Set(props.dates.map(day=>day.slice(0,7)))].sort());
  // Keep the focused day mounted when picking a different date in the same month.
  const month = createMemo(() => props.dates[props.selected]?.slice(0,7) || months()[0]);
  const days = createMemo(() => {
    const first = new Date(month()+'-01T00:00:00Z');
    const count = new Date(Date.UTC(first.getUTCFullYear(),first.getUTCMonth()+1,0)).getUTCDate();
    return Array.from({length:count},(_,i)=> {
      const day = month()+'-'+String(i+1).padStart(2,'0');
      return {day, n:i+1, index:props.dates.indexOf(day), start: i ? 'auto' : String((first.getUTCDay()+6)%7+1)};
    });
  });
  return <div class="csv-calendar">
    <select aria-label="选择月份" value={month()} onChange={event=>{
      const index = props.dates.findIndex(day=>day.startsWith(event.currentTarget.value));
      if (index>=0) props.select(index);
    }}>
      <For each={months()}>{m=><option>{m}</option>}</For>
    </select>
    <div>
      <For each={[...'一二三四五六日']}>{d=><small>{d}</small>}</For>
      <For each={days()}>{d=>{
        const value = () => props.metric.values[d.index];
        return <button type="button" disabled={value()==null} aria-pressed={d.index===props.selected} data-active={d.index===props.active}
          style={{'grid-column-start':d.start, '--tint':value()==null ? '0%' : (10+scaledValue(value()!,props.metric)*42)+'%'}}
          aria-label={d.day+' · '+(value()??'暂无数据')} onClick={()=>props.select(d.index)}
          onPointerEnter={()=>{if(value()!=null)props.hover(d.index);}} onPointerLeave={()=>props.hover()}>{d.n}</button>;
      }}</For>
    </div>
    <small>浅 → 深　{props.metric.min} – {props.metric.max}</small>
  </div>;
}

export default function CsvPreviewTable(props:{rows:string[][]}) {
  const series = createMemo(()=>csvSeries(props.rows));
  const [column,setColumn] = createSignal(series().preferred?.column);
  const [sort,setSort] = createSignal<CsvSort>();
  const [selected,setSelected] = createSignal(0);
  const [hovered,hover] = createSignal<number>();
  const metric = createMemo(()=>series().metrics.find(m=>m.column===column()) ?? series().preferred);
  const grid = () => series().grid && metric() && !metric().values.includes(null) ? series().grid : undefined;
  const views = createMemo<View[]>(() => {
    const modes:View[] = ['表格'];
    if (metric()) modes.push('趋势');
    if (series().interval) modes.push('区间');
    if (series().dates && metric()) modes.push('日历');
    if (grid()) modes.push('曲面');
    return modes;
  });
  const [mode,setMode] = createSignal<View>(grid()?'曲面':series().interval?'区间':'表格');
  const active = () => hovered() ?? selected();
  const order = createMemo(()=>sortedCsvIndices(series(),sort()));
  const toggleSort = (i:number) => setSort(previous => previous?.column!==i ? {column:i,order:'ascending'}
    : previous.order==='ascending' ? {column:i,order:'descending'} : undefined);
  const chart = {
    get metric(){return metric();}, get active(){return active();}, label:(i:number)=>series().label(i),
    select:(i:number)=>setSelected(i), hover:(i?:number)=>hover(i),
  };
  return <section class="csv-view" aria-label="CSV 数据">
    <div class="csv-toolbar">
      <Show when={views().length>1} fallback={<strong>数据表</strong>}>
        <div class="csv-views" role="group" aria-label="数据视图">
          <For each={views()}>{view =>
            <button type="button" aria-pressed={mode()===view} onClick={()=>{setMode(view);hover(undefined);}}>
              <StudioGlyph name={view==='趋势'?'symphony':view==='区间'?'range':view==='日历'?'calendar':view==='曲面'?'structure':'table'} size={14}/>{view}
            </button>
          }</For>
        </div>
      </Show>
      <span>{series().rows.length} 条 · {series().labels.length} 列</span>
    </div>
    <Show when={mode()!=='表格' && metric()}>
      <div class="csv-chart">
        <div class="csv-reading">
          <Show when={mode()!=='区间'} fallback={<span>{series().interval?.low.label} – {series().interval?.high.label}</span>}>
            <select aria-label="图表指标" value={column()} onChange={event=>{
              setColumn(Number(event.currentTarget.value));
              if (!views().includes(mode())) setMode('趋势');
            }}>
              <For each={series().metrics}>{m=><option value={m.column}>{m.label}</option>}</For>
            </select>
          </Show>
          <span title={series().label(active())}>{series().label(active())}</span>
          <b>{mode()==='区间' ? `${series().interval?.low.values[active()]} – ${series().interval?.high.values[active()]}`
            : series().rows[active()]?.[column()] || '—'}</b>
        </div>
        <Show when={mode()==='趋势'}><Trend {...chart}/></Show>
        <Show when={mode()==='日历' && series().dates}>{dates=><Calendar {...chart} selected={selected()} dates={dates()}/>}</Show>
        <Show when={mode()==='曲面' && grid()}>{g=><CsvSurface {...chart} grid={g()}/>}</Show>
        <Show when={mode()==='区间' && series().interval}>{range=>{
          const pos = (value:number)=>100*scaledValue(value,{min:range().low.min,max:range().high.max});
          return <div class="csv-ranges" onPointerLeave={()=>hover(undefined)}>
            <For each={order()}>{i=>{
              const low = range().low.values[i]!, high = range().high.values[i]!;
              return <button type="button" aria-pressed={selected()===i} data-active={active()===i}
                onPointerEnter={()=>hover(i)} onClick={()=>setSelected(i)}>
                <span title={series().label(i)}>{series().label(i)}</span>
                <i><em style={{left:pos(low)+'%',width:(pos(high)-pos(low))+'%'}}/></i>
                <b>{low} – {high}</b>
              </button>;
            }}</For>
          </div>;
        }}</Show>
      </div>
    </Show>
    <div class="csv-scroll" tabIndex={0} role="region" aria-label="CSV 表格预览">
      <table>
        <thead><tr><For each={series().labels}>{(name,i) =>
          <th scope="col" aria-sort={sort()?.column===i() ? sort()!.order : 'none'}>
            <button type="button" title="依次切换升序、降序与原始顺序" onClick={()=>toggleSort(i())}>
              {name}<span aria-hidden="true">{sort()?.column!==i() ? '↕' : sort()!.order==='ascending'?'↑':'↓'}</span>
            </button>
          </th>
        }</For></tr></thead>
        <tbody onPointerLeave={()=>hover(undefined)}><For each={order()}>{i=>
          <tr data-active={active()===i && (mode()!=='表格' || hovered()!=null)} onPointerEnter={()=>hover(i)}
            tabIndex={mode()!=='表格' && selected()===i ? 0 : undefined}
            onKeyDown={event=>{
              if (event.key!=='ArrowUp' && event.key!=='ArrowDown') return;
              event.preventDefault();
              const next = order()[order().indexOf(i)+(event.key==='ArrowUp' ? -1 : 1)];
              if (next===undefined) return;
              const row = event.key==='ArrowUp' ? event.currentTarget.previousElementSibling : event.currentTarget.nextElementSibling;
              hover(undefined); setSelected(next);
              if (row instanceof HTMLElement) row.focus();
            }}
            onClick={()=>{ if(!window.getSelection()?.toString()) setSelected(i); }}>
            <For each={series().labels}>{(_,j)=>
              <td data-date={series().dates?.[i]===series().rows[i][j()] && !!series().dates}
                data-measure={mode()!=='表格' && j()===column() && mode()!=='区间'}>{series().rows[i][j()]}</td>
            }</For>
          </tr>
        }</For></tbody>
      </table>
    </div>
  </section>;
}
