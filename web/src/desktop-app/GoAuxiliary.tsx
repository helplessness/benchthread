import { For, Show, createSignal } from 'solid-js';
import type { Auxiliary, AuxiliaryCatalog, SourceGrant } from './clientSources';
import './GoAuxiliary.css';

const current = (grant: SourceGrant): Auxiliary => ({
  embedding: grant.embedding || '', decision: grant.decision || '',
});

export function GoFields(props: {
  catalog: AuxiliaryCatalog;
  value: Auxiliary;
  disabled: boolean;
  change: (choice: Auxiliary) => void;
}) {
  const pair = () => props.catalog.embedding.length === 1 && props.catalog.decision.length === 1;
  return <div class="go-fields">
    <div class="go-pair">
      <For each={['embedding', 'decision'] as const}>{kind => {
        const vector = kind === 'embedding';
        const unavailable = () => props.value[kind] && !props.catalog[kind].includes(props.value[kind]);
        return <label class="source-field">
          {vector ? '记忆与知识检索' : '快速判断'}
          <select disabled={props.disabled || (!props.catalog[kind].length && !props.value[kind])}
            value={props.value[kind]} onChange={e=>props.change({...props.value,[kind]:e.currentTarget.value})}>
            <option value="" selected={!props.value[kind]}>{vector ? '不使用向量模型' : '跟随主模型'}</option>
            <Show when={unavailable()}><option selected disabled value={props.value[kind]}>{props.value[kind]} · 已不可用</option></Show>
            <For each={props.catalog[kind]}>{id=><option selected={id===props.value[kind]} value={id}>{id}</option>}</For>
          </select>
        </label>;
      }}</For>
    </div>
    <div class="go-note">
      <small>共享当前 Go 额度。{props.value.embedding ? '检索时会把查询和相关内容发给 Go 生成向量。' : ''}{props.value.decision ? '快速判断会把待判断内容发给 Go。' : ''}{!props.catalog.embedding.length || !props.catalog.decision.length ? '未提供的模型无法启用。' : ''}</small>
      <Show when={pair() && (!props.value.embedding || !props.value.decision)}>
        <button class="source-link" type="button" disabled={props.disabled}
          onClick={()=>props.change({embedding:props.catalog.embedding[0], decision:props.catalog.decision[0]})}>两项都选</button>
      </Show>
    </div>
  </div>;
}

export default function GoAuxiliary(props: {
  grant: SourceGrant;
  disabled: boolean;
  busy: boolean;
  refresh: () => void;
  apply: (choice: Auxiliary) => Promise<void>;
}) {
  const [draft,setDraft] = createSignal<Auxiliary>();
  const changed = () => draft()?.embedding !== current(props.grant).embedding || draft()?.decision !== current(props.grant).decision;
  const ready = () => {
    const options = props.grant.auxiliary;
    const value = draft();
    return !!options && !!value && (!value.embedding || options.embedding.includes(value.embedding)) &&
      (!value.decision || options.decision.includes(value.decision));
  };
  const apply = async () => {
    if (!ready() || props.disabled || !changed()) return;
    const value = draft()!;
    await props.apply(value);
    if (props.grant.embedding === value.embedding && props.grant.decision === value.decision) setDraft();
  };
  return <div class="go-auxiliary">
    <div class="go-aux-header">
      <span>向量检索 <b>{props.grant.embedding || '未开启'}</b></span>
      <span>快速判断 <b>{props.grant.decision || '跟随主模型'}</b></span>
      <Show when={!draft()}>
        <button class="source-link" type="button" disabled={props.disabled}
          onClick={()=>props.grant.auxiliary ? setDraft(current(props.grant)) : props.refresh()}>
          {props.grant.auxiliary ? '调整辅助模型' : '读取辅助模型'}
        </button>
      </Show>
    </div>
    <Show when={draft() && props.grant.auxiliary}>{options => <>
      <GoFields catalog={options()} value={draft()!} disabled={props.disabled} change={setDraft}/>
      <div class="go-aux-actions">
        <button type="button" disabled={props.busy} onClick={()=>setDraft()}>取消</button>
        <button class="source-primary" type="button" disabled={props.disabled || !changed() || !ready()}
          onClick={()=>void apply()}>{props.busy ? '核对中…' : '确认调整'}</button>
      </div>
    </>}</Show>
  </div>;
}
