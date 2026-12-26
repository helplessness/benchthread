import { createSignal, For, Show, type JSX } from 'solid-js';
import { Portal } from 'solid-js/web';
import { StudioGlyph } from './StudioGlyph';
import type { WorkspaceSessionDeletionPreview } from '../api/sessions';
import FeedbackDialog, { confirmAction, showFeedback } from './FeedbackDialog';

export async function confirmClear(title: string, preview: WorkspaceSessionDeletionPreview, local: boolean) {
  if (!preview.total && !preview.nested) {
    await showFeedback('「' + title + '」没有可删除的会话。', { title: '删除全部会话', tone: 'info' });
    return false;
  }
  const archived = preview.archived ? '（含 ' + preview.archived + ' 个已归档）' : '';
  const nested = preview.nested ? '，以及 ' + preview.nested + ' 个关联子会话' : '';
  return confirmAction(
    '将永久删除「' + title + '」中的 ' + preview.total + ' 个会话' + archived + nested + '。'
      + (local ? '进行中的会话会停止。' : '')
      + '\n\n工作区和文件会保留。会话删除后无法恢复。',
    { title: '删除全部会话？', tone: 'danger', confirmLabel: '删除全部会话' });
}

export function confirmTrash(title: string, local: boolean) {
  return confirmAction(
    '将「' + title + '」移到已删除工作区。' + (local ? '进行中的会话会停止，相关沙盒会被清理。' : '')
      + '\n\n文件和会话都会保留，可在已删除工作区中恢复。',
    { title: '删除工作区？', tone: 'warning', confirmLabel: '删除工作区' });
}

export function confirmPurge(source: string, name: string, alias?: string, residual = false) {
  const title = alias && alias !== name ? alias + '（' + name + '）' : name;
  const message = residual ? '将清理该工作区的残留文件，无法恢复。'
    : '将永久删除工作区内的文件和会话，无法恢复。外部文件夹和单独保存的个人文件不受影响。';
  return confirmAction(source + ' · ' + title + '\n\n' + message, {
    title: residual ? '清理残留文件？' : '永久删除工作区？',
    tone: 'danger', requiredName: name, confirmLabel: residual ? '确认清理' : '确认永久删除',
  });
}

export function WorkspaceTrash<T extends { status?: string; files_present?: boolean }>(props: {
  items: T[];
  label: (item: T) => string;
  original: (item: T) => string;
  restore: (item: T) => void;
  purge: (item: T) => void;
  disabled: boolean;
}) {
  return <Show when={props.items.length > 0}>
    <details class="session-workspace-trash">
      <summary>已删除工作区（{props.items.length}）</summary>
      <For each={props.items}>{item =>
        <div>
          <bdi title={props.original(item)}>{props.label(item)}</bdi>
          <Show when={(!item.status || item.status === 'deleted') && item.files_present !== false}>
            <button type="button" aria-label={'恢复工作区：' + props.label(item)} disabled={props.disabled}
              onClick={() => props.restore(item)}>恢复</button>
          </Show>
          <Show when={item.status !== 'purging'} fallback={<span role="status">清理中…</span>}>
            <button type="button" class="workspace-purge" aria-label={'永久删除工作区：' + props.label(item)}
              disabled={props.disabled} onClick={() => props.purge(item)}>
              {item.status === 'purge_failed' ? '重试清理' : '永久删除'}
            </button>
          </Show>
        </div>}
      </For>
    </details>
  </Show>;
}

function openWorkspaceMenu(event: MouseEvent) {
  if (!(event.currentTarget instanceof HTMLElement) || !(event.target instanceof Element)
    || event.target.closest('details, input, .wb-icon')) return;
  const menu = event.currentTarget.querySelector<HTMLDetailsElement>('.session-workspace-menu');
  if (!menu) return;
  event.preventDefault();
  event.stopPropagation();
  menu.open = true;
  menu.querySelector('summary')?.focus({ preventScroll: true });
}

// Both lists use the same menu, keyboard handling and display-name editor.
// Only the owning list can decide what a mutation targets.
type WorkspaceActions = {
  title: string;
  hint?: string;
  scope?: string;
  children?: JSX.Element;
  pinned: boolean;
  togglePin: () => void;
  rename: (label: string) => void;
  editFolders?: () => void;
  canMove: (direction: number) => boolean;
  move: (direction: number) => void;
  clear?: () => void;
  remove?: () => void;
  clearing?: boolean;
  disabled?: boolean;
};

export function WorkspaceHeading(props: WorkspaceActions & {
  expanded: boolean;
  toggle: () => void;
  count: string | number;
  countLabel: string;
  create?: () => void;
  createLabel?: string;
}) {
  return <div class="session-workspace-heading" onContextMenu={openWorkspaceMenu}
    role="button" tabIndex={0} aria-label={'工作区：' + props.title} aria-description={props.hint}
    aria-expanded={props.expanded} title={(props.hint ? props.hint + ' · ' : '') +
      '点击' + (props.expanded ? '折叠' : '展开') + '，长按拖动工作区，Alt + ↑/↓ 排序'}
    onClick={event => {
      // Solid portals bubble through the component tree, even when the
      // rename dialog lives outside this heading in the document.
      if (event.currentTarget.contains(event.target as Node)) props.toggle();
    }} onKeyDown={event => {
      if (event.target !== event.currentTarget) return;
      if (event.altKey && ['ArrowUp', 'ArrowDown'].includes(event.key)) {
        event.preventDefault();
        props.move(event.key === 'ArrowUp' ? -1 : 1);
      } else if (['Enter', ' '].includes(event.key)) {
        event.preventDefault();
        props.toggle();
      }
    }}>
    <svg class="session-workspace-chevron" aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m9 5 7 7-7 7"/></svg>
    <span class="session-workspace-icon" aria-hidden="true"><StudioGlyph name="assets" size={17}/></span>
    <Show when={props.pinned}><span class="session-pin-mark" aria-label="已置顶">◆</span></Show>
    <span class="session-workspace-name" title={props.title}>{props.title}</span>
    <span class="session-workspace-count" aria-label={props.countLabel} title={props.countLabel}>
      <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M20 14a2 2 0 0 1-2 2H8l-4 4V6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2Z"/></svg>
      <span>{props.count}</span>
    </span>
    <Show when={props.create}>
      <button type="button" class="wb-icon" data-hint="新建会话" aria-label={props.createLabel}
        disabled={props.disabled} onKeyDown={e => e.stopPropagation()}
        onClick={event => { event.stopPropagation(); props.create?.(); }}>
        <StudioGlyph name="compose" size={14}/>
      </button>
    </Show>
    <WorkspaceMenu {...props}/>
  </div>;
}

function WorkspaceMenu(props: WorkspaceActions) {
  const [name, setName] = createSignal<string>();
  const close = () => setName(undefined);
  return <>
    <details class="session-workspace-menu" onClick={event => event.stopPropagation()}
      onKeyDown={event => {
        event.stopPropagation();
        if (event.key === 'Escape') {
          event.currentTarget.open = false;
          event.currentTarget.querySelector('summary')?.focus();
        }
      }}>
      <summary data-hint={props.hint ? props.hint + ' · 工作区操作' : '工作区操作'} aria-label={'工作区操作：' + props.title}>
        {props.children || <span class="session-workspace-more">⋯</span>}
      </summary>
      <div onClick={event => {
        if ((event.target as Element).closest('button')) event.currentTarget.closest('details')!.open = false;
      }}>
        <button type="button" disabled={props.disabled} onClick={() => props.togglePin()}>{props.pinned ? '取消置顶' : '置顶工作区'}</button>
        <button type="button" disabled={props.disabled} onClick={() => setName(props.title)}>重命名</button>
        <button type="button" disabled={!props.editFolders}
          title={props.editFolders ? undefined : '仅本机可编辑关联目录'}
          onClick={() => props.editFolders?.()}>编辑工作区</button>
        <button type="button" disabled={!props.canMove(-1)} onClick={() => props.move(-1)}>上移</button>
        <button type="button" disabled={!props.canMove(1)} onClick={() => props.move(1)}>下移</button>
        <Show when={props.clear}>
          <button type="button" class="danger" disabled={props.disabled || props.clearing}
            onClick={() => props.clear?.()}>{props.clearing ? '正在删除…' : '删除全部会话'}</button>
        </Show>
        <Show when={props.remove}>
          <button type="button" class="danger" disabled={props.disabled || props.clearing}
            onClick={() => props.remove?.()}>删除工作区</button>
        </Show>
      </div>
    </details>
    <Show when={name() !== undefined}>
      <Portal>
        <FeedbackDialog title="重命名工作区" eyebrow={props.scope} onClose={close}>
          <form onSubmit={event => {
            event.preventDefault();
            const label = name()?.trim();
            if (label && !props.disabled) { props.rename(label); close(); }
          }}>
            <p>只修改会话列表中的显示名称，不修改磁盘目录或会话归属。</p>
            <input class="input w-full mt-3" aria-label="工作区显示名称" maxLength={100} value={name()}
              ref={element => queueMicrotask(() => { element.focus(); element.select(); })}
              onInput={event => setName(event.currentTarget.value)}/>
            <div class="feedback-dialog-actions">
              <button type="button" onClick={close}>取消</button>
              <button type="submit" class="feedback-primary" disabled={props.disabled || !name()?.trim()}>保存名称</button>
            </div>
          </form>
        </FeedbackDialog>
      </Portal>
    </Show>
  </>;
}
