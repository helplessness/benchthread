import { For, Show, createMemo } from 'solid-js';
import type { createReview } from './createReview';
import { ChangeList } from './ChangeList';
import { Icon, Tool } from './ReviewIcons';
import type { ReviewFile } from './review';

type Review = ReturnType<typeof createReview>;
export function ReviewSidebar(props: {
  review: Review; isolated: boolean; session: string; desktop: boolean; expanded: boolean;
  tree: boolean; toggleTree: () => void; toggleExpand: () => void; choose: (file: ReviewFile) => void;
  archive: () => void;
}) {
  const r = props.review;
  const gitCount = createMemo(() => new Set([...r.staged(), ...r.work()].map(item => item.path)).size);
  const git = () => r.tab() === 'git';
  const task = () => r.tab() === 'task';
  const log = () => r.tab() === 'history' && !r.revision();
  const canWrite = () => !!r.repo()?.writable;
  const branch = () => r.status()?.branch || (r.status()?.head ? 'HEAD · ' + r.status()!.head.slice(0, 7) : '');
  const pending = () => !r.status()?.upstream || !!r.work().length || !!r.staged().length;
  const staged = createMemo(() => r.files().filter(file => file.area === 'staged'));
  const unstaged = createMemo(() => r.files().filter(file => file.area === 'work'));
  const filteredCommits = createMemo(() => {
    const search = r.query().trim().toLowerCase();
    return r.history().commits.filter(c => [c.id, c.author, c.title].join(' ').toLowerCase().includes(search));
  });
  const selected = () => r.current()?.key;
  const date = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });

  return <aside class="cr-side" aria-label="改动文件与提交">
    <header class="cr-tabs">
      <nav aria-label="改动范围">
        <button aria-pressed={task()} disabled={r.busy()} onClick={() => r.switchTab('task')}>本次任务
          <Show when={r.task().files.length}>{count => <span class="cr-badge">{count()}</span>}</Show>
        </button>
        <Show when={r.repos().length}>
          <button aria-pressed={git()} disabled={r.busy()} onClick={() => r.switchTab('git')}>Git 变更
            <span class="cr-badge">{gitCount()}</span>
          </button>
          <button aria-pressed={r.tab() === 'history'} disabled={r.busy()} onClick={() => r.switchTab('history')}>提交记录</button>
        </Show>
      </nav>
      <Tool name="refresh" label="刷新改动" disabled={r.busy()} onClick={() => void r.refresh()}/>
      <Show when={!props.expanded}><Tool name="expand" label="全屏审查" onClick={props.toggleExpand}/></Show>
    </header>
    <div class="cr-filters">
      <Show when={task()} fallback={
        <>
          <div class="cr-repo">
            <Icon name="repo"/>
            <select aria-label="选择 Git 仓库" title={r.repo()?.name} disabled={r.busy()} value={r.repo()?.id}
              onChange={e => void r.refresh(e.currentTarget.value)}>
              <For each={r.repos()}>{repo => {
                const count = () => repo.id === r.repo()?.id && r.status() ? gitCount() : repo.count;
                return <option value={repo.id} selected={repo.id === r.repo()?.id}>
                  {repo.name}{count() !== undefined ? ' (' + count() + ')' : ''}{repo.writable ? '' : ' · 只读'}
                </option>;
              }}</For>
            </select>
            <span class="cr-branch" title={branch()}><Icon name="changes" size={14}/><bdi>{branch()}</bdi></span>
          </div>
          <Show keyed when={git() && r.status()}>{status =>
            <div class="cr-remote">
              <span title={status.upstream ? '基于本机上次同步的远端跟踪分支' : ''}>
                {status.upstream || (status.head ? '未设置上游' : '尚无提交')}
              </span>
              <Show when={status.upstream}>
                <span class="cr-tracking" title="相对上次同步的上游分支" aria-label={'领先 ' + status.ahead + '，落后 ' + status.behind}>
                  ↑{status.ahead} ↓{status.behind}
                </span>
              </Show>
              <Show when={canWrite() && status.remote}>
                <Tool name="pull" label={pending() ? '拉取需设置上游并清空本地改动' : '快进拉取'}
                  disabled={pending() || r.busy() || status.blocked} onClick={() => r.sync('pull')}>拉取</Tool>
                <Tool name="upload" label="推送当前分支" disabled={r.busy() || status.blocked} onClick={() => r.sync('push')}>推送</Tool>
              </Show>
            </div>
          }</Show>
          <Show keyed when={r.revision()}>{commit =>
            <button type="button" class="cr-back-log" onClick={() => void r.openCommit()} title="返回提交记录">
              <Icon name="back"/><span>{commit.id.slice(0, 8)}</span><bdi>{commit.title}</bdi>
            </button>
          }</Show>
        </>
      }>
        <div class="cr-task-toolbar">
          <Icon name={props.isolated ? 'layers' : 'assets'}/>
          <strong>{props.isolated ? '隔离副本' : '当前文件夹'}</strong>
          <button class="cr-link" onClick={props.archive}><Icon name="history"/>产物历史</button>
        </div>
      </Show>
      <Show when={log() || r.files().length || r.query()}>
        <div class="cr-search-bar">
          <label><Icon name="search"/><input type="search" aria-label={log() ? '搜索提交记录' : '搜索文件改动'}
            value={r.query()} placeholder={log() ? '筛选已加载的说明、作者或提交号' : '按文件名或路径筛选'}
            onInput={e => r.setQuery(e.currentTarget.value)}/></label>
          <Show when={!log()}>
            <Tool name={props.tree ? 'list' : 'tree'} label={props.tree ? '切换到列表' : '切换到文件树'} pressed={props.tree} onClick={props.toggleTree}/>
          </Show>
        </div>
      </Show>
    </div>
    <div class="cr-file-scroll">
      <Show when={task()}>
        <Show when={r.taskError()}><p role="alert" class="cr-hint">{r.taskError()}</p></Show>
        <Show when={r.task().notice}><p class="cr-hint">{r.task().notice}</p></Show>
        <ChangeList title={props.isolated ? '副本改动' : '任务写入'} files={r.files()} selected={selected()} tree={props.tree}
          busy={r.busy()} onSelect={props.choose}/>
        <Show when={!r.files().length && !r.loading() && !r.taskError()}>
          <div class="cr-empty"><Icon name="assets" size={26}/>
            <strong>{r.query() ? '没有匹配的文件' : props.session ? '本次任务暂无文件改动' : '还没有打开任务'}</strong>
            <Show when={!r.query()}><button class="cr-link" onClick={props.archive}>查看上传文件与产物历史</button></Show>
          </div>
        </Show>
        <Show when={props.desktop && !r.repos().length && !r.loading()}>
          <p class="cr-hint">关联的项目文件夹中未检测到 Git 主仓库。</p>
        </Show>
      </Show>
      <Show when={git() && r.status()}>
        <Show when={r.status()?.blocked}><p class="cr-hint" role="alert">仓库存在冲突或进行中的操作，请在终端处理后刷新。</p></Show>
        <ChangeList title="已暂存" files={staged()} selected={selected()} tree={props.tree} busy={r.busy()}
          onSelect={props.choose} onStage={canWrite() ? file => r.change(file) : undefined}
          included={r.included} onInclude={canWrite() ? r.include : undefined}/>
        <ChangeList title="未暂存" files={unstaged()} selected={selected()} tree={props.tree} busy={r.busy()}
          onSelect={props.choose} onStage={canWrite() ? file => r.change(file) : undefined}/>
        <Show when={!r.files().length && !r.loading()}>
          <div class="cr-empty"><Icon name={r.query() ? 'search' : 'check'} size={26}/>
            <strong>{r.query() ? '没有匹配的文件' : '工作区干净'}</strong>
            <Show when={r.status()?.head && !r.query()}><button class="cr-link" onClick={() => r.switchTab('history')}>查看提交记录</button></Show>
          </div>
        </Show>
      </Show>
      <Show when={log()}>
        <For each={filteredCommits()}>{commit =>
          <button type="button" class="cr-log" disabled={r.busy()} onClick={() => void r.openCommit(commit)}>
            <Icon name="commit"/><strong>{commit.title || '无提交说明'}</strong>
            <small><b>{commit.id.slice(0, 8)}</b><bdi>{commit.author}</bdi><time>{date.format(commit.date * 1000)}</time></small>
          </button>
        }</For>
        <Show when={!filteredCommits().length && !r.loading()}><p class="cr-hint">{r.query() ? '未找到匹配的提交' : '此分支暂无提交'}</p></Show>
        <Show when={r.history().more}><button type="button" class="cr-link" disabled={r.busy()} onClick={() => void r.showHistory(true)}>加载更多提交</button></Show>
      </Show>
      <Show when={r.tab() === 'history' && r.revision()}>
        <ChangeList title="提交的文件" files={r.files()} selected={selected()} tree={props.tree} busy={r.busy()} onSelect={props.choose}/>
        <Show when={!r.files().length && !r.loading()}><p class="cr-hint">没有匹配的文件改动。</p></Show>
      </Show>
      <Show when={r.loading() && !r.operation()}><p class="cr-hint" role="status">正在读取…</p></Show>
    </div>
    <Show when={git() && canWrite() && r.status()}>
      <section class="cr-composer" aria-label="提交已暂存文件">
        <div>
          <label for="cr-message">提交说明</label>
          <button class="cr-link" disabled={!r.canCommit() || !props.session}
            title={props.session ? '根据所选暂存文件生成说明' : '先打开主任务以使用模型'} onClick={r.generate}>
            <Icon name="sparkle"/>生成说明
          </button>
        </div>
        <textarea id="cr-message" aria-label="提交说明" disabled={!!r.operation()} value={r.draft()} maxLength={10000}
          placeholder="概括这次改动的目的" onInput={e => r.setDraft(e.currentTarget.value)}/>
        <button type="button" class="cr-submit" disabled={!r.canCommit() || !r.draft().trim()} onClick={r.commit}>
          <Icon name="commit"/>{r.paths().length ? '提交已选的 ' + r.paths().length + ' 个文件' : r.staged().length ? '请选择要提交的文件' : '请先暂存文件'}
          <Show when={r.paths().length}><kbd>{/Mac/.test(navigator.platform) ? '⌘' : 'Ctrl'} ↵</kbd></Show>
        </button>
      </section>
    </Show>
  </aside>;
}
