declare module '*.css';

declare module 'katex/contrib/auto-render' {
  const renderMathInElement: (element: HTMLElement, options?: Record<string, unknown>) => void;
  export default renderMathInElement;
}

declare module "*?raw" { const content: string; export default content; }
declare module "*?url" { const url: string; export default url; }
