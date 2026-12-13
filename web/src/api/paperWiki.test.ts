import { afterEach, expect, it, vi } from 'vitest';
import { deleteWikiEntityType, manageWikiEntityTypes, type WikiEntityType } from './paperWiki';

const item: WikiEntityType = {
  type_id: 'reading', display_name: '读物', status: 'approved', schema: {},
  page_count: 2, delete_token: 'reviewed-snapshot',
};

afterEach(() => vi.unstubAllGlobals());

it('does not submit a deletion without a reviewed snapshot', () => {
  const fetcher = vi.fn();
  vi.stubGlobal('fetch', fetcher);
  expect(() => deleteWikiEntityType('ws', { ...item, delete_token: undefined }, 'reading'))
    .toThrow('请刷新后重试');
  expect(fetcher).not.toHaveBeenCalled();
});

it.each([0, 2])('scopes deletion to the reviewed type and its %i pages', async page_count => {
  const fetcher = vi.fn(async (_url: string, _options?: RequestInit) =>
    new Response(JSON.stringify({ types: [{ ...item, page_count }] })));
  vi.stubGlobal('fetch', fetcher);
  const { types } = await manageWikiEntityTypes('ws');
  expect(fetcher.mock.calls[0][0]).toContain('include_all=true');
  await deleteWikiEntityType('ws', types[0], 'reading');
  const [url, options] = fetcher.mock.calls[1];
  const target = new URL(url, 'http://localhost');
  expect(options?.method).toBe('DELETE');
  expect(target.pathname).toBe('/api/paper-wiki/entity-types/reading');
  expect(Object.fromEntries(target.searchParams)).toEqual({
    workspace_id: 'ws', confirmation: 'reading', delete_token: 'reviewed-snapshot',
    ...(page_count ? { delete_pages: 'true' } : {}),
  });
});

it('does not retry a changed deletion scope with fresh confirmation on behalf of the user', async () => {
  const fetcher = vi.fn(async () =>
    new Response(JSON.stringify({ detail: '页面已变化' }), { status: 409 }));
  vi.stubGlobal('fetch', fetcher);
  await expect(deleteWikiEntityType('ws', item, 'reading')).rejects.toThrow('页面已变化');
  expect(fetcher).toHaveBeenCalledTimes(1);
});
