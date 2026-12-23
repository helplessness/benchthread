import { createMemo, createUniqueId, Show, type JSX } from 'solid-js';

export function ComposerInputCard(props: { compact?: boolean; children: JSX.Element }) {
  return (
    <div class={`composer-input-card rounded-xl border shadow-[0_12px_30px_rgba(0,0,0,0.16)] backdrop-blur-xl ${props.compact ? 'p-2' : 'p-2.5 md:p-3'}`}
      style={{ background: 'var(--composer-card-background, color-mix(in srgb, var(--tcode-surface) 82%, transparent))', 'border-color': 'var(--composer-card-border, var(--tcode-border))' }}>
      {props.children}
    </div>
  );
}

export function ComposerTextArea(props: {
  label: string;
  placeholder: string;
  value: string;
  compact?: boolean;
  disabled?: boolean;
  readOnly?: boolean;
  maxLength?: number;
  ref?: (element: HTMLTextAreaElement) => void;
  onInput: JSX.EventHandler<HTMLTextAreaElement, InputEvent>;
  onKeyDown: JSX.EventHandler<HTMLTextAreaElement, KeyboardEvent>;
  onClick?: JSX.EventHandler<HTMLTextAreaElement, MouseEvent>;
  onComposition: (composing: boolean) => void;
  onAccept: (text: string, element: HTMLTextAreaElement) => void;
  prediction: { text: () => string; isGenerating: () => boolean; dismiss: () => void };
}) {
  const hintId = createUniqueId();
  const suggestion = () => props.prediction.text();
  const hint = createMemo(() => suggestion() ? 'Tab 采纳' : props.prediction.isGenerating() ? '正在生成建议…' : '');
  const keyDown: JSX.EventHandler<HTMLTextAreaElement, KeyboardEvent> = event => {
    props.onKeyDown(event);
    if (event.defaultPrevented || event.isComposing) return;
    const text = suggestion();
    if (!text) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      props.prediction.dismiss();
    } else if (event.key === 'Tab' && !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey) {
      event.preventDefault();
      const element = event.currentTarget;
      element.value = text;
      element.setSelectionRange(text.length, text.length);
      props.onAccept(text, element);
    }
  };
  return <>
    <textarea ref={element => props.ref?.(element)} value={props.value} disabled={props.disabled} readOnly={props.readOnly} maxLength={props.maxLength}
      onInput={event => props.onInput(event)} onKeyDown={keyDown} onClick={event => props.onClick?.(event)}
      onCompositionStart={() => props.onComposition(true)} onCompositionEnd={() => props.onComposition(false)}
      aria-label={props.label} aria-describedby={hint() ? hintId : undefined}
      placeholder={suggestion() || props.placeholder} title={suggestion() || undefined} rows={1}
      class={`w-full resize-none border-0 bg-transparent px-1 outline-none placeholder:text-[var(--tcode-text-muted)] ${props.compact ? 'py-1 text-[14px] leading-6' : 'py-1.5 text-[15px] leading-6'}`}
      style={{ resize: 'none', 'overflow-y': 'auto', color: 'var(--tcode-text)',
        'padding-inline-end': hint() ? (suggestion() ? '5.5rem' : '7rem') : undefined }}
    />
    <Show when={hint()}>
      <span aria-hidden="true" class="pointer-events-none absolute right-1 top-1.5 text-xs text-[var(--tcode-text-muted)]">{hint()}</span>
    </Show>
    <span id={hintId} class="sr-only" role="status">
      {suggestion() ? `建议：${suggestion()}。按 Tab 采纳，按 Esc 忽略。` : hint()}
    </span>
  </>;
}

export function ComposerAttachmentButton(props: { open: boolean; onClick: () => void; disabled?: boolean; controls?: string; label?: string }) {
  const label = () => props.open ? '收起上传区域' : (props.label || '添加附件');
  return <button type="button" onClick={props.onClick} disabled={props.disabled} aria-controls={props.controls}
    class="composer-upload-toggle inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full border border-[#3e484f] bg-[#171c20] text-[#bdc8d1] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff] disabled:opacity-50"
    title={label()} aria-label={label()} aria-expanded={props.open}>
    <Show when={props.open} fallback={
      <svg aria-hidden="true" viewBox="0 0 24 24" fill="currentColor" class="h-6 w-6">
        <path d="M16.5 6v11.5c0 2.21-1.79 4-4 4s-4-1.79-4-4V5a2.5 2.5 0 0 1 5 0v10.5c0 .55-.45 1-1 1s-1-.45-1-1V6H10v9.5a2.5 2.5 0 0 0 5 0V5c0-2.21-1.79-4-4-4S7 2.79 7 5v12.5c0 3.04 2.46 5.5 5.5 5.5s5.5-2.46 5.5-5.5V6H16.5z" />
      </svg>
    }><svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" class="h-6 w-6"><path d="m6 6 12 12M18 6 6 18" /></svg></Show>
  </button>;
}

export function ComposerSendButton(props: { compact?: boolean; disabled: boolean; sending?: boolean }) {
  return <button type="submit" aria-label="发送消息" title="发送消息（回车）" disabled={props.disabled}
    class={`inline-flex items-center justify-center gap-2 rounded-full border border-[#38b46a]/28 bg-[#38b46a]/12 font-semibold text-[#9ee6bb] disabled:opacity-50 ${props.compact ? 'px-3 py-2 text-xs' : 'px-5 py-3 text-sm'}`}>
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="currentColor" class={props.compact ? 'h-3.5 w-3.5' : 'h-4 w-4'}><path d="M2.01 21 23 12 2.01 3 2 10l15 2-15 2z" /></svg>
    <span class="composer-send-label">{props.sending ? '发送中…' : props.compact ? '发送' : '发送指令'}</span>
  </button>;
}
