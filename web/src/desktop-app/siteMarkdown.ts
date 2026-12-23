import { Marked } from 'marked';

const asText = (text: string) => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const renderer = new Marked({
  gfm: true, breaks: true,
  renderer: {
    html: token => asText(token.raw),
    image: token => asText(token.text || '图片'),
    link(token) { return this.parser.parseInline(token.tokens); },
    code: token => '<pre><code>' + asText(token.text) + '</code></pre>',
  },
});

// No URI-bearing elements are even constructed before sanitizing. In particular,
// parsing a remote Markdown document must not perform a local-network fetch.
export function siteMarkup(text: string) {
  try { return renderer.parse(text, { async: false }); }
  catch { return '<pre>' + asText(text) + '</pre>'; }
}
