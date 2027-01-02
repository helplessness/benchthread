import { createSignal, createEffect, onCleanup, type Setter } from 'solid-js';
import { contextMention, sessionExcerpt, experimentMention, categories, type Category, type Mention } from './contextMentions';
import { searchWorkspace } from '../../api/globalSearch';
import { listResearchExperiments } from '../../api/research';
import type { SearchHit } from '../../api/globalSearch';
import { getSession, searchWorkspaceFiles } from '../../api/client';
import { type AttachedFile } from '../../stores/composer';
import { findFileMentionTrigger, removeFileMentionTrigger } from '../../utils/fileMentions';
import { generateId } from '../../utils/id';

/** Own debounced file search, attachment selection and menu scrolling. */
export function createFileMentions(options: {
  context?: () => { target: string; research?:string; recent: (query: string) => SearchHit[] } | undefined;
  workspaceId: () => string;
  input: () => string;
  feedback: (text: string) => void;
  stageMention?: (file: AttachedFile) => Promise<AttachedFile | undefined>;
  setInput: (value: string) => unknown;
  attachedFiles: () => AttachedFile[];
  setAttachedFiles: Setter<AttachedFile[]>;
  textarea: () => HTMLTextAreaElement | undefined;
  autoSizeTextarea: (textarea: HTMLTextAreaElement) => void;
  closeCommandMenu: () => void;
}) {
  const [category, setCategory] = createSignal<Category>(categories[0]);
  let request: AbortController | undefined;
  const [fileMentionItems, setFileMentionItems] = createSignal<Mention[]>([]);
  const [highlightedFileMentionIndex, setHighlightedFileMentionIndex] = createSignal(0);
  const [isFileMentionMenuOpen, setIsFileMentionMenuOpen] = createSignal(false);
  const [fileMentionLoading, setFileMentionLoading] = createSignal(false);
  const [fileMentionError, setFileMentionError] = createSignal('');
  let fileMentionSearchGeneration = 0;
  let fileMentionSearchTimer: ReturnType<typeof setTimeout> | null = null;
  let fileMentionListRef: HTMLDivElement | undefined;

  const closeFileMentionMenu = () => {
    request?.abort();
    setCategory(categories[0]);
    fileMentionSearchGeneration += 1;
    if (fileMentionSearchTimer !== null) {
      clearTimeout(fileMentionSearchTimer);
      fileMentionSearchTimer = null;
    }
    setIsFileMentionMenuOpen(false);
    setFileMentionLoading(false);
    setFileMentionError('');
    setFileMentionItems([]);
    setHighlightedFileMentionIndex(0);
  };

  const refreshFileMentionMenu = (value: string, caretPosition?: number) => {
    const trigger = findFileMentionTrigger(value, caretPosition);
    if (!trigger) {
      closeFileMentionMenu();
      return;
    }

    options.closeCommandMenu();
    setIsFileMentionMenuOpen(true);
    setHighlightedFileMentionIndex(0);

    const workspaceId = options.workspaceId();
    if (!workspaceId) {
      setFileMentionItems([]);
      setFileMentionLoading(false);
      setFileMentionError('请先选择一个 Workspace 会话');
      return;
    }

    request?.abort();
    const generation = ++fileMentionSearchGeneration;
    const context = options.context?.();
    const source = context ? category() : categories[0];
    const recent = context?.recent(trigger.query).map(hit => contextMention(hit, workspaceId)) || [];
    const valid = () => generation === fileMentionSearchGeneration && options.workspaceId() === workspaceId
      && context?.target === options.context?.()?.target && context?.research === options.context?.()?.research;
    if (fileMentionSearchTimer !== null) {
      clearTimeout(fileMentionSearchTimer);
    }
    setFileMentionItems([]);
    setFileMentionLoading(true);
    setFileMentionError('');
    fileMentionSearchTimer = setTimeout(async () => {
      fileMentionSearchTimer = null;
      try {
        if (source === '实验与分支') {
          if (!context?.research) {
            setFileMentionError('请先在当前会话关联研究课题');
            return;
          }
          request = new AbortController();
          const result = await listResearchExperiments(context.research, workspaceId, request.signal);
          if (!valid()) return;
          const query = trigger.query.toLocaleLowerCase().trim();
          setFileMentionItems(result.experiments.filter(row => row.research_id === context.research &&
            [row.title,row.experiment_id,row.result_summary,row.reason].join(' ').toLocaleLowerCase().includes(query))
            .slice(0,12).map(row=>experimentMention(row,workspaceId)));
          return;
        }
        if (source !== categories[0]) {
          if (!trigger.query.trim()) {
            if (source === '任务与聊天') setFileMentionItems(recent);
            else setFileMentionError('输入关键词搜索' + source);
            return;
          }
          request = new AbortController();
          const result = await searchWorkspace(trigger.query, workspaceId, request.signal, false, 12, undefined, source);
          if (!valid()) return;
          setFileMentionItems(result.hits.filter(hit => !hit.archived && !hit.temporary &&
            (hit.sessionId || hit.id) !== context?.target).map(hit => contextMention(hit, workspaceId)));
          setFileMentionError(result.warnings.join(' · '));
          return;
        }
        const items = await searchWorkspaceFiles(trigger.query, workspaceId, 40, notice => {
          if (generation === fileMentionSearchGeneration) setFileMentionError(notice);
        });
        if (!valid()) return;
        const attachedPaths = new Set(
          options.attachedFiles()
            .map(file => String(file.path || '').trim())
            .filter(Boolean),
        );
        setFileMentionItems(
          [...items.filter(item => !attachedPaths.has(item.path)).slice(0, 12), ...recent],
        );
      } catch (error) {
        if (!valid()) return;
        setFileMentionItems(source === categories[0] ? recent : []);
        setFileMentionError(
          error instanceof Error ? error.message : 'Workspace 文件搜索失败',
        );
      } finally {
        if (generation === fileMentionSearchGeneration) {
          setFileMentionLoading(false);
        }
      }
    }, 140);
  };

  const selectCategory = (value: Category) => {
    setCategory(value);
    refreshFileMentionMenu(options.input(), options.textarea()?.selectionStart);
  };

  const applyFileMention = async (item: Mention) => {
    const current = options.input();
    const textareaRef = options.textarea();
    const cursor = textareaRef?.selectionStart ?? current.length;
    const trigger = findFileMentionTrigger(current, cursor);
    if (!trigger) {
      closeFileMentionMenu();
      return;
    }

    const updated = removeFileMentionTrigger(current, trigger);
    if (item.type === 'reference') {
      const context = options.context?.();
      const valid = () => context && context.target === options.context?.()?.target &&
        fileMentionItems().includes(item) && options.input()===current && item.workspace === options.workspaceId();
      if (!context || !valid()) return;
      let selected = item;
      if (item.hit.kind === 'session' || item.hit.kind === 'message') {
        request?.abort();
        request = new AbortController();
        const source = await getSession(item.hit.sessionId || item.hit.id, {signal:request.signal, bustCache:true});
        if (!valid()) return;
        const checked = sessionExcerpt(item,source);
        if (!checked) {setFileMentionError('来源已变化或不可读取，请重新搜索');return;}
        selected = checked;
      }
      if (options.attachedFiles().some(file => file.content === selected.reference)) options.feedback('已添加此引用');
      else {
        const {kind,id,sessionId} = selected.hit;
        const referenceTarget = {workspace:item.workspace, experiment:category()==='实验与分支',
          hit:{kind,id,sessionId,title:selected.name,snippet:selected.display_path}};
        options.setAttachedFiles(prev => [...prev, {id:generateId(), sessionId:context.target, source:'smart',
          name:selected.label + ' · ' + selected.name, content:selected.reference, mode:'content',
          referenceTarget, selectionSummary:selected.display_path}]);
      }
    } else {
      const duplicate = options.attachedFiles().some(file => file.path === item.path ||
        !!options.stageMention && file.source === 'mention' && file.displayPath === (item.display_path || item.path));
      if (duplicate) options.feedback(`${item.display_path || item.name} 已在文件引用中`);
      else {
        const original: AttachedFile = { id:generateId(), name:item.name, path:item.path,
          displayPath:item.display_path, mode:'path', source:'mention' };
        try {
          const selected = options.stageMention ? await options.stageMention(original) : original;
          if (!selected || current !== options.input()) return;
          options.setAttachedFiles(prev => [...prev, selected]);
        } catch (error) {
          options.feedback(error instanceof Error ? error.message : '无法引用所选文件');
          return;
        }
      }
    }
    options.setInput(updated.value);
    closeFileMentionMenu();
    queueMicrotask(() => {
      const textareaRef = options.textarea();
      if (!textareaRef) return;
      textareaRef.focus();
      textareaRef.value = updated.value;
      textareaRef.selectionStart = updated.cursor;
      textareaRef.selectionEnd = updated.cursor;
      options.autoSizeTextarea(textareaRef);
    });
  };


  createEffect(() => {
    const menuOpen = isFileMentionMenuOpen();
    const itemIndex = highlightedFileMentionIndex();
    const itemCount = fileMentionItems().length;
    if (!menuOpen || itemCount === 0) return;
    queueMicrotask(() => {
      const list = fileMentionListRef;
      const item = list?.querySelector<HTMLElement>(
        `[data-file-mention-index="${itemIndex}"]`,
      );
      if (!list || !item) return;
      const itemTop = item.offsetTop;
      const itemBottom = itemTop + item.offsetHeight;
      if (itemTop < list.scrollTop) {
        list.scrollTop = itemTop;
      } else if (itemBottom > list.scrollTop + list.clientHeight) {
        list.scrollTop = itemBottom - list.clientHeight;
      }
    });
  });

  onCleanup(closeFileMentionMenu);
  const setFileMentionListRef = (element: HTMLDivElement) => { fileMentionListRef = element; };
  return {
    category, selectCategory, categories, hasContext: () => !!options.context?.(),
    fileMentionItems,
    highlightedFileMentionIndex,
    setHighlightedFileMentionIndex,
    isFileMentionMenuOpen,
    fileMentionLoading,
    fileMentionError,
    closeFileMentionMenu,
    refreshFileMentionMenu,
    applyFileMention,
    setFileMentionListRef,
  };
}
