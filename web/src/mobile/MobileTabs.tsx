import { For, Show } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import './MobileTabs.css';

const tabs = [
  { key: 'chat', label: '会话', icon: 'chat' },
  { key: 'tasks', label: '任务', icon: '任务' },
  { key: 'notices', label: '通知', icon: 'bell' },
  { key: 'me', label: '我的', icon: 'person' },
] as const;
export type MobileTab = typeof tabs[number]['key'];
export function MobileTabs(props: { current: MobileTab; select: (tab: MobileTab) => void;
  notices?: number; canShow?: (tab: MobileTab) => boolean }) {
  return <nav class="mobile-tabs" aria-label="手机导航">
    <For each={tabs}>{item => <Show when={props.canShow?.(item.key) !== false}>
      <button type="button" aria-label={item.label}
        aria-description={item.key === 'notices' && props.notices ? props.notices + ' 条新通知' : undefined} aria-current={props.current === item.key ? 'page' : undefined}
        onClick={() => props.select(item.key)}>
        <span><StudioGlyph size={22} name={item.icon}/>
          <Show when={item.key === 'notices' && !!props.notices}><i aria-hidden="true"/></Show>
        </span>{item.label}
      </button>
    </Show>}</For>
  </nav>;
}
