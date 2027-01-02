import { For, Show, createEffect, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import { useClientPlatform } from '../../clientPlatform';
import AssetHistory from '../AssetHistory';
import FeedbackDialog from '../FeedbackDialog';
import { createReview, type ReviewProps } from './createReview';
import { Counts, FileIcon, Icon, Tool } from './ReviewIcons';
import { fileName, folderName, statusLabels, type ReviewFile } from './review';
import { ReviewSidebar } from './ReviewSidebar';
import DiffViewer from './DiffViewer';
import './ChangesWorkspace.css';

type Props = Omit<ReviewProps, 'desktop' | 'workspaceId'> & { workspaceId?: string; identity: string };

export default function ChangesWorkspace(props: Props) {
  const desktop = useClientPlatform().surface === 'desktop';
  const scope = () => props.workspaceId && JSON.stringify([props.identity, props.workspaceId, props.sessionId, props.isolated]);
  return <Show keyed when={scope()} fallback={<p class="p-4 text-sm">请先选择工作区</p>}>
    {_scope => <Review {...props} desktop={desktop} workspaceId={props.workspaceId!}/>}
  </Show>;
}

function Review(props: ReviewProps) {
  const r = createReview(props);
  const [expanded, setExpanded] = createSignal(false);
  const [tree, setTree] = createSignal(false);
  const [split, setSplit] = createSignal(false);
  let dialog!: HTMLDialogElement;
  let panel: HTMLDivElement | undefined;

  function toggleExpand(value = !expanded()) {
    if (value) {
      setExpanded(true);
      dialog.showModal();
    } else {
      dialog.close();
      setExpanded(false);
      r.setFocus(false);
    }
    queueMicrotask(() => {
      if (!props.active) return;
      panel?.focus({ preventScroll: true });
      panel?.querySelector('.cr-file[data-selected=true]')?.scrollIntoView({ block: 'nearest' });
    });
  }
  createEffect(() => { if (!props.active && expanded()) toggleExpand(false); });
  onCleanup(() => dialog?.close());

  function choose(file: ReviewFile) {
    r.select(file);
    if (!expanded() && !r.wide() && window.innerWidth >= 840) toggleExpand(true);
  }
  function move(delta: number) {
    const file = r.files()[r.position() + delta];
    if (!file) return;
    r.select(file);
    queueMicrotask(() => panel?.querySelector('.cr-file[data-selected=true]')?.scrollIntoView({ block: 'nearest' }));
  }
  function keyDown(e: KeyboardEvent) {
    if (e.defaultPrevented || e.isComposing || r.confirmation() || !props.active) return;
    const editing = (e.target as HTMLElement).closest('select,input,textarea,[contenteditable=true]');
    if (e.key === 'Escape') {
      if (r.archive()) r.setArchive(false);
      else if (expanded()) toggleExpand(false);
      else if (r.focus()) r.setFocus(false);
      else return;
    } else if (r.archive()) return;
    else if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && r.tab() === 'git') {
      if (!e.repeat) r.commit();
    } else if (!editing && !e.ctrlKey && !e.metaKey && !e.altKey && (e.key === 'j' || e.key === 'k')) {
      move(e.key === 'j' ? 1 : -1);
    } else return;
    e.preventDefault(); e.stopPropagation();
  }
  function back() {
    r.setFocus(false);
    queueMicrotask(() => panel?.querySelector<HTMLButtonElement>('.cr-file[data-selected=true] .cr-file-name')?.focus());
  }
  function leave() {
    if (expanded()) toggleExpand(false);
    r.setArchive(false);
  }
  function quote(text: string) {
    leave();
    props.onQuote?.(text);
  }
  function askReview(file: ReviewFile) {
    const scope = file.area === 'task' ? (props.isolated ? '本次任务的隔离副本' : '本次任务')
      : r.label() + ' · ' + (file.area === 'history' ? '提交 ' + r.revision()?.id : file.area === 'staged' ? '已暂存' : '未暂存');
    quote('请审查' + scope + '中以下文件的改动，列出具体问题和建议。先不要修改、提交或推送。\n' +
      JSON.stringify([file.folder, file.path].filter(Boolean).join('/')));
  }

  function Detail() {
    const item = r.current;
    const working = () => item()?.area === 'work';
    const tracked = () => working() && (item()?.status === 'M' || item()?.status === 'D') && item()?.token;
    const gitFile = () => working() || item()?.area === 'staged';
    const canStage = () => gitFile() && r.repo()?.writable && (!working() || item()?.token);
    const direction = () => {
      switch (item()?.area) {
        case 'work': return item()?.status === '?' ? '新文件 → 工作区' : '暂存区 → 工作区';
        case 'staged': return '上次提交 → 暂存区';
        case 'history': return '父版本 → ' + r.revision()?.id.slice(0, 8);
        default: return props.isolated ? '原目录 → 隔离副本' : '写入前 → 写入后';
      }
    };
    const location = createMemo(() => {
      const file = item();
      if (!file) return '';
      return file.old ? file.old + ' → ' + file.path : [file.folder, folderName(file.path)].filter(Boolean).join('/');
    });
    return <section class="cr-detail" aria-label="改动审阅">
      <Show keyed when={item()} fallback={<div class="cr-empty">
        <Icon name={r.tab() === 'history' ? 'history' : 'changes'} size={30}/>
        <strong>{r.loading() ? '正在读取改动…' : r.tab() === 'history' && !r.revision() ? '选择一条提交查看改动' : '暂无可审阅的文件'}</strong>
      </div>}>{file => <>
        <header class="cr-file-header">
          <span class="cr-narrow"><Tool name="back" label="返回文件列表" onClick={back}/></span>
          <FileIcon path={file.path}/>
          <div title={file.path} class="cr-heading"><strong>{fileName(file.path)}</strong><small>{location()}</small></div>
          <Counts file={file}/>
          <Show when={canStage()}>
            <button class="cr-button" disabled={r.busy()} onClick={() => r.change(file)}>
              <Icon name={working() ? 'new' : 'minus'}/>{working() ? '暂存文件' : '取消暂存'}
            </button>
          </Show>
          <Show when={!expanded()}><Tool name="expand" label="全屏审查文件" onClick={() => toggleExpand(true)}/></Show>
        </header>
        <DiffViewer path={file.path} diff={r.preview()?.diff ?? ''} label={direction()}
          loading={r.reading()} notice={r.preview()?.notice} split={split()} onSplit={setSplit}
          full={r.full()} onFull={file.area !== 'task' && file.status !== '?' ? r.toggleFull : undefined}
          tools={<>
            <span class="cr-status">{statusLabels[file.status] || file.status}</span>
            <span class="cr-position">
              <Tool name="up" label="上一个文件 (K)" disabled={r.position() <= 0} onClick={() => move(-1)}/>
              {r.position() + 1} / {r.files().length}
              <Tool name="down" label="下一个文件 (J)" disabled={r.position() >= r.files().length - 1} onClick={() => move(1)}/>
            </span>
          </>}/>
        <Show when={r.preview()?.conflict}><p class="cr-hint" role="alert">原目录已变化，不能覆盖。请手动核对差异。</p></Show>
        <footer class="cr-detail-footer">
          <span class="cr-source" title={r.label()}><Icon name={file.area === 'task' ? 'assets' : 'changes'} size={14}/>
            <bdi>{file.area === 'task' ? props.isolated ? '隔离副本' : '当前文件夹' : r.label()}</bdi>
          </span>
          <span class="cr-keys"><kbd>J</kbd><kbd>K</kbd> 切换文件</span>
          <Show when={tracked() && r.repo()?.writable}>
            <button class="cr-link cr-danger" disabled={r.busy() || r.reading() || !r.preview()?.diff && !file.binary}
              onClick={() => r.change(file, true)}><Icon name="reopen"/>撤销修改</button>
          </Show>
          <Show when={file.area === 'task' && r.preview()?.confirmation && !r.preview()?.conflict}>
            <button class="cr-link" disabled={r.busy()} onClick={r.applyTask}><Icon name="reopen"/>{props.isolated ? '带回原目录' : '撤销此次写入'}</button>
          </Show>
          <Show when={props.onQuote}>
            <button class="cr-link" onClick={() => askReview(file)}><Icon name="chat"/>交给 Agent 审查</button>
          </Show>
        </footer>
      </>}</Show>
    </section>;
  }

  function Panel() {
    let container!: HTMLDivElement;
    onMount(() => {
      panel = container;
      const observer = new ResizeObserver(entries => r.setWide(entries[0].contentRect.width >= 800));
      observer.observe(container);
      onCleanup(() => observer.disconnect());
    });
    return <div ref={container} tabIndex={-1} class="cr-panel" onKeyDown={keyDown}>
      <Show when={expanded() || r.archive()}>
        <header class="cr-top">
          <Show when={r.archive()} fallback={<><Icon name="changes"/><strong>改动审阅</strong>
            <span>{r.tab() === 'task' ? '本次任务' : r.label()}</span></>}>
            <button class="cr-link" onClick={() => r.setArchive(false)}><Icon name="back"/>本次任务</button><strong>产物历史</strong>
          </Show>
          <Tool name={expanded() ? 'shrink' : 'expand'} label={expanded() ? '退出全屏' : '全屏审查'} onClick={() => toggleExpand()}/>
        </header>
      </Show>
      <Show when={r.error() || r.notice() || r.operation()}>
        <div class="cr-message" data-error={!!r.error()} role={r.error() ? 'alert' : 'status'}>
          <span>{r.operation() || r.error() || r.notice()}</span>
          <Show when={r.error() && r.failedCommit() && props.onQuote}>
            <button class="cr-link" onClick={() => quote('请排查 ' + r.label() + ' 的本地提交失败原因，并修复导致失败的问题。保留暂存区，修复后先让我审查，不要自行提交或推送。以下是 Git 返回的错误信息：\n' + r.failedCommit())}>
              交给 Agent 修复
            </button>
          </Show>
          <Show when={!r.operation()}><Tool name="close" label="关闭提示" onClick={() => { r.setError(''); r.setNotice(''); }}/></Show>
        </div>
      </Show>
      <Show when={r.archive()} fallback={
        <div class="cr-layout" data-detail={!!r.current() && r.focus()}>
          <Detail/>
          <ReviewSidebar review={r} isolated={props.isolated} session={props.sessionId} desktop={props.desktop} expanded={expanded()}
            tree={tree()} toggleTree={() => setTree(!tree())} toggleExpand={() => toggleExpand()} choose={choose} archive={() => r.setArchive(true)}/>
        </div>
      }>
        <AssetHistory workspaceId={props.workspaceId} onQuote={props.onQuote ? quote : undefined}
          onPreview={props.onPreview ? path => { leave(); props.onPreview?.(path); } : undefined}/>
      </Show>
    </div>;
  }

  return <div class="cr-dock" data-testid="change-review">
    <Show when={!expanded()}><Panel/></Show>
    <dialog class="cr-full" ref={dialog} aria-label="全屏改动审阅"
      onCancel={e => { e.preventDefault(); if (r.archive()) r.setArchive(false); else toggleExpand(false); }}>
      <Show when={expanded()}><Panel/></Show>
    </dialog>
    <Show when={r.confirmation()} keyed>{decision =>
      <FeedbackDialog title={decision.title} eyebrow="BenchThread · 改动审阅" tone={decision.danger ? 'danger' : 'info'}
        onClose={() => r.confirm(undefined)}>
        <p>{decision.detail}</p>
        <Show when={decision.paths}>{paths => <ul class="cr-confirm-list" aria-label="本次操作的文件">
          <For each={paths()}>{path => <li><FileIcon path={path}/><bdi>{path}</bdi></li>}</For>
        </ul>}</Show>
        <Show when={decision.content}><pre class="cr-confirm-text" tabIndex={0}>{decision.content}</pre></Show>
        <footer class="feedback-dialog-actions">
          <button type="button" autofocus onClick={() => r.confirm(undefined)}>取消</button>
          <button type="button" class="feedback-primary" onClick={() => { r.confirm(undefined); decision.accept(); }}>{decision.action}</button>
        </footer>
      </FeedbackDialog>
    }</Show>
  </div>;
}
