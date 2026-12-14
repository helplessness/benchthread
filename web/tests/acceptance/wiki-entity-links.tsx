import { render } from 'solid-js/web';
import { createSignal, Show } from 'solid-js';
import PaperWikiWorkspace from '../../src/components/PaperWikiWorkspace';
import '../../src/index.css';
import '../../src/paper-theme.css';
import '../../src/studio.css';
import '../../src/studioTheme.css';
import '../../src/interface.css';
import '../../src/components/StudioShell.css';

document.documentElement.classList.add('studio-theme');
if (new URLSearchParams(location.search).has('desktop')) {
  document.documentElement.dataset.desktop = 'true';
}
const [library, showLibrary] = createSignal(false);
window.addEventListener('tcode-open-evidence-library',()=>showLibrary(true));
window.addEventListener('tcode-open-paper-wiki',()=>showLibrary(false));
render(() => (
  <div style={{ height: '100dvh', display: 'flex' }}>
    <Show when={library()} fallback={<PaperWikiWorkspace workspaceId="fixture" />}>
      <PaperWikiWorkspace workspaceId="fixture" library/>
    </Show>
  </div>
), document.getElementById('root')!);
