import { expect, it } from 'vitest';
import { wikiMatcher } from './wikiInline';

const entity = (id: string, ...labels: string[]) => ({
  page_id: id, page_type: 'concept', title: labels[0], labels,
});
const match = wikiMatcher({
  page_id: 'self',
  inline_entities: [
    entity('self', '自己'),
    entity('short', 'EP', 'Example protein', '示例蛋白', '共享别名'),
    entity('long', 'EP-2', '示例蛋白复合物', 'A+B (II)', '共享别名'),
    entity('single', 'X'),
    entity('unicode', 'Fiancé'),
  ],
});
const links = (text: string) => {
  const parts = match(text);
  expect(parts.map(part => part.text).join('')).toBe(text);
  return parts.filter(part => part.target).map(part => [part.target!.page_id, part.text]);
};

it('prefers the longest authorized label and keeps literal punctuation', () => {
  expect(links('示例蛋白复合物与示例蛋白')).toEqual([['long','示例蛋白复合物'], ['short','示例蛋白']]);
  expect(links('A+B (II), AAB II, Example   protein.')).toEqual([['long','A+B (II)'], ['short','Example   protein']]);
});

it('preserves the original text and offsets for compatibility forms', () => {
  expect(links('📘 ﬁance\u0301：ＥＰ-２，与ep。')).toEqual([['unicode','ﬁance\u0301'], ['long','ＥＰ-２'], ['short','ep']]);
});

it('does not guess ambiguous, unknown, self or partial names', () => {
  expect(links('自己、X、共享别名、PEP、EP-3、EP_6、EP42、XEP-2、未收录、https://site.test/EP')).toEqual([]);
  expect(wikiMatcher(null)('EP')).toEqual([{text:'EP'}]);
});

it('links once per entity in each paragraph, including formatted text nodes', () => {
  const seen = new Set<string>();
  expect(match('EP', seen)[0].target?.page_id).toBe('short');
  expect(match('和示例蛋白', seen)).toEqual([{text:'和示例蛋白'}]);
  expect(links('EP 又称示例蛋白。')).toEqual([['short','EP']]);
});
