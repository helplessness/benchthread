import { createSignal, Show } from 'solid-js';
import SiteConnections, { monitorConnections } from './SiteConnections';
import AccountMenu from '../components/AccountMenu';

export default function DesktopAccountActions(props: { onOpenSettings: () => void }) {
  const [open, setOpen] = createSignal(false);
  monitorConnections();
  return <>
    <AccountMenu identity="本机工作区" managementLabel="本机设置" onManage={props.onOpenSettings}
      onConnections={() => setOpen(true)} />
    <Show when={open()}><SiteConnections onClose={() => setOpen(false)} /></Show>
  </>;
}
