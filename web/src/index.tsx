import { render } from 'solid-js/web';
import 'katex/dist/katex.min.css';
import './index.css';
import './paper-theme.css';
import { startSite, tellShell } from './siteSession';
import WebApp from './web/WebApp';
import AppErrorBoundary from './components/AppErrorBoundary';

const root = document.getElementById('root');
if (root) {
  void startSite().then(() => {
    tellShell({ kind: 'context-ready' });
    render(() => <AppErrorBoundary><WebApp /></AppErrorBoundary>, root);
  }).catch(() => {
    tellShell({ kind: 'startup-failed' });
    root.textContent = '暂时无法确认站点身份，请检查网络后刷新页面。';
  });
}
