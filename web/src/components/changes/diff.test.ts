import { describe, expect, it } from 'vitest';
import { parseDiff, sideBySide } from './diff';

describe('reviewing a unified patch', () => {
  it('numbers both sides across hunks and keeps code that looks like a header', () => {
    const diff = parseDiff([
      '--- a/old', '+++ b/new', '@@ -11,3 +11,4 @@ def example():',
      ' start', '--- old', '+++ new', '+', ' end', '@@ -34 +35,0 @@', '-last', '\\ No newline at end of file',
    ].join('\n'));
    expect([diff.added, diff.removed]).toEqual([2, 2]);
    expect(diff.hunks[1].lines[0]).toMatchObject({ text: 'last', before: 34 });
    expect(diff.hunks[1].lines[1].kind).toBe('note');
    expect(sideBySide(diff.hunks[0].lines).map(row => [row.left?.before, row.right?.after])).toEqual([
      [11, 11], [12, 12], [undefined, 13], [13, 14],
    ]);
  });

  it('keeps deletion-only and insertion-only runs separate when showing just changes', () => {
    const diff = parseDiff('@@ -1,3 +1,3 @@\n-removed\n middle\n+added\n end\n');
    const pairs = sideBySide(diff.hunks[0].lines).filter(p => p.left?.kind !== 'same');
    expect(pairs.map(p => [p.left?.text, p.right?.text])).toEqual([['removed', undefined], [undefined, 'added']]);
  });
});
