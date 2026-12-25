import { createSignal, For, onCleanup, Show } from 'solid-js';
import { namedSite, siteScope, tellShell } from '../siteSession';
import { addSmartReference, composerDrafts, composerKey } from '../stores/composer';
import { sessionStore } from '../stores/session';
import { generateId } from '../utils/id';
import { sameSiteObject } from '../api/computeFiles';
import type { Entry } from '../api/space';

type Project = {workspace_id:string; generation:number; name:string};
type Created = Project & {session_id:string; attachment: {name:string; ref?:Entry['ref']; result?:unknown}};
export const openResultSession = 'tcode-open-result-session';

export function attachResult(result: Created, expected?: Entry['ref']) {
  const {session_id, attachment} = result;
  const key = composerKey(session_id);
  const draft = composerDrafts.get(key);
  if (draft.files.length || draft.text || draft.structureRefs?.length || draft.roundRef ||
    draft.guidance || draft.failed || draft.stagedGuidance?.length) return false; // A recovered request must not overwrite edits.
  if (expected) {
    if (!sameSiteObject(attachment.ref, expected)) throw Error('结果版本已变更');
    composerDrafts.update(key, {files:[{id: generateId(), sessionId:session_id, mode:'path',
      name:attachment.name, siteRef:attachment.ref}]});
  } else if (attachment.result) {
    addSmartReference(session_id, '', attachment.name, JSON.stringify(attachment.result), '原任务的只读结果');
  } else throw Error('结果不可用');
  return true;
}

// Keep the destination explicit for account-level jobs with no originating
// session. Nothing is sent to a model or downloaded by opening a conversation.
export default function ResultConversation(props: {
  job:string; revision:number; workspace?:string; result?:Entry['ref']; buttonClass:string; close?:()=>void;
}) {
  const [projects, setProjects] = createSignal<Project[]>();
  const [target, select] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const controller = new AbortController();
  const source = siteScope(), previous = sessionStore.currentSessionId();
  const operation = generateId();
  onCleanup(() => controller.abort());
  const valid = () => namedSite && !!source && siteScope() === source && !controller.signal.aborted &&
    previous === sessionStore.currentSessionId();
  const proceed = async () => {
    if (busy() || !valid()) return;
    setError(''); setBusy(true);
    const job = props.job, revision = props.revision;
    const project = projects()?.find(p => p.workspace_id === target());
    try {
      const response = await fetch('/api/v1/workbench', {
        method: project ? 'POST' : 'GET', cache:'no-store', redirect:'error',
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]),
        ...(project && {headers:{'Content-Type':'application/json'}, body: JSON.stringify({
          action:'from_result', operation_id:operation, workspace_id:project.workspace_id,
          generation:project.generation, execution_id:job, revision,
        })}),
      });
      if (!response.ok) throw Error();
      const data = await response.json();
      if (!valid() || props.job !== job || props.revision !== revision) return;
      if (!project) {
        const options = data.projects as Project[];
        if (!options.length) { setError('请先在本站新建项目。'); return; }
        setProjects(options);
        select(options.find(p => p.workspace_id === props.workspace)?.workspace_id ||
          (options.length === 1 ? options[0].workspace_id : ''));
        return;
      }
      const created: Created = data.result;
      if (!created.session_id || created.workspace_id !== project.workspace_id ||
          created.generation !== project.generation) throw Error();
      const attached = attachResult(created, props.result);
      props.close?.();
      tellShell({kind:'updated'});
      window.dispatchEvent(new CustomEvent(openResultSession, {detail:{
        session_id:created.session_id, workspace_id:project.workspace_id,
        generation:project.generation, source, attached,
      }}));
    } catch {
      if (valid()) setError('暂时无法打开，请核对项目和原任务权限后重试。');
    } finally { setBusy(false); }
  };
  return <>
    <Show when={projects()} fallback={
      <button type="button" disabled={busy()} class={props.buttonClass} onClick={proceed}>用结果新建会话</button>
    }>{items => <div class="flex flex-wrap items-center gap-2 text-sm">
      <select class={props.buttonClass} aria-label="新会话所在项目" disabled={busy()}
        value={target()} onChange={e=>select(e.currentTarget.value)}>
        <option value="" disabled>选择本站项目</option>
        <For each={items()}>{item => <option value={item.workspace_id}>{item.name}</option>}</For>
      </select>
      <button type="button" disabled={busy() || !target()} class={props.buttonClass} onClick={proceed}>新建并引用</button>
      <button type="button" disabled={busy()} class={props.buttonClass} onClick={() => {setProjects();setError('');}}>取消</button>
      <small>仅加入草稿</small>
    </div>}</Show>
    <Show when={error()}><small role="alert">{error()}</small></Show>
  </>;
}
