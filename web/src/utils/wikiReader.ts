import { readPreference, savePreference } from './userPreferences';

const fontKey = 'tcode.wiki.reading-size';
const widthKey = 'tcode.wiki.source-width';

export const readingSizes = { small: '小', standard: '标准', large: '大', xlarge: '特大' } as const;
export type ReadingSize = keyof typeof readingSizes;

export function readSize(): ReadingSize {
  const value = readPreference<string>(fontKey, 'standard');
  return Object.prototype.hasOwnProperty.call(readingSizes, value) ? value as ReadingSize : 'standard';
}

export function saveSize(value: ReadingSize) {
  try { savePreference(fontKey, value); } catch { /* Session only in private browsing. */ }
}

export function readWidth() {
  const px = Number(readPreference<string>(widthKey, '0'));
  return Number.isFinite(px) && px > 0 ? px : 0;
}

export function saveWidth(px: number) {
  try { savePreference(widthKey, px); } catch { /* Keep the live value. */ }
}

export function sourceLayout(viewport: number, rect: Pick<DOMRect, 'left' | 'right' | 'top'>) {
  const right = viewport - rect.right;
  const available = Math.max(rect.left, right);
  const max = viewport < 600 ? viewport : viewport - 48;
  const min = Math.min(360, max);
  const preferred = available >= min ? Math.min(720, available) : Math.max(420, viewport * .44);
  return {
    side: right >= rect.left ? 'right' : 'left',
    top: Math.min(60, Math.max(0, rect.top)),
    min, max, preferred: Math.round(Math.min(max, Math.max(min, preferred))),
  } as const;
}

export function sourceWidth(layout: ReturnType<typeof sourceLayout>, width: number) {
  return Math.round(Math.max(layout.min, Math.min(layout.max, width || layout.preferred)));
}
