import { afterEach, expect, it, vi } from 'vitest';
import { isStructurePath, maxStructureBytes, readStructure, structureRecords } from './files';

afterEach(() => vi.unstubAllGlobals());

it('uses the same format list in a preview and a full structure workspace', () => {
  for (const ext of ['SDF','pdb','mmCIF','cif','mol2']) expect(isStructurePath('/dir/a.' + ext)).toBe(true);
  for (const path of ['a.sdf.zip', 'a.pdb.html', 'sdf', 'a.sdf/notes.txt']) expect(isStructurePath(path)).toBe(false);
});

it('splits only on complete SDF record terminators and keeps fixed columns and blank titles', () => {
  const one = '\r\n  blank name\r\n x$$$$\r\n$$$$  \r\n';
  const two = 'next\n\n  1   2\n$$$$';
  const records = structureRecords('all.SDF', one + two);
  expect(records.count).toBe(2);
  expect(records.at(0)).toBe(one);
  expect(records.at(1)).toBe(two);
  expect(structureRecords('file.sdf', one + '  \r\n').count).toBe(1);
  expect(structureRecords('file.sdf', one + 'last').at(1)).toBe('last');
  expect(structureRecords('file.pdb', one + two).at(0)).toBe(one + two);
});

it('reads the complete file, hashes bytes and rejects partial, missing, oversized or aborted data', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(new Response('abc'))
    .mockResolvedValueOnce(new Response('x',{status:206}))
    .mockResolvedValueOnce(new Response(null,{status:404}))
    .mockResolvedValueOnce(new Response('x',{headers:{'Content-Length': String(maxStructureBytes+1)}}))
    .mockResolvedValueOnce(new Response('abc'));
  vi.stubGlobal('fetch',fetch);
  const controller = new AbortController();
  const read = () => readStructure('/file',controller.signal);
  expect(await read()).toEqual({text:'abc',sha256:'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'});
  await expect(read()).rejects.toThrow(/读取/);
  await expect(read()).rejects.toThrow(/找不到/);
  await expect(read()).rejects.toThrow(/50 MB/);
  controller.abort();
  await expect(read()).rejects.toThrow();
});
