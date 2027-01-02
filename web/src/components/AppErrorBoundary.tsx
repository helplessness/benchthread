import { ErrorBoundary, type JSX } from 'solid-js';

export default function AppErrorBoundary(props: { children: JSX.Element }) {
  return <ErrorBoundary fallback={error => {
    console.error('BenchThread UI failed to render:', error);
    return <main role="alert" style={{ padding: '40px', 'max-width': '640px', margin: 'auto' }}>
      <h1>界面加载失败</h1>
      <p>界面资源可能已更新。请重新加载页面。</p>
      <button type="button" onClick={() => window.location.reload()}>重新加载界面</button>
    </main>;
  }}>{props.children}</ErrorBoundary>;
}
