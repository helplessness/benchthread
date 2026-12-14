/** All chart coordinates point to the original row, independent of the table sort. */
export type CsvMetric = { column: number; label: string; values: (number | null)[]; min: number; max: number };
export type CsvSort = { column: number; order: 'ascending' | 'descending' };
export type CsvGrid = { x: CsvMetric; y: CsvMetric; indices: number[][] };

function numericColumn(rows: string[][], column: number, label: string): CsvMetric[] {
  const values: (number | null)[] = [];
  for (const row of rows) {
    const field = row[column]?.trim();
    if (!field || /^(na|n\/a|null|nan|—)$/i.test(field)) { values.push(null); continue; }
    if (!/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(field)) return [];
    const value = Number(field);
    if (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value))) return [];
    values.push(value);
  }
  const numbers = values.filter((v): v is number => v !== null);
  if (numbers.length < 2) return [];
  return [{column, label, values, min: Math.min(...numbers), max: Math.max(...numbers)}];
}

function coordinateGrid(metrics: CsvMetric[]): CsvGrid | undefined {
  const x = metrics.find(m => /^(x|longitude|lon|lng|经度)$/i.test(m.label));
  const y = metrics.find(m => /^(y|latitude|lat|纬度)$/i.test(m.label));
  if (!x || !y || x.values.includes(null) || y.values.includes(null)) return;
  const sorted = (m: CsvMetric) => [...new Set(m.values)].sort((a,b)=>a!-b!);
  const xs = sorted(x), ys = sorted(y);
  if (xs.length < 2 || ys.length < 2 || xs.length * ys.length !== x.values.length) return;
  const indices = ys.map(() => xs.map(() => -1));
  for (let i = 0; i < x.values.length; i++) {
    const row = indices[ys.indexOf(y.values[i])], column = xs.indexOf(x.values[i]);
    if (row[column] !== -1) return;
    row[column] = i;
  }
  return {x, y, indices};
}

function distinctDays(rows: string[][], column: number) {
  const dates = rows.map(row => row[column]?.trim() || '');
  if (new Set(dates).size !== dates.length || dates.some(day => {
    if (!/^\d{4}-\d\d-\d\d$/.test(day)) return true;
    const time = Date.parse(day);
    return !Number.isFinite(time) || new Date(time).toISOString().slice(0,10) !== day;
  })) return;
  return dates;
}

export function csvSeries(data: string[][]) {
  const rows = data.slice(1);
  const labels = Array.from({length: Math.max(0,...data.map(row => row.length))}, (_, i) => data[0][i]?.trim() || `列 ${i+1}`);
  const numeric = labels.flatMap((label, i) => numericColumn(rows, i, label));
  const grid = coordinateGrid(numeric);
  const metrics = numeric.filter(m => m !== grid?.x && m !== grid?.y && !/^(id|index|序号|编号|#)$/i.test(m.label));
  const labelColumn = labels.findIndex((_,i) => !metrics.some(m => m.column === i));
  const dates = labels.map((_,i) => i).filter(i => /^\d{4}-\d\d-\d\d$/.test(rows[0]?.[i]?.trim()))
    .map(i=>distinctDays(rows,i)).find(Boolean);
  const low = metrics.find(m => /^(min(?:imum)?\b|最小值?|最低值?|下限)/i.test(m.label));
  const high = metrics.find(m => /^(max(?:imum)?\b|最大值?|最高值?|上限)/i.test(m.label));
  const interval = low && high && low.values.every((v,i) => v !== null && high.values[i] !== null && v <= high.values[i]!)
    && low.label.replace(/^(min(?:imum)?|最小值?|最低值?|下限)/i,'').trim() === high.label.replace(/^(max(?:imum)?|最大值?|最高值?|上限)/i,'').trim()
    ? {low, high} : undefined;
  const preferred = metrics.find(m => m !== low && m !== high && !m.values.includes(null)) || metrics[0];
  const label = (i: number) => grid ? `${grid.x.label} ${grid.x.values[i]} · ${grid.y.label} ${grid.y.values[i]}`
    : rows[i]?.[labelColumn] || `第 ${i+1} 条`;
  return {rows, labels, numeric, metrics, grid, dates, interval, preferred, label};
}

export function sortedCsvIndices(series: ReturnType<typeof csvSeries>, sort?: CsvSort) {
  const result = series.rows.map((_, index) => index);
  if (!sort) return result;
  const column = sort.column, metric = series.numeric.find(m => m.column === column);
  const value = (i: number) => metric ? metric.values[i] : series.rows[i][column]?.trim() || null;
  const collator = new Intl.Collator(undefined, { numeric: true });
  return result.sort((a,b) => {
    const left = value(a), right = value(b);
    if (left === null || right === null) return Number(left === null) - Number(right === null);
    const delta = typeof left === 'number' && typeof right === 'number' ? left-right : collator.compare(String(left),String(right));
    return sort.order === 'ascending' ? delta : -delta;
  });
}

export function scaledValue(value: number, {min,max}: Pick<CsvMetric,'min'|'max'>) {
  return min === max ? .5 : (value-min)/(max-min);
}
