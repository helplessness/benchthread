import { createEffect, For, onCleanup, Show } from 'solid-js';
import { quotaLabel } from '../api/resourceCatalog';
import { StudioGlyph } from '../components/StudioGlyph';
import type { PhoneFile, PhoneView } from './connection';
import { isStructurePath } from '../structure/files';
import type { PhoneEditor } from './phoneEditor';

export function ReceiptNotice(props: { editor: PhoneEditor; fallback?: string; task?: string }) {
  const edit = props.editor;
  const label = () => edit.status(props.task) || props.fallback;
  return <Show when={label() || edit.uncertain()}>
    <div class="pm-receipt" role="status">
      {label()}
      <Show when={edit.uncertain()}>
        <div>
          <button type="button" class="pm-action" disabled={edit.waiting()} onClick={edit.verify}>核对发送状态</button>
          <button type="button" class="pm-action" disabled={edit.waiting()} onClick={edit.reviewed}>我已核对记录</button>
        </div>
      </Show>
    </div>
  </Show>;
}

export function PhoneComposer(props: { editor: PhoneEditor; view: PhoneView; visible: boolean; keyboard: boolean;
  fileMenu: (file?:PhoneFile) => void; models: () => void; model: string; mode: string; missingModel?:boolean }) {
  const edit = props.editor;
  let input!: HTMLTextAreaElement;
  let frame = 0;
  const empty = () => !edit.draft().trim() || edit.blocked();
  const prompt = () => props.view.active ? props.view.can_guide ? '补充本轮，或排到下一轮' : '可先写下下一条消息'
    : props.missingModel ? '先写草稿，选择模型后发送' : '发送消息';
  function send(revision:string) {
    if (props.missingModel) { props.models(); return; }
    void edit.send('send',revision);
  }
  function resize() {
    if (!input || !props.visible) return;
    input.style.height = 'auto';
    input.style.height = input.scrollHeight + 'px';
  }
  createEffect(() => {
    edit.draft(); props.visible; props.view.active; props.keyboard;
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(resize);
  });
  onCleanup(() => cancelAnimationFrame(frame));

  return <div class="pm-compose-wrap" hidden={!props.visible}>
    <ReceiptNotice editor={edit} fallback={props.view.notice}/>
    <Show when={edit.files().length}>
      <div class="pm-files" aria-label="已选附件">
        <For each={edit.files()}>{file => <div>
          <button disabled={edit.blocked()} onClick={() => props.fileMenu(file)}>
            <StudioGlyph name={isStructurePath(file.name) ? 'structure' : 'file'} size={18}/><span>{file.name}</span>
          </button>
          <button aria-label={'移除 ' + file.name} disabled={edit.blocked()} onClick={() => edit.remove(file)}><StudioGlyph name="close" size={16}/></button>
        </div>}</For>
      </div>
    </Show>
    <div class="pm-compose" classList={{ 'pm-running': props.view.active }}>
      <Show when={props.view.access === 'agent' && !props.view.active && !props.view.official}>
        <button class="pm-icon pm-add" type="button" aria-label="添加附件或操作电脑" disabled={edit.blocked()} onClick={() => props.fileMenu()}>
          <StudioGlyph name="new" size={23}/>
        </button>
      </Show>
      <textarea ref={input} rows={1} maxlength={8000} value={edit.draft()} placeholder={prompt()}
        aria-label="消息内容" enterkeyhint="enter" onInput={event => edit.setDraft(event.currentTarget.value)}
        onKeyDown={event => {
          if (!event.isComposing && event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !props.view.active) {
            event.preventDefault(); send(String(props.view.revision));
          }
        }}/>
      <Show when={props.view.active} fallback={
        <Show when={String(props.view.revision)} keyed>{revision =>
          <button type="button" aria-label={props.missingModel ? '选择模型' : '发送消息'} class="pm-send" disabled={empty()}
            onClick={() => send(revision)}>
            <svg viewBox="0 0 24 24" width="23" height="23" stroke="currentColor" stroke-width="2"
              stroke-linecap="round" stroke-linejoin="round" fill="none" aria-hidden="true"><path d="M12 20V4m-7 7 7-7 7 7"/></svg>
          </button>}
        </Show>}>
        <Show when={props.view.reply} keyed fallback={<small class="pm-switching">等本轮结束后可发送</small>}>{reply =>
          <div class="pm-controls">
            <button type="button" class="pm-stop" disabled={edit.blocked() || edit.stopping() === reply} aria-label="停止回复"
              onClick={() => void edit.send('stop', reply)}><i/>停止</button>
            <Show when={props.view.can_guide} fallback={<small>本轮暂不支持追加</small>}>
              <button type="button" class="pm-queue" aria-label="排队" disabled={empty()}
                onClick={() => void edit.send('queue', reply)}>排队{props.view.queued ? ' · ' + props.view.queued : ''}</button>
              <button type="button" class="pm-steer" aria-label="追加" disabled={empty()}
                onClick={() => void edit.send('steer', reply)}><StudioGlyph name="steer" size={17}/>追加</button>
            </Show>
          </div>}
        </Show>
      </Show>
    </div>
    <Show when={props.view.official}>{current =>
      <details class="pm-official" aria-label="当前官方模型">
        <summary class="pm-model-row"><span>{current().name}</span><StudioGlyph name="down" size={15}/></summary>
        <div class="pm-model-row">
          <span>{current().payer} · 模型额度</span>
          <span>{!current().available ? '暂不可用' : current().percent === undefined ? '已开通'
            : quotaLabel({percent:current().percent!,low:!!current().low})}</span>
        </div>
      </details>}
    </Show>
    <Show when={!props.view.official && props.view.access === 'agent' && !props.keyboard && !props.view.active}>
      <div class="pm-model-row">
        <button type="button" aria-label={'切换模型，' + props.model} onClick={props.models} disabled={edit.blocked()}>
          <span>{props.model}</span><StudioGlyph name="down" size={15}/>
        </button>
        <span>{props.mode}</span>
      </div>
    </Show>
  </div>;
}
