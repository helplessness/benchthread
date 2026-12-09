import StudioShell from '../components/StudioShell';
import type { StudioShellProps } from '../components/studioControls';
import { openDesktopBrowser } from './browserTabs';
import ComputerUsePanel from './ComputerUsePanel';

export default function DesktopStudioShell(props: StudioShellProps) {
  return <StudioShell {...props} onOpenBrowser={openDesktopBrowser} nativeTools={<>
    <button class="studio-command-trigger" onClick={props.onCommandPalette} title="打开全局命令面板">搜索 <kbd>⌘K</kbd></button>
    <ComputerUsePanel/>
  </>}/>;
}
