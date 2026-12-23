import { describe, expect, it } from 'vitest';
import { siteMarkup } from './siteMarkdown';
describe('untrusted station text', () => {
  it('retains headings, lists, emphasis, fenced text and tables', () => {
    const html = siteMarkup('# 任务\n\n- **结果**\n\n|A|B|\n|---|---|\n|1|2|\n\n```txt\n<x>\n```');
    for (const tag of ['<h1>', '<li>', '<strong>结果</strong>', '<table>', '<code>&lt;x&gt;']) expect(html).toContain(tag);
  });
  it('does not create an image, frame, URI or active local reference even before sanitizing', () => {
    const html = siteMarkup('![图](https://example.test/a) [路径](file:///fake) <img src=x> <iframe> [跳转](javascript:void(0))');
    expect(html).not.toMatch(/<(img|iframe|a\b|script)|https:|file:|javascript:/i);
  });
});
