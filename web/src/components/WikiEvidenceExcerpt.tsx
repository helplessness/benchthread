import DOMPurify from 'dompurify';
import { marked } from 'marked';
import { createMemo, Show } from 'solid-js';

// The excerpt is source material, not an assistant response. Do not expand
// paths, run chat commands, fetch external images or rewrite citations.
function renderExcerpt(source: string, quote: string) {
  if (!source) return '';
  const renderer = new marked.Renderer();
  renderer.link = function ({ tokens }) { return this.parser.parseInline(tokens); };
  renderer.image = function ({ text }) { return text.replace(/&/g, '&amp;').replace(/</g, '&lt;'); };
  renderer.html = function ({ text }) { return text.replace(/&/g, '&amp;').replace(/</g, '&lt;'); };
  try {
    const html = marked.parse(source, { async: false, gfm: true, breaks: true, renderer });
    const root = DOMPurify.sanitize(html, {
      ALLOWED_TAGS: ['p','br','hr','em','strong','del','code','pre','blockquote','ul','ol','li',
        'h1','h2','h3','h4','h5','h6','table','thead','tr','th','td','tbody','sup','sub'],
      ALLOWED_ATTR: ['start'], ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false, RETURN_DOM: true,
    });
    if (!(root instanceof HTMLElement)) return '';
    const normalize = (s: string) => s.normalize('NFKC').replace(/\s+/g, ' ').trim();
    const cells = quote.trim().replace(/^\||\|$/g, '').split('|').map(normalize);
    if (cells.length > 1 && cells.some(Boolean)) {
      const rows = [...root.querySelectorAll('tbody tr')].filter(row =>
        row.children.length === cells.length && cells.every((c, i) => c === normalize(row.children[i].textContent || '')));
      if (rows.length === 1) rows[0].classList.add('wk-cited-row');
    }
    for (const table of root.querySelectorAll('table')) {
      const wrap = document.createElement('div');
      wrap.className = 'wk-excerpt-table';
      wrap.tabIndex = 0;
      wrap.setAttribute('role', 'region');
      wrap.setAttribute('aria-label', '原文表格');
      table.replaceWith(wrap);
      wrap.append(table);
    }
    return root.innerHTML;
  } catch {
    return '';
  }
}

export default function WikiEvidenceExcerpt(props: { content: string; quote?: string }) {
  const html = createMemo(() => renderExcerpt(props.content, props.quote || ''));
  return <Show when={html()} fallback={<pre class="wk-excerpt-fallback">{props.content}</pre>}>
    <div class="wk-excerpt" innerHTML={html()} />
  </Show>;
}
