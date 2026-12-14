import {describe, expect, it} from 'vitest';
import {preserveRows} from './preserveRows';

describe('preserveRows', () => {
  const rows = [{id:'first', instruction:'one', schedule:{days:[1]}}, {id:'second', instruction:'two', schedule:{days:[2]}}];
  it('does not unmount untouched menus and disclosures when a poll returns new JSON objects', () => {
    expect(preserveRows(rows, structuredClone(rows))).toBe(rows);
    const next = preserveRows(rows, structuredClone(rows).reverse());
    expect(next[0]).toBe(rows[1]);
    expect(next[1]).toBe(rows[0]);
  });
  it('retains only identical scoped versions when server messages are replayed', () => {
    const records = [{ session:'A', revision:'1', title:'图解' }];
    const key = (r: typeof records[number]) => JSON.stringify([r.session, r.revision]);
    expect(preserveRows(records, structuredClone(records), key)).toBe(records);
    expect(preserveRows(records, [{ ...records[0], session:'B' }],key)[0]).not.toBe(records[0]);
    expect(preserveRows(records, [{ ...records[0], revision:'2' }],key)[0]).not.toBe(records[0]);
  });
  it('reflects changed fields, inserted records and removals', () => {
    const edited = structuredClone(rows[0]);
    edited.schedule.days.push(2);
    const next = preserveRows(rows, [edited,{...rows[1],id:'new'}]);
    expect(next[0]).toBe(edited);
    expect(next[1].id).toBe('new');
    expect(preserveRows(rows, [])).toEqual([]);
  });
});
