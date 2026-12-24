import { createEffect, createMemo, createSignal, For, on, Show } from 'solid-js';
import type { RenderStation } from '../components/sessionSources';
import { reorderSessions } from '../utils/sessionReorder';
import { StudioGlyph } from '../components/StudioGlyph';
import { loginAgain, type Connection } from './SiteConnections';
import { host, manage, where, type Project, type Summary, type Workbench } from './workbench';

type Source = { hub: Workbench };
type Filters = { render: RenderStation; query: string; filter: string; adding: string; add: (binding: string) => void };
const labels = { online: '', offline: '离线', reauth: '登录', review: '核对', authorizing: '登录中', checking: '连接中' };

export function LocalHeading(props: Source & { expanded: boolean; toggle: () => void; status: string; create: () => void; tasks?: () => void }) {
  const activity = () => ['待确认', '等待回答', '运行中', '异步运行'].includes(props.status) ? props.status : '';
  return <>
    <Show when={props.tasks}>
      <button type="button" class="wb-all-jobs" onClick={() => props.tasks?.()} aria-haspopup="dialog">
        <StudioGlyph name="jobs" size={16}/>全部任务<StudioGlyph name="next" size={13}/>
      </button>
    </Show>
    <div class="wb-group-head" data-active={!props.hub.active()}>
      <button type="button" class="wb-group-label" aria-expanded={props.expanded} onClick={props.toggle}>
        <StudioGlyph name="next" size={13}/><StudioGlyph name="computer" size={16}/>
        <bdi>本机</bdi><Show when={activity()}><small>{activity()}</small></Show>
      </button>
      <button type="button" class="wb-icon" aria-label="新建本机任务" data-hint="新建本机任务" onClick={props.create}>
        <StudioGlyph name="compose" size={15}/>
      </button>
    </div>
  </>;
}

function Station(props: Source & Filters & { id: string }) {
  const h = props.hub;
  const group = createMemo<NonNullable<ReturnType<Workbench['section']>>>(previous =>
    h.section(props.id) || previous, h.section(props.id)!);
  const site = () => group().site;
  const active = () => h.active() === props.id;
  const [expanded, expand] = createSignal(true);
  const [folded, fold] = createSignal(new Set<string>());
  const [name, rename] = createSignal('');
  const [busy, wait] = createSignal(false);
  // Like Web's site preferences, keep order within this device binding only.
  const [pinned, pin] = createSignal<string[]>([]);
  const [orders, order] = createSignal(new Map<string,string[]>());
  const adding = () => !!site().binding && props.adding === site().binding;
  const online = () => !!group().data && !group().recovery && site().status === 'online';
  const query = () => props.query.toLocaleLowerCase().trim();
  const filtered = () => !!query() || props.filter !== 'all';
  const description = () => [where(site()), site().origin, site().subject?.email, site().subject?.tenant, group().error].filter(Boolean).join(' · ');
  const duplicate = () => h.groups().some(g => g.site.id !== props.id && where(g.site) === where(site()));
  const status = () => h.navigating() === props.id ? '打开中' : group().recovery ? '重连中'
    : busy() ? '连接中' : labels[site().status] || (group().error ? '重试' : '');
  const projects = createMemo(() => {
    const data = new Map<string, Project>();
    for (const p of group().data?.projects || []) {
      const sessions = p.sessions.filter(item => (!query() || [where(site()), host(site()), p.name, item.title]
        .some(text => text.toLocaleLowerCase().includes(query()))) && (props.filter === 'all' ||
          (props.filter === 'active' ? item.running : item.state === props.filter)));
      const key = JSON.stringify([p.workspace_id, p.generation]);
      const ids = orders().get(key) || [];
      const rank = (id: string) => ids.includes(id) ? ids.indexOf(id) : ids.length;
      sessions.sort((a,b) => Number(pinned().includes(b.session_id)) - Number(pinned().includes(a.session_id))
        || rank(a.session_id) - rank(b.session_id));
      if (!filtered() || sessions.length) data.set(key, { ...p, sessions });
    }
    return data;
  });
  createEffect(on(createMemo(() => site().binding), () => { rename(''); fold(new Set<string>()); pin([]); order(new Map()); }));
  createEffect(on(adding, open => { if (open) expand(true); }));
  createEffect(on(createMemo(() => active() && h.view()?.detail.session_id), id => {
    if (!id || !active()) return;
    expand(true);
    const item = h.view()!.detail;
    fold(previous => { const next = new Set(previous); next.delete(JSON.stringify([item.workspace_id, item.generation])); return next; });
  }));
  async function connect() {
    if (busy()) return;
    const s = site();
    wait(true);
    try {
      if (s.status === 'reauth') {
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
        <button type="button" class="wb-link" disabled={busy() || ['authorizing', 'checking'].includes(site().status) || !!h.navigating()}
          title={description()} onClick={() => void connect()}>{status()}</button>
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
      <For each={[...projects().keys()]} fallback={<Show when={online() && !adding()}>
        <small class="wb-no-rows">{filtered() ? '没有匹配的会话' : '暂无项目'}</small>
      </Show>}>{key => {
        const project = createMemo<Project>(previous => projects().get(key) || previous, projects().get(key)!);
        const open = () => filtered() || !folded().has(key);
        const current = () => active() && h.view()?.detail.workspace_id === project().workspace_id &&
          h.view()?.detail.generation === project().generation;
        const sessions = createMemo(() => new Map(project().sessions.map(s => [s.session_id, s])));
        return <section class="session-workspace-group" data-current={current() || undefined}>
          <div class="session-workspace-heading wb-project">
            <button type="button" class="wb-group-label" aria-expanded={open()} title={project().name}
              onClick={() => fold(prev => { const next = new Set(prev); if (next.has(key)) next.delete(key); else next.add(key); return next; })}>
              <StudioGlyph name="next" size={14}/><StudioGlyph name="assets" size={16}/>
              <bdi>{project().name}</bdi><small>{sessions().size}</small>
            </button>
            <button type="button" class="wb-icon" aria-label={'在' + project().name + '新建会话'} data-hint="新建会话"
              disabled={!online() || !!h.navigating()} onClick={() => void h.create(props.id, project())}>
              <StudioGlyph name="compose" size={14}/>
            </button>
          </div>
          <Show when={open()}>
            <div class="space-y-1">
              <For each={[...sessions().keys()]}>{id => {
                const entry = createMemo<Summary>(prev => sessions().get(id) || prev, sessions().get(id)!);
                const binding = site().binding;
                const enabled = () => !!binding && h.section(props.id)?.site.binding === binding && online() &&
                  sessions().has(id) && !h.navigating();
                const isPinned = () => pinned().includes(id);
                const peers = () => [...sessions().keys()].filter(other => pinned().includes(other) === isPinned());
                const neighbor = (step: number) => { const list = peers(); return list[list.indexOf(id) + step]; };
                return props.render({
                  id,
                  get title() { return entry().title; },
                  get updated() { return entry().updated; },
                  get current() { return current() && h.view()?.detail.session_id === id; },
                  get enabled() { return enabled(); },
                  get running() { return entry().running; },
                  get outcome() { return entry().outcome; },
                  get attention() { return entry().state === 'attention'; },
                  get pinned() { return isPinned(); },
                  togglePin() {
                    if (enabled()) pin(ids => ids.includes(id) ? ids.filter(k => k !== id) : [id, ...ids]);
                  },
                  canMove: step => enabled() && !!neighbor(step),
                  move(step) {
                    const other = neighbor(step);
                    if (!enabled() || !other) return;
                    const all = group().data!.projects.find(p => p.workspace_id === project().workspace_id)!.sessions;
                    const prev = orders().get(key) || [];
                    const ids = [...new Set([...prev, ...all.map(s => s.session_id)])];
                    order(o => new Map(o).set(key, reorderSessions(ids, peers(), id, other)));
                  },
                  select(action) { if (enabled()) void h.open(props.id, entry(), action); },
                });
              }}</For>
            </div>
          </Show>
        </section>;
      }}</For>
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
    <button class="wb-add-site" type="button" aria-label="管理服务器" onClick={manage}>
      <StudioGlyph name="new" size={15}/>{props.hub.groups().length ? '管理服务器' : '连接服务器'}
    </button>
  </>;
}
