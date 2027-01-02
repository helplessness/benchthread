import type { PageSection } from '../api/intelligentPage';

export type ChartSeries = Extract<PageSection, { type: 'chart' }>;

// A message references a saved revision. Never overlay incompatible series,
// including after the reader has switched to a different revision.
export function alignedCharts(sections: PageSection[]): ChartSeries[] | undefined {
  const first = sections[0];
  if (first?.type !== 'chart' || sections.length > 4 || !first.points.length) return;
  if (sections.every((s): s is ChartSeries =>
    s.type === 'chart' && !s.hidden && s.unit === first.unit && s.chart_type === first.chart_type
    && s.x_label === first.x_label
    && s.points.length === first.points.length && s.points.length <= 50
    && s.points.every((p, index) => p.label === first.points[index].label && Number.isFinite(p.value)
      && p.x === first.points[index].x && (s.chart_type !== 'scatter' || Number.isFinite(p.x)))
  )) return sections;
}

// A model may append an explanation or a separate chart of the differences.
// Keep neighboring comparable series together, without swallowing a section
// that a page button can independently show, hide or focus.
export function mixedChartGroups(sections: PageSection[]) {
  const targets = new Set(sections.flatMap(s => s.type === 'button' && s.action === 'show' ? [s.target_id] : []));
  const groups = new Map<string, ChartSeries[]>();
  for (let start = 0; start < sections.length; ) {
    const first = sections[start++];
    if (first.type !== 'chart' || targets.has(first.id)) continue;
    const series = [first];
    while (start < sections.length && series.length < 4) {
      const next = sections[start];
      if (next.type !== 'chart' || targets.has(next.id) || !alignedCharts([first, next])) break;
      series.push(next);
      start++;
    }
    if (series.length > 1) for (const chart of series) groups.set(chart.id, series);
  }
  return groups;
}

// Keep bars anchored to zero. Lines may show detail in a small interval.
export function chartAxis(values: number[], bar: boolean) {
  let low = Math.min(...values);
  let high = Math.max(...values);
  if (bar) {
    low = Math.min(0, low);
    high = Math.max(0, high);
  }
  if (low === high) {
    const padding = Math.abs(low) * 0.1 || 1;
    if (low !== 0) low -= padding;
    high += padding;
  }
  const rough = Math.max((high - low) / 4, Number.EPSILON * Math.max(Math.abs(low), Math.abs(high)), 1e-300);
  const base = 10 ** Math.floor(Math.log10(rough));
  const step = ([1, 2, 2.5, 5, 10].find(n => n * base >= rough) ?? 10) * base;
  const bottom = Math.floor(low / step);
  const top = Math.ceil(high / step);
  // Multiplying back can round the boundary just inside the data range.
  const min = Math.min(low, bottom * step);
  const max = Math.max(high, top * step);
  const ticks = Array.from({ length: Math.min(8, top - bottom + 1) }, (_, i) => (bottom + i) * step);
  // Scientific notation at fixed precision can give different ticks the
  // same label when a short interval is far from zero.
  let digits = 4;
  let labels = ticks.map(t => axisLabel(t, digits));
  while (new Set(labels).size < labels.length && digits < 17) {
    digits++;
    labels = ticks.map(t => axisLabel(t, digits));
  }
  return { ticks, labels, position: (value: number) => (max - value) / (max - min || 1) };
}

function axisLabel(value: number, digits: number) {
  const magnitude = Math.abs(value);
  const rounded = Number(value.toPrecision(digits));
  if (magnitude >= 1e6 || (magnitude > 0 && magnitude < 0.001)) {
    const scientific = rounded.toExponential().replace('e+', 'e');
    if (scientific.length <= String(rounded).length) return scientific;
  }
  return String(rounded);
}

export function labelIndices(count: number, width: number) {
  if (count === 1) return [0];
  const intervals = Math.min(count - 1, Math.max(1, Math.floor(width / 70)));
  return Array.from({ length: intervals + 1 }, (_, i) => Math.round(i * (count - 1) / intervals));
}

const charWidth = (char: string) => char.codePointAt(0)! < 128 ? 7 : 12;
export const labelWidth = (label: string) => Array.from(label).reduce((w, c) => w + charWidth(c), 0);

export function shortLabel(label: string, width: number) {
  if (labelWidth(label) <= width) return label;
  // Keep distinguishing suffixes, e.g. the month in a long date.
  const chars = Array.from(label);
  let left = 0, right = chars.length, used = charWidth('…');
  while (left < right) {
    const fromLeft = left <= chars.length - right;
    used += charWidth(chars[fromLeft ? left : right - 1]);
    if (used > width) break;
    if (fromLeft) left++;
    else right--;
  }
  return chars.slice(0, left).join('') + '…' + chars.slice(right).join('');
}
