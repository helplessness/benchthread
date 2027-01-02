import { describe, expect, it } from 'vitest';
import {
  autoEmbedStandaloneImagePaths,
  getInlineFileUrl,
  isImageFileRef,
  isLocalFileRef,
  normalizeInlineFilePath,
  publishedFileAliases,
  splitImageAttachments,
  toInlineImageMarkdown,
  toInlineHref,
} from './inlineFiles';

describe('inline workspace images', () => {
  it('lifts only generated image blocks without changing code, other files or prose', () => {
    const path = '/workspace/project-inputs/草图 (2)[v1].png';
    const name = '草图 (2)[v1].png';
    const block = '### File: ' + name + '\n\n' + toInlineImageMarkdown(path, name);
    const note = '### File: notes.md\nPath: upload/notes.md';
    const code = ['```md', '', block, '', '```'].join('\n');
    const prose = '请继续\n\n![示例](other.png)\n\n' + code;
    const content = [prose, block, note, block].join('\n\n');
    expect(splitImageAttachments(content)).toEqual({
      text: [prose, note].join('\n\n'), images: [{ name, path }, { name, path }],
    });
    expect(splitImageAttachments(block.replace(/\n/g, '\r\n'))).toEqual({ text: '', images: [{ name, path }] });
    for (const example of [code, '### File: a.png\n\n![b.png](b.png)',
      '### File: a.png\n\n![a.png](https://example.org/a.png)', '### File: a.png\n\n普通正文']) {
      expect(splitImageAttachments(example)).toEqual({ text: example, images: [] });
    }
  });
  it('leaves extension hints and wildcard examples inert while actual files stay clickable', () => {
    for (const hint of ['.yaml', '.YML', '.sdf', '*.cif', 'reports/*.json']) {
      expect(isLocalFileRef(hint)).toBe(false);
    }
    for (const file of ['sample.yml', 'item001/structure.cif', 'ester.sdf', './.yaml', '.data.yaml']) {
      expect(isLocalFileRef(file)).toBe(true);
    }
  });

  it('resolves only unique, successful publishes in the supplied turn', () => {
    const first = 'native-' + '1'.repeat(32);
    const second = 'native-' + '2'.repeat(32);
    const receipt = (job: string, paths: string[]) => ({
      tool_name: 'exec', call_id: job, arguments: {}, state: 'completed' as const,
      metadata: { sandbox: true, sandbox_job_id: job, published_outputs: paths.map(path => ({ path })) },
    });
    const aliases = publishedFileAliases([
      receipt(first, [`artifacts/local/${first}/out/result.xlsx`, `artifacts/local/${first}/out/docs.pdf`,
        `artifacts/local/${first}/../skip.txt`, `artifacts/local/${second}/wrong.txt`]),
      receipt(second, [`/workspace/artifacts/local/${second}/out/docs.pdf`]),
      {...receipt(second, [`artifacts/local/${second}/out/failed.txt`]), state: 'error'},
    ]);
    expect([...aliases]).toEqual([['out/result.xlsx', `/workspace/artifacts/local/${first}/out/result.xlsx`]]);
  });
  it('keeps the managed source in desktop link targets and inline URLs only', () => {
    for (const desktop of [false, true]) {
      for (const rel of ['project-inputs/hash/report.txt', 'artifacts/jobs/job/report.txt', 'artifacts/local/job/report.txt']) {
        const path = '/workspace/' + rel;
        expect(normalizeInlineFilePath(path, desktop)).toBe(desktop ? path : rel);
        expect(new URL(getInlineFileUrl(path, '', desktop), 'http://test').searchParams.get('path')).toBe(desktop ? path : rel);
        expect(normalizeInlineFilePath(rel, desktop)).toBe(rel);
      }
      expect(normalizeInlineFilePath('/workspace/docs/report.txt', desktop)).toBe('docs/report.txt');
      expect(normalizeInlineFilePath('/workspace/upload/guest.sdf', desktop)).toBe('upload/guest.sdf');
      expect(normalizeInlineFilePath('@roots/primary/guest.sdf', desktop)).toBe('@roots/primary/guest.sdf');
    }
  });
  it('recognizes workspace artifacts regardless of extension', () => {
    for (const file of ['sample.fasta', 'README']) {
      expect(toInlineHref('artifacts/local/job/' + file)).toMatch(/^\/api\/files\/inline/);
    }
  });
  it('routes workspace ZIP references to downloads and preserves external links', () => {
    expect(toInlineHref('archive.zip', 'ws')).toBe('/api/files/download?path=archive.zip&workspace_id=ws');
    expect(toInlineHref('https://example.com/archive.zip')).toBe('https://example.com/archive.zip');
  });

  it('maps the sandbox workspace root to a browser-visible workspace path', () => {
    expect(normalizeInlineFilePath('/workspace/docs/figure.png')).toBe('docs/figure.png');
    expect(getInlineFileUrl('/workspace/docs/figure.png', 'research')).toBe(
      '/api/files/inline?path=docs%2Ffigure.png&workspace_id=research',
    );
  });

  it('recognizes local images but not remote images', () => {
    expect(isImageFileRef('artifacts/plot.webp')).toBe(true);
    expect(isImageFileRef('https://example.com/plot.webp')).toBe(false);
  });

  it('routes a relative Excel artifact through the workspace file API', () => {
    expect(toInlineHref('artifacts/local/job/primers.xlsx', 'ws1', true)).toBe(
      '/api/files/inline?path=artifacts%2Flocal%2Fjob%2Fprimers.xlsx&workspace_id=ws1',
    );
    expect(toInlineHref('https://example.com/primers.xlsx')).toBe('https://example.com/primers.xlsx');
  });

  it('embeds a standalone image path without changing code fences', () => {
    const content = [
      '结果如下：',
      '/workspace/artifacts/plot.png',
      '```text',
      '/workspace/artifacts/debug.png',
      '```',
    ].join('\n');

    const rendered = autoEmbedStandaloneImagePaths(content);

    expect(rendered).toContain('![plot.png](/workspace/artifacts/plot.png)');
    expect(rendered).toContain('```text\n/workspace/artifacts/debug.png\n```');
  });

  it('does not mistake a prose sentence ending in an image name for a complete path', () => {
    const content = '文件已验证：page_2_figure_1.png';
    expect(autoEmbedStandaloneImagePaths(content)).toBe(content);
  });

  it('builds safe Markdown for an uploaded image path', () => {
    expect(toInlineImageMarkdown('/workspace/upload/my plot.png', 'my [plot].png')).toBe(
      '![my \\[plot\\].png](</workspace/upload/my plot.png>)',
    );
    expect(toInlineImageMarkdown('/workspace/upload/report.pdf', 'report')).toBe('');
  });
});
