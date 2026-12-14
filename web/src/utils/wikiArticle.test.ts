import { expect, it } from 'vitest';
import { wikiReadingText, wikiTypeTone } from './wikiArticle';
import { wikiLeadMatcher } from './wikiInline';
import type { WikiPage } from '../api/paperWiki';

it('keeps category accents distinct and stable across directory/filter order', () => {
  const types = ['gene', 'method', 'mutation', 'paper', 'protein', 'reading', 'compound'];
  expect(new Set(types.map(wikiTypeTone)).size).toBe(7);
  const custom = wikiTypeTone('自定义类型');
  expect(types.map(wikiTypeTone)).toContain(custom);
  expect(wikiTypeTone('自定义类型')).toBe(custom);
});

it('emphasizes the current name once, preserving longer neighbours, boundaries and links', () => {
  const matcher = wikiLeadMatcher({
    page_id: 'self', title: 'Ex-1', aliases: ['本条目'], page_type: 'reading',
    inline_entities: [{page_id: 'other', page_type: 'reading', title: 'Ex-10', labels: ['Ex-10']}],
  } as WikiPage);
  const text = 'Ex-10、EX-11、Ｅｘ-１、Ex-1、本条目';
  const parts = matcher(text);
  expect(parts.map(p => p.text).join('')).toBe(text);
  expect(parts.filter(p => p.target).map(p => p.target?.page_id)).toEqual(['other', 'self']);
  expect(parts.find(p => p.target?.page_id === 'self')?.text).toBe('Ｅｘ-１');
});

it('removes an exact exported copy even when a type or section was renamed', () => {
  const body = '简介。\n\n## 旧版标题\n\n- 甲。\n- 乙。\n\n## 相关实体\n\n- 指向：条目';
  expect(wikiReadingText(body, '简介。', ['甲。','乙。','指向：条目'])).toBe('');
});

it('keeps distinct text, manually linked phrases, unmatched evidence and checklists', () => {
  const body = '## 自定义\n\n- 已展示\n- 还没有展示\n- [已展示](wiki:dest)\n- 已展示 [evidence:ref]\n- [ ] 已展示\n\n## 结尾\n\n另有一段。';
  const result = wikiReadingText(body, '', ['已展示']);
  expect(result).not.toContain('- 已展示\n');
  expect(result).toContain('## 自定义');
  expect(result).toContain('- 还没有展示\n- [已展示](wiki:dest)');
  expect(result).toContain('[evidence:ref]');
  expect(result).toContain('- [ ] 已展示');
  expect(result).toContain('## 结尾\n\n另有一段。');
});

it('leaves standalone Markdown, code, nested lists, tables and reference links intact', () => {
  const body = '    代码\n\n## 记录\n\n- 示例\n  - 子条目\n\n~~~md\n- 示例\n~~~\n\n| 字段 |\n|---|\n| 示例 |\n\n[更多][ref]\n\n[ref]: https://example.com';
  expect(wikiReadingText(body, '', ['示例'])).toBe(body);
  expect(wikiReadingText(body, '', [])).toBe(body);
  expect(wikiReadingText('独有正文', '简介', [])).toBe('独有正文');
});

it('retains links and formatting even if the structured data contains literal markup', () => {
  const intro = '[名称](wiki:dest)';
  const items = ['`名称`', '**重点**', '[名称](wiki:dest)'];
  const text = intro + '\n\n## 笔记\n\n- ' + items.join('\n- ');
  expect(wikiReadingText(text, intro, items)).toBe(text);
});
