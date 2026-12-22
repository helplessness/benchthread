import { createSignal, Show, onMount, onCleanup } from 'solid-js';
import SiteConnections, { monitorConnections } from './SiteConnections';
import AccountMenu from '../components/AccountMenu';

export default function DesktopAccountActions(props: { onOpenSettings: () => void }) {
  const [open, setOpen] = createSignal(false);
  monitorConnections();
  onMount(() => {
    const show = () => setOpen(true);
    window.addEventListener('tcode:manage-sites', show);
    onCleanup(() => window.removeEventListener('tcode:manage-sites', show));
  });
  return <>
    <AccountMenu identity="本机工作区" managementLabel="本机设置" onManage={props.onOpenSettings}
      onConnections={() => setOpen(true)} />
    <Show when={open()}><SiteConnections onClose={() => setOpen(false)} /></Show>
  </>;
}
