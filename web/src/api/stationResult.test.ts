import { afterEach, expect, it, vi } from 'vitest';
import { readStationResult } from './compute';

let scope = 'initial';
vi.mock('../siteSession', () => ({siteScope: () => scope, siteUser: () => ({instance_id: 'example'})}));

const key = 'exec-' + '7'.repeat(32);
const expected = {tile: false, entries: [0, null], text: '<b>raw</b>', report: 'x'.repeat(4096)};
const receipt = {instance_id: 'example', execution_id: key, revision: 7, execution_state: 'succeeded',
  handoff_state: 'finished', check_state: 'known', result: expected};
const signal = new AbortController().signal;
afterEach(() => { scope = 'initial'; vi.unstubAllGlobals(); });

it('reads an entire receipt only from this station, preserving JSON, without a provider call', async () => {
  const get = vi.fn().mockResolvedValue(Response.json(receipt));
  vi.stubGlobal('fetch', get);
  await expect(readStationResult('../local', 7, signal)).rejects.toThrow();
  expect(JSON.parse((await readStationResult(key, 7, signal))!)).toEqual(expected);
  expect(get).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledWith('/api/v1/compute/jobs/'+key, expect.objectContaining({redirect: 'error', cache: 'no-store'}));
});

it.each([{revision: 8}, {instance_id: 'other'}, {execution_id: 'other'}, {artifact: {}}, {result: []},
  {check_state: 'unknown'}, {execution_state: 'failed'}, {handoff_state: 'unknown'}, {result_available: false}])
('does not show a changed or unverified receipt %o', async patch => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({...receipt, ...patch})));
  expect(await readStationResult(key, 7, signal)).toBeNull();
});

it('discards an old response across an account change or explicit revocation', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(Response.json(receipt))
    .mockResolvedValueOnce(new Response('', {status: 403})));
  const response = readStationResult(key, 7, signal);
  scope = 'another session';
  expect(await response).toBeNull();
  expect(await readStationResult(key, 7, signal)).toBeNull();
});
