import { render } from 'solid-js/web';
import 'katex/dist/katex.min.css';
import './index.css';
import './paper-theme.css';
import WebApp from './web/WebApp';
import AppErrorBoundary from './components/AppErrorBoundary';

const root = document.getElementById('root');
if (root) {
  render(() => <AppErrorBoundary><WebApp /></AppErrorBoundary>, root);
}
