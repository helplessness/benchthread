import { marked, type Token, type Tokens } from 'marked';

const tones = ['pine', 'ochre', 'berry', 'indigo', 'teal', 'slate', 'rust'] as const;
const types = ['gene', 'method', 'mutation', 'paper', 'protein', 'reading', 'compound'];

export function wikiTypeTone(type: string) {
  const builtin = types.indexOf(type);
  if (builtin >= 0) return tones[builtin];
  let hash = 0;
  for (const c of type) hash = (hash * 31 + c.charCodeAt(0)) >>> 0;
  return tones[hash % tones.length];
}

// A link, code span or formatted phrase carries more than its visible text.
const plain = (tokens?: Token[]) => tokens?.every(token => token.type === 'text');

// The compiler writes the lead and claim lists to Markdown for export. Only
// suppress exact copies of text already rendered in the reader, never mutate it.
export function wikiReadingText(source: string, summary: string, statements: string[]) {
  const lead = summary.trim();
  const shown = new Set([lead, ...statements.map(s => s.trim())].filter(Boolean));
  if (!source.trim() || !shown.size) return source;
  let blocks;
  try {
    blocks = marked.lexer(source);
  } catch {
    // De-duplication is optional. A parser error must not hide the article.
    return source;
  }
  const output: string[] = [];
  let heading = -1;
  let removed = false;
  const finish = () => {
    if (removed && heading >= 0 && output.slice(heading + 1).every(text => !text.trim())) output[heading] = '';
    removed = false;
  };
  for (const block of blocks) {
    if (block.type === 'heading') {
      finish();
      // The display name of a type can change after publication. A heading
      // alone is never proof that a section duplicates a published claim.
      heading = block.depth === 2 ? output.length : -1;
    }
    if (block.type === 'paragraph' && !output.length && block.text.trim() === lead && plain(block.tokens)) continue;
    if (heading >= 0 && block.type === 'list' && !block.ordered) {
      const items: Tokens.ListItem[] = block.items;
      const keep = items.filter(item => {
        const [body] = item.tokens;
        return item.task || item.tokens.length !== 1 || body.type !== 'text' ||
          !plain(body.tokens) || !shown.has(item.text.trim());
      });
      if (items.length !== keep.length) {
        removed = true;
        if (keep.length) output.push(keep.map(item => item.raw).join(''));
        continue;
      }
    }
    output.push(block.raw);
  }
  finish();
  return output.join('').replace(/^\n+|\n+$/g, '');
}
