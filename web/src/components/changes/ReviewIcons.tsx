import { Show, type JSX } from 'solid-js';
import { StudioGlyph, type GlyphName } from '../StudioGlyph';
import { fileName, type Stats } from './review';

const paths = {
  tree: 'M5 4v13q0 1 1 1h5M5 9h6M11 6h8v6h-8zM11 15h8v6h-8z',
  list: 'M4 6h1m4 0h11M4 12h1m4 0h11M4 18h1m4 0h11',
  split: 'M4 4h16v16H4zM12 4v16M6 9h4m4 6h4m-2-2v4',
  unified: 'M4 3h16v18H4zM7 8h10M7 15h4m-2-2v4m4-2h4',
  minus: 'M5 12h14',
  commit: 'M2 12h5m10 0h5M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0',
  repo: 'M5 18V5q0-2 2-2h12v18H7a3 3 0 0 1 0-6h12M9 7h5',
  shrink: 'M20 10h-6V4m0 6 7-7M4 14h6v6m0-6-7 7',
  fold: 'm8 3 4 4 4-4M4 12h16m-12 9 4-4 4 4',
  unfold: 'm8 7 4-4 4 4M4 12h16m-12 5 4 4 4-4',
  sparkle: 'm10 6 2.3 6L18 14l-5.7 2-2.3 6-2.3-6L2 14l5.7-2zM18 2v7m-3.5-3.5h7',
  pull: 'M12 3v13m-5-5 5 5 5-5M4 17v4h16v-4',
  up: 'm6 15 6-6 6 6',
  history: 'M3 5v5h5M3 10a9 9 0 1 1 1.4 7M12 7v5l3 2',
};
type IconName = GlyphName | keyof typeof paths;
export function Icon(props: { name: IconName; size?: number }) {
  return <Show when={paths[props.name as keyof typeof paths]} fallback={<StudioGlyph name={props.name as GlyphName} size={props.size ?? 16}/>}>
    {path => <svg aria-hidden="true" width={props.size ?? 16} height={props.size ?? 16} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d={path()}/></svg>}
  </Show>;
}
export function Tool(props: {
  name: IconName; label: string; pressed?: boolean; disabled?: boolean;
  onClick: JSX.EventHandler<HTMLButtonElement, MouseEvent>; children?: JSX.Element;
}) {
  return <button type="button" class="cr-tool" title={props.label} aria-label={props.label} aria-pressed={props.pressed}
    disabled={props.disabled} onClick={props.onClick}><Icon name={props.name}/>{props.children}</button>;
}

const colors: Record<string, string> = {
  ts: 'blue', tsx: 'blue', js: 'gold', jsx: 'gold', json: 'gold', py: 'gold', rs: 'gold', html: 'red',
  css: 'purple', scss: 'purple', yaml: 'purple', yml: 'purple', md: 'green', sh: 'green', go: 'blue',
  svg: 'red', jpg: 'purple', png: 'purple', pdf: 'red', sql: 'blue', vue: 'green', dart: 'blue',
};
export function FileIcon(props: { path: string }) {
  const ext = () => fileName(props.path).toLowerCase().split('.').pop() || '';
  return <span class="cr-type" data-color={colors[ext()]} aria-hidden="true">
    <Show when={ext() && ext().length <= 4 && fileName(props.path).includes('.')} fallback={<Icon name="file" size={15}/>}>
      {ext().toUpperCase()}
    </Show>
  </span>;
}

export function Counts(props: { file: Stats }) {
  return <span class="cr-counts">
    <Show when={props.file.binary}>二进制</Show>
    <Show when={props.file.added !== undefined}><span>+{props.file.added}</span><span>−{props.file.removed}</span></Show>
  </span>;
}
