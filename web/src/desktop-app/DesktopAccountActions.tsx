import { SessionSources } from '../components/sessionSources';
import { createSignal, Show, useContext, onMount, onCleanup } from 'solid-js';
import SiteConnections, { monitorConnections } from './SiteConnections';
import AccountMenu from '../components/AccountMenu';

export default function DesktopAccountActions(props: { onOpenSettings: () => void }) {
  const [open, setOpen] = createSignal(false);
  const location = useContext(SessionSources)?.currentSite;
  monitorConnections();
  onMount(() => {
    const show = () => setOpen(true);
    window.addEventListener('tcode:manage-sites', show);
    onCleanup(() => window.removeEventListener('tcode:manage-sites', show));
  });
  return <>
    <AccountMenu location={location?.()} identity={location?.() || '本机工作区'} managementLabel="本机设置" onManage={props.onOpenSettings}
      onConnections={() => setOpen(true)} />
    <Show when={open()}><SiteConnections onClose={() => setOpen(false)} /></Show>
  </>;
}
