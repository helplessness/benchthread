import { For, Show, createEffect, createMemo, createSignal } from 'solid-js';
import { Counts, FileIcon, Icon, Tool } from './ReviewIcons';
import { fileName, folderName, statusLabels, type ReviewFile, type Stats } from './review';

interface Entry { folder?: string; file?: ReviewFile; depth: number }

function treeEntries(files: ReviewFile[], collapsed: Set<string>): Entry[] {
  type Directory = { folders: Map<string, Directory>; files: ReviewFile[] };
  const directory = (): Directory => ({ folders: new Map(), files: [] });
  const root = directory();
  for (const file of files) {
    let parent = root;
    for (const part of [file.folder, ...file.path.split('/').slice(0, -1)].filter(Boolean)) {
      const name = part!;
      if (!parent.folders.has(name)) parent.folders.set(name, directory());
      parent = parent.folders.get(name)!;
    }
    parent.files.push(file);
  }
  const result: Entry[] = [];
  function visit(dir: Directory, parent: string, depth: number) {
    for (const [name, folder] of dir.folders) {
      const path = parent + name;
      result.push({ folder: path, depth });
      if (!collapsed.has(path)) visit(folder, path + '/', depth + 1);
    }
    for (const file of dir.files) result.push({ file, depth });
  }
  visit(root, '', 0);
  return result;
}

export function ChangeList(props: {
  title: string; files: ReviewFile[]; selected?: string; tree: boolean; busy: boolean;
  onSelect: (file: ReviewFile) => void; onStage?: (file: ReviewFile) => void;
  included?: (file: ReviewFile) => boolean; onInclude?: (files: ReviewFile[], include: boolean) => void;
}) {
  const [open, setOpen] = createSignal(true);
  const [closed, setClosed] = createSignal(new Set<string>());
  const items = createMemo<Entry[]>(() => props.tree ? treeEntries(props.files, closed()) :
    props.files.map(file => ({ file, depth: 0 })));
  const totals = createMemo<Stats>(() => {
    let added = 0, removed = 0, found = false;
    for (const file of props.files) {
      added += file.added ?? 0; removed += file.removed ?? 0; found ||= file.added !== undefined;
    }
    return found ? { added, removed } : {};
  });
  const all = () => !!props.included && props.files.every(props.included);
  const toggle = (folder: string) => {
    const next = new Set(closed());
    if (!next.delete(folder)) next.add(folder);
    setClosed(next);
  };
  return <Show when={props.files.length}>
    <section class="cr-group" aria-label={props.title}>
      <header>
        <Show when={props.onInclude}>
          <input type="checkbox" checked={all()} aria-label="选中本组所有暂存文件用于提交" disabled={props.busy}
            ref={input => createEffect(() => { input.indeterminate = !all() && props.files.some(file => props.included?.(file)); })}
            onChange={event => props.onInclude?.(props.files, event.currentTarget.checked)}/>
        </Show>
        <button type="button" aria-expanded={open()} onClick={() => setOpen(!open())}>
          <Icon name={open() ? 'down' : 'next'} size={13}/>{props.title}<span class="cr-badge">{props.files.length}</span>
          <Counts file={totals()}/>
        </button>
      </header>
      <Show when={open()}><For each={items()}>{entry =>
        <div class="cr-entry" style={{ '--depth': Math.min(entry.depth, 7) }}>
          <Show when={entry.folder}>{folder =>
            <button type="button" class="cr-folder" aria-expanded={!closed().has(folder())} onClick={() => toggle(folder())} title={folder()}>
              <Icon name={closed().has(folder()) ? 'next' : 'down'} size={13}/><Icon name="assets" size={15}/>
              <span>{fileName(folder())}</span>
            </button>
          }</Show>
          <Show when={entry.file} keyed>{file => {
            const path = [file.folder, file.path].filter(Boolean).join('/');
            const label = statusLabels[file.status] || file.status;
            const stage = file.area === 'staged' ? '取消暂存' : '暂存文件';
            return <div class="cr-file" data-selected={props.selected === file.key} data-status={file.status}>
              <Show when={props.onInclude}>
                <input type="checkbox" checked={props.included?.(file)} disabled={props.busy} aria-label={'提交 ' + path}
                  onChange={event => props.onInclude?.([file], event.currentTarget.checked)}/>
              </Show>
              <button type="button" class="cr-file-name" aria-pressed={props.selected === file.key}
                aria-label={label + ' ' + path} title={label + ' · ' + (file.old ? file.old + ' → ' : '') + path}
                onClick={() => props.onSelect(file)}>
                <FileIcon path={path}/>
                <span class="cr-file-text"><bdi>{fileName(file.path)}</bdi>
                  <Show when={!props.tree && folderName(path)}><small>{folderName(path)}</small></Show>
                </span>
                <Show when={file.status !== 'M' && file.status !== 'W' && file.status !== 'F'}>
                  <span class="cr-status" title={label}>{file.status}</span>
                </Show>
                <Counts file={file}/>
              </button>
              <Show when={props.onStage}>
                <Tool name={file.area === 'staged' ? 'minus' : 'new'} label={stage + ' ' + path}
                  disabled={props.busy || (file.area === 'work' && !file.token)} onClick={() => props.onStage?.(file)}/>
              </Show>
            </div>;
          }}</Show>
        </div>
      }</For></Show>
    </section>
  </Show>;
}
