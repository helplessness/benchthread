import { describe, expect, it } from 'vitest';
import { csvPreview } from './csvPreview';
import { csvSeries, scaledValue, sortedCsvIndices } from './csvSeries';

const parse = (text:string) => csvSeries(csvPreview(text).rows);
describe('local CSV chart data', () => {
  it('preserves zero and missing readings and sorts only the table, keeping empty values last', () => {
    const series = parse('站点,值\n甲,0\n乙,\n丙,-1.2e-3\n丁,2.4\n戊,NA');
    expect(series.preferred.values).toEqual([0,null,-.0012,2.4,null]);
    expect(sortedCsvIndices(series,{column:1,order:'ascending'})).toEqual([2,0,3,1,4]);
    expect(sortedCsvIndices(series,{column:1,order:'descending'})).toEqual([3,0,2,1,4]);
    expect(sortedCsvIndices(series)).toEqual([0,1,2,3,4]);
    expect(series.label(0)).toBe('甲');
    expect(series.rows[2][1]).toBe('-1.2e-3');
  });

  it('leaves identifiers, text, mixed units, and invalid numbers in the table', () => {
    expect(parse('序号,文本,值\n1,a,5%\n2,b,2').metrics).toEqual([]);
    expect(parse('id,数值\n1,1e888\n2,2').metrics).toEqual([]);
    expect(parse('序号,大数\n1,99999999999999999999\n2,4').metrics).toEqual([]);
    expect(parse('列头\n,A,B').labels).toEqual(['列头','列 2','列 3']);
    expect(scaledValue(5,{min:5,max:5})).toBe(.5);
  });

  it('uses real bounds only and rejects inverted or missing intervals', () => {
    const span = parse('地点,最高 °C,最低 °C\n甲,20,10\n乙,0,-5').interval!;
    expect(span.low.values).toEqual([10,-5]);
    expect(span.high.values).toEqual([20,0]);
    for(const rows of ['Min,Max\n1,0\n2,3','最低,最高\n,4\n1,2\n2,3','最小值 m,最大值 cm\n0,2\n1,2']) {
      expect(parse(rows).interval).toBeUndefined();
    }
  });

  it('recognizes unique calendar dates, including leap days, without changing time zones', () => {
    expect(parse('日期,值\n2024-02-29,1\n2024-03-01,2').dates).toEqual(['2024-02-29','2024-03-01']);
    expect(parse('日期,值\n2023-02-29,1\n2023-03-01,2').dates).toBeUndefined();
    expect(parse('日期,值\n2024-03-01,1\n2024-03-01,2').dates).toBeUndefined();
  });

  it('maps only a complete, unique coordinate grid to the original display rows', () => {
    const rows = 'x,y,z\n2,0,9\n0,3,7\n0,0,0';
    const complete = parse(rows+'\n2,3,4');
    expect(complete.grid?.indices).toEqual([[2,0],[1,3]]);
    expect(complete.preferred.label).toBe('z');
    expect(complete.label(1)).toBe('x 0 · y 3');
    expect(parse(rows).grid).toBeUndefined();
    expect(parse(rows+'\n2,0,4').grid).toBeUndefined();
    expect(parse('x,y\n1,3\n2,4').grid).toBeUndefined();
  });
});
