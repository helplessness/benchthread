import type { StudioPage } from '../utils/studioLayout';
import brand from '../brand.svg';

// One stroke weight across the two navigation levels, tabs and header.
const paths = {
  person: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0M4.5 21v-1a6 6 0 0 1 6-6h3a6 6 0 0 1 6 6v1',
  menu: 'M4 6h16M4 12h12M4 18h16',
  back: 'm14 5-7 7 7 7',
  phone: 'M7 2.5h10q1.5 0 1.5 1.5v16q0 1.5-1.5 1.5H7q-1.5 0-1.5-1.5V4Q5.5 2.5 7 2.5M11 18.5h2',
  new: 'M12 5v14M5 12h14',
  more: 'M5 12a1 1 0 1 0-2 0 1 1 0 0 0 2 0m8 0a1 1 0 1 0-2 0 1 1 0 0 0 2 0m8 0a1 1 0 1 0-2 0 1 1 0 0 0 2 0',
  next: 'm9 6 6 6-6 6',
  refresh: 'M20 5v5h-5M4 19v-5h5M20 10a8.3 8.3 0 0 0-15-3m14 10a8.3 8.3 0 0 1-15-3',
  reopen: 'M4 5v5h5M4 10a8 8 0 1 1 1.2 7.6',
  check: 'M4 12l5 5L20 6',
  upload: 'M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4M12 15V4m-5 5 5-5 5 5',
  compose: 'M14 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8M9 15l1-4 9-9 3 3-9 9z',
  任务: 'M4 4v14q0 2 2 2h3M4 8h5M12 6h9M12 13h9M12 20h9',
  研究库: 'M12 6Q8 3 3 4v15q5-1 9 2 4-3 9-2V4q-5-1-9 2v15',
  自动化: 'M4 3h6v6H4zM14 15h6v6h-6zM7 9v5q0 4 4 4h3M11 15l3 3-3 3',
  扩展: 'M3 4h7v7H3zM14 3h7v7h-7zM3 15h7v6H3zM14 14h7v7h-7z',
  浏览器: 'M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0M3 12h18M12 2.5q-8 9.5 0 19 8-9.5 0-19',
  设置: 'M10 2h4l.7 2.5 2 .9 2.3-1.2 2.2 3.7-2 1.9v4.4l2 1.9-2.2 3.7-2.3-1.2-2 .9L14 22h-4l-.7-2.5-2-.9L5 19.8 2.8 16l2-1.8V9.8l-2-1.9L5 4.2l2.3 1.2 2-.9zM15.3 12a3.3 3.3 0 1 1-6.6 0 3.3 3.3 0 1 1 6.6 0',
  jobs: 'M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3',
  review: 'M9 5H5v16h14V5h-4M9 3h6v4H9zM8 13l3 3 5-6',
  subagents: 'M10 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0M20 5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M20 19a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M10 10l5-4m-5 8 5 4',
  structure: 'M12 2 3 7v10l9 5 9-5V7zM3 7l9 5 9-5M12 12v10',
  assets: 'M3 19V5q0-1 1-1h6l2 3h8q1 0 1 1v11q0 1-1 1H4q-1 0-1-1zM3 10h18',
  changes: 'M6 7a2 2 0 1 1 0-4 2 2 0 1 1 0 4M6 21a2 2 0 1 1 0-4 2 2 0 1 1 0 4M18 7a2 2 0 1 1 0-4 2 2 0 1 1 0 4M6 7v10m12-10q0 6-6 6t-6 4',
  symphony: 'M2 12h5l3-9 4 18 3-9h5',
  research: 'M9 3h6m-5 0v7L4 19q-1 2 2 2h12q3 0 2-2l-6-9V3M8 14h8',
  library: 'M4 4v16M8 4v16m4-16v16m3-15 5 15',
  'evidence-library': 'M12 2q4 3 8 3v7q0 6-8 10-8-4-8-10V5q4 0 8-3zM8 12l3 3 5-6',
  wiki: 'M5 3h14v18H5q-2 0-2-2V5q0-2 2-2zM3 19q0-2 2-2h14M8 7h7M8 11h5',
  ontology: 'M9 2h6v6H9zM2 16h6v6H2zM16 16h6v6h-6zM12 8v4M5 16v-4h14v4',
  scheduled: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l4 2',
  steer: 'M5 4v8a4 4 0 0 0 4 4h11m-5-5 5 5-5 5',
  'runtime-workflow': 'M4 6h9m-4-4 4 4-4 4M20 18h-9m4 4-4-4 4-4M4 12v6h3m13-6V6h-3',
  workflow: 'M3 4h6v6H3zM15 14h6v6h-6zM9 7h6q3 0 3 3v4M7 16H4v4',
  kanban: 'M3 4h18v16H3zM9 4v16m6-16v16M5 8h2m4 3h2m4-4h2',
  mcp: 'M8 3v5m8-5v5M5 8h14M6 8v3q0 6 6 6t6-6V8m-6 9v5',
  plugins: 'M4 4h6a3 3 0 1 1 6 0h4v6a3 3 0 1 0 0 6v4H4v-6a3 3 0 1 0 0-6z',
  skill: 'M12 2q1 9 10 10-9 1-10 10-1-9-10-10 9-1 10-10z',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6',
  computer: 'M4 4h16q2 0 2 2v10q0 1-2 1H4q-2 0-2-1V6q0-2 2-2M12 17v4m-4 0h8',
  left: 'M4 3.5h16q1 0 1 1v15q0 1-1 1H4q-1 0-1-1v-15q0-1 1-1zM9 4v16',
  right: 'M4 3.5h16q1 0 1 1v15q0 1-1 1H4q-1 0-1-1v-15q0-1 1-1zM15 4v16',
  focus: 'M3 9V4h5m8 0h5v5m0 6v5h-5m-8 0H3v-5',
  layers: 'M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',
  layout: 'M3 4h18v16H3zM3 10h18M10 10v10',
  table: 'M3 4h18v16H3zM3 9h18M3 14.5h18M10 4v16',
  calendar: 'M4 5h16v16H4zM8 3v4m8-4v4M4 10h16M8 14h2m4 0h2m-8 3h2',
  range: 'M4 6h10m-8 6h14M3 18h12M4 4v4m10-4v4m-8 2v4m14-4v4M3 16v4m12-4v4',
  down: 'm6 9 6 6 6-6',
  expand: 'M14 4h6v6m-7 1 7-7M10 20H4v-6m7-1-7 7',
  chat: 'M4 4h16q1 0 1 1v12q0 1-1 1H8l-5 4V5q0-1 1-1zM8 9h8m-8 4h5',
  file: 'M5 2h9l5 5v15H5zM13 2v6h6M9 12h6m-6 4h6',
  server: 'M4 4h16v6H4zM4 14h16v6H4zM7 7h1M7 17h1',
  cloud: 'M7 19a5 5 0 1 1 0-10 6 6 0 0 1 12 1 4.5 4.5 0 0 1-1 9z',
  bell: 'M5 10a7 7 0 0 1 14 0v4l2 3H3l2-3zM10 20a2.5 2.5 0 0 0 4 0',
  close: 'M6 6l12 12M18 6 6 18',
  moon: 'M20.8 14A9 9 0 0 1 10 3.2a9 9 0 1 0 10.8 10.8Z',
  sun: 'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
} as const;

export function BenchThreadMark(props: {size?: number}) {
  return <img class="benchthread-mark" src={brand} alt="" draggable={false}
    width={props.size ?? 29} height={props.size ?? 29} />;
}

export type GlyphName = keyof typeof paths;
export function StudioGlyph(props: {name: GlyphName | StudioPage; size?: number}) {
  return <svg class="studio-glyph" aria-hidden="true" width={props.size ?? 17} height={props.size ?? 17}
    viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">
    <path d={paths[props.name as GlyphName] || paths.file}/>
  </svg>;
}
