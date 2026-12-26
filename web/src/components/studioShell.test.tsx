import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import DesktopStudioShell from '../desktop-app/DesktopStudioShell';
import { SiteViews } from '../desktop-app/Workspaces';
import type { Workbench } from '../desktop-app/workbench';
import StudioShell from './StudioShell';
import type { StudioShellProps } from './studioControls';

const noop = () => {};
const props: StudioShellProps = {
  chatHeader: <div class="studio-chat-header">会话工具栏</div>,
  identity: 'user:tenant', page: 'console', workspace: 'project', sessionTitle: '会话', status: '',
  onNavigate: noop, onNewSession: noop, onCommandPalette: noop, onOpenSkillCenter: noop,
  onOpenServiceSettings: noop, skillCount: 0, subagentCount: 0, sidebarRequest: 0,
  notices: [], noticeCounts: {jobs: 0, review: 0, workflow: 0}, onNoticeSelect: noop,
  sidebar: '会话列表', inspector: '共享预览内容', children: '共享会话内容', actions: '账号',
  inspectorScope: 'session', companionBar: {
    tabs: ['changes'], active: 'changes', label: () => '任务改动', title: () => '任务改动',
    merged: false, mainActive: false, plugins: [], canCreateChat: false, creatingChat: false,
    closePending: () => false, onMain: noop, onSelect: noop, onClose: noop,
    onCreateChat: noop, onReopen: noop, onSplit: noop,
  },
};

describe('工作区布局', () => {
  it('没有项目的账号和断连占位页仍能打开桌面全部任务，有站点页面时不重复显示', () => {
    const html = (locked: boolean, loaded: boolean) => {
      const hub = {
        active: () => 'lab', frames: () => [], view: () => loaded ? {} : null, empty: () => '',
        selected: () => ({locked, site: {status: 'online', name:'实验室'}, data: {projects: []}}),
        navigating: () => false, opening: () => '', reconnecting: () => false, noteSite: () => '',
      } as unknown as Workbench;
      return renderToString(() => <SiteViews hub={hub} onCreate={noop} onTaskBoard={noop}/>);
    };
    expect(html(false, false)).toContain('新建项目');
    expect(html(false, false).match(/aria-label="全部任务"/g)).toHaveLength(1);
    expect(html(true, true).match(/aria-label="全部任务"/g)).toHaveLength(1);
    expect(html(false, true)).not.toContain('全部任务');
  });
  it.each([true, false])('完成提醒只在桌面导航显示一次，不占文件标签的点击区域（远端 %s）', remote => {
    const html = renderToString(() => <StudioShell {...props} remoteActive={remote}
      taskReminder={<button aria-label="关闭任务提醒"/>}/>);
    const navigation = html.match(/<div class="studio-identity">[\s\S]*?studio-nav-toggle/)?.[0];
    expect(navigation).toContain('关闭任务提醒');
    expect(html.match(/关闭任务提醒/g)).toHaveLength(1);
  });

  it('全部任务只在顶部出现一次，桌面聚合与本站看板共用入口', () => {
    const html = renderToString(() => <DesktopStudioShell {...props}/>);
    const header = html.match(/<header[^>]*class="studio-topbar"[\s\S]*?<\/header>/)?.[0];
    expect(header).toMatch(/studio-tools[\s\S]*studio-inspector-toggle[\s\S]*aria-label="全部任务"[\s\S]*studio-right-toggle/);
    expect(html.match(/aria-label="全部任务"/g)).toHaveLength(1);
    expect(html.replace(header || '', '')).not.toContain('全部任务');
    const site = renderToString(() => <StudioShell {...props} onOpenTaskBoard={noop}/>);
    expect(site.match(/aria-label="全部任务"/g)).toHaveLength(1);
    expect(site).toMatch(/studio-tools[\s\S]*aria-label="全部任务"[\s\S]*studio-right-toggle/);
    expect(renderToString(() => <StudioShell {...props}/>)).not.toContain('全部任务');
  });

  it.each([false, true])('远端新建入口跟随本站可用状态 %s，本机操作保持分开', canCreate => {
    const remote = {
      body: '远端内容',
      start: noop, canCreate, search: noop, searching: false, reveal: 0,
    };
    const html = renderToString(() => <StudioShell {...props} remoteActive remote={remote}/>);
    const create = html.match(/<button[^>]*class="studio-new-task"[^>]*>/)?.[0];
    expect(create).toBeDefined();
    expect(create?.includes('disabled')).toBe(!canCreate);
    expect(html).toContain('新建任务');
    expect(html).not.toContain('站点计算');
    expect(html).toContain('远程计算');
    expect(html).toContain('远端内容');
    expect(html).not.toContain('station-inspector');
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
    for (const text of ['共享会话内容', '共享预览内容', '侧边标签', '关闭任务改动标签']) expect(html).toContain(text);
    expect(html).not.toMatch(/布局与面板|studio-dock|studio-divider-dock|底部执行区/);
    for (const text of ['studio-browser-host', 'studio-command-trigger']) {
      expect(html.includes(text)).toBe(surface === 'desktop');
    }
    expect(html).not.toContain('管理和查看可用 Skills');
  });
});
