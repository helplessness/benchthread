import { For, Show, createEffect, createSignal, onCleanup } from 'solid-js';
import { previewExperimentInputs, type ExperimentInput, type ResearchExperiment } from '../api/research';
import { searchWorkspaceFiles, type WorkspaceFileSearchItem } from '../api/files';

export type InputPlan = {ready:boolean; inputs?: ExperimentInput[]};

export default function ExperimentInputs(props:{
  parent?: Pick<ResearchExperiment, 'experiment_id' | 'title' | 'output_artifacts'>;
  workspaceId?:string; researchId:string; onChange:(plan:InputPlan) => void;
}) {
  type Mode = 'inherit'|'replace'|'empty';
  const [mode,setMode] = createSignal<Mode>(props.parent ? 'inherit' : 'empty');
  const [preview,setPreview] = createSignal<ExperimentInput[]>([]);
  const [busy,setBusy] = createSignal(false);
  const [notice,setNotice] = createSignal('');
  const [query,setQuery] = createSignal('');
  const [files,setFiles] = createSignal<WorkspaceFileSearchItem[]>([]);
  const [paths,setPaths] = createSignal<string[]>([]);
  const [searchNotice,setSearchNotice] = createSignal('');
  let current = 0;
  onCleanup(() => { current++; });
  createEffect(() => {
    if (mode() !== 'replace' || !props.workspaceId) return;
    const text = query();
    const workspace = props.workspaceId;
    let valid = true;
    const timer = setTimeout(async () => {
      try {
        const found = await searchWorkspaceFiles(text,workspace,40);
        if (!valid) return;
        setFiles(found.filter(f => f.origin !== 'project'));
        setSearchNotice(found.some(f => f.origin === 'project') ? '仅显示工作区上传和生成的文件。项目目录原件可先上传。' : '');
      } catch (err) {
        if (valid) setSearchNotice(err instanceof Error ? err.message : '读取工作区文件失败');
      }
    },180);
    onCleanup(() => { valid = false; clearTimeout(timer); });
  });
  const check = async (kind:Mode, selected:string[]) => {
    const request = ++current;
    setMode(kind); setNotice(''); setPaths(selected); setBusy(false);
    const parentId = props.parent?.experiment_id;
    setPreview(kind === 'inherit' ? props.parent?.output_artifacts || [] : []);
    if (kind === 'empty') { props.onChange({ready:true,inputs:[]}); return; }
    props.onChange({ready:false});
    if ((kind === 'replace' && !selected.length) || (kind === 'inherit' && !parentId)) return;
    setBusy(true);
    try {
      const source = kind === 'inherit' ? {parent_experiment_id:parentId!} : {paths:selected};
      const {inputs} = await previewExperimentInputs(props.researchId,source,props.workspaceId);
      if (request !== current) return;
      setPreview(inputs);
      props.onChange(kind === 'inherit' ? {ready:true} : {ready:true,inputs});
    } catch (err) {
      if (request === current) setNotice(err instanceof Error ? err.message : '输入核对失败，请重新选择');
    } finally { if (request === current) setBusy(false); }
  };
  void check(mode(), []);
  return <section class="experiment-inputs">
    <label>本次使用的输入
      <select value={mode()} onChange={e => void check(e.currentTarget.value as Mode, [])}>
        <Show when={props.parent}><option value="inherit">沿用父实验输出</option></Show>
        <option value="empty">{props.parent ? '不继承输入' : '暂不关联文件'}</option>
        <option value="replace">选择工作区中的新输入</option>
      </select>
    </label>
    <Show when={props.parent}><p>基于「{props.parent!.title}」。只关联所选版本，不复制运行环境或启动计算。</p></Show>
    <Show when={mode() === 'replace'}>
      <input type="search" aria-label="查找实验输入" placeholder="搜索工作区文件名" value={query()} onInput={e => setQuery(e.currentTarget.value)} />
      <div class="experiment-file-list">
        <For each={files()} fallback={<p>没有匹配的文件，请更换关键词或先上传文件。</p>}>{file =>
          <label><input type="checkbox" checked={paths().includes(file.path)} disabled={paths().length >= 50 && !paths().includes(file.path)}
            onChange={e => void check('replace',e.currentTarget.checked ? [...paths(),file.path] : paths().filter(p => p !== file.path))}/>
            <span>{file.display_path || file.path}</span>
          </label>
        }</For>
      </div>
      <Show when={searchNotice()}><p>{searchNotice()}</p></Show>
      <p>已选 {paths().length} / 50 份，替换全部输入。</p>
    </Show>
    <Show when={mode() !== 'empty'}>
      <For each={preview()}>{file => <p class="experiment-version"><span>{file.relative_path || file.name || '外部引用'}</span><code title={file.sha256}>{file.sha256 ? 'SHA-256 ' + file.sha256.slice(0,12) : '仅引用，无本地版本'}</code></p>}</For>
      <Show when={!preview().length && !busy() && !notice() && mode() === 'inherit'}><p>父实验未登记输出，本次输入为空。</p></Show>
      <Show when={busy()}><p role="status">正在核对输入版本…</p></Show>
      <Show when={notice()}><p role="alert">{notice()} <button type="button" onClick={() => void check(mode(),paths())}>重新核对</button></p></Show>
    </Show>
  </section>;
}
