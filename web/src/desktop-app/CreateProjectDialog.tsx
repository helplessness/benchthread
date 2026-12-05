import { createSignal, createUniqueId, For, onCleanup, Show } from 'solid-js';
import FeedbackDialog from '../components/FeedbackDialog';
import FolderIcon from '../components/FolderIcon';
import { desktop, type ProjectFolderChoice } from './bridge';
import './CreateProjectDialog.css';

type Folder = ProjectFolderChoice & { access: 'ro' | 'rw' };

export default function CreateProjectDialog(props: {
  onClose: () => void;
  onCreated: (project: { name: string; warning?: string }) => void;
}) {
  const native = desktop!;
  const [name, setName] = createSignal('');
  const [folders, setFolders] = createSignal<Folder[]>([]);
  const [defaultId, setDefaultId] = createSignal('');
  const [pending, setPending] = createSignal<'pick' | 'create' | null>(null);
  const [error, setError] = createSignal('');
  const nameId = createUniqueId();
  const defaultGroup = createUniqueId();
  let draftId: string | undefined;
  let disposed = false;

  onCleanup(() => {
    disposed = true;
    if (draftId) void native.discardProjectFolders?.(draftId).catch(() => {});
  });

  function report(error: unknown) {
    if (disposed) return;
    const message = error instanceof Error ? error.message : String(error);
    setError(message.replace(/^Error invoking remote method '[^']+': (?:Error: )?/, ''));
  }

  async function pick() {
    if (pending()) return;
    setPending('pick');
    setError('');
    try {
      const selection = await native.selectProjectFolders!(draftId);
      if (!selection) return;
      if (disposed) {
        void native.discardProjectFolders?.(selection.draftId).catch(() => {});
        return;
      }
      draftId = selection.draftId;
      const known = new Set(folders().map(folder => folder.id));
      const additions = selection.folders.filter(folder => !known.has(folder.id));
      setFolders(previous => [...previous, ...additions.map(folder => ({ ...folder, access: 'ro' as const }))]);
      if (!defaultId()) setDefaultId(folders()[0]?.id || '');
      if (!name().trim()) setName(folders()[0]?.name.slice(0, 100) || '');
    } catch (error) { report(error); }
    finally { if (!disposed) setPending(null); }
  }

  function remove(id: string) {
    const remaining = folders().filter(folder => folder.id !== id);
    setFolders(remaining);
    if (defaultId() === id) setDefaultId(remaining[0]?.id || '');
    setError('');
  }

  async function create() {
    if (!draftId || pending() || !name().trim() || !defaultId()) return;
    setPending('create');
    setError('');
    try {
      const project = await native.createProject!({
        draftId, name: name().trim(), defaultId: defaultId(),
        folders: folders().map(({ id, access }) => ({ id, access })),
      });
      if (project && !disposed) {
        draftId = undefined;
        props.onCreated(project);
      }
    } catch (error) { report(error); }
    finally { if (!disposed) setPending(null); }
  }

  return <FeedbackDialog title="从本地文件夹创建工作区" eyebrow="本机项目" icon={<FolderIcon/>}
    onClose={() => { if (!pending()) props.onClose(); }}>
    <form class="project-create-form" onSubmit={event => { event.preventDefault(); void create(); }}>
      <label for={nameId}>工作区名称</label>
      <input id={nameId} required maxLength={100} autofocus disabled={!!pending()}
        placeholder="输入工作区名称" value={name()} onInput={event => setName(event.currentTarget.value)}/>
      <fieldset class="project-create-folders" disabled={!!pending()}>
        <legend>本地文件夹</legend>
        <div class="project-create-picker" data-empty={!folders().length}>
          <Show when={!folders().length}><p>可一次选择多个文件夹。</p></Show>
          <button type="button" onClick={() => void pick()}><FolderIcon/>{pending() === 'pick' ? '正在选择…' : '添加文件夹'}</button>
        </div>
        <Show when={folders().length > 0}>
          <ul class="project-create-roots">
            <For each={folders()}>{folder => <li>
              <div class="project-create-path"><strong>{folder.name}</strong><span title={folder.path} dir="ltr">{folder.path}</span></div>
              <label class="project-create-default">
                <input type="radio" name={defaultGroup} checked={defaultId() === folder.id}
                  aria-label={`将 ${folder.name} 设为默认文件夹`} onChange={() => setDefaultId(folder.id)}/>
                默认
              </label>
              <select aria-label={`${folder.name} 的访问权限`} value={folder.access}
                onChange={event => {
                  const access = event.currentTarget.value === 'rw' ? 'rw' : 'ro';
                  setFolders(previous => previous.map(item => item.id === folder.id ? { ...item, access } : item));
                }}>
                <option value="ro">只读</option><option value="rw">读写</option>
              </select>
              <button type="button" aria-label={`移除 ${folder.name}`} onClick={() => remove(folder.id)}>移除</button>
            </li>}</For>
          </ul>
          <p class="project-create-note">同一工作区的会话共享这些目录。新添加的目录默认为只读。</p>
        </Show>
      </fieldset>
      <Show when={error()}><p class="project-create-error" role="alert">{error()}</p></Show>
      <footer class="feedback-dialog-actions">
        <button type="button" disabled={!!pending()} onClick={props.onClose}>取消</button>
        <button type="submit" class="feedback-primary" disabled={!!pending() || !name().trim() || !defaultId()}>
          {pending() === 'create' ? '正在创建…' : '创建工作区'}
        </button>
      </footer>
    </form>
  </FeedbackDialog>;
}
