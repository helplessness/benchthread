import StudioShell from '../components/StudioShell';
import type { StudioShellProps } from '../components/studioControls';
import { openDesktopBrowser } from './browserTabs';
import ComputerUsePanel from './ComputerUsePanel';
import { StudioGlyph } from '../components/StudioGlyph';
import { desktop } from './bridge';

export default function DesktopStudioShell(props: StudioShellProps) {
  return <StudioShell {...props} onOpenBrowser={openDesktopBrowser} nativeTools={<ComputerUsePanel/>}
    onThemeChange={theme => void desktop?.setTheme?.(theme).catch(() => console.warn('未能同步窗口主题'))}
    commandTrigger={<button type="button" class="studio-command-trigger" onClick={props.onCommandPalette}
      aria-label="搜索" data-hint="打开全局命令面板 (⌘K)"><StudioGlyph name="search"/></button>}/>;
}
