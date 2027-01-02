import { SessionSources } from '../components/sessionSources';
import { createSignal, Show, useContext, onMount, onCleanup } from 'solid-js';
import SiteConnections, { monitorConnections } from './SiteConnections';
import AccountMenu from '../components/AccountMenu';
import BenchThreadAccount from './BenchThreadAccount';

export default function DesktopAccountActions(props: { onOpenSettings: () => void }) {
  const [open, setOpen] = createSignal(false);
  const [resume, setResume] = createSignal<string>();
  const location = useContext(SessionSources)?.currentSite;
  monitorConnections();
  onMount(() => {
    const show = (event: Event) => {
      setResume((event as CustomEvent<{ origin?: string }>).detail?.origin);
      setOpen(true);
    };
    window.addEventListener('tcode:manage-sites', show);
    onCleanup(() => window.removeEventListener('tcode:manage-sites', show));
  });
  return <>
    <BenchThreadAccount/>
    <AccountMenu location={location?.()} identity={location?.() || '本机工作区'} managementLabel="本机设置" onManage={props.onOpenSettings}
      onConnections={() => setOpen(true)} />
    <Show when={open()}><SiteConnections origin={resume()} onClose={() => { setOpen(false); setResume(); }} /></Show>
  </>;
}
