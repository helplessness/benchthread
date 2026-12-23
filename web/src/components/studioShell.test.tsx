import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import DesktopStudioShell from '../desktop-app/DesktopStudioShell';
import StudioShell from './StudioShell';
import type { StudioShellProps } from './studioControls';

const noop = () => {};
const props: StudioShellProps = {
  chatHeader: <div class="studio-chat-header">会话工具栏</div>,
  identity: 'user:tenant', page: 'console', workspace: 'project', sessionTitle: '会话', status: '',
  onNavigate: noop, onNewSession: noop, onCommandPalette: noop, onOpenSkillCenter: noop,
  onOpenServiceSettings: noop, skillCount: 0, subagentCount: 0, sidebarRequest: 0,
  notices: [], noticeCounts: {jobs: 0, review: 0, workflow: 0}, onNoticeSelect: noop,
  sidebar: '会话列表', dock: '运行记录', inspector: '共享预览内容', children: '共享会话内容', actions: '账号',
  inspectorScope: 'session', companionBar: {
    tabs: ['changes'], active: 'changes', label: () => '任务改动', title: () => '任务改动',
    merged: false, mainActive: false, plugins: [], canCreateChat: false, creatingChat: false,
    closePending: () => false, onMain: noop, onSelect: noop, onClose: noop,
    onCreateChat: noop, onReopen: noop, onSplit: noop,
  },
};

describe('工作区布局', () => {
  it.each([false, true])('远端新建入口跟随本站可用状态 %s，本机操作保持分开', canCreate => {
    const remote = {
      title: '站点', body: '远端内容', inspector: '远程会话信息',
      start: noop, canCreate, search: noop, searching: false, reveal: 0,
    };
    const html = renderToString(() => <StudioShell {...props} remoteActive remote={remote}/>);
    const create = html.match(/<button[^>]*class="studio-new-task"[^>]*>/)?.[0];
    expect(create).toBeDefined();
    expect(create?.includes('disabled')).toBe(!canCreate);
    expect(html).toContain('新建任务');
    expect(html).toContain('查看本站文件');
    const computer = html.match(/<button[^>]*aria-label="电脑控制"[^>]*>/)?.[0];
    expect(computer).toContain('aria-disabled="true"');
    expect(html).toContain('远程计算');
    expect(html).toContain('远端内容');
    expect(html).toContain('aria-controls="station-inspector"');
    expect(html).toContain('会话列表');
    expect(html).not.toContain('wb-locations');
  });

  it.each([['desktop', DesktopStudioShell], ['web', StudioShell]] as const)('%s 共用工作区布局，按平台提供原生入口', (surface, Shell) => {
    const html = renderToString(() => <Shell {...props}/>);
    expect(html).toContain('BenchThread');
    expect(html).toContain('会话工具栏');
    expect(html).toContain('studio-new-task');
    expect(html).toContain('新建任务');
    expect(html).toContain('工作标签');
    expect(html).toContain('展开为完整界面');
    expect(html.includes('computer-use-trigger')).toBe(surface === 'desktop');
    for (const text of ['共享会话内容', '共享预览内容', '侧边标签', '关闭任务改动标签', '布局与面板']) expect(html).toContain(text);
    for (const text of ['studio-browser-host', 'studio-command-trigger']) {
      expect(html.includes(text)).toBe(surface === 'desktop');
    }
    expect(html).not.toContain('管理和查看可用 Skills');
  });
});
