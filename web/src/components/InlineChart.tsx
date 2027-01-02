import { For, Show, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import { chartAxis, labelIndices, labelWidth, shortLabel, type ChartSeries } from '../utils/inlineChart';

const dashes = ['', '7 4', '2 4', '9 3 2 3'];
const number = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 17 });

export default function InlineChart(props: { title: string; series: ChartSeries[]; onSelect?: (index: number) => void }) {
  const first = props.series[0];
  const count = first.points.length;
  const bar = first.chart_type === 'bar';
  const scatter = first.chart_type === 'scatter';
  const xAxis = scatter ? chartAxis(first.points.map(p => p.x!), false) : undefined;
  const [selected, setIndex] = createSignal(first.chart_type === 'line' ? count - 1 : 0);
  const setSelected = (index: number) => { setIndex(index); props.onSelect?.(index); };
  const [hover, setHover] = createSignal<number>();
  const [hidden, setHidden] = createSignal(new Set<string>());
  const active = () => hover() ?? selected();
  const visible = createMemo(() => props.series.filter(s => !hidden().has(s.id)));
  const toggle = (series: ChartSeries) => {
    const next = new Set(hidden());
    if (next.has(series.id)) next.delete(series.id);
    else if (visible().length > 1) next.add(series.id);
    setHidden(next);
  };
  const color = (series: ChartSeries) => `var(--chart-${props.series.indexOf(series) + 1})`;
  const value = (series: ChartSeries, i: number) => {
    const n = series.points[i].value;
    const label = n !== 0 && Math.abs(n) < 1e-6 ? String(n) : number.format(n);
    return label + (series.unit ? ' ' + series.unit : '');
  };
  const labelAt = (i: number) => first.points[i].label + (scatter ? ' · ' + (first.x_label || 'X') + ' ' + first.points[i].x : '');
  const summary = (i: number) => [labelAt(i), ...visible().map(s => s.title + ' ' + value(s, i))].join('，');
  const axis = createMemo(() => chartAxis(visible().flatMap(s => s.points.map(p => p.value)), bar));
  let plot!: HTMLDivElement;
  const [width, setWidth] = createSignal(560);
  onMount(() => {
    const measure = () => { if (plot.clientWidth) setWidth(plot.clientWidth); };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(plot);
    onCleanup(() => observer.disconnect());
  });

  const height = () => Math.max(162, Math.min(330, Math.round(width() * 0.35)));
  const left = () => Math.max(...axis().labels.map(labelWidth)) + 14;
  const inner = () => Math.max(1, width() - left() - 10);
  const step = () => inner() / (bar ? count : Math.max(1, count - 1));
  const x = (i: number) => xAxis ? left() + (1 - xAxis.position(first.points[i].x!)) * inner()
    : count === 1 ? left() + inner() / 2 : left() + (i + (bar ? 0.5 : 0)) * step();
  const y = (n: number) => 12 + axis().position(n) * height();
  const nearest = (event: MouseEvent) => {
    const rect = plot.getBoundingClientRect();
    let best = Infinity, index = 0;
    for (const series of visible()) series.points.forEach((p, i) => {
      const distance = Math.hypot(x(i) - (event.clientX - rect.left), y(p.value) - (event.clientY - rect.top));
      if (distance < best) { best = distance; index = i; }
    });
    return index;
  };
  const barWidth = () => Math.min(48, step() * 0.74 / visible().length);
  const labels = createMemo(() => labelIndices(xAxis?.ticks.length ?? count, bar ? inner() - step() : inner()));
  const showName = (s: ChartSeries) => props.series.length > 1 || s.title !== props.title;

  return <div class="inline-chart">
    <For each={props.series.filter(s => s.description)}>{s =>
      <p class="inline-chart-description">{props.series.length > 1 ? s.title + ' · ' : ''}{s.description}</p>
    }</For>
    <div class="inline-chart-readout">
      <strong class="inline-chart-label">{labelAt(active())}</strong>
      <For each={props.series}>{series => {
        const entry = () => <>
          <span class="inline-chart-key" style={{ background: color(series) }} aria-hidden="true"/>
          <Show when={showName(series)}><span>{series.title}</span></Show>
          <strong>{value(series, active())}</strong>
        </>;
        return <Show when={props.series.length > 1} fallback={<span class="inline-chart-value">{entry()}</span>}>
          <button type="button" class="inline-chart-value" aria-pressed={!hidden().has(series.id)}
            aria-label={`显示${series.title}`} disabled={!hidden().has(series.id) && visible().length === 1}
            onClick={() => toggle(series)}>{entry()}</button>
        </Show>;
      }}</For>
    </div>
    <div class="inline-chart-plot" ref={plot} data-scatter={scatter}
      onPointerMove={e => { if (scatter && e.pointerType === 'mouse') setHover(nearest(e)); }}
      onPointerLeave={() => setHover(undefined)}
      onClick={e => { if (scatter && e.detail) { setHover(undefined); setSelected(nearest(e)); } }}>
      <svg width="100%" height={height() + 44} role="img" aria-label={props.title + (bar ? '柱状图' : scatter ? '散点图' : '折线图')}>
        <For each={axis().ticks}>{(tick, i) => <>
          <text x={left() - 9} y={y(tick) + 4} text-anchor="end">{axis().labels[i()]}</text>
          <line x1={left()} x2={left() + inner()} y1={y(tick)} y2={y(tick)}
            stroke="currentColor" opacity={tick === 0 ? 0.46 : 0.17}/>
        </>}</For>
        <For each={labels()}>{i => {
          const label = createMemo(() => shortLabel(xAxis ? xAxis.labels[i] : first.points[i].label,
            count === 1 ? inner() : Math.min(90, inner() / labels().length - 8)));
          const half = () => labelWidth(label()) / 2;
          const at = () => xAxis ? left() + (1 - xAxis.position(xAxis.ticks[i])) * inner() : x(i);
          const center = () => Math.max(left() + half(), Math.min(at(), left() + inner() - half()));
          return <text x={center()} y={height() + 34} text-anchor="middle" data-current={!scatter && i === active()}>
            {label()}
          </text>;
        }}</For>
        <Show when={bar && visible().every(s => s.points[active()].value === 0)}>
          <line x1={x(active()) - barWidth()/2} x2={x(active()) + barWidth()/2}
            y1={y(0)} y2={y(0)} stroke="currentColor" stroke-width="3"/>
        </Show>
        <Show when={!bar}>
          <line x1={x(active())} x2={x(active())} y1="12" y2={height() + 12} stroke="currentColor" opacity="0.55" stroke-dasharray="3 4"/>
        </Show>
        <For each={visible()}>{(series, order) =>
          <g fill={color(series)}>
            <Show when={!bar && !scatter}>
              <polyline points={series.points.map((p,i) => `${x(i)},${y(p.value)}`).join(' ')}
                fill="none" stroke={color(series)} stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"
                stroke-dasharray={dashes[props.series.indexOf(series)]}/>
            </Show>
            <For each={series.points}>{(point, index) => bar
              ? <rect x={x(index()) + (order() - visible().length / 2) * barWidth()}
                  y={Math.min(y(0), y(point.value))} width={barWidth() * 0.92}
                  height={Math.abs(y(0) - y(point.value))} rx={Math.min(3, barWidth() * 0.14)}
                  opacity={index() === active() ? 1 : 0.62}/>
              : <circle cx={x(index())} cy={y(point.value)} r={index() === active() ? 5.5 : scatter ? 4 : count > 24 ? 0 : 3}
                  stroke="var(--tcode-surface)" stroke-width="1.5"/>
            }</For>
          </g>
        }</For>
      </svg>
      <Show when={count > 1}>
        <input type="range" min="0" max={count - 1} step="1" value={selected()} aria-label={props.title + '数据点'}
          aria-valuetext={summary(selected())}
          style={{ left: `${left()}px`, width: `${inner()}px`, '--chart-thumb': bar ? `${step()}px` : '1px' }}
          onPointerMove={e => {
            if (e.pointerType !== 'mouse' || e.buttons) return;
            const bounds = e.currentTarget.getBoundingClientRect();
            const index = Math.round((e.clientX - bounds.left) / step() - (bar ? 0.5 : 0));
            setHover(Math.max(0, Math.min(count - 1, index)));
          }}
          onPointerLeave={() => setHover(undefined)} onPointerDown={() => setHover(undefined)}
          onKeyDown={() => setHover(undefined)} onInput={e => setSelected(e.currentTarget.valueAsNumber)}/>
      </Show>
    </div>
    <For each={visible()}>{s => <Show when={s.points[active()].description}>{description =>
      <p class="inline-chart-note">{props.series.length > 1 ? s.title + ' · ' : ''}{description()}</p>
    }</Show>}</For>
    <details class="inline-chart-data">
      <summary>查看数据表</summary>
      <div class="intelligent-page-table" role="region" aria-label={props.title + '数据表'} tabIndex={0}>
        <table><thead><tr><th scope="col">项目</th><Show when={scatter}><th scope="col">{first.x_label || 'X'}</th></Show><For each={props.series}>{s => <th scope="col">{s.title}</th>}</For></tr></thead>
          <tbody><For each={first.points}>{(point, index) =>
            <tr data-current={selected() === index()}>
              <th scope="row"><button type="button" onClick={() => setSelected(index())}>{point.label}</button></th>
              <Show when={scatter}><td>{point.x}</td></Show>
              <For each={props.series}>{s => <td>{value(s, index())}</td>}</For>
            </tr>
          }</For></tbody>
        </table>
      </div>
    </details>
  </div>;
}
