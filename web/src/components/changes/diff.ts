export type DiffLine = {
  kind: 'add' | 'remove' | 'same' | 'note';
  before?: number;
  after?: number;
  text: string;
};
export interface Hunk { heading: string; lines: DiffLine[] }
export type Pair = { left?: DiffLine; right?: DiffLine };

export function parseDiff(diff: string) {
  const hunks: Hunk[] = [];
  const metadata: string[] = [];
  let hunk: Hunk | undefined;
  let before = 0, after = 0, added = 0, removed = 0;
  for (const raw of diff.split('\n')) {
    const line = raw.replace(/\r$/, '');
    const match = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (match) {
      before = Number(match[1]); after = Number(match[2]);
      hunk = { heading: line, lines: [] };
      hunks.push(hunk);
    } else if (!hunk) {
      if (line && !/^(diff --git |index |--- |\+\+\+ )/.test(line)) metadata.push(line);
    } else if (line.startsWith('-')) {
      hunk.lines.push({ kind: 'remove', before: before++, text: line.slice(1) });
      removed++;
    } else if (line.startsWith('+')) {
      hunk.lines.push({ kind: 'add', after: after++, text: line.slice(1) });
      added++;
    } else if (line.startsWith(' ')) {
      hunk.lines.push({ kind: 'same', before: before++, after: after++, text: line.slice(1) });
    } else if (line) {
      hunk.lines.push({ kind: 'note', text: line === '\\ No newline at end of file' ? '文件末尾没有换行' : line });
    }
  }
  return { hunks, added, removed, metadata };
}

/** Pair each replacement block separately, retaining a blank on the shorter side. */
export function sideBySide(lines: DiffLine[]): Pair[] {
  const pairs: Pair[] = [];
  let start = 0;
  for (const line of lines) {
    if (line.kind === 'remove') {
      pairs.push({ left: line });
    } else if (line.kind === 'add') {
      if (start < pairs.length) pairs[start].right = line;
      else pairs.push({ right: line });
      start++;
    } else if (line.kind === 'note') {
      const previous = pairs[Math.max(0, start - 1)];
      if (previous?.right?.kind === 'add') pairs.splice(start++, 0, { right: line });
      else pairs.push({ left: line });
    } else {
      pairs.push({ left: line, right: line });
      start = pairs.length;
    }
  }
  return pairs;
}

export function languageFor(path: string) {
  const ext = path.split('/').pop()?.split('.').pop()?.toLowerCase() || '';
  const languages: Record<string, string> = {
    tsx: 'typescript', ts: 'typescript', jsx: 'javascript', js: 'javascript', mjs: 'javascript', cjs: 'javascript',
    py: 'python', pyw: 'python', yml: 'yaml', md: 'markdown', html: 'xml', svg: 'xml', h: 'c', hpp: 'cpp',
    cc: 'cpp', cs: 'csharp', sh: 'bash', zsh: 'bash', rs: 'rust', jsonc: 'json',
  };
  return languages[ext] || ext;
}
