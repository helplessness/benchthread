import { render } from 'solid-js/web';
import PaperWikiWorkspace from '../../src/components/PaperWikiWorkspace';
import '../../src/index.css';
import '../../src/paper-theme.css';
import '../../src/components/StudioShell.css';

document.documentElement.classList.add('studio-theme');
if (new URLSearchParams(location.search).has('desktop')) {
  document.documentElement.dataset.desktop = 'true';
}
render(() => (
  <div style={{ height: '100dvh', display: 'flex' }}>
    <PaperWikiWorkspace workspaceId="fixture" />
  </div>
), document.getElementById('root')!);
