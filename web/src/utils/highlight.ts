type HighlightJsApi = typeof import('highlight.js/lib/core').default;
type HighlightLanguageModule = typeof import('highlight.js/lib/languages/plaintext');

let highlightJsPromise: Promise<HighlightJsApi> | null = null;

export const loadHighlightJs = async () => {
  if (!highlightJsPromise) {
    // 完整 highlight.js 会把约 190 种语言全部下载到浏览器。这里只注册
    // TCode 对话中常见的语言，未知语言仍按安全的纯文本代码块展示。
    highlightJsPromise = Promise.all([
      import('highlight.js/lib/core'),
      import('highlight.js/styles/github.css'),
      import('highlight.js/lib/languages/bash'),
      import('highlight.js/lib/languages/c'),
      import('highlight.js/lib/languages/cpp'),
      import('highlight.js/lib/languages/csharp'),
      import('highlight.js/lib/languages/css'),
      import('highlight.js/lib/languages/diff'),
      import('highlight.js/lib/languages/dockerfile'),
      import('highlight.js/lib/languages/go'),
      import('highlight.js/lib/languages/java'),
      import('highlight.js/lib/languages/javascript'),
      import('highlight.js/lib/languages/json'),
      import('highlight.js/lib/languages/markdown'),
      import('highlight.js/lib/languages/plaintext'),
      import('highlight.js/lib/languages/python'),
      import('highlight.js/lib/languages/rust'),
      import('highlight.js/lib/languages/sql'),
      import('highlight.js/lib/languages/typescript'),
      import('highlight.js/lib/languages/xml'),
      import('highlight.js/lib/languages/yaml'),
    ]).then(([coreModule, , ...languageModules]) => {
      const hljs = coreModule.default;
      const names = [
        'bash',
        'c',
        'cpp',
        'csharp',
        'css',
        'diff',
        'dockerfile',
        'go',
        'java',
        'javascript',
        'json',
        'markdown',
        'plaintext',
        'python',
        'rust',
        'sql',
        'typescript',
        'xml',
        'yaml',
      ];
      languageModules.forEach((module, index) => {
        hljs.registerLanguage(
          names[index],
          (module as HighlightLanguageModule).default,
        );
      });
      return hljs;
    });
  }
  return highlightJsPromise;
};
