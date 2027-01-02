// Both the full Mol* workspace and inline previews require the complete file.
// Never pass a truncated text preview or a guessed attachment path to Mol*.
export const maxStructureBytes = 50 * 1024 ** 2;
export const isStructurePath = (path: string) => /\.(pdb|cif|mmcif|sdf|mol2)$/i.test(path);

export async function readStructure(url: string, signal: AbortSignal) {
  const response = await fetch(url, {signal});
  if (response.status !== 200) throw new Error(response.status === 404 ? '项目里找不到这个结构文件。' : '结构文件暂时无法读取。');
  const large = '三维预览支持 50 MB 以内的结构文件，请下载后查看。';
  if (Number(response.headers.get('Content-Length')) > maxStructureBytes) {
    await response.body?.cancel();
    throw new Error(large);
  }
  const bytes = await response.arrayBuffer();
  signal.throwIfAborted();
  if (bytes.byteLength > maxStructureBytes) throw new Error(large);
  return decodeStructure(bytes);
}

export async function decodeStructure(bytes: ArrayBuffer) {
  if (bytes.byteLength > maxStructureBytes) throw new Error('结构文件过大，请下载后查看。');
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  const sha256 = [...new Uint8Array(hash)].map(n => n.toString(16).padStart(2, '0')).join('');
  return {text: new TextDecoder().decode(bytes), sha256};
}

// Split only on complete SDF terminators. Blank titles and column alignment
// matter to the parser. Keep one copy of the text while browsing large files.
export function structureRecords(path: string, text: string) {
  const ends: number[] = [];
  if (/\.sdf$/i.test(path)) {
    for (const match of text.matchAll(/^\$\$\$\$[ \t]*(?:\r?\n|$)/gm)) {
      ends.push(match.index + match[0].length);
    }
  }
  if (!ends.length || text.slice(ends[ends.length - 1]).trim()) ends.push(text.length);
  return {count: ends.length, at: (index: number) => text.slice(ends[index - 1] || 0, ends[index])};
}
