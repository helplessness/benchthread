// Only collapse the workbench's explicit, trailing reference blocks. The stored
// text still contains the full selection for copy, edit and non-UI clients.
const marker = ':::tcode-reference ';
const end = '\n:::';

export function formatSmartReference(name: string, content: string): string {
  const title = name.replace(/\s+/g, ' ').trim().slice(0, 120) || '工作台引用';
  // Keep embedded delimiters in quoted text from swallowing subsequent prose.
  return marker + title + '\n' + content.replace(/^( *:::)/gm, ' $1') + end;
}

export function splitSmartReferences(content: string) {
  const refs: { title: string; text: string }[] = [];
  let text = content;
  while (text.endsWith(end)) {
    const boundary = text.lastIndexOf('\n\n' + marker);
    const start = boundary < 0 ? 0 : boundary + 2;
    if (!text.startsWith(marker, start)) break;
    const next = text.indexOf('\n', start);
    const title = text.slice(start + marker.length, next);
    const body = text.slice(next + 1, -end.length);
    if (!title.trim() || title.length > 120 || !body.trim() || /^:::/m.test(body)) break;
    refs.push({ title, text: body.replace(/^ ( *:::)/gm, '$1') });
    text = text.slice(0, Math.max(0, start - 2));
  }
  return { text, refs: refs.reverse() };
}

// Reuse the snapshot already in the message. No duplicate payload, page fetch
// or access to the newest version when reading older conversations.
export const previewPrefix = '本地临时试算（未保存、未实验验证，请根据定义核对）：';
export function pageSelectionPreview(text: string): string {
  const lines = text.split('\n', 3);
  const index = lines[0].startsWith('{') ? 0 : 1;
  if (!lines[index]?.startsWith('{')) return '';
  try {
    const snapshot = JSON.parse(lines[index]);
    if (!snapshot.page_id || !snapshot.revision_id || !Array.isArray(snapshot.selections)) return '';
    const linesToShow: string[] = [];
    for (const s of snapshot.selections) {
      if (typeof s?.title === 'string' && typeof s.item?.label === 'string') linesToShow.push(s.title + '：' + s.item.label);
    }
    const local = lines[index + 1];
    if (local?.startsWith(previewPrefix)) {
      for (const model of JSON.parse(local.slice(previewPrefix.length))) {
        const inputs = model.parameters.map((p: {label: string; value: number; unit?: string}) =>
          p.label + ' ' + p.value + (p.unit || ''));
        linesToShow.push('临时试算 · ' + inputs.join('、'));
      }
    }
    return linesToShow.join('\n');
  } catch { return ''; } // edited/non-page references always show the full source
}
