import { createEffect, createMemo, createSignal, For, on, onCleanup, Show } from 'solid-js';
import { openResearchWiki, type ResearchFocus } from '../utils/wikiNavigation';
import EvidenceBookmark, { BOOKMARK, type BookmarkEvent } from './EvidenceBookmark';
import { evidenceCenter, evidenceJob, type EvidenceInventory, type EvidenceDetail,
  type EvidenceReport, type EvidenceIssue, type EvidenceItem, type WikiJob } from '../api/paperWiki';
import { evidenceKindLabel } from '../utils/evidenceDisplay';
import { evidenceStates, issueLabels, sourceExcerpt, sourceTitle, wikiLocator } from '../utils/wikiSources';
import WikiEvidenceExcerpt from './WikiEvidenceExcerpt';
import { confirmAction } from './FeedbackDialog';
import { namedSite } from '../siteSession';
import './WikiEvidenceCenter.css';

type Props = {
  workspace: string;
  check: boolean;
  active?: boolean;
  focus?: ResearchFocus;
  onFocused?: () => void;
  jobs: WikiJob[];
  onQueued: () => void;
  onPage: (pageId: string, claimId?: string) => void;
  onSource: (record: EvidenceDetail['record']) => void;
  onCloseSource: () => void;
  onChanged: () => void;
};

const pageSize = 15;
const label = (item: EvidenceItem) => sourceTitle(item);
const state = (s: string) => evidenceStates[s] || s;
const stageNames: Record<string,string> = {
  pending: '尚未同步', running: '正在同步', failed: '同步失败', skipped: '已跳过预同步', completed: '已同步',
};
const errorText = (error: unknown) => error instanceof Error ? error.message :
  typeof error === 'string' && error.trim() ? error : '无法完成请求，请稍后重试。';

export default function WikiEvidenceCenter(props: Props) {
  const [mode, setMode] = createSignal<'list' | 'check'>(props.check ? 'check' : 'list');
  const [query, setQuery] = createSignal('');
  const [savedOnly, setSavedOnly] = createSignal(false);
  const [filterOpen,setFilterOpen]=createSignal(false);
  const [pinned, setPinned] = createSignal('');
  const [back, setBack] = createSignal<ResearchFocus['origin']>();
  const [doc, setDoc] = createSignal('');
  const [status, setStatus] = createSignal('');
  const [page, setPage] = createSignal(0);
  const [inventory, setInventory] = createSignal<EvidenceInventory>();
  const [loadedDoc, setLoadedDoc] = createSignal('');
  const [report, setReport] = createSignal<EvidenceReport>();
  const [selected, setSelected] = createSignal('');
  const [detail, setDetail] = createSignal<EvidenceDetail>();
  const [action, setAction] = createSignal('');
  const [reason, setReason] = createSignal('');
  const [problem, setProblem] = createSignal('');
  const [message, setMessage] = createSignal('');
  const [filter, setFilter] = createSignal('actionable');
  const [checked, setChecked] = createSignal<string[]>([]);
  const [busy, setBusy] = createSignal(false);
  const [pending, setPending] = createSignal(false);
  const [loadingDetail, setLoadingDetail] = createSignal(false);
  const [job, setJob] = createSignal<WikiJob>();
  const [version, refresh] = createSignal(0);
  const update = () => refresh(v => v + 1);
  const changed = () => { update(); props.onChanged(); };
  const controller = new AbortController();
  const signal = controller.signal;
  let detailRequest = 0;
  let errorElement: HTMLDivElement | undefined;
  let container!: HTMLElement;
  onCleanup(() => {controller.abort(); detailRequest++;});
  const fail = (error: unknown) => {
    if (signal.aborted) return;
    setProblem(errorText(error));
    queueMicrotask(() => errorElement?.focus());
  };
  const clear = () => {
    ++detailRequest;
    props.onCloseSource();
    setPinned('');
    setDetail(undefined); setSelected(''); setLoadingDetail(false);
    setAction(''); setReason(''); setProblem(''); setMessage('');
  };
  const reset = () => {
    clear(); setPage(0); setChecked([]);
    if (container) container.scrollTop = 0;
  };
  const open = async (id: string, more = false, refresh = false) => {
    if (id === selected() && !pinned() && !more && !refresh) { clear(); return; }
    if (!more && !refresh) clear();
    const current = ++detailRequest;
    setSelected(id);
    setLoadingDetail(true);
    try {
      const previous = more ? detail()?.history || [] : [];
      const result = await evidenceCenter(props.workspace, 'detail', {evidence_id:id, offset:previous.length}, signal);
      if (current !== detailRequest) return;
      if (more && result.revision !== detail()?.revision) throw new Error('来源已更新，请重新打开该记录。');
      setDetail({...result, history:[...previous,...result.history]});
    } catch (e) { if (current === detailRequest) fail(e); }
    finally { if (current === detailRequest) setLoadingDetail(false); }
  };
  createEffect(on(()=>[props.focus,props.active] as const,([focus,active])=>{
    if(!focus || active===false) return;
    props.onFocused?.();
    if(focus.restore || (focus.workspace && focus.workspace!==props.workspace)) return;
    reset(); setBack(focus.origin); setSavedOnly(false);setFilterOpen(false);
    setMode(focus.check?'check':'list'); setQuery(''); setStatus(''); setDoc(focus.docId||'');
    if(focus.evidenceId) { setPinned(focus.evidenceId); void open(focus.evidenceId,false,true); }
  }));
  createEffect(on(()=>props.active,(active,prev)=>{
    if(active && prev===false && (!props.focus||props.focus.restore) && selected() && !action() && !busy())
      void open(selected(),false,true);
  }));
  const reload = () => {
    setProblem('');
    update();
    if (selected() && !action()) void open(selected(), false, true);
  };
  const bookmarkChanged = (event:Event) => {
    const {workspace,evidence_id,saved}=(event as CustomEvent<BookmarkEvent>).detail;
    if (props.workspace!==workspace) return;
    if (savedOnly() && !saved && selected()===evidence_id) clear();
    setDetail(d=>d?.record.evidence_id===evidence_id?{...d,saved,changed_since_save:false}:d);
    const current=inventory()?.items.find(item=>item.evidence_id===evidence_id);
    if (!current || savedOnly() || pending()) update();
    else if (current.saved!==saved) {
      setInventory(data=>data && ({...data,saved_total:Math.max(0,data.saved_total+(saved?1:-1)),
        items:data.items.map(row=>row.evidence_id===evidence_id?{...row,saved}:row)}));
    }
  };
  window.addEventListener(BOOKMARK,bookmarkChanged);
  onCleanup(()=>window.removeEventListener(BOOKMARK,bookmarkChanged));
  createEffect(() => {
    if(props.active===false) return;
    const ac = new AbortController();
    const checking = mode() === 'check';
    const params = checking ? {} : {query:query(), status:status(), saved_only:savedOnly(), doc_id:doc(), offset:page()*pageSize, limit:pageSize};
    version();
    setPending(true);
    const timer = window.setTimeout(async () => {
      try {
        if (checking) {
          const data = await evidenceCenter(props.workspace, 'check', {}, ac.signal);
          if (!ac.signal.aborted) setReport(data);
        } else {
          const data = await evidenceCenter(props.workspace, 'list', params, ac.signal);
          if (!ac.signal.aborted) {
            setInventory(data);
            setLoadedDoc(params.doc_id || '');
            if (page() && page()*pageSize >= data.total) setPage(Math.max(0, Math.ceil(data.total/pageSize)-1));
          }
        }
      } catch (e) { if (!ac.signal.aborted) fail(e); }
      finally { if (!ac.signal.aborted) setPending(false); }
    }, checking || !query() ? 0 : 240);
    onCleanup(() => { ac.abort(); clearTimeout(timer); });
  });
  const actionable = createMemo(() => (report()?.issues||[]).filter(i=>!i.measurement && i.severity!=='info'));
  const issues = createMemo(() => (filter()==='actionable'?actionable():(report()?.issues || [])).filter(i =>
    filter() === 'actionable' ? true : filter() === 'info' ? i.severity === 'info' : i.code === filter()
  ).sort((a,b) => Number(b.severity==='error')-Number(a.severity==='error')));
  const shown = createMemo(() => issues().slice(page()*pageSize,(page()+1)*pageSize));
  const repairable = createMemo(() => [...new Set(shown().flatMap(i =>
    i.code === 'unknown_evidence_id' && i.claim_id ? [i.claim_id] : []))]);
  const total = () => mode() === 'list' ? inventory()?.total || 0 : issues().length;
  const pages = () => Math.ceil(total()/pageSize);
  const paper = () => inventory()?.documents.find(d=>d.doc_id===doc());

  const live = (item?: WikiJob) => !!item && ['queued','running'].includes(item.status);
  const matchesDocument = (item: WikiJob) => !doc() || item.payload?.doc_id === doc();
  const compiling = () => job()?.job_type==='compile_document' && live(job());
  const wikiProgress = (event: Event) => {
    const detail = (event as CustomEvent).detail;
    if (props.active===false || detail?.workspace!==props.workspace) return;
    if (!live(job())) {
      props.onQueued();
      if (detail.settled) update();
    }
  };
  window.addEventListener('tcode-wiki-progress', wikiProgress);
  onCleanup(()=>window.removeEventListener('tcode-wiki-progress', wikiProgress));
  createEffect(on(()=>[props.jobs,doc(),props.active] as const, () => {
    if (props.active===false) return;
    const local = job();
    if (local && live(local) && matchesDocument(local)) return;
    const active = props.jobs.find(j => live(j) && matchesDocument(j) &&
      (j.job_type==='wiki_evidence_sync' || j.job_type==='compile_document') && j.job_id!==local?.job_id);
    if (active) setJob(active);
    else if (local && !matchesDocument(local)) setJob(undefined);
  }));

  createEffect(() => {
    const current = job();
    if (props.active===false || !current || !live(current) || !matchesDocument(current)) return;
    const ac = new AbortController();
    const compile = current.job_type==='compile_document';
    const timer = window.setTimeout(async () => {
      try {
        const result = await evidenceJob(props.workspace, current.job_id, ac.signal);
        if (ac.signal.aborted) return;
        setJob(result);
        if (result.status === 'completed') {
          if (compile) {
            // Compilation may enqueue a separate evidence sync. Refresh the
            // inventory and job list, without closing an open source preview.
            update(); props.onQueued(); return;
          }
          setMessage(result.message);
          clearDetailAfterSync();
          changed();
        } else if (result.status === 'failed' || result.status === 'cancelled') {
          fail(result.message); update();
        }
      } catch (error) { if (!ac.signal.aborted) { fail(error); setJob(undefined); } }
    }, compile ? 3000 : 1100);
    onCleanup(() => {ac.abort(); clearTimeout(timer);});
  });
  function clearDetailAfterSync() {
    if (!action()) { ++detailRequest; setSelected(''); setPinned(''); setDetail(undefined); setLoadingDetail(false); }
  }
  async function execute(fn: () => Promise<void>) {
    if (busy() || signal.aborted) return;
    setBusy(true); setProblem(''); setMessage('');
    try { await fn(); } catch (error) { fail(error); }
    finally { setBusy(false); }
  }
  function saveStatus() {
    const info = detail();
    if (!info || !reason().trim() || !action()) return;
    const next = action(), note = reason().trim();
    void execute(async () => {
      if (!await confirmAction('当前有 ' + info.references.length + ' 条 Wiki 结论引用这条证据。' +
          (next === 'active' ? '恢复后可再次参与检索，原文变更仍需重新核对。' : '它将不再作为有效依据，历史引用会保留。'),
          {title:'将证据标为「' + state(next) + '」？',confirmLabel:'确认变更'}) || signal.aborted) return;
      const saved = await evidenceCenter(props.workspace, 'status', {evidence_id:info.record.evidence_id,
        revision:info.revision, reason:note, status:next}, signal);
      if (signal.aborted) return;
      if (selected() === saved.record.evidence_id) {
        setAction(''); setReason(''); setDetail(saved);
        if (status() && status() !== next) { setSelected(''); setDetail(undefined); }
      }
      setMessage('已标为「' + state(next) + '」，变更原因已记录。');
      changed();
    });
  }
  const synchronize = (visuals: boolean) => {
    const id = doc(), name = paper()?.title;
    void execute(async () => {
      if (!await confirmAction('核对「' + name + '」的原文件后在后台执行。不会修改 Wiki 正文或恢复已撤回的证据。',
          {title:visuals ? '重新生成原文图像？' : '同步这篇论文的证据？',confirmLabel:'开始处理'}) || signal.aborted) return;
      setJob(await evidenceCenter(props.workspace, 'sync', {doc_id:id, visuals}, signal));
      if (!signal.aborted) props.onQueued();
    });
  };
  const repair = () => {
    const ids = checked();
    void execute(async () => {
      if (!ids.length || !await confirmAction('仅按原论文和原定位补回缺失的引用，不会替换现有证据。',
          {title:'修复 ' + ids.length + ' 条结论的缺失引用？',confirmLabel:'开始修复'}) || signal.aborted) return;
      const result = await evidenceCenter(props.workspace, 'repair', {claim_ids:ids}, signal);
      if (signal.aborted) return;
      const reason = result.items.find(i => i.reason)?.reason;
      setMessage('已完整恢复 ' + result.complete + ' / ' + ids.length + ' 条。' + (reason || ''));
      setChecked([]); setPage(0); changed();
    });
  };
  const running = () => live(job());
  const jobLabel = () => compiling() ? '正在生成 Wiki 提案 · '+Math.round((job()?.progress||0)*100)+'%' : job()?.message;
  const toPage = (index:number) => { clear(); setPage(index); setChecked([]); container.scrollTop=0; };
  const go = (issue:EvidenceIssue) => {
    if(issue.measurement && issue.claim_id) {
      openResearchWiki({workspace:props.workspace,verify:true,reviewClaim:issue.claim_id,origin:'evidence'});
    } else if(issue.page_id) props.onPage(issue.page_id,issue.claim_id);
  };

  const Detail = (p:{info:EvidenceDetail}) => {
    const data = () => p.info;
    const [exhausted, setExhausted] = createSignal(false);
    return <section class="we-detail" aria-label="证据详情">
      <div class="we-excerpt" tabIndex={0} role="region" aria-label="证据摘录">
        <WikiEvidenceExcerpt content={data().record.content} />
      </div>
      <div class="we-line">
        <button class="we-link" onClick={()=>props.onSource(data().record)}>查看完整来源</button>
        <Show when={pinned()}><EvidenceBookmark workspace={props.workspace} id={data().record.evidence_id} saved={data().saved}/></Show>
        <Show when={data().changed_since_save}><small class="we-warning">收藏后来源已更新</small></Show>
      </div>
      <details open={data().references.length > 0 && data().references.length < 5}>
        <summary>引用此证据的结论 · {data().references.length}</summary>
        <For each={data().references} fallback={<p>还没有 Wiki 结论引用它。</p>}>{ref =>
          <button type="button" class="we-ref" onClick={()=>props.onPage(ref.page_id,ref.claim_id)}>
            <strong>{ref.title}{ref.status==='archived' ? '（已归档）' : ''}</strong>
            <span>{ref.statement}</span>
          </button>
        }</For>
      </details>
      <details>
        <summary>变更记录</summary>
        <For each={data().history} fallback={<p>还没有状态或原文变更记录。</p>}>{event=>
          <div class="we-history">
            <small>{new Date(event.at).toLocaleString()} · {event.actor === 'sync' ? '来源同步' : event.actor}</small>
            <p><strong>{event.old_status === event.new_status ? '原文或定位更新' :
              state(event.old_status) + ' → ' + state(event.new_status)}</strong>　{event.reason}</p>
            <Show when={event.old_source !== event.new_source}>
              <details><summary>查看上一版摘录</summary><p>{wikiLocator(event.previous.locator)}</p>
                <WikiEvidenceExcerpt content={event.previous.content} />
              </details>
            </Show>
          </div>}</For>
        <Show when={!exhausted() && data().history.length && data().history.length%20===0}>
          <button class="we-link" disabled={loadingDetail()} onClick={async()=>{
            const length=data().history.length;
            await open(selected(),true);
            setExhausted(length===data().history.length);
          }}>更早的记录</button>
        </Show>
      </details>
      <Show when={action()} fallback={
        <button type="button" class="we-link" disabled={namedSite} title={namedSite ? '本站仅支持查看和收藏' : undefined} onClick={()=>setAction(data().record.status==='active'?'stale':'active')}>更改状态</button>
      }>
        <form class="we-form" onSubmit={e=>{e.preventDefault(); saveStatus();}}>
          <label>新状态<select value={action()} onChange={e=>setAction(e.currentTarget.value)} disabled={busy()}>
            <For each={Object.keys(evidenceStates).filter(key=>key!==data().record.status)}>{key=>
              <option value={key} selected={key===action()}>{state(key)}</option>
            }</For>
          </select></label>
          <label>变更原因<textarea rows={2} required maxLength={500} value={reason()} disabled={busy()}
            onInput={e=>setReason(e.currentTarget.value)} placeholder="简述原因，供日后核对"/></label>
          <div class="we-line">
            <button type="submit" class="wk-primary" disabled={busy()||!reason().trim()}>确认变更</button>
            <button type="button" disabled={busy()} onClick={()=>{setAction('');setReason('');}}>取消</button>
          </div>
        </form>
      </Show>
    </section>;
  };
  return <main class="we-center tcode-scrollbar" aria-label="证据库" ref={container}>
    <div class="we-body">
      <Show when={back()==='wiki'}><div class="wv-crumb">
        <button onClick={()=>openResearchWiki({workspace:props.workspace,restore:true})}>← 返回研究 Wiki</button>
      </div></Show>
      <div class="we-heading">
        <h2>证据库</h2>
        <div class="we-modes" role="group" aria-label="证据视图">
          <button aria-pressed={mode()==='list'&&!savedOnly()} disabled={busy()} onClick={()=>{reset();setMode('list');setSavedOnly(false);}}>来源记录</button>
          <button aria-pressed={mode()==='list'&&savedOnly()} disabled={busy()} onClick={()=>{reset();setMode('list');setSavedOnly(true);}}>
            我的收藏<Show when={inventory()?.saved_total}> · {inventory()?.saved_total}</Show>
          </button>
          <button aria-pressed={mode()==='check'} disabled={busy()} onClick={()=>{reset();setMode('check');}}>检查 Wiki</button>
        </div>
      </div>
      <Show when={problem()}><div class="we-alert" ref={errorElement} tabindex="-1" role="alert">
        {problem()} <button class="we-link" disabled={busy()} onClick={reload}>刷新</button></div></Show>
      <Show when={message()||running()||busy()||pending()}>
        <p role="status" class="we-status">{busy() ? '正在处理…' : running() ? jobLabel() : pending() ? '正在读取…' : message()}</p>
      </Show>
      <Show when={mode()==='list'}>
        <div class="we-filters">
          <input type="search" aria-label="搜索证据" value={query()} placeholder="搜索标题、摘录或编号" disabled={busy()}
            onInput={e=>{reset();setQuery(e.currentTarget.value);}} />
          <button type="button" class="we-filter-btn" aria-expanded={filterOpen()} disabled={busy()}
            onClick={()=>setFilterOpen(!filterOpen())}>{filterOpen()?'收起':'筛选'}
            <Show when={doc() || status()}> · {Number(!!doc())+Number(!!status())}</Show>
          </button>
          <Show when={filterOpen()}><div class="we-options">
          <label>来源论文<select value={doc()} disabled={busy()} onChange={e=>{reset();setDoc(e.currentTarget.value);}}>
            <option value="">所有来源</option>
            <For each={inventory()?.documents}>{d=>
              <option value={d.doc_id} selected={doc()===d.doc_id}>{d.title}{d.visual_errors ? ' · 图像异常' : ''}</option>
            }</For>
          </select></label>
          <label>状态<select value={status()} disabled={busy()} onChange={e=>{reset();setStatus(e.currentTarget.value);}}>
            <option value="">全部状态</option>
            <For each={Object.keys(evidenceStates)}>{key=>
              <option value={key} selected={status()===key}>{state(key)} · {inventory()?.counts[key] || 0}</option>
            }</For>
          </select></label>
          </div></Show>
        </div>
        <Show when={!filterOpen() && (status() || doc())}>
          <div class="we-count"><span>{[paper()?.title, status() && state(status())].filter(Boolean).join(' · ')}</span>
            <button class="we-link" disabled={busy()} onClick={()=>{reset();setStatus('');setDoc('');}}>清除筛选</button>
          </div>
        </Show>
        <Show when={pinned()}>
          <section class="we-pinned" aria-label="定位的证据" aria-busy={loadingDetail()}>
            <div class="we-count"><strong>{detail() ? label(detail()!.record) : loadingDetail() ? '正在定位证据…' : '无法定位证据'}</strong>
              <button class="we-link" disabled={busy()} onClick={reset}>收起定位</button></div>
            <Show when={detail()}>{data=><Detail info={data()}/>}</Show>
          </section>
        </Show>
        <Show when={doc()===loadedDoc() && paper() && inventory()?.coverage}>{coverage =>
          <section class="we-paper">
            <Show when={filterOpen()}><strong>{paper()?.title}</strong></Show>
            <Show when={!coverage().unavailable && !coverage().reference_only} fallback={<p>原文不可用或仅有书目信息。</p>}>
              <p>{compiling() ? '正在整理证据' : coverage().on_demand && ['','pending','skipped'].includes(paper()?.stage || '')
                ? '按需同步' : stageNames[paper()?.stage || ''] || '可用来源'}
               　片段 {coverage().synced_chunks}/{coverage().chunks}　事实 {coverage().synced_facts}/{coverage().facts}
               　页图 {coverage().pages}/{coverage().expected_pages}　表图 {coverage().tables}　插图 {coverage().figures}</p>
              <Show when={coverage().errors}><p class="we-warning">{coverage().errors} 项图像处理未完成</p></Show>
              <Show when={coverage().inactive}><p class="we-warning">{coverage().inactive} 条已停用，不计入可用来源。</p></Show>
              <Show when={coverage().truncated && !running()}><p>尚未全量同步，其余条目随引用补齐。</p></Show>
              <div class="we-line">
                <button class="we-link" disabled={namedSite||busy()||running()} title={namedSite ? '本站未启用来源同步' : undefined} onClick={()=>synchronize(false)}>同步证据</button>
                <button class="we-link" disabled={namedSite||busy()||running()} title={namedSite ? '本站未启用来源同步' : undefined} onClick={()=>synchronize(true)}>恢复来源图像</button>
              </div>
            </Show>
          </section>
        }</Show>

        <div class="we-count"><span>共 {total()} 条证据</span><button class="we-link" disabled={busy()} onClick={reload}>刷新</button></div>
        <Show when={inventory() && !pending()}>
          <For each={inventory()?.items} fallback={<p class="we-empty">{savedOnly()?'当前筛选下没有收藏。在 Wiki 或聊天来源中点「收藏」，就能在这里找回。':
            running() && !query() && !status()?'证据正在整理，完成后会自动显示。':'没有匹配的记录。请调整筛选条件或选择已入库的论文。'}</p>}>{item=>
            <article class="we-row">
              <div class="we-record">
              <button type="button" class="we-toggle" disabled={busy()} aria-expanded={!pinned() && selected()===item.evidence_id}
                onClick={()=>void open(item.evidence_id)}>
                <span class="we-main">
                  <strong>{label(item)}</strong>
                  <Show when={pinned() || selected()!==item.evidence_id}><span class="we-clip">{sourceExcerpt(item.excerpt)}</span></Show>
                  <small>{evidenceKindLabel(item.kind).split('（')[0]}　{wikiLocator(item.locator)}</small>
                </span>
                <span class="we-meta"><span classList={{'we-warning':item.status!=='active'}}>{state(item.status)}</span>
                  <small>{item.reference_count} 条引用</small></span>
              </button>
              <EvidenceBookmark workspace={props.workspace} id={item.evidence_id} saved={item.saved} compact/>
              </div>
              <Show when={!pinned() && selected()===item.evidence_id}>
                <Show when={detail()} fallback={<Show when={loadingDetail()}>正在读取来源…</Show>}>
                  {data=><Detail info={data()}/>}
                </Show>
              </Show>
            </article>
          }</For>
        </Show>
      </Show>
      <Show when={mode()==='check' && report()}>{data=>
        <>
          <Show when={data().measurements?.pending || data().measurements?.history ? data().measurements : undefined}>{totals=>
            <div class="we-count we-paper">
              <span><strong>{totals().pending} 条待归属</strong>
                <Show when={totals().overlap}>（其中 {totals().overlap} 条也需核对读数）</Show>
                <Show when={totals().history}> · {totals().history} 条历史复查</Show></span>
              <button class="we-link" disabled={busy()} onClick={()=>openResearchWiki({workspace:props.workspace,verify:true,origin:'evidence'})}>测量核验 ↗</button>
            </div>
          }</Show>
          <div class="we-line we-count">
            <span>来源 · {data().counts.error} 项错误 · {actionable().filter(i=>i.severity==='warning').length} 项待核对 · {data().counts.info} 项说明</span>
            <button class="we-link" disabled={pending()||busy()} onClick={()=>{reset();update();}}>重新检查</button>
          </div>
          <label class="we-issue-filter">查看
            <select value={filter()} disabled={busy()} onChange={e=>{reset();setFilter(e.currentTarget.value);}}>
              <option value="actionable">来源问题 · {actionable().length}</option>
              <option value="info">仅说明 · {data().counts.info}</option>
              <For each={Object.entries(data().by_code)}>{([code,count])=>
                <option value={code} selected={filter()===code}>{issueLabels[code]||'其他检查'} · {count}</option>
              }</For>
            </select>
          </label>
          <Show when={repairable().length}>
            <div class="we-line we-batch">
              <label><input type="checkbox" checked={!!checked().length && checked().length===repairable().length}
                disabled={busy()} onChange={e=>setChecked(e.currentTarget.checked ? repairable() : [])}/>全选本页缺失引用</label>
              <button class="we-link" disabled={busy()||!checked().length} onClick={repair}>按原定位修复（{checked().length}）</button>
            </div>
          </Show>
          <For each={shown()} fallback={<Show when={!pending()}><p class="we-empty">此分类下没有待显示的记录。</p></Show>}>{issue=>
            <>
            <div class="we-row we-issue">
              <Show when={issue.code==='unknown_evidence_id' && issue.claim_id}>{cid=>
                <input type="checkbox" aria-label={'选择修复 '+issue.title} checked={checked().includes(cid())} disabled={busy()}
                  onChange={e=>setChecked(ids=>e.currentTarget.checked?[...new Set([...ids,cid()])]:ids.filter(i=>i!==cid()))}/>
              }</Show>
              <button type="button" class="we-toggle" disabled={!issue.page_id||busy()} onClick={()=>go(issue)}>
                <span class="we-main"><strong>{issue.title || 'Wiki 记录'}</strong>
                  <span>{issue.statement}</span></span>
                <span class="we-meta"><span classList={{'we-warning':issue.severity!=='info'}}>{issueLabels[issue.code]||'需核对'}</span>
                  <small>{issue.severity==='warning'?'待核对':issue.severity==='error'?'错误':'说明'}</small></span>
              </button>
            </div>
            <Show when={issue.page_id && issue.comparisons?.length}>
              <details class="we-comparisons">
                <summary>对照其他论文</summary>
                <For each={issue.comparisons}>{other=>
                  <button class="we-ref" type="button" disabled={busy()} onClick={()=>props.onPage(issue.page_id!,other.claim_id)}>
                    <strong>{inventory()?.documents.find(d=>d.doc_id===other.doc_id)?.title || '查看对应出处'}</strong>
                    <span>{other.statement}</span>
                  </button>
                }</For>
              </details>
            </Show>
            </>
          }</For>
        </>
      }</Show>
      <Show when={pages()>1}>
        <nav class="we-pager" aria-label="证据翻页">
          <button disabled={busy()||page()===0} onClick={()=>toPage(page()-1)}>上一页</button>
          <span>{page()+1} / {pages()}</span>
          <button disabled={busy()||page()+1>=pages()} onClick={()=>toPage(page()+1)}>下一页</button>
        </nav>
      </Show>
    </div>
  </main>;
}
