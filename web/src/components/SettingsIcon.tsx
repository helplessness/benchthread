import type { SettingsSection } from '../utils/settingsSections';

const paths: Record<SettingsSection, string> = {
  general: 'M3 7h9m4 0h5M3 17h5m4 0h9M16 7a2.1 2.1 0 1 1-4.2 0 2.1 2.1 0 1 1 4.2 0M12 17a2.1 2.1 0 1 1-4.2 0 2.1 2.1 0 1 1 4.2 0',
  account: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4.5 20a7.6 6 0 0 1 15 0',
  storage: 'M3 14l2.6-9h12.8l2.6 9v5H3zM3 14h18M16 16.5h2',
  notifications: 'M10 20q2 2 4 0M6 9a6 6 0 0 1 12 0c0 5 2 5 2 8H4c0-3 2-3 2-8Z',
  mobile: 'M8 2.5h8q2 0 2 2v15q0 2-2 2H8q-2 0-2-2v-15q0-2 2-2ZM11 18.3h2',
  models: 'm12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5M3 16l9 5 9-5',
  research: 'M9 3h6M10 3v6l-6 9q-1 3 2 3h12q3 0 2-3l-6-9V3M7 14h10',
  rsi: 'M4 11a8 8 0 0 1 14-4l2 2m-5 0h5V4M20 13a8 8 0 0 1-14 4l-2-2m5 0H4v5',
  collaboration: 'M12 7a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM3 19v-1a6 5 0 0 1 12 0v1M16 4a3 3 0 0 1 0 6m2 4q3 1 3 5',
  structure: 'm12 2 9 5v10l-9 5-9-5V7l9-5Zm-9 5 9 5 9-5m-9 5v10',
  knowledge: 'M3 4q5-1 9 2 4-3 9-2v14q-5-1-9 2-4-3-9-2V4Zm9 2v14',
  mcp: 'm8 8 8 8m-6-6 4-4a4 4 0 1 1 6 6l-2 2m-4 0-4 4a4 4 0 0 1-6-6l2-2',
  desktop: 'M3 6q0-2 2-2h5l2 3h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2V6Z',
  feishu: 'm3 11 18-8-7 18-3-7-8-3Zm8 3 10-11',
  websearch: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6',
  'internet-content': 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-18 0h18M12 3c-5 4-5 14 0 18 5-4 5-14 0-18Z',
};

export function SettingsIcon(props: { name: SettingsSection }) {
  return <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d={paths[props.name]}/></svg>;
}
