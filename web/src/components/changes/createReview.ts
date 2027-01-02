import { batch, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import {
  errorText, reviewClient, rows, type Action, type Commit, type DraftPreview, type FileChange, type Log,
  type Preview, type Repository, type ReviewFile, type Status, type Tab, type Task,
} from './review';

export type ReviewProps = {
  workspaceId: string; sessionId: string; isolated: boolean; active: boolean; desktop: boolean;
  onQuote?: (text: string) => void; onPreview?: (path: string) => void;
};
type Confirmation = {
  title: string; action: string; detail: string; paths?: string[]; content?: string; danger?: boolean;
  accept: () => void;
};

export function createReview(props: ReviewProps) {
  const controller = new AbortController();
  const api = reviewClient(props.workspaceId, props.sessionId, props.isolated, controller.signal);
  const [tab, setTab] = createSignal<Tab>('task');
  const [repos, setRepos] = createSignal<Repository[]>([]);
  const [repo, setRepo] = createSignal<Repository>();
  const [status, setStatus] = createSignal<Status>();
  const [task, setTask] = createSignal<Task>({ files: [] });
  const [taskError, setTaskError] = createSignal('');
  const [history, setHistory] = createSignal<Log>({ commits: [], more: false });
  const [revision, setRevision] = createSignal<Commit>();
  const [pastFiles, setPastFiles] = createSignal<FileChange[]>([]);
  const [drafts, setDrafts] = createSignal<Record<string, string>>({});
  const [excluded, setExcluded] = createSignal(new Set<string>());
  const [loading, setLoading] = createSignal(false);
  const [operation, setOperation] = createSignal('');
  const [confirmation, confirm] = createSignal<Confirmation>();
  const [error, setError] = createSignal('');
  const [failedCommit, setFailedCommit] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const [query, setQuery] = createSignal('');
  const [selected, setSelected] = createSignal('');
  const [focus, setFocus] = createSignal(false);
  const [wide, setWide] = createSignal(false);
  const [archive, setArchive] = createSignal(false);
  const [preview, setPreview] = createSignal<Preview>();
  const [reading, setReading] = createSignal(false);
  const [fullFor, setFullFor] = createSignal('');
  const busy = () => loading() || !!operation();
  const staged = createMemo(() => rows('staged', status()?.staged));
  const work = createMemo(() => rows('work', status()?.work));
  const allFiles = createMemo(() => tab() === 'task' ? rows('task', task().files)
    : tab() === 'history' ? rows('history', pastFiles()) : [...staged(), ...work()]);
  const files = createMemo(() => {
    const search = query().trim().toLowerCase();
    return search ? allFiles().filter(file => [file.folder, file.path, file.old].join('/').toLowerCase().includes(search)) : allFiles();
  });
  const current = createMemo(() => files().find(item => item.key === selected()) ?? files()[0]);
  const position = () => files().findIndex(item => item === current());
  const full = () => !!current() && fullFor() === current()?.key;
  const draftKey = () => JSON.stringify([repo()?.id, status()?.branch || status()?.head]);
  const draft = () => drafts()[draftKey()] || '';
  const setDraft = (value: string) => setDrafts(prev => ({ ...prev, [draftKey()]: value }));
  const included = (item: FileChange) => !excluded().has(item.path);
  const paths = createMemo(() => staged().filter(included).map(item => item.path));
  const canCommit = () => !!repo()?.writable && !!paths().length && !busy() && !status()?.blocked;
  const base = () => ({ repo: repo()?.id, version: status()?.version });
  const label = () => (repo()?.name || '') + ' / ' + (status()?.branch || status()?.head.slice(0, 8) || 'HEAD');
  let initialized = false;
  let generation = 0;

  function include(items: FileChange[], value: boolean) {
    const next = new Set(excluded());
    for (const item of items) {
      if (value) next.delete(item.path);
      else next.add(item.path);
    }
    setExcluded(next);
  }

  function deselect() {
    setFocus(false); setSelected(''); setQuery(''); setFullFor('');
  }

  function select(file: ReviewFile) {
    setSelected(file.key);
    setFocus(true);
    setFullFor('');
  }

  async function loadHistory(more = false) {
    const offset = more ? history().commits.length : 0;
    const value = await api.git<Log>('history', { repo: repo()?.id, offset });
    setHistory(prev => ({ more: value.more, commits: more ? [...prev.commits, ...value.commits] : value.commits }));
  }

  async function openCommit(commit?: Commit) {
    if (busy()) return;
    batch(() => { deselect(); setRevision(commit); setPastFiles([]); setError(''); });
    if (!commit) return;
    setLoading(true);
    try {
      const value = await api.git<{ files: FileChange[] }>('files', { repo: repo()?.id, oid: commit.id });
      setPastFiles(value.files);
    } catch (e) { setError(errorText(e)); }
    finally { setLoading(false); }
  }

  async function showHistory(more = false) {
    setLoading(true);
    try { await loadHistory(more); }
    catch (e) { setError(errorText(e)); }
    finally { setLoading(false); }
  }

  function switchTab(value: Tab) {
    if (busy() || (value === tab() && !archive())) return;
    batch(() => {
      setTab(value); setArchive(false); setNotice(''); setError(''); setRevision(undefined); setPastFiles([]);
      deselect();
    });
    if (value === 'history') void showHistory();
  }

  async function refresh(id = repo()?.id, preserveNotice = false) {
    if (loading()) return;
    const epoch = ++generation;
    setLoading(true);
    if (!preserveNotice) { setError(''); setNotice(''); setFailedCommit(''); }
    const taskRequest = api.task().then(value => {
      if (generation === epoch) { setTask(value); setTaskError(''); }
    }).catch(e => {
      if (generation === epoch) { setTask({ files: [] }); setTaskError(errorText(e)); }
    });
    try {
      if (!props.desktop) { await taskRequest; return; }
      const list = preserveNotice && repos().length ? repos() : (await api.git<{ repos: Repository[] }>('repos')).repos;
      const next = list.find(r => r.id === id) ?? list[0];
      batch(() => {
        if (repo()?.id !== next?.id) {
          deselect(); setStatus(undefined); setHistory({ commits: [], more: false }); setExcluded(new Set<string>());
        }
        setRepos(list); setRepo(next);
        if (!next || (!initialized && props.isolated)) setTab('task');
        else if (!initialized) setTab('git');
        initialized = true;
      });
      if (!next) { await taskRequest; return; }
      const state = await api.git<Status>('status', { repo: next.id });
      batch(() => {
        if (status()?.branch !== state.branch) setExcluded(new Set<string>());
        else setExcluded(old => new Set(state.staged.filter(f => old.has(f.path)).map(f => f.path)));
        setStatus(state);
        if (!files().length) setFocus(false);
      });
      if (tab() === 'history') {
        setRevision(undefined); setPastFiles([]); deselect(); await loadHistory();
      }
    } catch (e) {
      setStatus(undefined);
      setError(errorText(e));
    } finally { setLoading(false); }
  }

  createEffect(on(() => props.active, active => {
    if (!active) confirm(undefined);
    else if (!busy()) void refresh();
  }));
  onCleanup(() => { generation++; controller.abort(); });

  createEffect(() => {
    const file = current(), show = props.active && !archive() && (focus() || wide());
    if (busy()) { setPreview(undefined); setReading(false); return; }
    const fullContext = full();
    const target = base();
    const oid = revision()?.id;
    setPreview(undefined);
    if (!file || !show) { setReading(false); return; }
    if (file.area === 'work' && !file.token) {
      setReading(false);
      setPreview({ diff: '', notice: file.status === 'U' ? '文件存在冲突，请在终端处理后刷新。' : '链接、子模块或特殊文件，请在终端中检查。' });
      return;
    }
    const read = new AbortController();
    onCleanup(() => read.abort());
    setReading(true);
    const result = file.area === 'task' ? api.inspect(file, undefined, read.signal)
      : api.git<Preview>('diff', { ...target, area: file.area, token: file.token, path: file.path, full: fullContext, oid }, read.signal);
    void result.then(value => { if (!read.signal.aborted) setPreview(value); })
      .catch(e => { if (!read.signal.aborted) setPreview({ diff: '', notice: errorText(e) }); })
      .finally(() => { if (!read.signal.aborted) setReading(false); });
  });

  async function perform(title: string, action: () => Promise<string>, kind?: Action) {
    if (busy()) return;
    setOperation(title); setNotice(''); setError(''); setFailedCommit('');
    try {
      const result = await action();
      setNotice(result);
    } catch (e) {
      setError(errorText(e));
      if (kind === 'commit') setFailedCommit(errorText(e));
    } finally {
      if (!controller.signal.aborted && kind !== 'message' && kind !== 'message_preview') await refresh(repo()?.id, true);
      setOperation('');
    }
  }

  function change(file: ReviewFile, discard = false) {
    const action = discard ? 'discard' : file.area === 'staged' ? 'unstage' : 'stage';
    const fields = { ...base(), path: file.path, token: file.token };
    const accept = () => void perform('正在更新文件…', async () => {
      await api.git(action, fields);
      if (!discard && file.key === current()?.key) {
        setSelected(JSON.stringify([action === 'stage' ? 'staged' : 'work', undefined, file.path]));
      }
      return discard ? '已将文件恢复到暂存区版本。' : '';
    }, action);
    if (!discard) { accept(); return; }
    confirm({ title: '撤销未暂存的修改？', action: '撤销修改', paths: [file.path], danger: true,
      detail: label() + '\n将用暂存区版本恢复这个文件。未暂存的内容会丢失，已暂存的修改保留。', accept });
  }

  function applyTask() {
    const item = current(), data = preview();
    if (item?.area !== 'task' || !data?.confirmation || data.conflict) return;
    const action = props.isolated ? '带回原目录' : '撤销此次写入';
    confirm({ title: action + '？', action, paths: [[item.folder, item.path].filter(Boolean).join('/')],
      detail: '将在原目录' + data.action + '这个文件。', danger: true, accept: () => void perform('正在处理文件…', async () => {
        await api.inspect(item, data.confirmation);
        setFocus(false);
        return props.isolated ? '已将选中的改动带回原目录。' : '已撤销此次写入。';
      }) });
  }

  function commit() {
    if (!canCommit() || !draft().trim()) return;
    const fields = { ...base(), paths: paths(), message: draft().trim() };
    confirm({ title: '提交到本地仓库？', action: '确认提交', paths: fields.paths, content: fields.message,
      detail: label() + '\n仅提交所选文件的暂存版本。会运行仓库提交钩子，不会推送。',
      accept: () => void perform('正在提交…', async () => {
        const result = await api.git<{ commit: string }>('commit', fields);
        setDraft(''); setExcluded(new Set<string>()); setFocus(false);
        return '本地提交成功 · ' + result.commit.slice(0, 8);
      }, 'commit') });
  }

  function generate() {
    if (!canCommit()) return;
    const fields = { ...base(), paths: paths(), session_id: props.sessionId };
    void perform('正在准备暂存差异…', async () => {
      const p = await api.git<DraftPreview>('message_preview', fields);
      if (!props.active || controller.signal.aborted) return '';
      confirm({ title: '生成提交说明？', action: '发送并生成', content: p.context,
        detail: '将以下暂存内容发送给 ' + [p.provider, p.model].filter(Boolean).join(' · ') +
          '。请检查敏感信息，调用可能产生费用。' + (draft() ? '生成成功后会替换现有草稿。' : ''),
        accept: () => void perform('正在生成说明…', async () => {
          const response = await api.git<{message: string}>('message', { ...fields, approval: p.approval });
          setDraft(response.message); return '';
        }, 'message') });
      return '';
    }, 'message_preview');
  }

  function sync(action: 'pull' | 'push') {
    const state = status(), remote = state?.remote;
    if (!state || !remote) return;
    const push = action === 'push', fields = base(), verb = push ? '推送' : '拉取';
    const upstream = remote.name + '/' + remote.branch;
    confirm({ title: verb + '到' + (push ? '远端' : '本地') + '？', action: '确认' + verb,
      detail: (push ? label() + ' → ' + upstream : upstream + ' → ' + label()) + '\n' +
        (push ? remote.push : remote.fetch) + '\n' +
        (push ? '将发送当前分支截至 ' + state.head.slice(0, 8) + ' 的提交。' +
          (!state.upstream ? '首次推送将设置此分支的上游。' : '') + '不会强制推送。' : '只允许快进更新，分支分叉时将停止。'),
      accept: () => void perform('正在' + verb + '…', async () => { await api.git(action, fields); return verb + '成功。'; }, action) });
  }

  return { tab, switchTab, repos, repo, status, task, taskError, history, revision, showHistory, openCommit,
    loading, operation, busy, error, setError, notice, setNotice, failedCommit, confirmation, confirm,
    selected, select, focus, setFocus, wide, setWide, archive, setArchive, query, setQuery, current, files,
    position, staged, work, paths, included, include, draft, setDraft, canCommit, preview, reading, full,
    toggleFull: () => setFullFor(full() ? '' : current()?.key || ''), label, refresh, change, applyTask, commit, generate, sync };
}
