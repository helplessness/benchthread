import { createSignal, For, onCleanup, onMount, Show } from 'solid-js';
import { buildTopicWiki, getPublishedTopicWiki, getTopicWikiJob } from '../api/research';
import { getWikiPage, listWikiPages, type WikiPage, type WikiJob } from '../api/paperWiki';

export default function TopicWikiActions(props: {project: string; workspace: string}) {
  const [open, setOpen] = createSignal(false), [papers, setPapers] = createSignal<WikiPage[]>([]);
  const [total, setTotal] = createSignal(0), [ids, setIds] = createSignal<string[]>([]);
  const [busy, setBusy] = createSignal(false), [message, setMessage] = createSignal('');
  const [job, setJob] = createSignal<WikiJob>();
  let alive = true, timer: ReturnType<typeof setTimeout>, requestId = '';
  onCleanup(() => { alive = false; clearTimeout(timer); });
  const action = async (fn: () => Promise<void>) => {
    if (busy()) return;
    setBusy(true); setMessage('');
    try { await fn(); } catch (e) { if (alive) setMessage(e instanceof Error ? e.message : '操作失败，请重试'); }
    finally { if (alive) setBusy(false); }
  };
  const load = async () => {
    const data = await listWikiPages({workspaceId:props.workspace, pageType:'paper',status:'canonical',offset:papers().length,limit:30});
    if (alive) {setPapers([...papers(), ...data.pages]);setTotal(data.total);}
  };
  const [available, setAvailable] = createSignal<boolean>();
  const [progressError, setProgressError] = createSignal(false);
  const observe = async () => {
    clearTimeout(timer);
    setProgressError(false);
    try {
      const {job: latest} = await getTopicWikiJob(props.project, props.workspace);
      if (!alive) return;
      setAvailable(true);
      if (!latest) return;
      if (Array.isArray(latest.payload.page_ids)) setIds(latest.payload.page_ids.filter((id): id is string=>typeof id==='string'));
      setJob(latest);
      if (['queued','running'].includes(latest.status)) timer=setTimeout(()=>void observe(),1500);
      if (latest.status==='failed') requestId='';
    } catch (error) {
      if (!alive) return;
      // A disabled optional Wiki has no pending progress to retry on a new project.
      if (!job() && error instanceof Error && (error as Error & {status?:number}).status===400
          && error.message.startsWith('Paper Wiki is disabled')) {
        setAvailable(false);
        return;
      }
      setAvailable(true);
      setProgressError(true);
      setMessage('进度暂时无法读取，请刷新进度。不需要重新提交。');
    }
  };
  onMount(()=>void action(observe));
  const running = () => ['queued','running'].includes(job()?.status || '');
  const button = 'rounded-lg border px-3 py-2 text-xs disabled:opacity-50';
  return <Show when={available()}><section aria-label="课题知识" class="mt-3 space-y-2">
    <div class="flex flex-wrap gap-2"><button class={button} disabled={busy()} aria-expanded={open()} onClick={()=>{
      setOpen(!open()); if(open()&&!papers().length) void action(load);
    }}>整理论文为课题知识</button>
    <button class={button} disabled={busy()} onClick={()=>void action(async()=>{
      const {page_id}=await getPublishedTopicWiki(props.project,props.workspace);
      if(!alive)return;
      if(!page_id){setMessage('本课题还没有已发布的知识，请先整理论文并审核结论。');return;}
      const page=await getWikiPage(page_id,props.workspace,false);
      if(alive) window.dispatchEvent(new CustomEvent('tcode-use-wiki-in-chat',{detail:{
        page_id, title:page.title,revision:page.revision,page_type:page.page_type,status:page.status,
        access:'owner',text:'这个课题有哪些已批准的结论？请引用对应证据，并指出仍不确定的地方。'}}));
    })}>问这个课题</button></div>
    <Show when={open()}><fieldset disabled={running()||busy()||progressError()} class="space-y-2">
      <legend class="text-xs">选择本次要比较的 2 至 8 篇已发布论文</legend>
      <div class="max-h-48 overflow-auto"><For each={papers()} fallback={<p class="text-xs">{busy()?'正在读取论文…':'没有可选论文。请先在研究 Wiki 发布论文页面。'}</p>}>{p=>
        <label class="flex items-baseline gap-2 py-1 text-sm"><input type="checkbox" checked={ids().includes(p.page_id)}
          disabled={!ids().includes(p.page_id)&&ids().length>=8} onChange={e=>{
            requestId='';setJob(undefined);setIds(e.currentTarget.checked?[...ids(),p.page_id]:ids().filter(id=>id!==p.page_id));
          }}/>{p.title}</label>}</For></div>
      <Show when={papers().length<total()}><button class={button} onClick={()=>void action(load)}>更多论文</button></Show>
      <button class={button} disabled={ids().length<2||job()?.status==='completed'} onClick={()=>void action(async()=>{
        requestId ||= crypto.randomUUID();
        const started=await buildTopicWiki(props.project,props.workspace,ids(),requestId);
        if(alive){setJob(started);await observe();}
      })}>生成待审核建议（{ids().length} 篇）</button>
    </fieldset></Show>
    <Show when={job()}>{j=><div role="status" class="flex flex-wrap items-center gap-2 text-xs">{j().message}
      <Show when={j().result.proposal_id}>{id=><button class={button} onClick={()=>
        window.dispatchEvent(new CustomEvent('tcode-open-paper-wiki',{detail:{proposalId:id()}}))}>审核本次建议</button>}</Show>
    </div>}</Show>
    <Show when={progressError()}><button class={button} onClick={()=>void action(observe)}>刷新进度</button></Show>
    <Show when={message()}><p role="status" class="text-sm">{message()}</p></Show>
  </section></Show>;
}
