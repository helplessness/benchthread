import { createEffect, createMemo, createSignal, For, on, Show } from 'solid-js';
import type { RenderStation } from '../components/sessionSources';
import { reorderSessions, stationSort } from '../utils/sessionReorder';
import { folderCommand, siteFolderPreferences, type FolderOperation, workspaceAccentHue, workspaceListDefaults } from '../utils/sessionWorkspaces';
import { confirmClear, confirmPurge, confirmTrash, WorkspaceHeading, WorkspaceTrash } from '../components/WorkspaceMenu';
import { showFeedback } from '../components/FeedbackDialog';
import type { WorkspaceSessionDeletionPreview } from '../api/sessions';
import { flat, projectKey, stationFolders } from './stationFolders';
import { StudioGlyph } from '../components/StudioGlyph';
import { loginAgain, type Connection } from './SiteConnections';
import { benchAccount, officialName, officialStatus, membership, openBenchAccount, refreshAccount } from './benchThread';
import { host, manage, request, usable, where, type ProjectRef, type Summary, type Workbench } from './workbench';

type Source = { hub: Workbench };
type Filters = { grouped: boolean; render: RenderStation; query: string; filter: string; adding: string; add: (binding: string) => void };
const labels = { online: '', offline: '离线', reauth: '登录', review: '核对', authorizing: '登录中', checking: '连接中' };

export function LocalHeading(props: Source & { expanded: boolean; toggle: () => void; status: string; create: () => void }) {
  const activity = () => ['待确认', '等待回答', '运行中', '异步运行'].includes(props.status) ? props.status : '';
  return (
    <div class="wb-group-head" data-active={!props.hub.active()}>
      <button type="button" class="wb-group-label" aria-expanded={props.expanded} onClick={props.toggle}>
        <StudioGlyph name="next" size={13}/><StudioGlyph name="computer" size={16}/>
        <bdi>本机</bdi><Show when={activity()}><small>{activity()}</small></Show>
      </button>
      <button type="button" class="wb-icon" aria-label="新建本机任务" data-hint="新建本机任务" onClick={props.create}>
        <StudioGlyph name="compose" size={15}/>
      </button>
    </div>
  );
}

function Station(props: Source & Filters & { id: string }) {
  const h = props.hub;
  const group = createMemo<NonNullable<ReturnType<Workbench['section']>>>(previous =>
    h.section(props.id) || previous, h.section(props.id)!);
  const site = () => group().site;
  const active = () => h.active() === props.id;
  const [expanded, expand] = createSignal(true);
  const [collapsed, setCollapsed] = createSignal<string[]>([]);
  const [pending, setPending] = createSignal('');
  const [name, rename] = createSignal('');
  const [busy, wait] = createSignal(false);
  // Individual conversation order is scoped to this binding, independent of folder preferences.
  const [pinned, pin] = createSignal<string[]>([]);
  const [orders, order] = createSignal(new Map<string,string[]>());
  const adding = () => !!site().binding && props.adding === site().binding;
  const online = () => !!group().data && !group().recovery && site().status === 'online';
  const query = () => props.query.toLocaleLowerCase().trim();
  const filtered = () => !!query() || props.filter !== 'all';
  const description = () => site().cloud ? group().error || "云端任务可在其他设备继续，本机资料不会自动上传" : [where(site()), site().origin, site().subject?.email, site().subject?.tenant, group().error].filter(Boolean).join(' · ');
  const duplicate = () => h.groups().some(g => g.site.id !== props.id && where(g.site) === where(site()));
  const status = () => h.navigating() === props.id ? '打开中' : group().recovery ? '重连中'
    : busy() ? '连接中' : labels[site().status] || (group().error ? '重试' : '');
  const projects = createMemo(() => new Map((group().data?.projects || []).map(p => [projectKey(p), p])));
  const folders = createMemo(() => siteFolderPreferences([...projects().values()], projectKey,
    { ...workspaceListDefaults(), collapsed: collapsed() }));
  const list = createMemo(() => stationFolders([...projects().values()], { ...folders(), grouped: props.grouped },
    pinned(), orders(), props.filter, query(), [where(site()), host(site())]));
  const rows = () => list().rows;
  const deleted = () => group().data?.deleted || [];
  const disabled = () => !online() || !!pending() || !!h.navigating();

  async function organize(operation: FolderOperation, ids: string[], label?: string) {
    const original = site();
    if (!ids.length || disabled() || !usable(original)) return;
    const rows = ids.map(key => projects().get(key));
    if (rows.some(row => !row)) return;
    const current = () => h.section(props.id)?.site.binding === original.binding;
    setPending(ids[0]);
    try {
      await request(original, folderCommand(operation, rows as ProjectRef[], label));
    } catch (error) {
      if (current()) await showFeedback(error instanceof Error ? error.message : '未能保存工作区列表，请刷新后重试。');
    } finally {
      if (current()) await h.refresh(original.id, true, true);
      setPending('');
    }
  }

  async function mutate(operation: 'clear' | 'trash' | 'restore' | 'purge', project: ProjectRef & { name: string }, token?: string) {
    const original = site();
    if (disabled() || !usable(original)) return;
    const key = projectKey(project);
    const current = () => h.section(props.id)?.site.binding === original.binding;
    const target = { workspace_id: project.workspace_id, generation: project.generation, operation };
    setPending(key);
    let reconcile = false;
    // Only the conversations present before review can belong to this clear.
    const reviewed = operation === 'clear' ? projects().get(key)?.sessions.map(s => s.session_id) : undefined;
    try {
      if (operation === 'purge') {
        const originalItem = () => deleted().find(row => projectKey(row) === key);
        const { confirmation_token } = await request<{ confirmation_token: string }>(original, { action: 'review_project', ...target });
        const item = originalItem();
        if (!item || !current() || !online() || item.status === 'purging') return;
        if (!await confirmPurge(where(original), item.name, item.folder?.alias) || !originalItem()) return;
        token = confirmation_token;
      } else if (operation !== 'restore') {
        const preview = await request<WorkspaceSessionDeletionPreview>(original, { action: 'review_project', ...target });
        if (!current() || !online() || !projects().has(key)) return;
        const label = list().names.get(key);
        const title = where(original) + ' · ' + (label && label !== project.name ? label + '（' + project.name + '）' : project.name);
        const ok = operation === 'clear' ? await confirmClear(title, preview, false) : await confirmTrash(title, false);
        if (!ok || !projects().has(key)) return;
        token = preview.confirmation_token;
      }
      if (!token || !current() || !online() || h.navigating()) return;
      reconcile = true;
      const result = await request<{ status?: string; failed_count?: number }>(original, {
        action: 'change_project', ...target, confirmation_token: token,
        ...(operation === 'purge' ? { confirmed_name: project.name } : {}),
      });
      if (current() && operation === 'purge' && result.status === 'purging') h.retireDrafts(original, target);
      if (current() && reviewed?.length && result.failed_count === 0) h.retireDrafts(original, target, reviewed);
      if (current() && result.failed_count)
        await showFeedback('还有 ' + result.failed_count + ' 个会话未删除，请刷新后重试。');
    } catch (error) {
      const status = (error as {status?: number}).status;
      reconcile ||= status === 409 || status === 423;
      if (current()) await showFeedback(error instanceof Error ? error.message : '请刷新后核对工作区状态。', {
        title: status === 423 ? '暂时无法删除' : status === 409 ? '请重新核对' : '操作未完成',
        tone: status === 423 || status === 409 ? 'info' : 'danger',
      });
    } finally {
      if (reconcile && current()) {
        await h.refresh(original.id, true, true);
        if (operation === 'purge' && current() && deleted().some(row => row.workspace_id === project.workspace_id && row.status === 'purging')) {
          await new Promise(resolve => setTimeout(resolve, 650));
          if (current() && online()) await h.refresh(original.id, true, true);
        }
      }
      setPending('');
    }
  }
  createEffect(on(adding, open => { if (open) expand(true); }));
  createEffect(on(createMemo(() => active() && h.view()?.detail.session_id), id => {
    if (!id || !active()) return;
    expand(true);
    const item = h.view()!.detail;
    setCollapsed(old => old.filter(id => id !== projectKey(item)));
  }));
  async function connect() {
    if (busy()) return;
    const s = site();
    wait(true);
    try {
      if (s.cloud && s.status === 'reauth') {
        await refreshAccount();
        if (!membership()) openBenchAccount();
      } else if (s.status === 'reauth') {
        if (!await loginAgain(s.id, s.origin)) manage();
      } else if (s.status === 'review') manage();
      else await h.reconnect(s.id);
    } catch (error) {
      if (h.section(s.id)?.site.origin === s.origin) h.setNote(error instanceof Error ? error.message : '连接未完成', props.id);
    } finally { wait(false); }
  }
  return <section class="wb-source" aria-label={where(site())}>
    <div class="wb-group-head" data-active={active()}>
      <button type="button" class="wb-group-label" title={description()} aria-expanded={expanded() || filtered()}
        onClick={() => expand(!expanded())}>
        <StudioGlyph name="next" size={13}/><StudioGlyph name={site().official ? 'cloud' : 'server'} size={16}/>
        <bdi>{where(site())}</bdi>
        <Show when={duplicate()}><small><bdi>{host(site())}</bdi></small></Show>
      </button>
      <Show when={status()} fallback={<>
        <button class="wb-icon" type="button" aria-label={'刷新' + where(site()) + '会话'} data-hint="刷新会话"
          disabled={group().loading} onClick={() => void h.refresh(site().id)}><StudioGlyph name="refresh" size={14}/></button>
        <button class="wb-icon" type="button" aria-label={'在' + where(site()) + '新建项目'} data-hint="新建项目"
          disabled={!online() || !!h.navigating()} onClick={() => props.add(adding() ? '' : site().binding!)}>
          <StudioGlyph name="new" size={16}/>
        </button>
      </>}>
        <Show when={h.opening() === props.id} fallback={
          <button type="button" class="wb-link" disabled={busy() || ['authorizing', 'checking'].includes(site().status) || !!h.navigating()}
            title={description()} onClick={() => void connect()}>{status()}</button>
        }>
          <button type="button" class="wb-link" aria-label={'取消打开' + where(site()) + '的会话'} title="取消打开，留在当前页面"
            onClick={() => h.cancelOpen(props.id)}>打开中<StudioGlyph name="close" size={12}/></button>
        </Show>
      </Show>
    </div>
    <Show when={h.noteSite() === props.id && h.note() && !active()}>
      <p class="wb-warning" role="alert">{h.note()} <button type="button" class="wb-link"
        aria-label="关闭提示" onClick={() => h.setNote('')}>×</button></p>
    </Show>
    <Show when={expanded() || filtered()}>
      <Show when={adding() && online()}>
        <form class="wb-row wb-project-add" onSubmit={async e => {
          e.preventDefault();
          const s = site(), value = name().trim();
          if (!value || !adding() || !online() || h.navigating()) return;
          await h.create(s.id, undefined, value);
          if (h.section(s.id)?.site.binding === s.binding && !h.note()) { rename(''); if (props.adding === s.binding) props.add(''); }
        }}>
          <input aria-label="新项目名称" placeholder="新项目名称" ref={el => queueMicrotask(() => el.focus())}
            value={name()} required maxlength={80} onInput={e => rename(e.currentTarget.value)}
            onKeyDown={e => { if (e.key === 'Escape') props.add(''); }}/>
          <button type="submit" class="wb-link" disabled={!name().trim() || !!h.navigating()}>新建</button>
        </form>
      </Show>
      <For each={[...rows().keys()]} fallback={<Show when={online() && !adding()}>
        <small class="wb-no-rows">{filtered() ? '没有匹配的会话' : props.grouped ? '暂无项目' : '暂无会话'}</small>
      </Show>}>{key => {
        const grouped = key !== flat;
        const project = () => projects().get(key);
        const title = () => list().names.get(key) || '';
        const open = () => !grouped || filtered() || !folders().collapsed.includes(key);
        const sessions = () => rows().get(key) || new Map<string, Summary>();
        const isTop = () => folders().pinned.includes(key);
        const peers = () => [...rows().keys()].filter(id => folders().pinned.includes(id) === isTop());
        const neighbor = (step: number) => { const ids = peers(); return ids[ids.indexOf(key) + step]; };
        const move = (target: string) => {
          if (!target || disabled() || !grouped) return;
          const order = reorderSessions([...list().names.keys()], peers(), key, target);
          void organize('order', order);
        };
        return <section classList={{ 'session-workspace-group': grouped }}
          style={grouped ? { '--workspace-hue': String(workspaceAccentHue(key)) } : undefined}
          ref={el => { if (grouped) stationSort(el, move); }}
          data-workspace-sort-id={grouped ? key : undefined}
          data-sort-group={grouped ? JSON.stringify([props.id, isTop()]) : undefined}
          data-current={grouped && active() && h.view() && projectKey(h.view()!.detail) === key || undefined}>
          <Show when={grouped}>
            <WorkspaceHeading title={title()} scope={where(site())} expanded={open()}
              toggle={() => setCollapsed(old => old.includes(key) ? old.filter(id => id !== key) : [...old, key])} count={sessions().size} countLabel={sessions().size + ' 个会话'}
              pinned={isTop()} togglePin={() => void organize(isTop() ? 'unpin' : 'pin', [key])}
              rename={label => void organize('rename', [key], label)}
              canMove={step => !disabled() && !!neighbor(step)} move={step => move(neighbor(step))}
              disabled={disabled()} createLabel={'在' + title() + '新建会话'}
              create={() => { const p = project(); if (p && !disabled()) void h.create(props.id, p); }}
              clear={() => { const p = project(); if (p) void mutate('clear', p); }}
              remove={() => { const p = project(); if (p) void mutate('trash', p); }}/>
          </Show>
          <Show when={open()}>
            <div class="space-y-1">
              <For each={[...sessions().keys()]}>{id => {
                const entry = createMemo<Summary>(prev => sessions().get(id) || prev, sessions().get(id)!);
                const binding = site().binding;
                const enabled = () => !!binding && h.section(props.id)?.site.binding === binding && !disabled() && sessions().has(id);
                const isPinned = () => pinned().includes(id);
                const peers = () => [...sessions().keys()].filter(other => pinned().includes(other) === isPinned());
                const neighbor = (step: number) => { const list = peers(); return list[list.indexOf(id) + step]; };
                const drop = (other: string) => {
                  if (!enabled() || !other) return;
                  const ids = reorderSessions(list().full.get(key) || [], peers(), id, other);
                  order(o => new Map(o).set(key, ids));
                };
                return props.render({
                  sortGroup: JSON.stringify([props.id, key]), drop,
                  get workspace() { return grouped ? undefined : list().names.get(projectKey(entry())); },
                  id,
                  get title() { return entry().title; },
                  get updated() { return entry().updated; },
                  get current() { return active() && h.view()?.detail.session_id === id; },
                  get enabled() { return enabled(); },
                  get running() { return entry().running; },
                  get outcome() { return entry().outcome; },
                  get attention() { return entry().state === 'attention'; },
                  get pinned() { return isPinned(); },
                  togglePin() {
                    if (enabled()) pin(ids => ids.includes(id) ? ids.filter(k => k !== id) : [id, ...ids]);
                  },
                  canMove: step => enabled() && !!neighbor(step),
                  move(step) { drop(neighbor(step)); },
                  select(action) { if (enabled()) void h.open(props.id, entry(), action); },
                });
              }}</For>
            </div>
          </Show>
        </section>;
      }}</For>
      <Show when={!filtered()}>
        <WorkspaceTrash items={deleted()} disabled={disabled()} original={item => item.name}
          label={item => item.folder?.alias || item.name}
          restore={item => void mutate('restore', item, item.confirmation_token)}
          purge={item => void mutate('purge', item)}/>
      </Show>
    </Show>
  </section>;
}

export function orderedSites(sites: Connection[]) {
  return [...sites].sort((a, b) => Number(!!b.official) - Number(!!a.official)).map(s => s.id);
}

export function SiteGroups(props: Source & Filters) {
  return <>
    <For each={orderedSites(props.hub.groups().map(g => g.site))}>{id =>
      <Show when={props.hub.section(id)?.site.binding || id} keyed>{_binding => <Station {...props} id={id}/>}</Show>
    }</For>
    <Show when={(membership() || benchAccount().offline) && !props.hub.groups().some(g => g.site.cloud)}>
      <button class="wb-add-site bt-connection" type="button" onClick={manage} aria-label="查看官方服务连接">
        <span>{officialName()}</span><span data-live={officialStatus() === '已连接'}>{officialStatus()}</span>
      </button>
    </Show>
    <button class="wb-add-site" type="button" aria-label="管理服务器" onClick={manage}>
      <StudioGlyph name="new" size={15}/>{props.hub.groups().length ? '管理服务器' : '连接工作区服务器'}
    </button>
  </>;
}
