import { describe, expect, it } from 'vitest';
import { displayCell, visibleRows } from './researchCompare';

const rows = [null, 0, 10, 2].map((v, index) => ({
  label: 'Option ' + index, candidate_id: String(index),
  fields: { margin: v }, details: [], sources: index === 2 ? ['Ref'] : [],
}));
const data = { candidates: rows, sort: {key: 'margin', order: 'desc' as const} };

describe('comparison data', () => {
  it('keeps unknowns last in either direction and preserves the canonical order', () => {
    expect(visibleRows(data, '', false, '', false).map(c=>c.fields.margin)).toEqual([10, 2, 0, null]);
    expect(visibleRows(data, '', false, 'margin', false).map(c=>c.fields.margin)).toEqual([0, 2, 10, null]);
    expect(rows[0].fields.margin).toBeNull();
  });
  it('filters by references without requiring a specific database or field', () => {
    expect(visibleRows(data, 'opt', true, '', false)).toEqual([rows[2]]);
    expect(visibleRows(data, '10', false, '', false)).toEqual([rows[2]]);
    expect(displayCell(false)).toBe('否');
    expect(displayCell(0)).toBe('0');
    expect(displayCell(null)).toBe('未知');
  });
});
