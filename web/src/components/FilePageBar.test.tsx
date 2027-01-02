import { renderToString } from 'solid-js/web';
import { expect, it } from 'vitest';
import FilePageBar, { directoryParams, filePage, manifestPage } from './FilePageBar';

it('sends the prefix and offset to the workspace and does not re-slice server pages', () => {
  const params = directoryParams('a/b', 50, '论文_1%');
  expect(Object.fromEntries(params)).toEqual({path: 'a/b', limit: '50', offset: '50', name_prefix: '论文_1%'});
  expect(directoryParams('', 0, '').has('name_prefix')).toBe(false);
  const server = [{ name: '论文_1%.pdf' }];
  expect(filePage(server, 50, '论文_1%', null).items).toEqual(server);
  expect(filePage([], 50, '', 100).next).toBe(100);
});

it('pages a legacy directory after filtering and bounds even oversized responses', () => {
  const files = Array.from({length: 10000}, (_, i) => ({name: `Run-${i}`}));
  const filtered = files.filter(f => f.name.startsWith('Run-9'));
  const page = filePage(files, 50, 'run-9');
  expect(page.items).toEqual(filtered.slice(50, 100));
  expect(page.next).toBe(100);
  expect(filePage(files, 9950).next).toBeNull();
  expect(filePage(files, 0, '', null).items).toHaveLength(50);
});

it('previews and saves use absolute manifest member numbers, including on the last page', () => {
  const files = Array.from({length: 121}, (_, i) => ({relative_path: `row-${i}.json`}));
  const rows = [0, 50, 100].map(offset => manifestPage(files, offset));
  expect(rows.map(r => r.next)).toEqual([50, 100, null]);
  expect(rows.flatMap(r => r.items)).toEqual(files.map((file, member) => ({ file, member })));
  expect(rows[1].items[0].file).toBe(files[50]);
  expect(rows[2].items[20].member).toBe(120);
});

it('keeps navigation out of small folders, keeps search reset visible and supports empty later pages', () => {
  const view = (offset: number, next: number | null, prefix?: string, count = 0) =>
    renderToString(() => <FilePageBar label="文件夹分页" offset={offset} next={next} prefix={prefix}
      count={count} busy={false} change={() => {}} />);
  expect(view(0, null, '', 4)).not.toContain('上一页');
  expect(view(0, null, 'test')).toContain('清除');
  expect(view(0, 50, '')).toContain('查找');
  expect(view(50, null)).toContain('上一页');
  expect(view(50, null)).not.toContain('查找');
  expect(view(50, null, '', 7)).toContain('51–57');
  expect(view(50, null, '', 1)).toContain('第 51 项');
  expect(view(50, null, '', 1)).not.toContain('51–51');
  expect(view(50, null, '', 0)).toContain('无结果');
});
