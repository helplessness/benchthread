import { readFileSync } from 'node:fs';
import { expect, it } from 'vitest';

it('keeps Wiki controls unclipped and adapts to inspector width, not window width', () => {
  const source = readFileSync(new URL('./PaperWikiWorkspace.tsx', import.meta.url), 'utf8');
  const css = readFileSync(new URL('../interface.css', import.meta.url), 'utf8');
  expect(source).not.toContain('max-h-[20%]');
  const menu = readFileSync(new URL('./WikiMenu.tsx', import.meta.url), 'utf8');
  expect(source).toContain('<WikiMenu label="更多操作" compact>');
  expect(source).toContain('aria-label="自然语言操作 Wiki"');
  expect(menu).toContain('popover="auto"');
  expect(menu).toContain("e.key === 'Escape'");
  expect(source.match(/paper-wiki-body flex min-h-0/g)).toHaveLength(2);
  const articleCss = readFileSync(new URL('./WikiArticle.css', import.meta.url), 'utf8');
  expect(articleCss).toMatch(/\.paper-wiki-workspace\s*\{\s*container-type:\s*inline-size/);
  expect(css).toContain('@container (max-width:560px)');
  expect(css).toContain('form>input{flex-basis:180px}');
});

it('reserves note editing space in the shared workspace layout', () => {
  const source = readFileSync(new URL('./PaperWikiWorkspace.tsx', import.meta.url), 'utf8');
  const css = readFileSync(new URL('./StudioShell.css', import.meta.url), 'utf8');
  expect(source).toContain('hidden={Boolean(selectedPage())}');
  expect(source).toContain('hidden={!selectedPage()}');
  expect(source).toContain('minHeight={320}');
  expect(source).toContain('aria-label="编辑 Wiki 用户笔记"');
  expect(source).toContain("height: 'min(860px, 92vh)'");
  expect(css).toContain('.wiki-notes-editor-actions{position:sticky;bottom:0');
  expect(css).toContain('@container (max-width:480px)');
});
