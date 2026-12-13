import type { WikiPage } from '../api/paperWiki';

type Entity = NonNullable<WikiPage['inline_entities']>[number];
type Fragment = { text: string; target?: Entity };
const fold = (s: string) => s.normalize('NFKC').trim().replace(/\s+/g, ' ').toLowerCase();

// Match full-width characters, ligatures and composed accents without changing
// the text the author wrote. A compatibility character may span several units.
function searchable(text: string) {
  const normalized = text.normalize('NFKC');
  if (normalized === text) return { normalized, offset: (i: number) => i };
  const offsets = new Map<number, number>([[0, 0]]);
  let position = 0;
  for (const segment of text.matchAll(/.\p{M}*/gsu)) {
    position += segment[0].normalize('NFKC').length;
    offsets.set(position, segment.index + segment[0].length);
  }
  return { normalized, offset: (i: number) => offsets.get(i) };
}

// The server has already checked visibility. Never use the filtered page
// directory as a dictionary: it can be incomplete or from a different scope.
export function wikiMatcher(page?: Pick<WikiPage, 'page_id' | 'inline_entities'> | null) {
  const terms = new Map<string, Entity | null>();
  for (const entity of page?.inline_entities || []) {
    for (const name of entity.labels) {
      const key = fold(name);
      if ([...key].length < 2) continue;
      const duplicate = terms.has(key) && terms.get(key)?.page_id !== entity.page_id;
      terms.set(key, duplicate || entity.page_id === page?.page_id ? null : entity);
    }
  }
  const names = [...terms.keys()].sort((a,b) => b.length - a.length)
    .map(name => name.replace(/[.*+?^$()|[\]{}\\]/g, '\\$&').replace(/ /g, '\\s+'));
  const pattern = names.length
    ? new RegExp('https?://\\S+|(?<![a-z0-9_-])(?:' + names.join('|') + ')(?![a-z0-9_-])', 'giu')
    : null;
  return (text: string, seen = new Set<string>()): Fragment[] => {
    if (!pattern) return [{ text }];
    const parts: Fragment[] = [];
    const { normalized, offset } = searchable(text);
    let start = 0;
    for (const match of normalized.matchAll(pattern)) {
      const target = terms.get(fold(match[0]));
      if (!target || seen.has(target.page_id)) continue;
      const from = offset(match.index);
      const to = offset(match.index + match[0].length);
      if (from == null || to == null) continue;
      seen.add(target.page_id);
      if (from > start) parts.push({ text: text.slice(start, from) });
      parts.push({ text: text.slice(from, to), target });
      start = to;
    }
    if (start < text.length) parts.push({text:text.slice(start)});
    return parts;
  };
}

export type WikiMatcher = ReturnType<typeof wikiMatcher>;

// Include the current entry only in the lead, so the same word boundaries
// and longest-match rules apply to bold names and clickable neighbours.
export function wikiLeadMatcher(page: WikiPage | null) {
  if (!page) return wikiMatcher(null);
  return wikiMatcher({
    page_id: '',
    inline_entities: [...(page.inline_entities || []), {
      page_id: page.page_id, page_type: page.page_type, title: page.title,
      labels: [page.title, ...(page.aliases || [])],
    }],
  });
}

// Apply to sanitized Markdown text nodes only. Do not replace markup, citation
// controls, existing links, code, or source paths.
export function linkWikiProse(root: HTMLElement, match: WikiMatcher, readable?: string[]) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes: Text[] = [];
  while (walker.nextNode()) {
    const node = walker.currentNode as Text;
    if (!node.parentElement?.closest('a,button,pre,code,svg,math,kbd,[data-local-path],[role="button"],.katex,.mermaid')) nodes.push(node);
  }
  const permitted = readable && new Set(readable);
  const linked = new Map<Element, Set<string>>();
  const inBlock = (node: Node) => {
    const block = node.parentElement?.closest('p,li,td,th,h1,h2,h3,h4,h5,h6') || root;
    if (!linked.has(block)) linked.set(block, new Set());
    return linked.get(block)!;
  };
  for (const link of root.querySelectorAll<HTMLElement>('[data-wiki-page]')) {
    if (permitted && !permitted.has(link.dataset.wikiPage!)) link.replaceWith(...link.childNodes);
    else {
      inBlock(link).add(link.dataset.wikiPage!);
      link.setAttribute('role', 'link');
    }
  }
  for (const node of nodes) {
    const parts = match(node.data, inBlock(node));
    if (!parts.some(p => p.target)) continue;
    node.replaceWith(...parts.map(({text, target}) => {
      if (!target) return text;
      const button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('role', 'link');
      button.dataset.wikiPage = target.page_id;
      button.title = target.title;
      button.textContent = text;
      return button;
    }));
  }
}
