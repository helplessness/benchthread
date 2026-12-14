import { For, Show, createMemo, createSignal, onCleanup } from 'solid-js';
import { bindSessionToResearch, bootstrapSession, getChatRuntimeStatus } from '../api/client';
import { listResearchProjects } from '../api/research';
import { composerDrafts, composerKey } from '../stores/composer';
import DraftSummary from './DraftSummary';
import { sessionStore, type Session } from '../stores/session';
import type { SessionPlaceStore } from '../stores/sessionPlaces';
import { sessionTimestamp, type SessionNavigator } from '../stores/sessionNavigation';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';
import {
  continuationText, filterSessionChoices, hasSessionDraft, inProject, prepareContinuation, projectOf,
  researchLink, sessionTabNames, sessionTitle, type Continuation, type ProjectScope, type SessionFilter,
} from '../utils/sessionPlaces';
import FeedbackDialog, { confirmAction } from './FeedbackDialog';
import './SessionSwitcher.css';

export type SwitchRequest = {
  project?: ProjectScope;
  continuation?: Continuation;
  target?: string;
};

export default function SessionSwitcher(props: {
  request: SwitchRequest;
  places: SessionPlaceStore;
  navigation: SessionNavigator;
  workspaceLabel: (id: string) => string;
  onClose: () => void;
  onNew: () => void;
  onResearch: () => void;
  onAppend: () => void;
}) {
  const { request, places, navigation } = props;
  const [filter, setFilter] = createSignal<SessionFilter>(request.project ? 'project' : 'all');
  const [query, setQuery] = createSignal('');
  const [preview, setPreview] = createSignal(request.target || '');
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [needsProject, setNeedsProject] = createSignal(false);
  const initialScope = places.key();
  const workspace = sessionWorkspaceId(sessionStore.currentSession());
  const project = request.project || places.project();
  const choices = createMemo(() => filterSessionChoices(sessionStore.sessions(), filter(), query(), project, props.workspaceLabel));
  const selected = createMemo(() => sessionStore.sessions().find(item => item.session_id === preview()));
  const prompt = createMemo<Continuation | undefined>(() => request.continuation || projectOf(selected()));
  const draftFor = (item: Session) => composerDrafts.get(composerKey(item.session_id));
  const running = (item: Session) => sessionStore.getSessionRuntimeState(item.session_id).isRunning;
  let disposed = false;
  onCleanup(() => { disposed = true; });
  const checkScope = () => {
    if (disposed || places.key() !== initialScope) throw new Error('会话已变更，请关闭后重新选择。');
  };
  const perform = async (action: () => Promise<void>) => {
    if (busy()) return;
    setBusy(true);
    setError('');
    try { checkScope(); await action(); }
    catch (reason) { if (!disposed) setError(reason instanceof Error ? reason.message : '会话操作失败，请重试。'); }
    finally { setBusy(false); }
  };
  const open = async (item: Session, append = false) => {
    const id = item.session_id;
    const continuation = prompt();
    const key = composerKey(id);
    const original = composerDrafts.get(key);
    if (append) {
      if (!continuation || !inProject(item, continuation)) throw new Error('课题关联已变化，请重新选择。');
      const status = await getChatRuntimeStatus(id);
      checkScope();
      if (!status || status.session_id !== id) throw new Error('无法确认运行状态，请重试或只打开会话。');
      if (status.running || status.chat_running || status.background_running || running(item)) throw new Error('目标会话正在运行，请稍后再追加。');
    }
    const opened = await navigation.open(id, {
      expected: item,
      onVerified: target => {
        checkScope();
        if (!append || !continuation) return;
        if (!inProject(target, continuation) || running(target)) throw new Error('会话状态已变化，请重新核对。');
        const latest = composerDrafts.get(key);
        if (key !== composerKey(id) || latest.text !== original.text || JSON.stringify(latest.roundRef) !== JSON.stringify(original.roundRef)) {
          throw new Error('草稿有新内容，请重新核对后追加。');
        }
        composerDrafts.update(key, prepareContinuation(latest, continuation));
      },
    });
    if (!opened) throw new Error('会话已变更，请重新选择。');
    props.onClose();
    if (append) props.onAppend();
  };
  const createResearch = () => perform(async () => {
    const { projects } = await listResearchProjects(workspace, false);
    checkScope();
    const active = projects.find(item => item.status !== 'archived' && (!project || item.research_id === project.researchId));
    if (!active) {
      setNeedsProject(true);
      throw new Error('当前工作区没有可关联的课题。可以先在研究中心确认课题。');
    }
    if (!await confirmAction(`在“${props.workspaceLabel(workspace)}”新建会话并关联课题“${active.title}”？此操作不会启动任务。`,
      { title: '新建研究会话', confirmLabel: '新建并关联', tone: 'info' })) return;
    checkScope();
    const created = await bootstrapSession(sessionStore.selectedAgentName(), undefined, workspace);
    checkScope();
    const item: Session = {
      session_id: created.session_id, agent_name: created.agent_name, workspace_id: workspace,
      mode: 'general', messages: [], created_at: Date.now(), updated_at: Date.now(),
    };
    sessionStore.upsertSession(item);
    const result = await bindSessionToResearch(item.session_id, active.research_id).catch(reason => {
      throw new Error(`已保留新建的普通会话。${reason instanceof Error ? reason.message : '关联课题失败。'}`);
    });
    checkScope();
    const linked: Session = {
      ...item, title: result.title, mode: 'research', research_id: active.research_id, mode_source: result.mode_source,
      workdir: result.workdir, workdir_name: result.workdir_name,
      created_at: sessionTimestamp(result.created_at), updated_at: sessionTimestamp(result.updated_at),
    };
    sessionStore.upsertSession(linked);
    if (request.continuation) setPreview(linked.session_id);
    else await open(linked);
  });

  const close = () => { if (!busy()) props.onClose(); };
  const filters: [SessionFilter, string][] = [['all', '全部'], ['general', '普通'], ['research', '研究']];
  if (project) filters.push(['project', '同课题']);
  const pick = (item: Session) => {
    if (request.continuation) setPreview(item.session_id);
    else void perform(() => open(item));
  };
  return <FeedbackDialog title={preview() ? '接续研究' : request.continuation ? '选择接续会话' : '切换会话'}
    eyebrow={(selected() ? props.workspaceLabel(sessionWorkspaceId(selected())) : project?.title || props.workspaceLabel(workspace)) || '工作台'} closeButton busy={busy()} onClose={close}
    icon={<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8h16l-4-4M20 16H4l4 4"/></svg>}>
    <div class="session-switcher">
      <Show when={preview()} fallback={<>
        <input type="search" autofocus aria-label="搜索会话" placeholder="搜索会话或工作区" value={query()}
          onInput={e => setQuery(e.currentTarget.value)} onKeyDown={e => {
            if (e.key === 'Enter' && !e.isComposing && choices()[0] && !busy()) pick(choices()[0]);
          }}/>
        <Show when={!request.continuation}>
          <div class="switch-filters" role="group" aria-label="会话类型">
            <For each={filters}>{([id, name]) => <button type="button" aria-pressed={filter() === id}
              onClick={() => { setFilter(id); setError(''); }}>{name}</button>}</For>
            <small>{choices().length} 条</small>
          </div>
        </Show>
        <div class="switch-list">
          <For each={choices()} fallback={<p>{query() ? '没有匹配的会话' : '暂无可用会话'}</p>}>{item => {
            const current = () => sessionStore.currentSessionId() === item.session_id;
            const research = () => !!researchLink(item);
            return <div class="switch-row" data-current={current()}>
              <button type="button" class="switch-open" disabled={busy()} aria-current={current() ? 'true' : undefined}
                onClick={() => pick(item)}>
                <span class="switch-mode" data-research={research()}>{research() ? '研究' : '普通'}</span>
                <span class="switch-name"><strong>{sessionTitle(item)}</strong>
                  <small>{[props.workspaceLabel(sessionWorkspaceId(item)), sessionTabNames[places.tabFor(item)],
                    hasSessionDraft(draftFor(item)) && '有草稿', running(item) && '运行中', current() && '当前'].filter(Boolean).join(' · ')}</small>
                </span>
              </button>
              <Show when={research() && !request.continuation}>
                <button class="switch-continue" type="button" disabled={busy()} aria-label={`接续 ${sessionTitle(item)}`}
                  onClick={() => { setPreview(item.session_id); setError(''); }}>接续</button>
              </Show>
            </div>;
          }}</For>
        </div>
        <footer class="feedback-dialog-actions">
          <Show when={!request.continuation}><button type="button" disabled={busy()} onClick={() => {close(); props.onNew();}}>新建普通会话</button></Show>
          <Show when={workspace && !needsProject()} fallback={<button type="button" onClick={() => {close(); props.onResearch();}}>前往研究中心</button>}>
            <button type="button" disabled={busy()} onClick={createResearch}>新建研究会话</button>
          </Show>
        </footer>
      </>}>
        <Show when={selected()} fallback={<p>该会话已不可用，请重新选择。</p>}>{item => <>
          <h3>{sessionTitle(item())}</h3>
          <DraftSummary draft={draftFor(item())} />
          <Show when={prompt()}>{detail => <section class="switch-addition">
            <h3>建议追加</h3><p>{continuationText(detail())}</p>
            <Show when={detail().roundRef}><small>引用运行记录 · {detail().roundRef?.run_id}</small></Show>
          </section>}</Show>
          <p class="switch-note">{running(item()) ? '会话正在运行，可先打开查看。' : '保留已有内容，追加后由你决定是否发送。'}</p>
          <footer class="feedback-dialog-actions">
            <button type="button" disabled={busy()} onClick={() => {setPreview(''); setError('');}}>返回</button>
            <button type="button" disabled={busy()} onClick={() => perform(() => open(item()))}>只打开</button>
            <button type="button" class="feedback-primary" disabled={busy() || running(item()) || !prompt()}
              onClick={() => perform(() => open(item(), true))}>追加到草稿</button>
          </footer>
        </>}</Show>
      </Show>
      <Show when={error()}><p role="alert">{error()}</p></Show>
    </div>
  </FeedbackDialog>;
}
