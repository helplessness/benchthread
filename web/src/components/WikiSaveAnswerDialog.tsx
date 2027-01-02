import {createEffect, createMemo, createSignal, For, onCleanup, onMount, Show} from 'solid-js';
import {evidenceCenter, type AnswerPage, type AnswerSource} from '../api/paperWiki';
import {openEvidenceLibrary, openResearchWiki} from '../utils/wikiNavigation';
import {sourceTitle as title, wikiLocator} from '../utils/wikiSources';
import WikiEvidenceExcerpt from './WikiEvidenceExcerpt';
import {BOOKMARK} from './EvidenceBookmark';
import WikiFileSourceDialog from './WikiFileSourceDialog';
import {confirmAction} from './FeedbackDialog';
import './WikiSaveAnswerDialog.css';

type Props = {workspaceId:string; statement:string; ids:string[]; sideSessionId?:string; onClose:()=>void};
type Selected = AnswerSource & {relation?:'supports'|'context_only'};
const reason = (e:unknown) => e instanceof Error ? e.message : '操作失败，请稍后重试。';

export default function WikiSaveAnswerDialog(props:Props) {
  const ids = [...new Set(props.ids)];
  const workspace = props.workspaceId;
  const side = props.sideSessionId ? {side_session_id: props.sideSessionId} : {};
  let dialog!:HTMLDialogElement;
  let body!:HTMLDivElement;
  const [mode, setMode] = createSignal<'save'|'wiki'>(ids.length?'save':'wiki');
  const [savedList, setSavedList] = createSignal(!ids.length);
  const [offset, setOffset] = createSignal(0);
  const [query, setQuery] = createSignal('');
  const [term, setTerm] = createSignal('');
  const [pageOffset, setPageOffset] = createSignal(0);
  const [page, setPage] = createSignal<AnswerPage>();
  const [pages, setPages] = createSignal<{items:AnswerPage[];more:boolean}>();
  const [sources, setSources] = createSignal<{items:AnswerSource[];total:number;unavailable:number}>();
  const [picks, setPicks] = createSignal<Selected[]>([]);
  const initialStatement = props.statement.replace(/\[(?:evidence|knowledge):[A-Za-z0-9_.:-]+\]/g,'').trim();
  const [statement, setStatement] = createSignal(initialStatement);
  let wikiDraft: {picks: Selected[]; savedList:boolean; query:string; offset:number} | undefined;
  let initialPickOffered = false;
  const [error,setError] = createSignal('');
  const [outcome,setOutcome] = createSignal('');
  const [busy,setBusy] = createSignal(false);
  const [file,setFile] = createSignal(false);
  const [reload, setReload] = createSignal(0);
  const saving = () => mode()==='save';
  const rows = () => sources()?.items || [];
  const available = () => rows().filter(s=>saving()?!s.saved:s.can_cite);
  const marked = (s:AnswerSource) => picks().find(p=>p.id===s.id);
  const intended = createMemo(()=>picks().map(({id,version,relation,side_source_id})=>({id,version,relation,side_source_id})));
  const size = () => Array.from(statement().trim()).length;
  const limit = () => savedList()?12:50;
  const total = () => savedList()?sources()?.total||0:ids.length;
  const stop = new AbortController();
  onMount(()=>dialog.showModal());
  onCleanup(()=>{stop.abort();dialog.close();});
  function reset() {
    setOutcome(''); setError(''); setOffset(0); setQuery(''); setPicks([]);
    body.scrollTop=0;
  }
  function switchMode(next:'save'|'wiki') {
    if (next === mode()) return;
    if (next === 'save') wikiDraft = {picks:picks(), savedList:savedList(), query:query(), offset:offset()};
    reset();
    setMode(next);
    setSavedList(next === 'wiki' && (wikiDraft?.savedList ?? !ids.length));
    if (next === 'wiki' && wikiDraft) {
      setPicks(wikiDraft.picks);
      setQuery(wikiDraft.query);
      setOffset(wikiDraft.offset);
    }
  }
  async function canLeave() {
    if (busy()) return false;
    if (statement() === initialStatement) return true;
    return await confirmAction('关闭后，尚未提交的结论修改不会保留。已收藏的原文不受影响。',
      {title:'放弃结论修改？', confirmLabel:'放弃修改', tone:'warning'}) && !stop.signal.aborted;
  }
  async function close() {if(await canLeave()) props.onClose();}
  async function jump(s?:AnswerSource) {
    if (!await canLeave()) return;
    props.onClose();
    openEvidenceLibrary({workspace, evidenceId:s?.id, origin:'chat'});
  }
  function choose(s:AnswerSource, selected:boolean) {
    setPicks(old=>selected?[...old,s]:old.filter(p=>p.id!==s.id));
  }
  createEffect(()=>{
    const pos=offset(), saved=savedList(), search=query(), pin=saving();
    reload();
    setSources(undefined);
    const controller = new AbortController();
    const fetch = async()=>{
      try {
        const data=await evidenceCenter(workspace,'answer-sources',
          saved?{query:search,offset:pos}:{ids:ids.slice(pos,pos+50),...side},controller.signal);
        if(controller.signal.aborted) return;
        setSources(data);
        if(pin) setPicks(outcome()?[]:data.items.filter(s=>!s.saved));
        else if(!initialPickOffered && !saved && !pos && data.items.length===1 && data.items[0].can_cite) {
          // Returning from the saved list must not undo a deliberate deselection.
          initialPickOffered = true;
          setPicks(prev=>prev.length?prev:[data.items[0]]);
        }
      } catch(e) {if(!controller.signal.aborted) setError(reason(e));}
    };
    const timer=window.setTimeout(()=>void fetch(),search?220:0);
    onCleanup(()=>{clearTimeout(timer);controller.abort();});
  });
  createEffect(()=>{
    if(saving() || page()) return;
    const q=term(), pos=pageOffset();
    reload();
    setPages(undefined);
    const controller=new AbortController();
    const timer=window.setTimeout(async()=>{
      try {
        const data=await evidenceCenter(workspace,'answer-pages',{query:q,offset:pos},controller.signal);
        if(!controller.signal.aborted) setPages(data);
      } catch(e) {if(!controller.signal.aborted) setError(reason(e));}
    },q?200:0);
    onCleanup(()=>{clearTimeout(timer);controller.abort();});
  });
  function review(result:{proposal_id:string}) {
    if(stop.signal.aborted) return;
    props.onClose();
    openResearchWiki({workspace,proposalId:result.proposal_id,origin:'chat'});
  }
  async function submit() {
    if(busy() || !picks().length) return;
    setBusy(true);setError('');
    try {
      if(!saving()) {
        review(await evidenceCenter(workspace,'propose-answer',{page_id:page()?.page_id,revision:page()?.revision,
          statement:statement().trim(),sources:intended()}));
        return;
      }
      const saved=await evidenceCenter(workspace,'save-sources',{sources:intended(),...side});
      if(stop.signal.aborted) return;
      for(const evidence_id of saved) window.dispatchEvent(new CustomEvent(BOOKMARK,
        {detail:{workspace,evidence_id,saved:true}}));
      const addedExcerpt=picks().some(s=>s.side_source_id);
      setSources(data=>data && ({...data,items:data.items.map(s=>saved.includes(s.id)?{...s,saved:true}:s)}));
      setPicks([]);setOutcome('已收藏 '+saved.length+' 条原文');
      // Project excerpts have their own version. Fetch it before expanding or citing.
      if(addedExcerpt) setReload(n=>n+1);
    } catch(e) {if(!stop.signal.aborted)setError(reason(e));}
    finally {setBusy(false);}
  }
  return <dialog class="answer-keeper" ref={dialog} role="dialog" aria-modal="true" aria-labelledby="keeper-title"
    onCancel={e=>{e.preventDefault(); if(!file())close();}} onClick={e=>{if(e.target===dialog&&!file())close();}}>
    <section class="ak-sheet" hidden={file()}>
      <header class="ak-line">
        <h2 id="keeper-title">收藏与整理</h2>
        <button aria-label="关闭收藏与整理" disabled={busy()} onClick={close}>×</button>
      </header>
      <nav aria-label="保存方式">
        <button class="ak-mode" disabled={busy()} aria-pressed={saving()} onClick={()=>switchMode('save')}>收藏原文</button>
        <button class="ak-mode" disabled={busy()} aria-pressed={!saving()} onClick={()=>switchMode('wiki')}>整理到 Wiki</button>
      </nav>
      <div class="ak-body tcode-scrollbar" ref={body}>
        <Show when={rows().some(s=>s.side_source_id)}>
          <p class="ak-empty">{saving() ? '收藏会将选中的侧聊原文摘录和出处存入项目证据库，不会注入对话或复制附件。'
            : '仅在侧聊中的原文，请先切换到「收藏原文」将摘录存入项目，再用于 Wiki 审核。'}</p>
        </Show>
        <Show when={!saving()}>
          <div class="ak-line">
            <strong>目标条目</strong>
            <Show when={page()}><button class="ak-link" disabled={busy()} onClick={()=>setPage(undefined)}>更换</button></Show>
          </div>
          <Show when={page()} fallback={<>
            <input type="search" aria-label="搜索目标条目" placeholder="搜索自己的 Wiki 条目"
              value={term()} onInput={e=>{setTerm(e.currentTarget.value);setPageOffset(0);}}/>
            <Show when={pages()}>{list=>
              <div class="ak-pages">
                <For each={list().items} fallback={<span>没有匹配的条目。请先在研究 Wiki 创建条目。</span>}>
                  {p=><button class="ak-page" onClick={()=>setPage(p)}>{p.title}<small>{p.type_label||p.page_type}</small></button>}
                </For>
                <Show when={pageOffset()}><button class="ak-link" onClick={()=>setPageOffset(p=>p-20)}>上一页</button></Show>
                <Show when={list().more}><button class="ak-link" onClick={()=>setPageOffset(p=>p+20)}>下一页</button></Show>
              </div>}
            </Show>
          </>}>{p=><b class="ak-target">{p().title}</b>}</Show>
          <label for="ak-note" class="ak-line"><strong>结论</strong>
            <small classList={{'ak-alert':size()>2000}}>{size()>2000?'请精简到 2,000 字以内 · ':''}{size()} / 2000</small>
          </label>
          <textarea id="ak-note" rows={3} value={statement()} disabled={busy()} onInput={e=>setStatement(e.currentTarget.value)}/>
        </Show>
        <div class="ak-line">
          <strong>{savedList()?'我的收藏':'回答引用'} · {total()}</strong>
          <Show when={!saving() && ids.length>0}><button class="ak-link" disabled={busy()} onClick={()=>{
            setSavedList(!savedList());setOffset(0);setQuery('');
          }}>{savedList()?'返回回答引用':'从收藏补充'}</button></Show>
          <Show when={saving() && available().length>1}>
            <button class="ak-link" disabled={busy()} onClick={()=>setPicks(picks().length===available().length?[]:available())}>
              {picks().length===available().length?'取消本页全选':'本页全选'}
            </button>
          </Show>
        </div>
        <Show when={savedList()}>
          <input type="search" aria-label="搜索收藏" value={query()} disabled={busy()} placeholder="搜索已收藏的原文"
            onInput={e=>{setQuery(e.currentTarget.value);setOffset(0);}}/>
        </Show>
        <Show when={!saving() && picks().some(p=>!rows().some(r=>r.id===p.id))}>
          <div class="ak-picked">
            <For each={picks().filter(p=>!rows().some(r=>r.id===p.id))}>
              {s=><button disabled={busy()} onClick={()=>choose(s,false)} title="移除本条引用">{title(s)} ×</button>}
            </For>
          </div>
        </Show>
        <Show when={sources()} fallback={<Show when={!error()}><p role="status">查找原文…</p></Show>}>
          <Show when={sources()!.unavailable}>
            <small>{sources()!.unavailable} 条引用不可用，已跳过。</small>
          </Show>
          <For each={rows()} fallback={
            <p class="ak-empty">{savedList()?'暂无匹配的收藏，可指定文件作为来源。':'未找到可用的原文引用。回答本身不会作为证据保存。'}</p>}>
            {s=>{
              const checked=()=>saving() && s.saved || !!marked(s);
              const [full,setFull]=createSignal<AnswerSource>();
              const [expanded,setExpanded]=createSignal(false);
              const [loading,setLoading]=createSignal(false);
              const [warning,setWarning]=createSignal('');
              const controller=new AbortController();
              onCleanup(()=>controller.abort());
              async function toggleExcerpt() {
                if(expanded() || full()) { setExpanded(!expanded());return; }
                setLoading(true);setWarning('');
                try {
                  const data=await evidenceCenter(workspace,'answer-sources',{ids:[s.side_source_id || s.id],expand:true,
                    ...(s.side_source_id ? side : {})},controller.signal);
                  if (controller.signal.aborted) return;
                  const item=data.items[0];
                  if(!item || item.version!==s.version) throw new Error('原文已变更或失效，请刷新并重新选择。');
                  setFull(item);setExpanded(true);
                } catch(e) { if(!controller.signal.aborted)setWarning(reason(e)); }
                finally {setLoading(false);}
              }
              return <article class="ak-source" data-selected={checked()}>
                <label>
                  <input type="checkbox" checked={checked()}
                    disabled={busy()||(saving()?s.saved:!s.can_cite||(!checked()&&picks().length>=8))}
                    onChange={e=>choose(s,e.currentTarget.checked)}/>
                  <strong>{title(s)}</strong>
                  <Show when={s.side_source_id}><small>侧聊摘录</small></Show>
                  <Show when={s.saved}><small>已收藏</small></Show>
                </label>
                <Show when={s.locator}><small>{wikiLocator(s.locator)}</small></Show>
                <div class="ak-quote" data-expanded={expanded()}>
                  <WikiEvidenceExcerpt content={expanded()?full()!.excerpt:s.excerpt}/>
                </div>
                <Show when={warning()}><small role="alert">{warning()}</small></Show>
                <div class="ak-line">
                  <Show when={s.truncated}>
                    <button class="ak-link" disabled={busy()||loading()} aria-expanded={expanded()} onClick={()=>void toggleExcerpt()}>
                      {loading()?'正在读取…':expanded()?'收起原文':'展开原文'}
                    </button>
                    <Show when={expanded()&&full()?.truncated}><small>仅显示前 32,000 字</small></Show>
                  </Show>
                  <Show when={saving() && !s.truncated && (!s.side_source_id || s.saved)}>
                    <button class="ak-link" disabled={busy()} onClick={()=>jump(s)}>证据库查看 ↗</button>
                  </Show>
                  <Show when={!saving() && !s.can_cite}><small>{s.side_source_id?'请先收藏到项目':'仅可收藏，缺少可定位的原始来源'}</small></Show>
                  <Show when={!saving() && marked(s)}>
                    <select aria-label={'引用关系：'+title(s)} disabled={busy()}
                      value={marked(s)?.relation||'context_only'}
                      onChange={e=>{const rel=e.currentTarget.value==='supports'?'supports':'context_only';
                        setPicks(old=>old.map(p=>p.id===s.id?{...p,relation:rel}:p));}}>
                      <option value="context_only">背景引用</option>
                      <option value="supports">直接支持</option>
                    </select>
                  </Show>
                </div>
              </article>;
            }}
          </For>
        </Show>
        <Show when={total()>limit()}>
          <div class="ak-line">
            <button disabled={offset()===0||busy()} onClick={()=>setOffset(p=>p-limit())}>上一页</button>
            <span>{offset()/limit()+1} / {Math.ceil(total()/limit())}</span>
            <button disabled={offset()+limit()>=total()||busy()} onClick={()=>setOffset(p=>p+limit())}>下一页</button>
          </div>
        </Show>
        <Show when={!saving() && !picks().length}>
          <button class="ak-link" disabled={!page()||busy()||size()>2000} onClick={()=>setFile(true)}>从文件选取原文…</button>
        </Show>
      </div>
      <footer>
        <Show when={error()}><div role="alert" class="ak-alert">{error()}
          <button class="ak-link" disabled={busy()} onClick={()=>{reset();setPage(undefined);setReload(v=>v+1);}}>刷新</button>
        </div></Show>
        <div class="ak-line">
          <Show when={saving()} fallback={
            <small>引用 {picks().length} / 8 · 审核后才写入条目</small>
          }>
            <small role="status">{outcome()||'只收藏原文，不修改 Wiki'}</small>
          </Show>
          <Show when={!saving() || picks().length || !rows().length || available().length} fallback={
            <button class="ak-main" onClick={()=>jump(rows()[0])}>查看证据</button>}>
            <button class="ak-main" onClick={()=>void submit()}
              disabled={busy()||!picks().length||(!saving()&&(!page()||!size()||size()>2000))}>
              {busy()?'处理中…':saving()?'收藏到证据库 · '+picks().length:'提交 Wiki 审核'}
            </button>
          </Show>
        </div>
      </footer>
    </section>
    <Show when={file()}>
      <WikiFileSourceDialog workspaceId={workspace} page={page()||null} pages={page()?[page()!]:[]}
        initialStatement={statement()} onClose={()=>setFile(false)} onStaged={review}/>
    </Show>
  </dialog>;
}
