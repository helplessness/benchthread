import { renderToString } from 'solid-js/web';
import { expect, it, vi } from 'vitest';
import DesktopServices from './DesktopServices';

// Server rendering skips onMount. Seed the initially empty service status
// signal with the same shape as the desktop /services response.
const fixture = vi.hoisted(() => ({ status: {} as object }));
vi.mock('../clientPlatform', () => ({ useClientPlatform: () => ({ surface: 'desktop' }) }));
vi.mock('../siteSession', () => ({ namedSite: false }));
vi.mock('solid-js', async importOriginal => {
  const solid = await importOriginal<typeof import('solid-js')>();
  return {
    ...solid,
    createSignal: (...args: unknown[]) => solid.createSignal(args.length ? args[0] : fixture.status),
  };
});

function view(job: string, artifact: string, personalBindings: number) {
  fixture.status = {
    job_protocol: { state: job, managed: true, personal_file_bindings: personalBindings },
    artifact: { state: artifact },
    artifact_configured: artifact !== 'unconfigured',
  };
  return renderToString(() => <DesktopServices onOpenSettings={() => {}} />);
}

it('distinguishes general file outages from the gateway and individually bound MCP services', () => {
  const html = view('connected', 'disconnected', 1);
  expect(html).toContain('计算网关已连接，部分文件服务异常');
  expect(html).toContain('通用文件服务连接异常');
  expect(html).toContain('管理 MCP 个人文件绑定');
  expect(html).not.toContain('远程服务连接异常');
});

it.each([['disconnected', 1], ['connected', 0]] as const)(
  'keeps the error visible with gateway %s and %i bindings', (job, count) => {
    const html = view(job, 'disconnected', count);
    expect(html).toContain('远程服务连接异常');
    expect(html).not.toContain('计算网关已连接，部分文件服务异常');
  },
);

it('distinguishes optional general uploads from a configured outage', () => {
  expect(view('connected', 'unconfigured', 1)).toContain('计算网关已连接，MCP 已绑定个人文件服务');
  expect(view('connected', 'connected', 1)).toContain('远程服务已连接');
});
