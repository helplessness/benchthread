import { describe, expect, it, vi, afterEach } from 'vitest';
import { type Job, type Target, computeClient, handoff } from './compute';
import {
  connections,
  deadline,
  fileTargets,
  localPath,
  matches,
  original,
  readLink,
  suggest,
  unlink,
} from './localCompute';

const live: Job = {
  request_id: 'r',
  execution_id: 'e',
  request_digest: 'd',
  instance_id: 'i',
  source: 'desktop',
  attempt: 1,
  revision: 4,
  target_id: 'copy',
  target_label: 'Copy',
  acceptance: 'accepted',
  accepted_ms: 1000,
  execution_state: 'running',
  handoff_state: 'independent',
  check_state: 'known',
  publication_state: 'none',
  allowed_actions: ['cancel'],
  run_deadline_ms: 20000,
  time_limits: { queue_deadline_ms: 4000, total_deadline_ms: 24000 },
};
const source = { session_id: 'same', workspace_id: 'project' };
const target = { site: 'station', binding: 'original-device' };
const link = { reference: 'SITE-LINK-b', target };
const sample: Target = {
  target_id: 'copy',
  tool: 'read_file',
  target_version: '1',
  contract_digest: 'c',
  label: '文件核对',
  output: { contract: 'artifact-bundle-v1' },
  files: [{ pointer: '/data', kind: 'file' }],
  input_schema: { properties: { data: { type: 'object' } }, required: ['data'] },
};

afterEach(() => vi.unstubAllGlobals());

describe('P7-A Desktop links', () => {
  it('offers only compatible file tools from the current catalog', () => {
    const alt = { ...sample, target_id: 'text', tool: 'other', label: '计算件数' };
    const offered = fileTargets([
      sample,
      { ...sample, context_revision: 'remote' },
      alt,
      { ...sample, files: [] },
      { ...sample, output: { contract: 'json' } },
      { ...sample, input_schema: {} },
    ]);
    expect(offered).toEqual([sample, alt]);
    expect(suggest('请帮我做文件核对。', offered)).toBe('copy');
    expect(suggest('请使用 ＣＯＰＹ。', offered)).toBe('copy');
    expect(suggest('请先做文件核对，再计算件数', offered)).toBe('');
    expect(suggest('不确定', offered)).toBe('');
    expect(suggest('请处理', [])).toBe('');
  });
  it('accepts only a project-relative path', () => {
    expect(localPath('/workspace/dir/file')).toBe('dir/file');
    expect(localPath('dir/test.txt')).toBe('dir/test.txt');
    for (const name of ['../x', 'dir/../x', '/other/dir', '/workspace/', '//x', 'a\\b', 'a\x00b'])
      expect(() => localPath(name)).toThrow();
  });
  it('uses the original absolute deadline and withdraws a positive hint at expiry', () => {
    expect(deadline(live)).toBe(20000);
    expect(deadline({ ...live, execution_state: 'queued' })).toBe(4000);
    expect(handoff(live, {}, 19999)).toBe('independent');
    expect(handoff(live, { later: true }, 19999)).toBe('later');
    expect(handoff(live, { later: true }, 20000)).toBe('unknown');
    expect(handoff({ ...live, stop_origin: 'deadline' }, {}, 19000)).toBe('unknown');
    expect(handoff(live, { stale: true }, 19000)).toBe('unknown');
  });
  it('rejects delayed, cross-execution and backwards projections', () => {
    expect(matches(live, { ...live, revision: 5 })).toBe(true);
    for (const field of [
      'instance_id',
      'request_id',
      'execution_id',
      'request_digest',
      'attempt',
      'target_id',
    ])
      expect(matches(live, { ...live, [field]: 'other' })).toBe(false);
    expect(matches(live, { ...live, revision: 3 })).toBe(false);
    expect(matches({ ...live, execution_state: 'succeeded' }, live)).toBe(false);
  });
  it('always reloads by the same opaque link and never sends a site job POST', async () => {
    const seen: unknown[] = [];
    const { signal } = new AbortController();
    vi.stubGlobal('fetch', async (url: string, options: RequestInit) => {
      expect(url).toBe('/api/desktop/compute');
      expect(options.signal).toBe(signal);
      expect(options.cache).toBe('no-store');
      const body = JSON.parse(options.body as string);
      seen.push(body);
      return Response.json({ job: live, reference: link.reference });
    });
    await connections(source, signal);
    const focus = { ...source, ...link };
    await readLink(focus, focus, signal);
    await unlink(source, link, signal);
    await original(link, signal);
    expect(seen).toEqual([
      { action: 'links', ...source },
      { action: 'linked', ...source, target, key: link.reference },
      { action: 'unlink', ...source, target, key: link.reference },
      { action: 'origin', workspace_id: '', session_id: '', target, key: link.reference },
    ]);
  });
  it('fails closed when a binding disappears, changes or a read is interrupted', async () => {
    const controller = new AbortController();
    const send = vi.fn(async () => Response.json({ job: live, reference: 'foreign' }));
    vi.stubGlobal('fetch', send);
    await expect(readLink(source, { ...link, target: null }, controller.signal)).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
    await expect(readLink(source, link, controller.signal)).rejects.toThrow();
    send.mockImplementation(async () => {
      controller.abort();
      return Response.json({ job: live, reference: link.reference });
    });
    await expect(readLink(source, link, controller.signal)).rejects.toThrow();
  });
  it('does not allow a station client to bind a local conversation or instruction', async () => {
    const send = vi.fn();
    vi.stubGlobal('fetch', send);
    const client = computeClient(
      { ...target, origin: 'https://s1.test', account: 'a', instance: 'i', tenant: 'lab', label: 'lab' },
      false,
      'project',
      'x'
    );
    await expect(
      client.submit({ request_id: 'r' }, { instruction: 'keep private', follow_up: true })
    ).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
  });
});
