import { render } from 'solid-js/web';
import AppErrorBoundary from '../components/AppErrorBoundary';
import 'katex/dist/katex.min.css';
import '../index.css';
import '../paper-theme.css';
import DesktopApp from './DesktopApp';

const root = document.getElementById('root');
if (root) render(() => <AppErrorBoundary><DesktopApp /></AppErrorBoundary>, root);
