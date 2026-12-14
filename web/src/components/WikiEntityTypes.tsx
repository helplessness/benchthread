import { For, Show, createEffect, createSignal, onCleanup, type JSX } from 'solid-js';
import { Portal } from 'solid-js/web';
import WikiMenu from './WikiMenu';
import './WikiEntityTypes.css';
import { deleteWikiEntityType, getWikiStorage, manageWikiEntityTypes, requestWikiEntityType, reviewWikiEntityType, saveWikiExtractionRule, type WikiEntityType, type WikiExtractionRule, type WikiStorageStats } from '../api/paperWiki';

const presets = [
  {
    type: 'paper', label: '论文', description: '抽取这篇文献本身的书目信息、研究类型和核心结论。只使用论文首页或摘要中直接写明的信息，不根据标题猜测。',
    fields: ['标题|text', '作者|text', '期刊|text', '年份|integer', 'DOI|text', '摘要|text', '研究类型|term', '关键结论|text'],
    relations: [{ predicate: '研究', target_type: 'protein' }],
  },
  {
    type: 'protein', label: '蛋白', description: '抽取论文实际研究或明确表征的蛋白。登录号、家族和结构信息只采用原文直接给出的内容；不同物种的同名蛋白分开记录。',
    fields: ['酶名|text', '物种|text', '基因名|text', '登录号|text', '家族|text', 'EC|text', '结构特征|text', '功能|text', '催化残基|text'],
    relations: [],
  },
  {
    type: 'mutation', label: '变体', description: '抽取论文实际构建或测定的变体。必须给出所属蛋白和编号参考；不把只在高通量筛选中出现的序列当作已表征变体。',
    fields: ['所属蛋白|text', '原文变体名|text', '参考编号|text', '构建|text', '效应|text', 'kcat|number', 'Km|number', 'kcat/Km|number', 'Ki|number', '数值|number', '单位|text', '条件|text'],
    relations: [{ predicate: '属于', target_type: 'protein' }],
  },
  {
    type: 'compound', label: '化合物', description: '只抽取论文明确记录的化合物，保留原文名称、标识以及在该测定中的角色，例如底物、供体、受体、产物或抑制剂。不要从名称推断角色。',
    fields: ['原文名称|text', '反应角色|term', '标识|text', '浓度|number', '浓度单位|text', '所属测定|text'],
    relations: [],
  },
];

function TypeDialog(props: {
  titleId: string; wide?: boolean; busy: boolean; onClose: () => void; children: JSX.Element;
}) {
  return <Portal><dialog
    aria-labelledby={props.titleId}
    class="wk-type-dialog tcode-scrollbar"
    classList={{ 'wk-type-wide': !!props.wide }}
    ref={dialog => {
      let opener: HTMLElement | null = null;
      queueMicrotask(() => {
        if (!dialog.isConnected) return;
        opener = document.activeElement as HTMLElement | null;
        dialog.showModal();
      });
      onCleanup(() => {
        if (dialog.open) dialog.close();
        queueMicrotask(() => { if (opener?.isConnected) opener.focus({ preventScroll: true }); });
      });
    }}
    onCancel={event => { event.preventDefault(); if (!props.busy) props.onClose(); }}
  >{props.children}</dialog></Portal>;
}

export default function WikiEntityTypes(props: { workspaceId: string; onUpdated: () => void }) {
  const [items, setItems] = createSignal<WikiEntityType[]>([]);
  const [id, setId] = createSignal('');
  const [name, setName] = createSignal('');
  const [reason, setReason] = createSignal('');
  const [reviewing, setReviewing] = createSignal<{ item: WikiEntityType; status: string }>();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const [editing, setEditing] = createSignal<string>();
  const [description, setDescription] = createSignal('');
  const [fields, setFields] = createSignal('');
  const [relations, setRelations] = createSignal('');
  const [enabled, setEnabled] = createSignal(false);
  const [standalone, setStandalone] = createSignal(true);
  const [deleteTarget, setDeleteTarget] = createSignal<WikiEntityType>();
  const [deleteConfirmation, setDeleteConfirmation] = createSignal('');
  const [deleteError, setDeleteError] = createSignal('');
  const [deleting, setDeleting] = createSignal(false);
  const [adding, setAdding] = createSignal(false);
  const [storage, setStorage] = createSignal<WikiStorageStats>();
  const formatBytes = (value: number) => {
    const bytes = Math.max(0, Number(value) || 0);
    if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
    if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
    if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${bytes} B`;
  };
  const loadStorage = async () => {
    const ws = props.workspaceId;
    try {
      const stats = await getWikiStorage(ws);
      if (ws === props.workspaceId) setStorage(stats);
    } catch {
      if (ws === props.workspaceId) setStorage(undefined);
    }
  };

  const labels: Record<string, string> = { pending: '待审核', approved: '已批准', rejected: '已驳回', disabled: '已停用' };
  const editingItem = () => items().find(item => item.type_id === editing());
  const editingPreset = () => presets.find(preset => preset.type === editing());

  const actions = (item: WikiEntityType) => {
    if (!item.schema.requested_by) {
      return item.status === 'approved' ? ['disabled'] : item.status === 'disabled' ? ['approved'] : [];
    }
    return ({ pending: ['approved', 'rejected'], approved: ['disabled'], rejected: ['pending'], disabled: ['approved'] } as Record<string, string[]>)[item.status] || [];
  };
  const run = async (action: () => Promise<{ types: WikiEntityType[] }>, after?: () => void) => {
    const ws = props.workspaceId;
    setBusy(true); setError(''); setNotice('');
    try {
      const result = await action();
      if (ws !== props.workspaceId) return;
      setItems(result.types); after?.(); props.onUpdated();
    } catch (e) { if (ws === props.workspaceId) setError(e instanceof Error ? e.message : '操作失败'); }
    finally { if (ws === props.workspaceId) setBusy(false); }
  };
  const actionLabel = (item: WikiEntityType, status: string) => ({
    approved: item.status === 'pending' ? '批准' : '恢复',
    rejected: '驳回', disabled: '停用', pending: '重新申请',
  } as Record<string, string>)[status];
  const openReview = (item: WikiEntityType, status: string) => {
    setError(''); setReason(''); setReviewing({ item, status });
  };
  const closeDialog = () => {
    setError(''); setAdding(false); setEditing(undefined); setReviewing(undefined);
  };
  const editRule = (item: WikiEntityType, rule: Partial<WikiExtractionRule> = item.schema.extraction || {}) => {
    setEditing(item.type_id);
    setDescription(rule.description || '');
    setFields((rule.fields || []).map(field => typeof field === 'string'
      ? `${field}|text`
      : [field.name, field.type || 'text', field.unit || ''].join('|')).join('\n'));
    setRelations((rule.relations || []).map(relation => `${relation.predicate}|${relation.target_type}`).join('\n'));
    setEnabled(rule.enabled ?? false);
    setStandalone(rule.standalone ?? true);
    setError('');
  };
  const saveRule = async (event: Event) => {
    event.preventDefault();
    const item = editingItem();
    if (!item) return;
    const ws = props.workspaceId;
    setBusy(true); setError(''); setNotice('');
    try {
      const result = await saveWikiExtractionRule(ws, item.type_id, {
        description: description(),
        fields: fields().split('\n').map(line => line.trim()).filter(Boolean).map(line => {
          const [fieldName, type = 'text', unit = ''] = line.split('|').map(part => part.trim());
          return { name: fieldName, type: type as 'text' | 'number' | 'integer' | 'boolean' | 'term', unit };
        }),
        relations: relations().split('\n').map(line => line.trim()).filter(Boolean).map(line => {
          const [predicate, targetType] = line.split('|').map(part => part.trim());
          return { predicate, target_type: targetType };
        }),
        enabled: enabled(), standalone: standalone(),
      });
      if (ws !== props.workspaceId) return;
      setItems(result.types);
      props.onUpdated();
      setEditing(undefined);
      setNotice('抽取规则已保存。');
    } catch (e) {
      if (ws === props.workspaceId) setError(e instanceof Error ? e.message : '保存抽取规则失败');
    } finally {
      if (ws === props.workspaceId) setBusy(false);
    }
  };
  const requestDelete = (item: WikiEntityType) => {
    setError(''); setNotice('');
    if ((item.page_count ?? 0) > 500) {
      setError('单次最多删除 500 个页面，请先分批清理该类型的页面。');
      return;
    }
    setDeleteConfirmation('');
    setDeleteError('');
    setDeleteTarget(item);
  };
  const cascadeDelete = async () => {
    const item = deleteTarget();
    if (!item || deleteConfirmation() !== item.type_id) return;
    const ws = props.workspaceId;
    const removePages = (item.page_count ?? 0) > 0;
    setDeleting(true); setDeleteError(''); setError(''); setNotice('');
    try {
      const result = await deleteWikiEntityType(ws, item, deleteConfirmation());
      if (ws !== props.workspaceId) return;
      setDeleteTarget(undefined);
      setDeleteConfirmation('');
      void loadStorage();
      props.onUpdated();
      if (result.status === 'partial') {
        setError(`${result.message || '部分页面删除失败'}。已删除 ${result.deleted_pages || 0} 页。`);
        try {
          const refreshed = await manageWikiEntityTypes(ws);
          if (ws === props.workspaceId) setItems(refreshed.types);
        } catch {
          if (ws === props.workspaceId) setError(message => message + ' 列表刷新失败，请重新打开类型管理。');
        }
        return;
      }
      setItems(result.types ?? items().filter(t => t.type_id !== item.type_id));
      setNotice(removePages
        ? `已删除类型“${item.display_name}”及 ${result.deleted_pages || 0} 个页面。`
        : `实体类型“${item.display_name}”已删除。`);
      if (result.cleanup_warnings?.length) setError('有文件清理或索引刷新未完成，请检查服务日志，无需重复删除。');
    } catch (e) {
      if (ws !== props.workspaceId) return;
      setDeleteConfirmation('');
      try {
        const refreshed = await manageWikiEntityTypes(ws);
        if (ws !== props.workspaceId) return;
        setItems(refreshed.types);
        const next = refreshed.types.find(t => t.type_id === item.type_id);
        if (next?.delete_token !== item.delete_token) {
          setDeleteTarget(undefined);
          setError('类型或页面内容已变化，列表已刷新。请核对后重新操作。');
          return;
        }
      } catch { /* 保留原始删除错误 */ }
      if (ws === props.workspaceId) setDeleteError(e instanceof Error ? e.message : '删除类型或页面失败');
    } finally {
      if (ws === props.workspaceId) setDeleting(false);
    }
  };
  createEffect(() => {
    const ws = props.workspaceId;
    closeDialog(); setItems([]); setDeleteTarget(undefined); setDeleting(false);
    setId(''); setName(''); setReason(''); setStorage(undefined);
    void run(() => manageWikiEntityTypes(ws));
    void loadStorage();
  });

  return <section class="wk-types tcode-scrollbar" aria-label="实体类型管理">
    <div class="wk-type-list">
      <header>
        <h2>实体类型 <span>{items().length}</span></h2>
        <button type="button" class="wk-primary" disabled={busy()} onClick={() => { setError(''); setAdding(true); }}>添加实体类型</button>
      </header>
      <Show when={error() && !adding() && !editing() && !reviewing()}><p role="alert">{error()}</p></Show>
      <Show when={notice()}><p role="status">{notice()}</p></Show>
      <div aria-busy={busy()}>
        <For each={items()} fallback={
          <Show when={!error()}><p role="status">{busy() ? '正在加载类型…' : '还没有实体类型，可添加自定义类型。'}</p></Show>
        }>{item => (
          <article class="wk-type-row">
            <div class="wk-type-name">
              <h3>{item.display_name} <span>{item.type_id}</span></h3>
              <small>{item.schema.requested_by ? `申请人：${item.schema.requested_by}` : '内置类型'}</small>
              <Show when={item.schema.review_reason}>
                <details><summary>审核备注</summary><p>{item.schema.review_reason}</p></details>
              </Show>
            </div>
            <div class="wk-type-meta">
              <span>{item.page_count ?? 0} 页</span>
              <span data-status={item.status} title={labels[item.status]}>
                {item.status === 'approved' ? (item.schema.extraction?.enabled ? '抽取已启用' : '抽取未启用') : labels[item.status] || item.status}
              </span>
            </div>
            <div class="wk-type-actions">
              <Show when={item.status === 'approved'}>
                <button type="button" class="wk-action" disabled={busy()} onClick={() => editRule(item)}>配置抽取</button>
              </Show>
              <For each={actions(item).filter(status => status === 'approved' || status === 'pending')}>{status =>
                <button type="button" class="wk-action" disabled={busy()} onClick={() => openReview(item, status)}>{actionLabel(item, status)}</button>
              }</For>
              <WikiMenu label={`${item.display_name}的更多操作`} compact>
                <For each={actions(item).filter(status => status === 'rejected' || status === 'disabled')}>{status =>
                  <button type="button" disabled={busy()} onClick={() => openReview(item, status)}>{actionLabel(item, status)}</button>
                }</For>
                <button type="button" class="wk-type-danger" disabled={busy() || deleting()} onClick={() => requestDelete(item)}>
                  {(item.page_count ?? 0) > 0 ? '删除类型及页面' : '删除类型'}
                </button>
              </WikiMenu>
            </div>
          </article>
        )}</For>
      </div>
      <Show when={storage()}>{stats =>
        <details class="wk-type-storage">
          <summary>本地文件证据 <span>{stats().file_evidence_count} 条 · {formatBytes(stats().file_bytes)}</span></summary>
          <p>未引用的自动证据 {stats().unreferenced_auto_count} 条。未引用满 30 天后自动清理，配额 2 GB。</p>
          <For each={stats().files || []}>{file => (
            <div>
              <span>{file.title}</span>
              <span>{formatBytes(file.bytes)} · {file.evidence_count} 条{file.unreferenced_count ? `，${file.unreferenced_count} 条未引用` : ''}</span>
            </div>
          )}</For>
        </details>
      }</Show>
    </div>

    <Show when={adding()}>
      <TypeDialog titleId="wiki-create-type-title" busy={busy()} onClose={closeDialog}>
        <form onSubmit={event => {
          event.preventDefault();
          void run(() => requestWikiEntityType(props.workspaceId, id(), name()), () => {
            setAdding(false); setId(''); setName(''); setNotice('已提交类型申请。');
          });
        }}>
          <h3 id="wiki-create-type-title">添加实体类型</h3>
          <label>类型 ID<input autofocus required maxLength={64} value={id()} onInput={e => setId(e.currentTarget.value)} placeholder="例如 enzyme_family" /></label>
          <label>显示名称<input required maxLength={100} value={name()} onInput={e => setName(e.currentTarget.value)} /></label>
          <Show when={error()}><p role="alert">{error()}</p></Show>
          <footer>
            <button type="button" disabled={busy()} onClick={closeDialog}>取消</button>
            <button type="submit" class="wk-primary" disabled={busy() || !id().trim() || !name().trim()}>{busy() ? '正在提交…' : '提交申请'}</button>
          </footer>
        </form>
      </TypeDialog>
    </Show>

    <Show when={reviewing()}>{review =>
      <TypeDialog titleId="wiki-type-review-title" busy={busy()} onClose={closeDialog}>
        <form onSubmit={event => {
          event.preventDefault();
          const { item, status } = review();
          if (busy() || (status === 'rejected' && !reason().trim())) return;
          void run(() => reviewWikiEntityType(props.workspaceId, item, status, reason().trim()), () => {
            setReviewing(undefined); setNotice(`${item.display_name}：${labels[status]}`);
          });
        }}>
          <h3 id="wiki-type-review-title">{actionLabel(review().item, review().status)}「{review().item.display_name}」</h3>
          <label>审核备注{review().status === 'rejected' ? '（必填）' : '（选填）'}
            <textarea autofocus required={review().status === 'rejected'} rows={3} maxLength={1000} value={reason()} onInput={e => setReason(e.currentTarget.value)} />
          </label>
          <Show when={error()}><p role="alert">{error()}</p></Show>
          <footer>
            <button type="button" disabled={busy()} onClick={closeDialog}>取消</button>
            <button type="submit" class="wk-primary" disabled={busy() || (review().status === 'rejected' && !reason().trim())}>
              {busy() ? '正在提交…' : actionLabel(review().item, review().status)}
            </button>
          </footer>
        </form>
      </TypeDialog>
    }</Show>

    <Show when={editingItem()}>{item =>
      <TypeDialog titleId="wiki-extraction-title" wide busy={busy()} onClose={closeDialog}>
        <form onSubmit={event => void saveRule(event)}>
          <header>
            <h3 id="wiki-extraction-title">{item().display_name} · 抽取规则</h3>
            <Show when={editingPreset()}>{preset =>
              <button type="button" disabled={busy()} onClick={() => editRule(item(), preset())}>填入推荐模板</button>
            }</Show>
          </header>
          <div class="wk-type-options">
            <label><input type="checkbox" checked={enabled()} onChange={e => setEnabled(e.currentTarget.checked)} /> 启用入库抽取</label>
            <label><input type="checkbox" checked={standalone()} onChange={e => setStandalone(e.currentTarget.checked)} /> 建议创建独立条目</label>
          </div>
          <p>规则用于本工作区的论文入库、重新编译和外部导入。未勾选独立条目时，内容记录在论文页。</p>
          <label>识别说明
            <textarea rows={3} maxLength={1500} value={description()} onInput={e => setDescription(e.currentTarget.value)} placeholder="说明应纳入和排除的对象" />
          </label>
          <label>字段 <small>每行：字段名 | 类型 | 单位</small>
            <textarea rows={5} value={fields()} onInput={e => setFields(e.currentTarget.value)} placeholder={'酶名|text\nkcat|number|s^-1'} />
            <small>可选类型：text、number、integer、boolean、term</small>
          </label>
          <label>关系 <small>每行：谓语 | 目标类型 ID，目标类型也须启用</small>
            <textarea rows={2} value={relations()} onInput={e => setRelations(e.currentTarget.value)} placeholder="属于|protein" />
          </label>
          <Show when={error()}><p role="alert">{error()}</p></Show>
          <footer>
            <button type="button" disabled={busy()} onClick={closeDialog}>取消</button>
            <button type="submit" class="wk-primary" disabled={busy()}>{busy() ? '保存中…' : '保存抽取规则'}</button>
          </footer>
        </form>
      </TypeDialog>
    }</Show>

    <Show when={deleteTarget()}>{item =>
      <TypeDialog titleId="wiki-delete-type-title" busy={deleting()} onClose={() => setDeleteTarget(undefined)}>
        <div class="wk-delete-type">
          <h3 id="wiki-delete-type-title">永久删除「{item().display_name}」{(item().page_count ?? 0) > 0 ? `及 ${item().page_count} 个页面` : ''}？</h3>
          <Show when={(item().page_count ?? 0) > 0}>
            <p>页面正文、结论、历史版本、个人笔记、实体链接、搜索索引和共享授权将一并删除。论文原文和 EvidenceStore 原始证据会保留。</p>
          </Show>
          <label>删除后无法恢复。请输入完整类型 ID <strong>{item().type_id}</strong> 确认。
            <input autofocus autocomplete="off" spellcheck={false} value={deleteConfirmation()} onInput={e => setDeleteConfirmation(e.currentTarget.value)} placeholder={item().type_id} />
          </label>
          <Show when={deleteError()}><p role="alert">{deleteError()}</p></Show>
          <footer>
            <button type="button" disabled={deleting()} onClick={() => setDeleteTarget(undefined)}>取消</button>
            <button type="button" class="wk-type-danger" disabled={deleting() || deleteConfirmation() !== item().type_id} onClick={() => void cascadeDelete()}>
              {deleting() ? '正在删除…' : (item().page_count ?? 0) > 0 ? '确认删除类型及页面' : '确认永久删除类型'}
            </button>
          </footer>
        </div>
      </TypeDialog>
    }</Show>
  </section>;
}
