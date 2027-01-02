import { AppBridge } from '@modelcontextprotocol/ext-apps/app-bridge';

// Phone and studio use the same SDK handshake. Each caller independently
// binds the read/tool handlers that its authenticated transport permits.
export function createAppBridge(frame: HTMLIFrameElement, sandbox: NonNullable<ConstructorParameters<typeof AppBridge>[2]>['sandbox']) {
  return new AppBridge(
    null,
    { name: 'BenchThread MCP Apps Host', version: '0.2.0' },
    {
      serverTools: {},
      serverResources: {},
      sandbox,
    },
    {
      hostContext: {
        theme: 'light',
        displayMode: 'inline',
        availableDisplayModes: ['inline'],
        locale: document.documentElement.lang || navigator.language || 'zh-CN',
        timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        userAgent: 'BenchThread Web',
        platform: 'web',
        containerDimensions: {
          maxHeight: 1200,
          maxWidth: frame.clientWidth || 960,
        },
      },
    },
  );
}
