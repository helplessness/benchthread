import { confirmAction } from './FeedbackDialog';
import { installWikiNavigationGuard } from '../utils/wikiNavigationGuard';
import { restoreWikiPosition, wikiPosition } from '../utils/wikiReadingPosition';
import { For, Show, batch, createEffect, createMemo, createSignal, on, onCleanup, onMount } from 'solid-js';
import TabIndicator from './TabIndicator';
import WikiEntityLinks from './WikiEntityLinks';
import WikiReviewPager from './WikiReviewPager';
import WikiMeasurementReview, { measurementBlocked } from './WikiMeasurementReview';
import { isReviewFocus } from '../utils/wikiReviewFocus';
import { reviewAction, type ReviewPolicy, type ReviewState } from '../api/paperWiki';
import { addWikiEntityLinks, getProposalLinkOptions, getWikiLinkOptions, type WikiLinkChoice } from '../api/paperWiki';
import { Portal } from 'solid-js/web';
import {
  approveWikiProposal,
  archiveWikiPage,
  getClaimEvidence,
  generateWikiPageBackground,
  repairClaimEvidence,
  getWikiProposal,
  getWikiEvidence,
  getWikiPage,
  getWikiStats,
  importExtraction,
  listWikiSharedSources,
  listWikiPages,
  controlWikiCompile,
  mergeWikiEntities,
  listWikiJobs,
  listWikiAutoUpdates,
  listWikiEntityTypes,
  listWikiProposals,
  purgeWikiPage,
  rebuildWikiVectorIndex,
  reconcileWikiMarkdown,
  regenerateWikiProposal,
  rejectWikiProposal,
  restoreWikiPage,
  rollbackWikiPage,
  searchWikiPages,
  undoWikiAutoUpdate,
  updateWikiPageUserNotes,
  type WikiAutoUpdate,
  type WikiClaim,
  type WikiEvidenceLink,
  type WikiEvidenceState,
  type WikiJob,
  type WikiPage,
  type WikiProposal,
  type WikiStats,
  type WikiReviewSelection,
  type WikiSharedSource,
  type WikiShareGrant,
} from '../api/paperWiki';
import {
  evidenceKindLabel,
  shortDisplayPath,
  readableSourceLabel,
} from '../utils/evidenceDisplay';
import WikiMenu from './WikiMenu';
import { wikiMatcher, wikiLeadMatcher } from '../utils/wikiInline';
import { wikiReadingText, wikiTypeTone } from '../utils/wikiArticle';
import {
  WIKI_CLAIM_EVIDENCE_PREFIX,
  buildWikiAgentDisplayContent,
  supportLabel,
} from '../utils/wikiEvidenceDisplay';
import { latestScopedRead } from '../utils/latestScopedRead';
import { wikiHitBlock } from '../utils/wikiSearchLocation';
import MarkdownContent from './MarkdownContent';
import MarkdownEditor from './MarkdownEditor';
import { ZoomableImage } from './ImageLightbox';
import WikiSharePanel from './WikiSharePanel';
import WikiEntityTypes from './WikiEntityTypes';
import WikiFileSourceDialog from './WikiFileSourceDialog';
import WikiMeasurements from './WikiMeasurements';
import WikiEntityProfile from './WikiEntityProfile';
import { WikiArticleReferences, WikiPaperDetails } from './WikiArticleSources';
import './WikiArticle.css';
import './WikiWorkspace.css';
import WikiPdfPreview, { type WikiPdfTarget } from './WikiPdfDrawer';
import WikiSourcePane from './WikiSourcePane';
import WikiEvidenceExcerpt from './WikiEvidenceExcerpt';
import { anchorLabel, evidenceStates, issueLabels, paperSource, sourceTitle, wikiLocator } from '../utils/wikiSources';
import WikiEvidenceCenter from './WikiEvidenceCenter';
import EvidenceBookmark from './EvidenceBookmark';
import WikiVerification, {type VerificationDrafts} from './WikiVerification';
import { openEvidenceLibrary, openResearchWiki, type ResearchFocus } from '../utils/wikiNavigation';
import { readingSizes, readSize, saveSize, type ReadingSize } from '../utils/wikiReader';
import { getWikiNoteDraft, saveWikiNoteDraft } from '../api/paperWiki';

type Props = {
  workspaceId?: string;
  active?: boolean;
  library?: boolean;
  focusRequest?: ResearchFocus;
  onFocused?: () => void;
};

type ViewMode = 'pages' | 'review' | 'types' | 'evidence' | 'verify';
type PageStatusFilter = 'active' | 'archived' | 'all';

type EvidencePanelData = {
  claim?: WikiClaim;
  links: WikiEvidenceLink[];
  evidence: Array<Record<string, any>>;
  requested_evidence_ids: string[];
  missing_evidence_ids: string[];
  evidence_state: WikiEvidenceState;
  effective_support_status?: string;
};

const emptyEvidencePanelData = (claim?: WikiClaim): EvidencePanelData => ({
  claim,
  links: [],
  evidence: [],
  requested_evidence_ids: [],
  missing_evidence_ids: [],
  evidence_state: 'none',
});


const emptyStats: WikiStats = {
  enabled: true,
  page_count: 0,
  active_page_count: 0,
  archived_page_count: 0,
  claim_count: 0,
  pending_proposal_count: 0,
  active_job_count: 0,
  page_types: {},
  fts_available: false,
};

const HISTORY_PAGE_SIZE = 5;

const statusLabel = (status: string) => ({
  canonical: '正式',
  draft: '草稿',
  pending_review: '待审核',
  stale: '待更新',
  conflicting: '有冲突',
  archived: '已归档',
  rebuilding: '重建中',
  applied: '已应用',
  rejected: '已驳回',
  superseded: '已被替代',
}[status] || status || '未知');

const statusClass = (status: string) => {
  if (status === 'canonical' || status === 'applied') return 'border-[#38b46a]/30 bg-[#38b46a]/10 text-[#9ee6bb]';
  if (status === 'pending_review' || status === 'stale') return 'border-[#f1a02b]/30 bg-[#f1a02b]/10 text-[#ffc176]';
  if (status === 'conflicting' || status === 'rejected') return 'border-[#da3633]/30 bg-[#da3633]/10 text-[#ffb6b0]';
  return 'border-[#3e484f] bg-[#171c20] text-[#9faeb7]';
};

const operationLabel = (operation: any) => {
  if (operation.type === 'archive_page') return '归档页面';
  if (operation.type === 'restore_page') return '恢复页面';
  if (operation.type === 'purged_page') return '页面已永久删除';
  return operation.before ? '更新页面' : '新增页面';
};

const evidenceLinksFor = (claim: Partial<WikiClaim>) => (
  (claim.evidence_links && claim.evidence_links.length > 0)
    ? claim.evidence_links
    : (claim.evidence_ids || []).map((evidence_id) => ({ evidence_id, relation: 'supports', support_strength: 1 }))
);

const relationLabel = (relation: string) => ({
  supports: '支持',
  contradicts: '反驳',
  context_only: '仅上下文',
}[relation] || relation || '支持');

const relationSummary = (claim: Partial<WikiClaim>) => {
  const counts = evidenceLinksFor(claim).reduce<Record<string, number>>((result, link) => {
    result[link.relation] = (result[link.relation] || 0) + 1;
    return result;
  }, {});
  return [
    counts.supports ? `支持 ${counts.supports}` : '',
    counts.contradicts ? `反驳 ${counts.contradicts}` : '',
    counts.context_only ? `上下文 ${counts.context_only}` : '',
  ].filter(Boolean).join(' · ');
};

function ReviewStatement(props: { text: string }) {
  let statement!: HTMLDivElement;
  const [expanded, setExpanded] = createSignal(false);
  const [clipped, setClipped] = createSignal(false);
  onMount(() => {
    // Wrapping changes with the pane width, font size and writing system.
    const observer = new ResizeObserver(() => {
      if (!expanded() && statement.clientHeight) {
        setClipped(statement.scrollHeight > statement.clientHeight + 1);
      }
    });
    observer.observe(statement);
    onCleanup(() => observer.disconnect());
  });
  return <>
    <div ref={statement} class="wr-statement" classList={{'wr-excerpt': !expanded()}}>{props.text}</div>
    <Show when={clipped()}>
      <button type="button" class="wr-expand" aria-expanded={expanded()}
        onClick={() => setExpanded(!expanded())}>{expanded() ? '收起' : '展开全文'}</button>
    </Show>
  </>;
}

export default function PaperWikiWorkspace(props: Props) {
  const [viewMode, setViewMode] = createSignal<ViewMode>(props.library ? 'evidence' : 'pages');
  const [fromEvidence, setFromEvidence] = createSignal(false);
  const [reviewClaim, setReviewClaim] = createSignal('');
  const [returnPage,setReturnPage] = createSignal('');
  const [stats, setStats] = createSignal<WikiStats>(emptyStats);
  const [pages, setPages] = createSignal<WikiPage[]>([]);
  const [proposals, setProposals] = createSignal<WikiProposal[]>([]);
  const [autoUpdates, setAutoUpdates] = createSignal<WikiAutoUpdate[]>([]);
  const [fileSourceOpen, setFileSourceOpen] = createSignal(false);
  const [fileSourceStatement, setFileSourceStatement] = createSignal('');
  const [jobs, setJobs] = createSignal<WikiJob[]>([]);
  const [entityTypes, setEntityTypes] = createSignal<Array<{ type_id: string; display_name: string }>>([]);
  const [selectedPage, setSelectedPage] = createSignal<WikiPage | null>(null);
  const [selectedProposal, setSelectedProposal] = createSignal<WikiProposal | null>(null);
  const [historyPage, setHistoryPage] = createSignal(0);
  const [query, setQuery] = createSignal('');
  const [resultQuery, setResultQuery] = createSignal('');
  const [pageType, setPageType] = createSignal('');
  const [pageStatusFilter, setPageStatusFilter] = createSignal<PageStatusFilter>('active');
  const [loading, setLoading] = createSignal(false);
  const [saving, setSaving] = createSignal(false);
  const [error, setError] = createSignal('');
  const [notice, setNotice] = createSignal('');
  const [editing, setEditing] = createSignal(false);
  const [editContent, setEditContent] = createSignal('');
  const [draftStatus, setDraftStatus] = createSignal('');
  const [draftRevision, setDraftRevision] = createSignal(0);
  const [draftBase, setDraftBase] = createSignal(0);
  const [draftContent, setDraftContent] = createSignal('');
  let draftQueue: Promise<unknown> = Promise.resolve();
  const dirtyNotes = () => isActive() && viewMode() === 'pages' && editing() && editContent() !== (selectedPage()?.user_notes || '');
  const flushDraft = () => {
    const page = selectedPage(); const content = editContent(); const ws = workspaceId(); const base = draftBase();
    if (!page || !editing() || content === draftContent()) return draftQueue;
    setDraftStatus('正在保存草稿…');
    draftQueue = draftQueue.catch(() => {}).then(async () => {
      const result = await saveWikiNoteDraft(page.page_id, ws, { content, base_revision: base, expected_revision: draftRevision() });
      setDraftRevision(result.draft?.revision || 0); setDraftContent(content); setDraftStatus('草稿已自动保存；尚未发布');
    }).catch(e => { setDraftStatus(`草稿保存失败：${e instanceof Error ? e.message : '请重试'}`); throw e; });
    return draftQueue;
  };
  createEffect(() => {
    if (!editing()) return;
    editContent();
    const timer = window.setTimeout(() => { void flushDraft().catch(() => {}); }, 800);
    onCleanup(() => window.clearTimeout(timer));
  });
  onMount(() => {
    const leave = (e: BeforeUnloadEvent) => { if (dirtyNotes()) { e.preventDefault(); e.returnValue = ''; } };
    const stopNavigationGuard=installWikiNavigationGuard(dirtyNotes,flushDraft);
    window.addEventListener('beforeunload', leave);
    onCleanup(() => { window.removeEventListener('beforeunload', leave); stopNavigationGuard(); });
  });
  const [evidenceOpen, setEvidenceOpen] = createSignal(false);
  const [evidenceLoading, setEvidenceLoading] = createSignal(false);
  const [evidenceData, setEvidenceData] = createSignal<EvidencePanelData>(emptyEvidencePanelData());
  const [pdfPreview, setPdfPreview] = createSignal<WikiPdfTarget>();
  const [fontSize, setFontSize] = createSignal(readSize());
  let pdfOpener: HTMLElement | undefined;
  const [rejectReason, setRejectReason] = createSignal('');
  const [reviewComment, setReviewComment] = createSignal('');
  const [selectedChangeIds, setSelectedChangeIds] = createSignal<Set<string>>(new Set());
  const [generatingPages, setGeneratingPages] = createSignal(new Set<string>());
  const backgroundKey = () => JSON.stringify([workspaceId(), sourceId(), selectedPage()?.page_id]);
  const generatingBackground = () => generatingPages().has(backgroundKey());
  const [backgroundResult, setBackgroundResult] = createSignal<{ pageId: string; message: string; error?: boolean }>();
  const generateBackground = async () => {
    const page = selectedPage();
    if (!page || generatingBackground() || !canGenerateBackground() || pendingBackground()) return;
    const ws = workspaceId(), pageId = page.page_id, key = backgroundKey(), count = backgroundClaims().length;
    if (count && !await confirmAction(
      `「${page.title}」已有 ${count} 条基础知识。继续会再次调用模型，新建议需要审核，不会覆盖已有内容。`,
      { title: '再次生成基础知识？', confirmLabel: '再次生成' },
    )) return;
    if (backgroundKey() !== key || selectedPage() !== page || generatingBackground() || !canGenerateBackground() || pendingBackground()) return;
    setGeneratingPages(keys => new Set(keys).add(key));
    setBackgroundResult(undefined);
    try {
      const result = await generateWikiPageBackground(ws, pageId, count ? page.revision : undefined);
      if (workspaceId() !== ws || isReadOnly()) return;
      if (result.proposal_id) void loadProposals().catch(() => setError('暂时无法刷新提案列表，请稍后重试。'));
      const current = selectedPage();
      if (current?.page_id !== pageId || current.revision !== page.revision) return;
      if (result.proposal_id) {
        const pending = {
          proposal_id: result.proposal_id, background_count: result.background_count || 1,
          record_count: result.record_count || result.background_count || 1,
        };
        setSelectedPage({ ...current, pending_changes: [pending,
          ...(current.pending_changes || []).filter(item => item.proposal_id !== pending.proposal_id)] });
      } else {
        setBackgroundResult({ pageId, message: '没有新的基础知识可以补充，现有内容未改变。' });
      }
    } catch (err) {
      if (workspaceId() === ws && !isReadOnly() && selectedPage()?.page_id === pageId) {
        setBackgroundResult({ pageId, error: true, message: err instanceof Error ? err.message : '生成失败，请重试。' });
      }
    } finally {
      setGeneratingPages(keys => {
        const updated = new Set(keys);
        updated.delete(key);
        return updated;
      });
    }
  };
  const [selectedPageFields, setSelectedPageFields] = createSignal<Set<number>>(new Set());
  const [selectedOperations, setSelectedOperations] = createSignal<Set<number>>(new Set());
  const [regenerationInstructions, setRegenerationInstructions] = createSignal('');
  const [searchMode, setSearchMode] = createSignal('');
  const [markdownSyncing, setMarkdownSyncing] = createSignal(false);
  const [sharedSources, setSharedSources] = createSignal<WikiSharedSource[]>([]);
  const [sourceId, setSourceId] = createSignal('');
  const [shareOpen, setShareOpen] = createSignal(false);
  const [shareTarget, setShareTarget] = createSignal<{ type: WikiShareGrant['target_type']; id: string; label?: string } | null>(null);
  const [purgeTarget, setPurgeTarget] = createSignal<WikiPage | null>(null);
  const [purgeConfirmation, setPurgeConfirmation] = createSignal('');
  const [agentPrompt, setAgentPrompt] = createSignal('');
  const [promptingPage, setPromptingPage] = createSignal('');
  const [importingExtraction, setImportingExtraction] = createSignal(false);

  const isActive = () => props.active ?? true;
  const [sourceRevision,setSourceRevision] = createSignal(0);
  const sourceContext = () => JSON.stringify([workspaceId(), sourceId(), viewMode(), selectedPage()?.page_id, selectedProposal()?.proposal_id, sourceRevision()]);
  let openedIn = '';
  let readingArea!: HTMLDivElement;
  const workspaceId = () => String(props.workspaceId || '').trim();
  const drafts = createMemo<VerificationDrafts>(on(
    () => [workspaceId(),sourceId()] as const, () => new Map()
  ));
  const isReadOnly = createMemo(() => Boolean(sourceId()) || stats().access?.read_only === true);
  const openPdfPreview = (target: WikiPdfTarget) => {
    if (isReadOnly() || !target.docId) return;
    openedIn = sourceContext();
    pdfOpener = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    const pageNumber = Number(target.pageNumber);
    setPdfPreview({ ...target, pageNumber: Number.isSafeInteger(pageNumber) && pageNumber > 0 ? pageNumber : undefined });
  };
  const closePdfPreview = () => {
    setPdfPreview(undefined);
    if (pdfOpener?.getClientRects().length) pdfOpener.focus({ preventScroll: true });
    pdfOpener = undefined;
  };
  const selectedSource = createMemo(() => sharedSources().find((item) => item.source_id === sourceId()));
  const enabledTypeIds = createMemo(() => new Set(entityTypes().map(type => type.type_id)));
  const pageTypes = createMemo(() => Object.entries(stats().page_types || {})
    .filter(([type]) => !enabledTypeIds().size || enabledTypeIds().has(type))
    .sort((a, b) => a[0].localeCompare(b[0])));
  const pendingProposals = createMemo(() => proposals().filter((item) => item.status === 'pending_review'));
  const reviewProposals = createMemo(() => isReadOnly() ? proposals() : pendingProposals());
  const [queuePage, setQueuePage] = createSignal(0);
  const [queueSize, setQueueSize] = createSignal(10);
  const [historyItem,setHistoryItem]=createSignal<WikiProposal>();
  const [batchIds,setBatchIds]=createSignal(new Set<string>());
  const [queueQuery,setQueueQuery]=createSignal('');
  const filteredQueue=createMemo(()=>reviewProposals().filter(p=>
    [p.display_title,p.proposal_id,...(p.trigger_doc_ids || [])].join(' ').toLowerCase().includes(queueQuery().trim().toLowerCase())));
  const queueSlice=createMemo(()=>filteredQueue().slice(queuePage()*queueSize(),(queuePage()+1)*queueSize()));
  const startBatch=async()=>{
    const scope=detailScope(), ids=batchIds();
    const targets=pendingProposals().filter(p=>ids.has(p.proposal_id));
    if(isReadOnly()||!targets.length||!await confirmAction(`将调用模型审核 ${targets.length} 份提案，不会自动发布。继续？`))return;
    setSaving(true);
    try{
      for(const p of targets){
        if(scope!==detailScope())return;
        await reviewAction(p,workspaceId(),'start');
        toggleSetValue(setBatchIds,p.proposal_id,false);
      }
    }catch(e){setError(e instanceof Error?e.message:'批量审核提交失败');}
    finally{setSaving(false);if(scope===detailScope())await loadJobs();}
  };
  const undoBatch=async(p:WikiProposal)=>{
    const scope=detailScope();
    if(isReadOnly()||!await confirmAction('撤销这批审核？新增页面将归档，原页面恢复到批准前版本，关联的剩余待审提案将失效。'))return;
    if(scope!==detailScope())return;
    try{
      setSaving(true);
      await reviewAction(p,workspaceId(),'undo',{approval_hash:p.approval_hash});
      if(scope!==detailScope())return;
      setHistoryItem(undefined);
      await Promise.all([loadPages(false),loadProposals(),loadStats()]);
      setNotice('已撤销本批修改，新增页面已归档。');
    }catch(e){setError(e instanceof Error?e.message:'无法撤销该批次');}finally{setSaving(false);}
  };
  const [directoryPage, setDirectoryPage] = createSignal(0);
  const [directorySize, setDirectorySize] = createSignal(15);
  const [claimPage, setClaimPage] = createSignal(0);
  const [claimSize, setClaimSize] = createSignal(10);
  const [reviewQuery, setReviewQuery] = createSignal('');
  const [reviewType, setReviewType] = createSignal('');
  const [activeEntry, setActiveEntry] = createSignal(0);
  const [showIndex,setShowIndex]=createSignal(false);
  const [reviewData,setReviewData] = createSignal<ReviewState>();
  const [reviewDraftStatus,setReviewDraftStatus] = createSignal('');
  const [policy,setPolicy] = createSignal<ReviewPolicy>({mode:'assist',types:[]});
  const [risk,setRisk] = createSignal('');
  const riskNames:Record<string,string> = {low:'建议通过',medium:'需要确认',high:'存在问题',unknown:'未审核'};
  const verdict = (id:string) => reviewData()?.review?.items?.[id];
  const riskCounts = createMemo(() => {
    const counts: Record<string, number> = { '': 0 };
    for (const op of selectedProposal()?.review_model?.operations || []) {
      for (const change of op.claim_changes) {
        const level = verdict(change.change_id)?.risk || 'unknown';
        counts[level] = (counts[level] || 0) + 1;
        counts['']++;
      }
    }
    return counts;
  });
  const matchesRisk = (id:string) => !risk() || (verdict(id)?.risk || 'unknown') === risk();
  const reviewRows = (i:number) => selectedProposal()?.review_model?.operations[i]?.claim_changes.filter(c=>matchesRisk(c.change_id)) || [];
  const reviewRunning = createMemo(()=>jobs().find(j=>j.job_type==='wiki_review' && j.payload.proposal_id===selectedProposal()?.proposal_id && ['queued','running'].includes(j.status)));
  const entries = createMemo(() => (selectedProposal()?.operations || []).map((op, i) => ({
    op, i, title: op.page?.title || op.before?.title || op.page_id || '未命名页面',
    type: op.page?.page_type || op.before?.page_type || op.type,
  })));
  const [reviewGroup,setReviewGroup]=createSignal('');
  const [measurementFocus, setMeasurementFocus] = createSignal<{ id: string }>();
  const inGroup=(i:number,group:string)=>{
    const op=selectedProposal()?.review_model?.operations[i];
    if(!op)return false;
    if(group==='已有')return !op.is_new;
    if(group==='重点条目'||group==='其他条目')return isReviewFocus(entries()[i].type,op)===(group==='重点条目');
    if(group==='待核实')return op.claim_changes.some(c=>c.after?.scope?.verification_issue);
    if(group==='待归属')return op.claim_changes.some(c=>c.after?.scope?.attribution_pending && !c.after.scope.verification_issue);
    if(group==='含测量')return op.claim_changes.some(c=>c.after?.scope?.metrics||c.after?.scope?.measurement);
    return group===(op.claim_changes.length>1?'多条结论':'单条或更少');
  };
  const matchingEntries = createMemo(() => entries().filter(row =>
    (!reviewGroup() || (reviewGroup()==='已选' ? selectedOperations().has(row.i)||selectedPageFields().has(row.i)
      || reviewRows(row.i).some(c=>selectedChangeIds().has(c.change_id)) : reviewGroup()==='新增'?
      selectedProposal()?.review_model?.operations[row.i]?.is_new : inGroup(row.i,reviewGroup()))) &&
    (!reviewType() || row.type === reviewType()) && (!risk() || reviewRows(row.i).length>0)
      && row.title.toLowerCase().includes(reviewQuery().trim().toLowerCase())));
  const visibleEntries = createMemo(() => matchingEntries().slice(directoryPage() * directorySize(), (directoryPage()+1) * directorySize()));
  const currentEntry = createMemo(() => visibleEntries().find(row => row.i === activeEntry()) || visibleEntries()[0]);
  const moveDirectory = (page: number) => {setDirectoryPage(page);setActiveEntry(-1);setClaimPage(0);};
  createEffect(() => {
    if(directoryPage() && directoryPage()*directorySize()>=matchingEntries().length)moveDirectory(0);
    if (queuePage() * queueSize() >= filteredQueue().length && queuePage()) setQueuePage(0);
  });
  const visibleJobs = createMemo(() => {
    if (props.library) return [];
    const seen = new Set<string>();
    return jobs().filter(job => {
      if (job.job_type === 'wiki_evidence_sync' && viewMode()==='evidence') return false;
      if (job.job_type === 'wiki_evidence_sync' && job.status === 'failed') return false;
      const key = job.job_type === 'wiki_review' ? 'review:'+job.payload.proposal_id :
        job.job_type === 'compile_document' ? String(job.payload?.doc_id || job.job_id) : job.job_id;
      if (seen.has(key)) return false;
      seen.add(key);
      return job.status !== 'completed';
    }).sort((a,b) => Number(['failed','cancelled'].includes(a.status)) - Number(['failed','cancelled'].includes(b.status))).slice(0,5);
  });
  const activeJobs = createMemo(() => jobs().some((item) => item.status === 'queued' || item.status === 'running'));
  const compiling = createMemo(() => jobs().some(job => job.job_type === 'compile_document' &&
    (job.status === 'queued' || job.status === 'running')));
  const vectorReady = createMemo(() => stats().vector?.state?.status === 'ready' && !stats().vector?.dirty);
  const vectorLabel = createMemo(() => {
    if (!stats().vector?.available || stats().vector?.state?.status === 'below_threshold') return '仅 FTS';
    return vectorReady() ? '已就绪' : '待更新';
  });
  const selectedClaims = createMemo(() => selectedPage()?.claims || []);
  const outdatedClaims = createMemo(() => selectedClaims().filter(claim =>
    claim.evidence_warnings?.some(code=>['changed','inactive','missing','partial','contradiction'].includes(code))));
  const comparisons = createMemo(() => {
    const groups = new Map<string, { claim: WikiClaim; doc: string; value: string }[]>();
    for (const claim of selectedClaims()) {
      const s = claim.scope;
      if (!s?.source_doc_id || !claim.evidence_ids?.length || s.attribution_pending) continue;
      const add = (field: string, value: string) => {
        const group = groups.get(field) || [];
        group.push({claim, doc: String(s.source_doc_id), value});
        groups.set(field, group);
      };
      if (Array.isArray(s.metrics)) for (const m of s.metrics) {
        if (!m?.metric || m.value == null) continue;
        const participant = (s.measurement as {participant?: string})?.participant;
        add([s.entity_name, m.metric, m.unit, participant, s.conditions].filter(Boolean).join(' · '), String(m.value));
      }
      if (s.profile_fields && typeof s.profile_fields === 'object')
        for (const [name,value] of Object.entries(s.profile_fields))
          if (name !== '对象' && typeof value === 'string' && value) add(name,value);
    }
    return [...groups].filter(([,rows]) => new Set(rows.map(r => r.doc)).size > 1);
  });
  const mergeDuplicate = async (target: WikiPage, source: NonNullable<WikiPage['duplicates']>[number]) => {
    const id = workspaceId();
    if (isReadOnly() || saving() || dirtyNotes()) return;
    if (!await confirmAction(`确认是同一实体？保留「${target.title}」，合入「${source.title}」的正文、结论与来源并更新引用。原页归档，个人笔记保留在原页。恢复原页不会撤销其他页面的修改。`)) return;
    if (id !== workspaceId() || isReadOnly() || selectedPage()?.page_id !== target.page_id) return;
    setSaving(true);
    try {
      const result = await mergeWikiEntities(target, source, id);
      await refreshAll();
      await selectPage(target.page_id);
      setNotice(`已合并，更新了 ${result.references} 个引用页。`);
    } catch (e) { setError(e instanceof Error ? e.message : '合并未完成，请刷新核对版本'); }
    finally { setSaving(false); }
  };
  const historyEntries = createMemo(() => selectedPage()?.history || []);
  const historyPageCount = createMemo(() => Math.max(1, Math.ceil(historyEntries().length / HISTORY_PAGE_SIZE)));
  const historyPageNumber = createMemo(() => Math.min(Math.max(historyPage(), 0), historyPageCount() - 1));
  const historyPageItems = createMemo(() => {
    const start = historyPageNumber() * HISTORY_PAGE_SIZE;
    return historyEntries().slice(start, start + HISTORY_PAGE_SIZE);
  });
  createEffect(() => {
    const lastPage = historyPageCount() - 1;
    if (historyPage() > lastPage) setHistoryPage(lastPage);
  });
  createEffect(on(() => selectedPage()?.page_id, () => setHistoryPage(0), { defer: true }));
  // Deduplicate identical text without replacing a whole source class.
  const primaryClaims = createMemo(() => {
    const seen = new Set<string>();
    return selectedClaims().filter(claim => {
      if (claim.scope?.entity_section || !claim.statement) return true;
      const key = claim.statement.trim().toLowerCase() + JSON.stringify(claim.evidence_ids || []);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  });
  const readingClaims = createMemo(() => primaryClaims().filter(claim => !claim.scope?.entity_section
    && claim.scope?.source_kind !== 'model_knowledge'
    && !['tcode.measurement/v1', 'tcode.wiki-relation/v1'].includes(String(claim.scope?.schema || ''))
    && !(['kinetic_metric', 'assay_result'].includes(String(claim.scope?.fact_type || ''))
      && claim.scope?.table_alignment_status === 'aligned' && claim.evidence_ids.length)));
  const fileSources = createMemo(() => {
    const seen = new Map<string, { title: string; locator: string; claim: WikiClaim }>();
    for (const claim of selectedClaims()) {
      if (claim.scope?.source_kind !== 'file') continue;
      const external = claim.scope?.external_source as Record<string, unknown> | undefined;
      const title = String(external?.title || '本地文件');
      const locator = String(external?.range || external?.locator || '');
      const key = `${title}\u0000${locator}`;
      if (!seen.has(key)) seen.set(key, { title, locator, claim });
    }
    return Array.from(seen.values());
  });
  const articleSections = createMemo(() => Array.from(new Set(primaryClaims().flatMap(claim => {
    const name = claim.scope?.entity_section;
    return typeof name === 'string'
      && !['简介', '相关实体', '实验数据', '基础知识'].includes(name)
      && claim.scope?.schema !== 'tcode.measurement/v1'
      && (claim.evidence_ids?.length || claim.scope?.source_kind === 'model_knowledge') ? [name] : [];
  }))));
  const profileClaims = createMemo(() => primaryClaims().filter(claim =>
    claim.scope?.entity_section !== '简介'
    && claim.scope?.source_kind !== 'model_knowledge'
    && !['tcode.wiki-relation/v1', 'tcode.measurement/v1'].includes(String(claim.scope?.schema || ''))));
  const backgroundClaims = createMemo(() => selectedClaims().filter(
    claim => claim.scope?.source_kind === 'model_knowledge',
  ));
  const canGenerateBackground = () => !isReadOnly() && selectedPage()?.page_type !== 'paper' && selectedPage()?.status !== 'archived';
  const pendingBackground = createMemo(() => selectedPage()?.pending_changes?.find(change => change.background_count));
  const backgroundStatus = () => {
    const count = backgroundClaims().length;
    const published = count ? `已有 ${count} 条` : '';
    const pending = pendingBackground()?.background_count;
    const action = generatingBackground() ? '正在生成…' : pending ? `${pending} 条待审核` : '';
    return [published, action].filter(Boolean).join('，') || '尚未生成';
  };
  const relatedEntities = createMemo(() => (selectedPage()?.relations || []).filter((item, index, all) =>
    all.findIndex(other => other.predicate === item.predicate && other.title === item.title) === index));
  const typeLabel = (kind: string) => entityTypes().find(t => t.type_id === kind)?.display_name || kind;
  const [originalScroll, setOriginalScroll] = createSignal<number>();
  const showOriginal = () => originalScroll() != null;
  const readingText = createMemo(() => {
    const page = selectedPage();
    if (!page) return '';
    const shown = primaryClaims().filter(claim => claim.scope?.entity_section && claim.evidence_ids?.length
      && !['tcode.measurement/v1', 'tcode.wiki-relation/v1'].includes(String(claim.scope?.schema || '')));
    return wikiReadingText(page.content || '', page.summary || '', [
      ...[...readingClaims(), ...shown].map(claim => claim.statement),
      ...relatedEntities().map(item => item.predicate + '：' + item.title),
    ]);
  });
  const selectedAgentContent = createMemo(() => buildWikiAgentDisplayContent(
    showOriginal() ? selectedPage()?.content || '' : readingText(), primaryClaims(),
  ));

  const evidenceImageUrl = (evidence: any, image: any) => {
    const params = new URLSearchParams();
    if (workspaceId()) params.set('workspace_id', workspaceId());
    if (sourceId()) params.set('source_id', sourceId());
    const query = params.toString();
    return `/api/paper-wiki/evidence/${encodeURIComponent(String(evidence.evidence_id || ''))}/images/${Number(image.index)}${query ? `?${query}` : ''}`;
  };

  const evidenceLocation = (evidence: any) => {
    const resolved = anchorLabel(evidence.wiki_anchor);
    if (resolved) return resolved;
    const locator = wikiLocator(evidence.locator);
    if (locator) return readableSourceLabel(locator, '');
    const citation = (evidence.citations || []).find((item: any) => item && typeof item === 'object') || {};
    const chunk = evidence.metadata?.paper_chunk || {};
    const anchor = evidence.metadata?.paper_anchor || {};
    const page = citation.page || citation.page_number || chunk.page || anchor.page;
    const section = citation.section || citation.heading || chunk.heading || anchor.heading;
    const table = citation.table || citation.table_id || chunk.table_id || anchor.table_id;
    return [page ? `第 ${page} 页` : '', section ? `章节：${readableSourceLabel(section, '未标注')}` : '', table ? wikiLocator(table) : ''].filter(Boolean).join(' · ');
  };

  const evidenceRows = (evidence: any) => [
    ['来源文件', evidence.source_path ? readableSourceLabel(shortDisplayPath(evidence.source_path), '来源文件') : ''],
    ['原文位置', evidenceLocation(evidence)],
  ].filter(([, value]) => String(value || '').trim());

  const claimSourceLabel = (claim: WikiClaim) => ({
    user_confirmation: '用户确认', web: '网页来源', database: '数据库来源',
    file: '本地文件', model_knowledge: '基础知识',
  } as Record<string, string>)[String(claim.scope?.source_kind || '')] || '';
  const externalSourceLabel = (claim: WikiClaim) => {
    const kind = String((claim.scope?.external_source as Record<string, unknown> | undefined)?.kind || '');
    return ({
      user_confirmation: '用户确认', web: '网页来源', database: '数据库来源', file: '本地文件',
    } as Record<string, string>)[kind] || '外部资料';
  };

  const evidencePdf = (evidence: any): WikiPdfTarget | undefined => {
    if (isReadOnly() || evidence.source_type !== 'paper') return undefined;
    const target = paperSource(evidence, evidenceData().claim);
    return target.docId ? target : undefined;
  };

  const loadStats = async () => {
    const key=scopeKey();
    const result = await getWikiStats(workspaceId(), sourceId());
    if (scopeKey()===key) setStats(result);
    return result;
  };

  const loadEntityTypes = async () => {
    const result = await listWikiEntityTypes(workspaceId(), sourceId());
    setEntityTypes(result.types || []);
  };

  let listRequest = 0, pageRequest = 0;
  let readingBody: HTMLDivElement | undefined;
  let readingScroll: HTMLElement | undefined;
  let directoryScroll: HTMLDivElement | undefined;
  const [readingTrail, setReadingTrail] = createSignal<{ pageId: string; original?: number; location: ReturnType<typeof wikiPosition> }[]>([]);
  const [visited, setVisited] = createSignal(new Set<string>());
  createEffect(on(() => [workspaceId(), sourceId()] as const, () => {
    setVisited(new Set<string>());
    setReadingTrail([]);
    setLinkEdit(undefined);
    setOriginalScroll(undefined);
    setSelectedPage(null);
    setBackgroundResult(undefined);
    setPages([]);
  }, { defer: true }));
  // Both the Markdown renderer and the structured sections emit this attribute.
  // The visit history lives only in this panel and only within one source.
  createEffect(on(() => [selectedPage(), viewMode(), editing(), showOriginal()] as const, ([page, mode, editingNotes]) => {
    if (!page || mode !== 'pages' || editingNotes) return;
    if (!visited().has(page.page_id)) setVisited(ids => new Set(ids).add(page.page_id));
    queueMicrotask(() => {
      if (!readingScroll || selectedPage() !== page) return;
      for (const link of readingScroll.querySelectorAll<HTMLElement>('[data-wiki-page]')) {
        link.toggleAttribute('data-visited', visited().has(link.dataset.wikiPage!));
      }
    });
  }));
  let stopRestoring: (() => void) | undefined;
  onCleanup(() => stopRestoring?.());
  let resultsScroll = 0;
  const [linkEdit, setLinkEdit] = createSignal<{ page: WikiPage; mention: string }>();
  const [linkChoices, setLinkChoices] = createSignal<WikiLinkChoice[]>([]);
  const [proposalLinks, setProposalLinks] = createSignal<{ id: string; links: Record<number, WikiLinkChoice[]> }>();
  const [filteredList, setFilteredList] = createSignal(false);
  const [moreOffset, setMoreOffset] = createSignal(0);
  const [appending, setAppending] = createSignal(false);
  const loadPages = async (preserveSelection = true, offset = 0) => {
    if (!preserveSelection && !offset) {
      setReadingTrail([]);
      resultsScroll = 0;
    }
    if (!offset) setMoreOffset(0);
    const request = ++listRequest, scope = sourceId(), workspace = workspaceId();
    const type = pageType(), term = query().trim();
    const statusFilter = pageStatusFilter();
    const includeArchived = statusFilter !== 'active';
    const status = statusFilter === 'archived' ? 'archived' : '';
    const result = term
      ? await searchWikiPages(term, workspace, includeArchived, scope, status, type)
      : await listWikiPages({
          workspaceId: workspaceId(),
          pageType: pageType(),
          status,
          includeArchived,
          limit: 200, offset,
          sourceId: sourceId(),
        });
    if (request !== listRequest || scope !== sourceId() || workspace !== workspaceId()) return;
    const nextOffset = 'pages' in result ? offset + result.pages.length : 0;
    setMoreOffset('pages' in result && result.pages.length && nextOffset < result.total ? nextOffset : 0);
    if (offset && 'pages' in result) {
      setPages(old => [...old, ...result.pages.filter(p => !old.some(x => x.page_id === p.page_id))]);
      return;
    }
    ++pageRequest;
    setOpening(false);
    setFilteredList(Boolean(term || type || statusFilter !== 'active'));
    setResultQuery(term);
    const nextPages = 'hits' in result ? result.hits : result.pages;
    setSearchMode('hits' in result ? String(result.search_mode || 'fts') : '');
    setPages(nextPages);
    const currentId = preserveSelection ? selectedPage()?.page_id : '';
    if (currentId && pages().some((item) => item.page_id === currentId)) {
      await selectPage(currentId);
    } else {
      setSelectedPage(null);
      setEditing(false);
    }
  };

  const detailScope = () => JSON.stringify([workspaceId(), sourceId(), isActive()]);
  const evidenceReads = latestScopedRead(sourceContext), proposalReads = latestScopedRead(detailScope);
  const jobReads = latestScopedRead(detailScope);
  const [evidenceError,setEvidenceError] = createSignal('');
  let proposalsListVersion = 0;
  const loadAutoUpdates = async () => {
    if (isReadOnly()) {
      setAutoUpdates([]);
      return;
    }
    try {
      const result = await listWikiAutoUpdates(workspaceId(), sourceId());
      setAutoUpdates(result.updates || []);
    } catch {
      // A failed update log must not block the main Wiki view.
    }
  };

  const undoAutoUpdate = async (update: WikiAutoUpdate) => {
    if (isReadOnly() || !update.can_undo || saving()) return;
    if (!await confirmAction(`撤销这次自动更新？\n\n${update.statement}`)) return;
    setSaving(true);
    setError('');
    try {
      await undoWikiAutoUpdate(update.event_id, workspaceId(), sourceId());
      await loadAutoUpdates();
      if (selectedPage()?.page_id === update.page_id) await selectPage(update.page_id);
      else await loadPages();
      setNotice('已撤销这次自动更新。');
    } catch (e) {
      setError(e instanceof Error ? e.message : '撤销自动更新失败');
    } finally {
      setSaving(false);
    }
  };

  const [moreQueue,setMoreQueue]=createSignal(false);
  const extendQueue=async()=>{
    const scope=detailScope(),version=proposalsListVersion;
    setSaving(true);
    try{
      const next=await listWikiProposals(workspaceId(),'',sourceId(),proposals().length);
      if(scope!==detailScope()||version!==proposalsListVersion)return;
      setProposals([...new Map([...proposals(),...next.proposals].map(p=>[p.proposal_id,p])).values()]);
      setMoreQueue(!!next.has_more);
    }catch{setError('无法加载更多提案');}finally{setSaving(false);}
  };
  const loadProposals = async () => {
    const scope = detailScope(), version = ++proposalsListVersion;
    const result = await listWikiProposals(workspaceId(), '', sourceId());
    if (version !== proposalsListVersion || scope !== detailScope()) return;
    const page = selectedPage();
    const pendingIds = (list: WikiProposal[]) => list.filter(p => page && p.status === 'pending_review'
      && p.base_revisions?.[page.page_id] === page.revision).map(p=>p.proposal_id).sort().join(',');
    const changedForArticle = page && !isReadOnly() && pendingIds(result.proposals) !== pendingIds(proposals());
    setProposals(result.proposals || []);
    setMoreQueue(!!result.has_more);
    if (changedForArticle) {
      // Update only the article's review links, not its scroll, notes or active editor.
      void getWikiPage(page.page_id, workspaceId(), false).then(latest => {
        if (scope === detailScope() && version === proposalsListVersion && page === selectedPage()
            && page.revision === latest.revision) {
          setSelectedPage({...page, pending_changes:latest.pending_changes});
        }
      }).catch(()=>{});
    }
    const currentId = selectedProposal()?.proposal_id;
    if (currentId) {
      const current = result.proposals.find((item) => item.proposal_id === currentId);
      if (!current) {
        // Refresh fetches only the first batch. Absence from a partial list
        // doesn't mean a deep-linked or older proposal was removed.
        if (!result.has_more) setSelectedProposal(null);
      } else if (!isReadOnly() && current.status !== 'pending_review') {
        const replacement = result.proposals.find(
          (item) => item.proposal_id === current.superseded_by && item.status === 'pending_review',
        );
        if (replacement) await selectProposal(replacement);
        else setSelectedProposal(null);
      }
    }
  };

  const loadJobs = async () => {
    const current = jobReads.begin();
    if (isReadOnly()) {
      setJobs([]);
      return;
    }
    const result = await listWikiJobs(workspaceId());
    if (current()) setJobs(result.jobs || []);
  };

  const loadSharedSources = async () => {
    const scope=scopeKey();
    const result = await listWikiSharedSources();
    if(scope!==scopeKey())return [];
    setSharedSources(result.sources || []);
    if (sourceId() && !(result.sources || []).some((item) => item.source_id === sourceId())) {
      setSourceId('');
      setNotice('该共享来源已撤销或不可用，已切回我的 Wiki。');
    }
    return result.sources || [];
  };

  const refreshAll = async () => {
    if (!isActive()) return;
    if (props.library) { await loadJobs().catch(()=>{}); return; }
    setLoading(true);
    setError('');
    try {
      const key=scopeKey();
      // The local library does not depend on the list of incoming shares. A
      // failed optional request must not hide the article a user just followed.
      if(sourceId()) await loadSharedSources();
      else void loadSharedSources().catch(()=>{});
      if(scopeKey()!==key)return;
      const currentStats = await loadStats();
      if(scopeKey()!==key)return;
      if (!currentStats.enabled) {
        setPages([]);
        setProposals([]);
        setJobs([]);
        setSelectedPage(null);
        setSelectedProposal(null);
        return;
      }
      await Promise.all([loadEntityTypes(), loadPages(false), loadProposals(), loadJobs(), loadAutoUpdates()]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '加载研究 Wiki 失败');
    } finally {
      setLoading(false);
    }
  };

  async function syncMarkdown(silent = false) {
    if (isReadOnly() || markdownSyncing() || !stats().features?.markdown_sync_enabled) return;
    setMarkdownSyncing(true);
    try {
      const result = await reconcileWikiMarkdown(workspaceId());
      if (result.rejected_count > 0) {
        setNotice(`检测到 ${result.rejected_count} 个机器 Markdown 外部修改，已恢复为当前审核版本；用户笔记不受影响。`);
      } else if (!silent) {
        setNotice(`Markdown 校验完成，扫描 ${result.scanned_count} 个页面，机器内容保持一致。`);
      }
      const unexpectedIssues = (result.issues || []).filter((item) => item.code !== 'machine_markdown_edit_rejected');
      if (!silent && unexpectedIssues.length) {
        setError(`Markdown 校验发现 ${unexpectedIssues.length} 个问题，请查看服务端日志或故障排查文档。`);
      }
    } catch (e) {
      if (!silent) setError(e instanceof Error ? e.message : 'Markdown 校验失败');
    } finally {
      setMarkdownSyncing(false);
    }
  }

  const rebuildVectorIndex = async () => {
    setLoading(true);
    setError('');
    try {
      // force 只要求重新同步；不等于全量重新嵌入。
      const result = await rebuildWikiVectorIndex(workspaceId(), true);
      setNotice(result.job?.job_id
        ? '已提交索引更新，可在后台任务中查看进度。'
        : `未创建向量任务：${result.status === 'disabled' ? '功能已关闭，继续使用 FTS5' : 'FAISS 不可用，继续使用 FTS5'}`);
      await Promise.all([loadJobs(), loadStats()]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '提交向量索引重建失败');
    } finally {
      setLoading(false);
    }
  };

  const [readyScope, setReadyScope] = createSignal('');
  const scopeKey = () => JSON.stringify([workspaceId(), sourceId()]);
  const refreshQueue = async () => {
    const scope = detailScope();
    try { await loadJobs(); if (scope === detailScope()) await loadProposals(); }
    catch { if (scope === detailScope()) setError('待审核列表暂时无法刷新，请重试。'); }
  };
  let refreshSequence = 0;
  createEffect(on(() => [workspaceId(), sourceId(), isActive()] as const, ([,,active], previous) => {
    const seq = ++refreshSequence;
    const key = scopeKey();
    const switched = !previous || previous[0] !== workspaceId() || previous[1] !== sourceId();
    if (switched) {
      setFromEvidence(false);
      setStats(emptyStats);
      setReviewClaim('');setReturnPage('');
      setReadyScope('');
      evidenceReads.invalidate(); proposalReads.invalidate();
      jobReads.invalidate(); setJobs([]);
      setEvidenceOpen(false); setSelectedProposal(null);
      setHistoryItem(undefined); setBatchIds(new Set<string>()); setQueueQuery('');
      setPdfPreview(undefined);
    }
    if (!active) return;
    if (readyScope() === key) {
      if (!props.library) {
        void Promise.all([loadJobs(),loadStats(),loadProposals()]).catch(()=>{});
      }
      return;
    }
    void refreshAll().finally(()=>{ if (seq === refreshSequence && key === scopeKey()) setReadyScope(key); });
  }));
  createEffect(on(sourceContext, context => {
    // Navigation and opening the cited claim can finish in the same Solid update.
    if (openedIn === context) return;
    openedIn = '';
    evidenceReads.invalidate();
    setEvidenceOpen(false);
    setPdfPreview(undefined);
    pdfOpener = undefined;
  }, { defer: true }));

  createEffect(() => {
    if (!isActive() || isReadOnly() || !stats().features?.markdown_sync_enabled) return;
    const intervalSeconds = Math.max(2, stats().features?.markdown_sync_interval_seconds || 5);
    const timer = window.setInterval(() => void syncMarkdown(true), intervalSeconds * 1000);
    onCleanup(() => window.clearInterval(timer));
  });

  createEffect(() => {
    if (props.library || !isActive() || !activeJobs()) return;
    let reading = false;
    const scope = detailScope();
    const timer = window.setInterval(async () => {
      if (reading) return;
      reading = true;
      try {
        const previous = jobs().filter(item => ['queued','running'].includes(item.status));
        await loadJobs();
        if (scope !== detailScope()) return;
        // Fetch the heavier snapshots after a job settles, not on every tick
        // or in parallel with the terminal status (which can race the commit).
        if (previous.some(old => !jobs().some(item => item.job_id === old.job_id &&
            ['queued','running'].includes(item.status)))) {
          await Promise.all([loadStats(), loadProposals()]);
        }
      } catch {
        if (scope === detailScope() && !activeJobs()) setError('任务状态已更新，请刷新待审核列表。');
      } finally { reading = false; }
    }, 2500);
    onCleanup(() => window.clearInterval(timer));
  });

  createEffect(() => {
    if (props.library || !isActive() || isReadOnly()) return;
    const timer = window.setInterval(() => void loadAutoUpdates(), 20000);
    onCleanup(() => window.clearInterval(timer));
  });

  const selectPage = async (pageId: string, hit?: WikiPage, chunkIndex = 0, fromLink = false) => {
    const request = ++pageRequest, scope = sourceId(), workspace = workspaceId();
    stopRestoring?.();
    setOpening(true);
    const current = () => request === pageRequest && scope === sourceId() && workspace === workspaceId();
    setError('');
    try {
      const page = await getWikiPage(pageId, workspaceId(), true, sourceId());
      if (!current()) return;
      if (fromLink && page.status === 'archived') {
        setError('目标 Wiki 条目不可用。');
        return;
      }
      const switching = selectedPage()?.page_id !== pageId;
      if (switching) setOriginalScroll(undefined);
      setSelectedPage(page);
      setBackgroundResult(undefined);
      if (switching && readingScroll) {
        for (const section of readingScroll.querySelectorAll<HTMLDetailsElement>('.wk-article-content > details')) {
          section.open = false;
        }
      }
      setLinkEdit(undefined);
      if (readingScroll) readingScroll.scrollTop = 0;
      setEditing(false);
      setEditContent(page.user_notes || '');
      const chunk = hit?.matched_chunks?.[chunkIndex];
      const titleHit = !chunkIndex && hit?.title.toLowerCase() === resultQuery().toLowerCase();
      if (chunk && !titleHit) requestAnimationFrame(() => {
        if (!current() || selectedPage()?.page_id !== pageId) return;
        const blocks = Array.from(readingScroll?.querySelectorAll<HTMLElement>(
          '.wiki-prose :is(p,h1,h2,h3,h4,h5,h6,li,pre,td,th),.wiki-article-lead,.wiki-profile-statement,#wiki-article-findings p',
        ) || []);
        const texts = blocks.map(block => block.dataset.statement || block.textContent || '');
        const index = page.revision === hit?.revision ? wikiHitBlock(chunk.content, texts) : -1;
        const block = blocks[index];
        if (!block) { setNotice('已打开页面，但无法准确定位这段搜索结果。请重新搜索或在正文中核对。'); return; }
        const appendix = block.closest('details');
        if (appendix) appendix.open = true;
        block.scrollIntoView({block: 'center', behavior: 'instant'});
        if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) block.animate?.([{outline: '2px solid var(--tcode-accent, #38bdf8)'}, {outline: '2px solid transparent'}], {duration: 2400});
      });
      return true;
    } catch (e) {
      if (current()) setError(fromLink ? '目标 Wiki 条目不可用。' : e instanceof Error ? e.message : '加载 Wiki 页面失败');
    } finally {
      if (request===pageRequest) setOpening(false);
    }
  };

  const openReadingPage = (pageId: string, hit?: WikiPage, chunkIndex = 0) => {
    resultsScroll = directoryScroll?.scrollTop || directoryScroll?.parentElement?.scrollTop || 0;
    setReadingTrail([]);
    void selectPage(pageId, hit, chunkIndex);
  };
  const followWikiLink = async (pageId: string, trigger: HTMLElement) => {
    const current = selectedPage();
    if (!current || current.page_id === pageId || !readingScroll) return;
    const previous = { pageId: current.page_id, original: originalScroll(), location: wikiPosition(readingScroll, trigger) };
    if (await selectPage(pageId, undefined, 0, true)) {
      setReadingTrail(items => [...items, previous]);
      readingScroll?.focus({ preventScroll: true });
    }
  };
  const backToWiki = async () => {
    const trail = readingTrail();
    const previous = trail[trail.length - 1];
    if (previous) {
      if (await selectPage(previous.pageId)) {
        setReadingTrail(trail.slice(0, -1));
        setOriginalScroll(previous.original);
        if (readingScroll) stopRestoring = restoreWikiPosition(readingScroll, previous.location);
      }
    } else {
      ++pageRequest;
      setOpening(false);
      setSelectedPage(null);
      setLinkEdit(undefined);
      requestAnimationFrame(() => {
        if (directoryScroll) {
          directoryScroll.scrollTop = resultsScroll;
          if (directoryScroll.parentElement) directoryScroll.parentElement.scrollTop = resultsScroll;
        }
        directoryScroll?.focus({ preventScroll: true });
      });
    }
  };

  const savePageLinks = async () => {
    const editor = linkEdit();
    if (!editor || !linkChoices().length) return;
    const ws = workspaceId();
    setSaving(true);
    setError('');
    try {
      const page = await addWikiEntityLinks(editor.page, ws, linkChoices());
      if (workspaceId() === ws && selectedPage()?.page_id === page.page_id && !isReadOnly()) {
        setSelectedPage({ ...selectedPage()!, ...page });
        setLinkEdit(undefined);
        setNotice('已保存实体链接');
      }
    } catch (error) {
      setError(error instanceof Error ? error.message : '无法保存实体链接');
    } finally {
      setSaving(false);
    }
  };

  const startEdit = async () => {
    if (isReadOnly()) return;
    const page = viewMode()==='pages' ? selectedPage() : null;
    if (!page) return;
    try {
      await draftQueue.catch(() => {});
      const { draft } = await getWikiNoteDraft(page.page_id, workspaceId());
      if (!isActive() || selectedPage() !== page || viewMode() !== 'pages') return;
      const content = draft?.content ?? page.user_notes ?? '';
      setDraftRevision(draft?.revision || 0); setDraftBase(draft?.base_revision ?? page.user_notes_revision ?? 0);
      setDraftContent(content); setEditContent(content); setEditing(true);
      setDraftStatus(draft ? (draft.base_revision !== (page.user_notes_revision || 0) ? '已恢复草稿；正式笔记版本已变化，请核对后重新编辑' : '已恢复自动保存的草稿') : '编辑后自动保存草稿');
    } catch (e) { setError(e instanceof Error ? e.message : '读取草稿失败'); }
  };

  const closeNotes = async (explicitSave = false) => {
    if (!explicitSave && dirtyNotes() && !await confirmAction('笔记尚未发布。保存草稿并关闭编辑器吗？',
      {title:'离开笔记编辑器？', confirmLabel:'保存草稿并关闭'})) return;
    setSaving(true);
    try { await flushDraft(); setEditing(false); }
    catch (e) { setError(e instanceof Error ? e.message : '草稿保存失败，请重试'); }
    finally { setSaving(false); }
  };
  const discardDraft = async () => {
    const page = selectedPage();
    if (!page || !await confirmAction('丢弃草稿并恢复当前正式笔记？')) return;
    setSaving(true);
    try {
      await draftQueue.catch(() => {});
      await saveWikiNoteDraft(page.page_id, workspaceId(), { expected_revision: draftRevision(), delete: true });
      setDraftRevision(0); setDraftBase(page.user_notes_revision || 0);
      setDraftContent(page.user_notes || ''); setEditContent(page.user_notes || '');
      setDraftStatus('草稿已丢弃，已恢复正式笔记');
    } catch (e) { setError(e instanceof Error ? e.message : '丢弃草稿失败'); }
    finally { setSaving(false); }
  };

  const savePage = async () => {
    if (isReadOnly()) return;
    const current = selectedPage();
    if (!current) return;
    setSaving(true);
    setError('');
    try {
      await flushDraft();
      const notes = await updateWikiPageUserNotes({ ...current, user_notes_revision: draftBase() }, editContent(), workspaceId());
      setSelectedPage({ ...current, ...notes });
      setEditing(false);
      setNotice('个人笔记已保存，未修改结论和证据。');
      if (notes.user_notes) requestAnimationFrame(() => {
        if (selectedPage()?.page_id !== current.page_id || !isActive()) return;
        const saved = readingScroll?.querySelector<HTMLDetailsElement>('#wiki-personal-notes');
        if (saved) { saved.open = true; saved.scrollIntoView({block:'nearest'}); }
      });
      try { await saveWikiNoteDraft(current.page_id, workspaceId(), { expected_revision: draftRevision(), delete: true }); }
      catch { setNotice('用户笔记已保存；旧草稿清理失败，下次打开时请核对并丢弃旧草稿。'); }
    } catch (e) {
      setError(e instanceof Error ? e.message : '保存用户笔记失败');
    } finally {
      setSaving(false);
    }
  };

  const toggleArchive = async () => {
    if (isReadOnly()) return;
    const page = selectedPage();
    if (!page) return;
    setSaving(true);
    setError('');
    try {
      const updated = page.status === 'archived'
        ? await restoreWikiPage(page, workspaceId())
        : await archiveWikiPage(page, workspaceId());
      setSelectedPage(updated);
      setNotice(updated.status === 'archived' ? '页面已软删除，可以随时恢复。' : '页面已恢复。');
      await Promise.all([loadStats(), loadPages(true)]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '更新页面状态失败');
    } finally {
      setSaving(false);
    }
  };

  const openPermanentDelete = () => {
    if (isReadOnly()) return;
    const page = selectedPage();
    if (!page || page.status !== 'archived') return;
    setPurgeTarget(page);
    setPurgeConfirmation('');
  };

  const permanentlyDeletePage = async () => {
    if (isReadOnly()) return;
    const page = purgeTarget();
    if (!page || page.status !== 'archived') return;
    const confirmation = purgeConfirmation().trim();
    if (confirmation !== 'yes') return;
    setSaving(true);
    setError('');
    try {
      const result = await purgeWikiPage(page, confirmation, workspaceId());
      setSelectedPage(null);
      setEditing(false);
      setEvidenceOpen(false);
      setPurgeTarget(null);
      setPurgeConfirmation('');
      const deletedClaims = Number(result.deleted?.claims || 0);
      const revokedShares = Number(result.share_cleanup?.revoked_direct_shares || 0)
        + Number(result.share_cleanup?.revoked_collection_shares || 0);
      const warning = (result.cleanup_warnings || []).length
        ? `；另有 ${result.cleanup_warnings?.length} 项文件清理警告，请查看服务端日志`
        : '';
      setNotice(`Wiki 页面已永久删除（清理 ${deletedClaims} 条 Claim、撤销 ${revokedShares} 条共享授权）${warning}。论文原文和 EvidenceStore 未删除。`);
      await Promise.all([loadStats(), loadPages(false), loadProposals(), loadJobs()]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '永久删除 Wiki 页面失败');
    } finally {
      setSaving(false);
    }
  };

  const rollback = async (revision: number) => {
    if (isReadOnly()) return;
    const page = selectedPage();
    if (!page || revision === page.revision) return;
    if (!await confirmAction(`确认将页面内容恢复到 revision ${revision}？当前版本仍会保留在历史中。`)) return;
    setSaving(true);
    try {
      const updated = await rollbackWikiPage(page.page_id, revision, workspaceId());
      setSelectedPage(updated);
      setNotice(`已基于 revision ${revision} 创建新的回滚版本 revision ${updated.revision}。`);
      await loadPages(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : '回滚失败');
    } finally {
      setSaving(false);
    }
  };

  const startEvidence = () => {
    openedIn = sourceContext();
    const valid = evidenceReads.begin(); setEvidenceError('');
    setPdfPreview(undefined);
    pdfOpener = undefined;
    setEvidenceRepairMessage('');
    return () => evidenceOpen() && valid();
  };
  const openEvidence = async (claim: WikiClaim | string) => {
    const current = startEvidence();
    setEvidenceOpen(true);
    setEvidenceLoading(true);
    setEvidenceData(emptyEvidencePanelData(typeof claim==='string'?undefined:claim));
    try {
      const data = await getClaimEvidence(typeof claim==='string'?claim:claim.claim_id, workspaceId(), sourceId());
      if (current()) setEvidenceData(data);
    } catch (e) {
      if (current()) setEvidenceError('原始证据暂时无法读取，请关闭后重试。');
    } finally {
      if (current()) setEvidenceLoading(false);
    }
  };
  const [repairingEvidence, setRepairingEvidence] = createSignal(false);
  const [evidenceRepairMessage, setEvidenceRepairMessage] = createSignal('');
  const evidenceProvenance = () => {
    const locations = evidenceData().claim?.scope?.provenance;
    return Array.isArray(locations) ? locations as { page: number; locator: string }[] : [];
  };
  const repairSource = async () => {
    const claim = evidenceData().claim;
    if (!claim || isReadOnly() || repairingEvidence()) return;
    const current = startEvidence();
    setEvidenceRepairMessage('');
    setRepairingEvidence(true);
    try {
      const data = await repairClaimEvidence(claim.claim_id, workspaceId());
      if (current()) {
        setEvidenceData(data);
        setEvidenceRepairMessage(data.evidence_state === 'complete' ? '来源已恢复。'
          : data.missing_evidence_ids.length ? '已恢复部分引用。' : '已找到记录，但来源状态或版本仍需核对。');
      }
    } catch (error) {
      if (current()) setEvidenceRepairMessage(error instanceof Error ? error.message : '暂时无法同步来源。');
    } finally {
      setRepairingEvidence(false);
    }
  };

  const copyEvidence = async () => {
    const data = evidenceData(), claim = data.claim;
    if (!claim) return;
    const text = [claim.statement, '支持情况：' + supportLabel(data.effective_support_status || claim.support_status),
      !data.requested_evidence_ids.length && !data.evidence.length ? '未关联论文来源，不能据此验证结论。' : '',
      data.missing_evidence_ids.length ? '部分来源未能读取，证据链不完整。' : '',
      ...data.evidence.map(e => [sourceTitle(e), e.wiki_source_changed ? '原文已变化，请重新核对' : relationLabel(e.wiki_relation),
        e.status && e.status !== 'active' ? '来源状态：' + supportLabel(e.status) : '',
        ...evidenceRows(e).map(row => row.join('：')), e.content].filter(Boolean).join('\n'))
    ].filter(Boolean).join('\n\n');
    try { await navigator.clipboard.writeText(text); setNotice('已复制结论与出处。'); }
    catch { setError('无法访问剪贴板，可选择原文后手动复制。'); }
  };

  const openAgentContentEvidence = (markerId: string) => {
    const normalizedId = String(markerId || '').trim();
    const claim = normalizedId.startsWith(WIKI_CLAIM_EVIDENCE_PREFIX)
      ? selectedClaims().find(
        (item) => item.claim_id === normalizedId.slice(WIKI_CLAIM_EVIDENCE_PREFIX.length),
      )
      : selectedClaims().find((item) => (item.evidence_ids || []).includes(normalizedId));
    if (claim) void openEvidence(claim);
  };

  const openProposalEvidence = async (claim: WikiClaim) => {
    const current = startEvidence();
    setEvidenceOpen(true);
    setEvidenceLoading(true);
    setEvidenceData(emptyEvidencePanelData(claim));
    try {
      const result = await getWikiEvidence(claim.evidence_ids || [], workspaceId(), sourceId(), claim);
      if (!current()) return;
      const links = evidenceLinksFor(claim);
      const linkById = new Map(links.map((link) => [link.evidence_id, link]));
      setEvidenceData({
        claim,
        links,
        requested_evidence_ids: result.requested_evidence_ids || result.evidence_ids || [],
        missing_evidence_ids: result.missing_evidence_ids || [],
        evidence_state: result.evidence_state || 'none',
        evidence: (result.evidence || []).map((record) => ({
          ...record,
          wiki_relation: linkById.get(String(record.evidence_id || ''))?.relation || 'supports',
        })),
      });
    } catch (e) {
      if (current()) setEvidenceError('原始证据暂时无法读取，请关闭后重试。');
    } finally {
      if (current()) setEvidenceLoading(false);
    }
  };

  const externalClaimChange = (change: { after?: WikiClaim; before?: WikiClaim }) => (
    Boolean((change.after || change.before)?.scope?.source_kind)
  );

  const selectProposal = async (proposal: Pick<WikiProposal, 'proposal_id'>,
    focus?: { fromReceipt: true } | { pageId: string }) => {
    setReviewData(undefined);setReviewDraftStatus('');setRisk('');
    const current = proposalReads.begin();
    setSelectedProposal(null);
    setError('');
    setReviewComment('');
    setRejectReason('');
    setRegenerationInstructions('');
    try {
      const detail = await getWikiProposal(proposal.proposal_id, workspaceId(), sourceId());
      if (!current()) return;
      if (focus && detail.status !== 'pending_review') {
        setNotice('该提案已处理，请查看当前待审核列表或审核历史。');
        await refreshQueue();
        return;
      }
      // Closing the previous view flushes its debounced selection. Reopening
      // it immediately must not restore an older copy of the user's picks.
      await saveQueue;
      if (!current()) return;
      const data = isReadOnly() ? undefined : await reviewAction(detail,workspaceId(),'read');
      if (!current()) return;
      setSelectedProposal(detail);
      setShowIndex(false);setReviewQuery(''); setReviewType(''); setReviewGroup(''); moveDirectory(0);
      const reviewOperations = detail.review_model?.operations || [];
      setSelectedChangeIds(new Set(['paper_extraction', 'conversation_correction'].includes(detail.trigger_kind) ? [] :
        reviewOperations.flatMap(item => item.claim_changes
          .filter(change => change.after?.origin !== 'configured_entity_extraction'
            && !measurementBlocked(change) && !externalClaimChange(change))
          .map(change => change.change_id)),
      ));
      setSelectedPageFields(new Set(
        reviewOperations
          .filter((item) => !item.is_new && item.page_fields_changed)
          .map((item) => item.operation_index),
      ));
      setSelectedOperations(new Set(reviewOperations
        .filter(item => detail.operations?.[item.operation_index]?.page?.origin !== 'configured_entity_extraction')
        .map(item => item.operation_index)));
      if(detail.trigger_kind==='paper_ingest'){
        setSelectedOperations(new Set<number>());setSelectedPageFields(new Set<number>());setSelectedChangeIds(new Set<string>());
      }
      if (data) {
        setPolicy(data.policy);
        const d = data.draft;
        if (d?.hash===detail.proposal_hash && d.selection?.operations) {
          const ops=d.selection.operations;
          const unavailable = new Set(reviewOperations.flatMap(o => o.claim_changes.filter(measurementBlocked).map(c=>c.change_id)));
          setSelectedChangeIds(new Set(ops.flatMap(o=>o.accepted_claim_change_ids).filter(id => !unavailable.has(id))));
          setSelectedPageFields(new Set(ops.filter(o=>o.include_page_fields).map(o=>o.operation_index)));
          setSelectedOperations(new Set(ops.filter(o=>o.include_operation && !onlyBlocked(reviewOperations[o.operation_index])).map(o=>o.operation_index)));
          setReviewGroup(d.group||'');setReviewComment(d.comment);setRejectReason(d.reason);setReviewQuery(d.query);setReviewType(d.type);
          setRisk(d.risk);setActiveEntry(d.entry);setDirectorySize(d.size);setDirectoryPage(d.page);
          setClaimSize(d.claimSize);setClaimPage(d.claimPage);setReviewDraftStatus('已恢复审核草稿');
        }
        // A page shortcut takes precedence over a saved filter or cursor.
        // Keep the draft's actual selections, notes and page sizes intact.
        if (focus && 'pageId' in focus) {
          const index = reviewOperations.findIndex(op => op.page_id === focus.pageId);
          if (index >= 0) {
            setReviewGroup(''); setRisk(''); setReviewType(''); setReviewQuery('');
            setDirectoryPage(Math.floor(index / directorySize()));
            setActiveEntry(index); setClaimPage(0);
          }
        }
        setReviewData(data);
      }
    } catch (e) {
      if (current()) setError(e instanceof Error ? e.message : '加载审核详情失败');
    }
  };

  const stageExtraction = async (form: HTMLFormElement) => {
    if (importingExtraction() || isReadOnly()) return;
    const inputs = new FormData(form);
    const extraction = inputs.get('extraction');
    const pdf = inputs.get('pdf');
    if (!(extraction instanceof File) || !(pdf instanceof File) || !extraction.size || !pdf.size) return;
    const scope = detailScope();
    setImportingExtraction(true);
    setNotice('');
    setError('');
    try {
      const result = await importExtraction(workspaceId(), extraction, pdf);
      if (scope !== detailScope()) return;
      form.reset();
      await loadProposals();
      if (scope !== detailScope()) return;
      if (result.status === 'pending_review') {
        await selectProposal(result);
        setNotice(`已生成待审 Proposal，包含 ${result.measurements} 条测量。`);
      } else {
        setNotice(`这份抽取结果已有审核记录（${statusLabel(result.status)}）。`);
      }
    } catch (e) {
      if (scope === detailScope()) setError(e instanceof Error ? e.message : '无法导入论文抽取结果');
    } finally {
      setImportingExtraction(false);
    }
  };

  const reviewOperation = (operationIndex: number) => (
    selectedProposal()?.review_model?.operations.find((item) => item.operation_index === operationIndex)
  );

  const toggleSetValue = (
    setter: (value: Set<any> | ((previous: Set<any>) => Set<any>)) => void,
    value: string | number,
    checked: boolean,
  ) => {
    setter((previous: Set<any>) => {
      const next = new Set(previous);
      if (checked) next.add(value);
      else next.delete(value);
      return next;
    });
  };

  const onlyBlocked = (op?: ReturnType<typeof reviewOperation>) =>
    !!op?.is_new && op.claim_changes.length > 0 && op.claim_changes.every(measurementBlocked);
  const selectableRows = (index: number) => reviewRows(index).filter(c => !measurementBlocked(c));
  const toggleReviewOperation = (operationIndex: number, checked: boolean, clearAll=false) => {
    if (checked && onlyBlocked(reviewOperation(operationIndex))) return;
    if(risk() && !clearAll){
      const ids=new Set(selectedChangeIds());
      for(const c of selectableRows(operationIndex)) checked ? ids.add(c.change_id) : ids.delete(c.change_id);
      setSelectedChangeIds(ids);
      const item=reviewOperation(operationIndex);
      if(item?.is_new)toggleSetValue(setSelectedOperations,operationIndex,item.claim_changes.some(c=>ids.has(c.change_id)));
      return;
    }
    toggleSetValue(setSelectedOperations, operationIndex, checked);
    const review = reviewOperation(operationIndex);
    if (!review) return;
    if (!review.is_new && review.page_fields_changed && review.type === 'upsert_page')
      toggleSetValue(setSelectedPageFields, operationIndex, checked);
    setSelectedChangeIds((previous) => {
      const next = new Set(previous);
      for (const change of review.claim_changes) {
        if (checked && !measurementBlocked(change)) next.add(change.change_id);
        else next.delete(change.change_id);
      }
      return next;
    });
  };

  const currentReviewSelection = (): WikiReviewSelection => ({
    operations: (selectedProposal()?.review_model?.operations || []).map((item) => ({
      operation_index: item.operation_index,
      include_operation: selectedOperations().has(item.operation_index),
      include_page_fields: selectedPageFields().has(item.operation_index),
      accepted_claim_change_ids: item.claim_changes.filter(change => !measurementBlocked(change))
        .map((change) => change.change_id)
        .filter((changeId) => selectedChangeIds().has(changeId)),
    })),
  });

  let saveQueue = Promise.resolve();
  createEffect(()=>{
    const p=selectedProposal(), workspace=workspaceId();
    if (!p || !reviewData() || isReadOnly() || p.status!=='pending_review') return;
    const draft={selection:currentReviewSelection(),comment:reviewComment(),reason:rejectReason(),query:reviewQuery(),group:reviewGroup(),
      type:reviewType(),risk:risk(),entry:activeEntry(),page:directoryPage(),size:directorySize(),claimSize:claimSize(),claimPage:claimPage()};
    let sent=false;
    const persist=()=>{
      if(sent) return;
      sent=true;
      saveQueue=saveQueue.then(async()=>{
        await reviewAction(p,workspace,'save',{draft});
        if(selectedProposal()===p)setReviewDraftStatus('草稿已保存');
      }).catch(()=>{if(selectedProposal()===p)setReviewDraftStatus('草稿保存失败，请重试');});
    };
    const timer=window.setTimeout(persist,600);
    onCleanup(()=>{window.clearTimeout(timer);if(selectedProposal()!==p && workspace===workspaceId())persist();});
  });
  const handleReview=async(action:string, args:Record<string,unknown>={})=>{
    const p=selectedProposal();
    if(!p||isReadOnly()) return;
    if(action==='save'&&policy().mode==='auto'&&!await confirmAction(
      '授权所选类型的低风险新条目，并允许核验时快速归属原文唯一匹配的测量？' +
      (policy().auto_files?'你还允许 Agent 在明确要求写入 Wiki 时，自动追加符合条件的文件结论。':''))) return;
    if(p!==selectedProposal())return;
    try {
      setSaving(true);
      await reviewAction(p,workspaceId(),action,args);
      if(p!==selectedProposal())return;
      if(action==='save')setReviewData(await reviewAction(p,workspaceId(),'read'));
      await loadJobs();
    }catch(e){setError(e instanceof Error?e.message:'审核操作失败');}finally{setSaving(false);}
  };
  createEffect(()=>{
    const p=selectedProposal();
    const job=jobs().find(j=>j.job_type==='wiki_review'&&j.payload.proposal_id===p?.proposal_id);
    if(!p||!job||!reviewData()||isReadOnly()||job.status!=='completed'||reviewData()?.review?.job_id===job.job_id)return;
    void reviewAction(p,workspaceId(),'read').then(data=>{
      if(p===selectedProposal() && data.review?.job_id===job.job_id){setReviewData(data);setClaimPage(0);}
    }).catch(()=>setError('请重新打开提案以加载审核结果'));
  });

  const selectedReview = createMemo(() => {
    let created = 0, actions = 0;
    for (const item of selectedProposal()?.review_model?.operations || []) {
      if (!selectedOperations().has(item.operation_index)) continue;
      if (item.type !== 'upsert_page') actions++;
      else if (item.is_new) created++;
    }
    const changes = selectedChangeIds().size;
    const fields = selectedPageFields().size;
    const label = [
      created && `新建 ${created} 页`, fields && `更新 ${fields} 页属性`,
      actions && `${actions} 项页面操作`, changes && `${changes} 条结论变更`,
    ].filter(Boolean).join(' · ');
    return { count:created + actions + changes + fields, label };
  });
  const selectedReviewCount = () => selectedReview().count;

  const reviseMeasurement = async (args: Record<string, unknown>) => {
    const p = selectedProposal(), scope = detailScope();
    if (!p || isReadOnly() || saving() || reviewRunning()) return;
    try {
      setSaving(true);
      const result = await reviewAction<{proposal_id:string}>(p,workspaceId(),'measurements',args);
      if (scope !== detailScope() || selectedProposal() !== p) return;
      await loadProposals();
      if (scope !== detailScope()) return;
      if (selectedProposal() === p) await selectProposal(result);
      if (selectedProposal()?.proposal_id === result.proposal_id) setNotice('测量已更新，请审核新版提案。尚未发布。');
    } finally { setSaving(false); }
  };

  const approveProposal = async () => {
    if (isReadOnly()) return;
    const proposal = selectedProposal();
    if (!proposal) return;
    const scope = detailScope();
    if (selectedReviewCount() <= 0) {
      setError('请至少勾选一项页面或结论修改');
      return;
    }
    if (!await confirmAction(`确认应用：${selectedReview().label}？未勾选内容不会写入正式页面。`)) return;
    if (scope !== detailScope() || selectedProposal()?.proposal_id !== proposal.proposal_id) return;
    setSaving(true);
    setError('');
    try {
      const applied = await approveWikiProposal(
        proposal,
        workspaceId(),
        reviewComment(),
        currentReviewSelection(),
        proposalLinks()?.id === proposal.proposal_id ? proposalLinks()?.links : undefined,
        proposal.trigger_kind === 'paper_ingest',
      );
      if (scope !== detailScope()) return;
      setNotice(applied.remaining_proposal_id ? '已应用所选修改，未选内容保留待审。' : '已应用选中的修改。');
      await Promise.all([loadStats(), loadPages(false), loadProposals()]);
      if (selectedProposal()?.proposal_id === proposal.proposal_id) setSelectedProposal(null);
      if (scope === detailScope() && !selectedProposal() && applied.remaining_proposal_id)
        await selectProposal({proposal_id: applied.remaining_proposal_id});
    } catch (e) {
      setError(e instanceof Error ? e.message : '批准并应用失败');
    } finally {
      setSaving(false);
    }
  };

  const canRewrite = (p: WikiProposal) => stats().features?.regeneration_enabled &&
    !['conversation_correction','paper_extraction','entity_background'].includes(p.trigger_kind) &&
    !p.operations?.some(op => op.page?.claims?.some(c => c.origin === 'configured_entity_extraction'));
  const supplement=(subset:string,change_id?:string)=>{
    const p=selectedProposal();
    if(p)void controlCompile({proposal_id:p.proposal_id,hash:p.proposal_hash,subset,change_id,operation_index:currentEntry()?.i});
  };
  const controlCompile = async (target: Parameters<typeof controlWikiCompile>[1]) => {
    if (saving() || isReadOnly()) return;
    const id = workspaceId();
    if (!await confirmAction('cancel' in target ? '停止本次抽取？已入库的论文会保留。' : 'subset' in target ?
      '只对所选来源片段重新抽取？可能包含同段其他实体。结果单独待审，不覆盖原提案。' : '按当前规则重新调用模型抽取？结果需重新审核，不会删除原提案。')) return;
    if (id !== workspaceId() || isReadOnly()) return;
    setSaving(true);
    try {
      await controlWikiCompile(id, target);
      await loadJobs();
    } catch (e) { setError(e instanceof Error ? e.message : '操作失败，请刷新任务状态'); }
    finally { setSaving(false); }
  };

  const regenerateProposal = async () => {
    if (isReadOnly()) return;
    const proposal = selectedProposal();
    if (!proposal) return;
    if (!await confirmAction('根据现有证据和审核意见重新生成修改建议？新建议生成成功后才会替代原建议。')) return;
    setSaving(true);
    setError('');
    try {
      await regenerateWikiProposal(
        proposal,
        regenerationInstructions().trim(),
        workspaceId(),
      );
      setNotice('已提交重新生成任务。完成后请审核新的修改建议。');
      await Promise.all([loadJobs(), loadStats()]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '提交 LLM 重新生成失败');
    } finally {
      setSaving(false);
    }
  };

  const rejectProposal = async () => {
    if (isReadOnly()) return;
    const proposal = selectedProposal();
    if (!proposal || !rejectReason().trim()) {
      setError('请填写驳回原因');
      return;
    }
    setSaving(true);
    try {
      await rejectWikiProposal(proposal, rejectReason().trim(), workspaceId());
      const page = selectedPage();
      if (page?.pending_changes?.some(item => item.proposal_id === proposal.proposal_id)) {
        setSelectedPage({ ...page, pending_changes: page.pending_changes.filter(item => item.proposal_id !== proposal.proposal_id) });
      }
      setNotice('修改建议已驳回，正式 Wiki 页面没有变化。');
      setSelectedProposal(null);
      await Promise.all([loadStats(), loadProposals()]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '驳回失败');
    } finally {
      setSaving(false);
    }
  };

  const fileProposalSummary = (proposal: WikiProposal | null) => {
    if (!proposal) return undefined;
    for (const operation of proposal.operations || []) {
      for (const claim of operation.page?.claims || []) {
        if (claim.scope?.source_kind !== 'file') continue;
        const external = claim.scope?.external_source as Record<string, unknown> | undefined;
        return {
          statement: claim.statement,
          sourceTitle: String(external?.title || '本地文件'),
          sourceLocator: String(external?.range || external?.locator || ''),
          reason: proposal.validation?.warnings?.[0] || '需要你确认',
        };
      }
    }
    return undefined;
  };

  const approveFileProposal = async (proposal: WikiProposal) => {
    if (isReadOnly() || saving()) return;
    const review = proposal.review_model?.operations || [];
    const fileChanges = new Set(review.flatMap(operation => operation.claim_changes
      .filter(change => change.after?.scope?.source_kind === 'file')
      .map(change => change.change_id)));
    if (!fileChanges.size) {
      setError('这条建议里没有可写入的文件结论。');
      return;
    }
    const selection: WikiReviewSelection = {
      operations: review.map(operation => ({
        operation_index: operation.operation_index,
        include_operation: true,
        include_page_fields: false,
        accepted_claim_change_ids: operation.claim_changes
          .filter(change => fileChanges.has(change.change_id))
          .map(change => change.change_id),
      })),
    };
    setSaving(true);
    setError('');
    try {
      await approveWikiProposal(proposal, workspaceId(), '文件来源确认', selection);
      setSelectedProposal(null);
      await Promise.all([loadStats(), loadProposals(), loadPages(), loadAutoUpdates()]);
      setNotice('已写入 Wiki。');
    } catch (e) {
      setError(e instanceof Error ? e.message : '写入失败');
    } finally {
      setSaving(false);
    }
  };

  const ignoreFileProposal = async (proposal: WikiProposal) => {
    if (isReadOnly() || saving()) return;
    setSaving(true);
    setError('');
    try {
      await rejectWikiProposal(proposal, '忽略文件来源建议', workspaceId());
      setSelectedProposal(null);
      await Promise.all([loadStats(), loadProposals(), loadAutoUpdates()]);
      setNotice('已忽略这条建议。');
    } catch (e) {
      setError(e instanceof Error ? e.message : '忽略失败');
    } finally {
      setSaving(false);
    }
  };

  const showCenter = (check = false) => {
    if (!isReadOnly()) openEvidenceLibrary({workspace:workspaceId(), check, origin:'wiki'});
  };
  const openReference = async (pageId: string, claimId?: string) => {
    setViewMode('pages');
    setReadingTrail([]);
    if (!await selectPage(pageId) || viewMode() !== 'pages') return;
    const claim = selectedClaims().find(c=>c.claim_id===claimId);
    if (claim) await openEvidence(claim);
  };

  const openShare = (target?: { type: WikiShareGrant['target_type']; id: string; label?: string }) => {
    if (isReadOnly()) return;
    setShareTarget(target || null);
    setShareOpen(true);
  };

  const openWikiChat = (prompt?: string) => {
    const text = String(prompt || agentPrompt() || '').trim();
    if (!text) return;
    const page = !prompt && viewMode() === 'pages' ? selectedPage() : null;
    window.dispatchEvent(new CustomEvent('tcode-use-wiki-in-chat', {
      detail: {
        text,
        page_id: String(page?.page_id || '').trim(),
        source_id: sourceId(),
        title: String(page?.title || 'Wiki 页面').trim(),
        page_type: String(page?.page_type || '').trim(),
        status: String(page?.status || '').trim(),
        revision: Number(page?.revision || 0),
        access: isReadOnly() ? 'shared_read_only' : 'owner',
      },
    }));
    setAgentPrompt('');
    setPromptingPage('');
  };

  const [searching, setSearching] = createSignal(false);
  const [opening, setOpening] = createSignal(false);
  let searchToken = 0;
  const searchDirectory = async () => {
    const token = ++searchToken, scope = detailScope();
    setSearching(true);
    setError('');
    try {
      await loadPages(false);
      if (token === searchToken && scope === detailScope() && directoryScroll) directoryScroll.scrollTop = 0;
    } catch (error) {
      if (token === searchToken && scope === detailScope()) setError(error instanceof Error ? error.message : '搜索失败，请重试。');
    } finally {
      if (token === searchToken) setSearching(false);
    }
  };
  const toggleQuestion = () => setPromptingPage(current =>
    current ? '' : (viewMode() === 'pages' && selectedPage()?.page_id) || 'wiki');
  createEffect(on(() => [workspaceId(), sourceId(), viewMode(), selectedPage()?.page_id] as const, () => {
    setPromptingPage('');
    setAgentPrompt('');
  }, {defer:true}));
  const toggleOriginal = () => {
    const scroll = originalScroll();
    stopRestoring?.();
    setOriginalScroll(scroll == null ? readingScroll?.scrollTop || 0 : undefined);
    setLinkEdit(undefined);
    if (readingScroll) {
      readingScroll.scrollTop = scroll ?? 0;
      readingScroll.focus({ preventScroll: true });
    }
  };
  const resultPattern = createMemo(() => {
    const query = resultQuery();
    return query ? new RegExp('(' + query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'iu') : null;
  });
  const snippet = (text: string) => {
    const pattern = resultPattern();
    return pattern ? text.split(pattern).map((part, i) => i % 2 ? <mark>{part}</mark> : part) : text;
  };
  const match = createMemo(() => wikiMatcher(selectedPage()));
  const leadMatch = createMemo(() => wikiLeadMatcher(selectedPage()));
  const introClaims = createMemo(() => primaryClaims().filter(claim =>
    claim.scope?.entity_section === '简介' && claim.scope?.source_kind !== 'model_knowledge'));
  const firstMention = createMemo(() => {
    const page = selectedPage();
    if (!page) return;
    const mentionsName = (text: string) => leadMatch()(text).some(part => part.target?.page_id === page.page_id);
    if (mentionsName(page.summary || '')) return;
    // Fields and background notes are not part of the article introduction.
    for (const group of [introClaims(), profileClaims()]) {
      const claim = group.find(item => item.scope?.entity_section && item.evidence_ids?.length && mentionsName(item.statement));
      if (claim) return claim;
    }
    return readingClaims().find(item => mentionsName(item.statement));
  });
  const statement = (claim: WikiClaim) => prose(claim.statement, claim === firstMention());
  const prose = (text: string, lead = false) => <For each={(lead ? leadMatch() : match())(text)}>{part =>
    part.target?.page_id && part.target.page_id === selectedPage()?.page_id ? <strong>{part.text}</strong> : (
    <Show when={part.target} fallback={part.text}>{target =>
      <button type="button" role="link" data-wiki-page={target().page_id} title={target().title}
        onClick={event => void followWikiLink(target().page_id, event.currentTarget)}>{part.text}</button>
    }</Show>
  )}</For>;
  const jumpTo = (anchor: string, label = '') => {
    const section = anchor ? readingScroll?.querySelector<HTMLElement>('#' + anchor) :
      Array.from(readingScroll?.querySelectorAll<HTMLElement>('[data-wiki-section]') || [])
        .find(el=>el.dataset.wikiSection === label);
    if (!section) return;
    if (section instanceof HTMLDetailsElement) section.open = true;
    section.scrollIntoView({block:'start'});
    section.tabIndex = -1;
    section.focus({preventScroll:true});
  };
  const focusWiki = (detail:ResearchFocus) => {
    setFromEvidence(detail.origin==='evidence');
    setReviewClaim(detail.reviewClaim||'');
    setReturnPage(detail.verify && detail.origin==='wiki'?selectedPage()?.page_id||'':'');
    if (detail.verify) { setViewMode('verify'); return; }
    if (detail.proposalId) {
      setViewMode('review');
      setLoading(true);
      void selectProposal({proposal_id:detail.proposalId}, detail.review ? {fromReceipt:true} : undefined)
        .finally(()=>setLoading(false));
    } else if (detail.review) {
      setViewMode('review');
      setSelectedProposal(null);
      void refreshQueue();
    } else if (detail.pageId) {
      void openReference(detail.pageId,detail.claimId);
    }
  };
  createEffect(on(() => [props.focusRequest,isActive(),readyScope(),scopeKey()] as const, ([req,active,ready,key]) => {
    if (props.library || !active || !req) return;
    if (req.workspace && req.workspace!==workspaceId()) { props.onFocused?.(); return; }
    if (req.restore) { props.onFocused?.(); return; }
    if (sourceId()) { setSourceId(''); return; }
    if (key !== ready) return;
    props.onFocused?.();
    focusWiki(req);
  }));
  onMount(() => {
    if (props.library) return;
    const sourcesChanged = (event: Event) => {
      if ((event as CustomEvent).detail?.workspace!==workspaceId() || sourceId()) return;
      setSourceRevision(v=>v+1);
      const id=selectedPage()?.page_id;
      if(id && !editing()) void selectPage(id);
    };
    window.addEventListener('tcode-evidence-sources-changed', sourcesChanged);
    // An already open review tab has no poller until it knows a job exists.
    const wikiProgress = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (!isActive() || isReadOnly() || detail?.workspace !== workspaceId()) return;
      if (detail.settled) void Promise.all([loadStats(), refreshQueue()]).catch(()=>{});
      else if (!activeJobs()) void loadJobs().catch(()=>{});
    };
    window.addEventListener('tcode-wiki-progress', wikiProgress);
    onCleanup(()=>window.removeEventListener('tcode-wiki-progress', wikiProgress));
    onCleanup(()=>window.removeEventListener('tcode-evidence-sources-changed', sourcesChanged));
    const focusPaperWiki = (event: Event) => focusWiki((event as CustomEvent<ResearchFocus>).detail || {});
    const refreshWiki = (event: Event) => {
      const detail = (event as CustomEvent<{ workspaceId?: string }>).detail || {};
      if (String(detail.workspaceId || '').trim() && String(detail.workspaceId || '').trim() !== workspaceId()) return;
      void refreshAll();
    };
    window.addEventListener('tcode-focus-paper-wiki', focusPaperWiki as EventListener);
    window.addEventListener('tcode-wiki-changed', refreshWiki as EventListener);
    onCleanup(() => {
      window.removeEventListener('tcode-focus-paper-wiki', focusPaperWiki as EventListener);
      window.removeEventListener('tcode-wiki-changed', refreshWiki as EventListener);
    });
  });

  const WikiEvidenceDetails = () => (
    <Show when={!evidenceError()} fallback={<p class="p-4 text-sm" role="alert">{evidenceError()}</p>}><Show when={!evidenceLoading()} fallback={<div class="p-8 text-center text-sm text-[#8b949e]">正在加载论文证据…</div>}>
      <Show when={evidenceData().claim}><button type="button" class="mt-3 rounded border px-3 py-1 text-xs" onClick={() => void copyEvidence()}>复制结论与出处</button></Show>
      <Show when={evidenceData().missing_evidence_ids.length}>
        <div class="wiki-source-recovery">
          <p>有 {evidenceData().missing_evidence_ids.length} 条引用当前不可读。</p>
          <Show when={!isReadOnly() && selectedClaims().some(claim => claim.claim_id === evidenceData().claim?.claim_id) && (evidenceData().claim?.scope?.source_fact_id || evidenceData().claim?.scope?.source_chunk_id || evidenceProvenance().length)}>
            <button type="button" class="wiki-inline-link" disabled={repairingEvidence()} onClick={() => void repairSource()}>
              {repairingEvidence() ? '正在同步来源…' : '按原定位同步这条来源'}
            </button>
          </Show>
          <details><summary>查看引用定位</summary>
            <p>{String(evidenceData().claim?.scope?.source_doc_id || '无论文编号')}</p>
            <For each={evidenceData().missing_evidence_ids}>{id => <code>{id}</code>}</For>
            <Show when={evidenceData().claim?.scope?.source_quote}><WikiEvidenceExcerpt content={String(evidenceData().claim?.scope?.source_quote)} /></Show>
            <For each={evidenceProvenance()}>{location => (
              <p>第 {location.page} 页 · {wikiLocator(location.locator)}</p>
            )}</For>
          </details>
        </div>
      </Show>
      <p role="status" class="mt-2 text-sm">{evidenceRepairMessage()}</p>
      <Show when={evidenceData().evidence.length > 0} fallback={
        <Show
          when={evidenceData().requested_evidence_ids.length > 0}
          fallback={<div class="mt-4 rounded-xl border border-[#f1a02b]/25 bg-[#f1a02b]/8 p-4 text-sm leading-6 text-[#ffc176]">该结论没有关联论文 Evidence，应视为用户笔记或未验证内容。</div>}
        >
          <p class="mt-2 text-sm">当前无法读取原文证据，请查看引用定位。</p>
        </Show>
      }>
        <div class="mt-4 space-y-3">
          <For each={evidenceData().evidence}>
            {(evidence) => (
              <article class="wk-source-record">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="rounded-full border border-[#3e484f] px-2 py-0.5 text-[9px] text-[#9faeb7]">{evidenceKindLabel(evidence.kind)}</span>
                  <Show when={evidence.wiki_relation && !evidence.wiki_source_changed && evidence.status==='active'}>
                    <span class="we-tag">{relationLabel(evidence.wiki_relation)}</span>
                  </Show>
                  <Show when={evidence.status && evidence.status !== 'active'}><strong class="we-warning">{evidenceStates[evidence.status]} · 仅供追溯</strong></Show>
                  <Show when={evidence.wiki_source_changed}><strong class="we-warning">原文已变化 · 请重新核对</strong></Show>
                </div>
                <h3>{sourceTitle(evidence)}</h3>
                <Show when={evidence.wiki_anchor?.issue}>{issue=>
                  <p class="we-warning">{issueLabels[String(issue())] || '请核对原文定位'}</p>
                }</Show>
                <Show when={evidence.wiki_anchor?.row?.length}>
                  <div class="we-cell-wrap"><table aria-label="原表定位">
                    <thead><tr><For each={evidence.wiki_anchor.headers as string[]}>{header=><th scope="col">{header}</th>}</For></tr></thead>
                    <tbody><tr><For each={evidence.wiki_anchor.row as string[]}>{(cell,i)=>
                      <td><Show when={evidence.wiki_anchor.column_index===i()+1} fallback={cell}><mark>{cell}</mark></Show></td>
                    }</For></tr></tbody>
                  </table></div>
                </Show>
                <Show when={evidenceRows(evidence).length > 0}>
                  <dl>
                    <For each={evidenceRows(evidence)}>{(row) => (
                      <>
                        <dt>{row[0]}</dt>
                        <dd>{row[1]}</dd>
                      </>
                    )}</For>
                  </dl>
                </Show>
                <Show when={evidence.source_type === 'web' && /^https?:\/\//i.test(String(evidence.source_id || ''))}>
                  <a class="wiki-inline-link mt-3 inline-block text-xs" href={String(evidence.source_id)} target="_blank" rel="noreferrer noopener">打开来源网页</a>
                </Show>
                <Show when={evidence.source_type === 'conversation'}>
                  <p class="mt-3 text-[11px] text-[#9faeb7]">这条来源来自当前用户明确确认的对话内容，不是论文证据。</p>
                </Show>
                <div class="we-line">
                <Show when={!isReadOnly() && evidence.evidence_id}>
                  <EvidenceBookmark workspace={workspaceId()} id={evidence.evidence_id} origin={props.library?undefined:'wiki'}/>
                </Show>
                <Show when={evidencePdf(evidence)}>{pdf =>
                  <button type="button" class="wiki-inline-link"
                    onClick={() => openPdfPreview(pdf())}>
                    打开原文 PDF{pdf().pageNumber ? ` 第 ${pdf().pageNumber} 页` :
                      pdf().pageRange ? ` 第 ${pdf().pageRange!.join('–')} 页` : ''}
                  </button>
                }</Show>
                </div>
                <h4>{evidence.metadata?.extraction_source ? '抽取摘录（请对照原文）' : '原文摘录'}</h4>
                <WikiEvidenceExcerpt content={String(evidence.metadata?.paper_chunk?.text || evidence.content || '')} quote={paperSource(evidence, evidenceData().claim).quote} />
                <Show when={(evidence.images || []).length > 0}>
                  <details class="wk-source-figures" open>
                    <summary>来源图片（{evidence.images.length}）</summary>
                    <div class="mt-2 space-y-2">
                      <For each={evidence.images || []}>{(image: any) => (
                        <figure class="overflow-hidden rounded-lg border border-[#252c31] bg-[#0b1014]">
                          <ZoomableImage src={evidenceImageUrl(evidence, image)} alt={readableSourceLabel(image.label || image.name, '来源图片')} downloadName={String(image.name || '') || undefined} class="max-h-[520px] w-full object-contain" loading="lazy" />
                          <figcaption class="border-t border-[#252c31] px-3 py-2 text-[11px] text-[#8b949e]">{readableSourceLabel(image.label || image.name, '来源图片')}</figcaption>
                        </figure>
                      )}</For>
                    </div>
                  </details>
                </Show>
              </article>
            )}
          </For>
        </div>
      </Show>
    </Show></Show>
  );

  return (
    <div class="paper-wiki-workspace flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[#0f1418]/92 text-[#dee3e8]" data-wiki-size={fontSize()}>
      <Show when={!props.library}>
      <header class="wk-mast">
        <h1 class="sr-only">研究 Wiki</h1>
        <nav class="wiki-view-tabs elastic-tabs" aria-label="研究 Wiki">
          <TabIndicator active={viewMode()} />
          <button data-active={viewMode()==='pages'} aria-current={viewMode()==='pages'?'page':undefined} onClick={()=>setViewMode('pages')}>知识条目</button>
          <button data-active={viewMode()==='review'} aria-current={viewMode()==='review'?'page':undefined} onClick={()=>{setViewMode('review');void refreshQueue();}}>待审核<Show when={reviewProposals().length}> <span>{reviewProposals().length}</span></Show></button>
          <Show when={!isReadOnly() && viewMode()!=='types'}>
            <button data-active={viewMode()==='verify'} aria-current={viewMode()==='verify'?'page':undefined}
              onClick={()=>{setReviewClaim('');setReturnPage('');setViewMode('verify');}}>测量核验</button>
          </Show>
          <Show when={viewMode()==='types'}><button data-active="true" aria-current="page">实体类型</button></Show>
        </nav>
        <Show when={sharedSources().length || isReadOnly()}><div class="wk-source">
          <Show when={isReadOnly()}><span>共享只读</span></Show>
          <select aria-label="知识来源" title={selectedSource() ? `来自 ${selectedSource()!.owner.name || selectedSource()!.owner.email || '共享来源'}，授权范围 ${selectedSource()!.page_ids.length} 页 + ${selectedSource()!.page_types.length} 类` : '知识来源'} value={sourceId()} onChange={(event) => { setSourceId(event.currentTarget.value); setSelectedPage(null); setSelectedProposal(null); setEditing(false); setViewMode('pages'); }}>
            <option value="">我的 Wiki · {workspaceId() || 'default'}</option>
            <For each={sharedSources()}>{(source) => <option value={source.source_id}>共享 · {source.owner.name || source.owner.email || '共享来源'} / {source.workspace_id}</option>}</For>
          </select>
        </div></Show>
        <Show when={viewMode()==='pages'}>
        <WikiMenu label="字号">
          <For each={Object.entries(readingSizes)}>{([value, label]) =>
            <button type="button" class="wk-font-choice" aria-pressed={fontSize() === value}
              onClick={() => { setFontSize(value as ReadingSize); saveSize(value as ReadingSize); }}>
              {label}
            </button>
          }</For>
        </WikiMenu>
        </Show>
        <WikiMenu label="更多操作" compact>
          <small>工作区 · {workspaceId() || 'default'}</small>
          <Show when={!isReadOnly()}>
            <button onClick={() => { setFileSourceStatement(''); setFileSourceOpen(true); }}>添加资料</button>
            <button onClick={() => openShare()}>共享管理</button>
            <button onClick={() => setViewMode('types')}>实体类型管理</button>
            <button onClick={() => showCenter()}>打开证据库</button>
          </Show>
          <button onClick={toggleQuestion}>{viewMode()==='pages' && selectedPage() ? '询问当前页' : '询问 Wiki'}</button>
          <button onClick={() => openWikiChat('当前 Workspace 有几个 Wiki 页面？分别有哪些实体类型？')}>统计 Wiki</button>
          <hr/>
          <Show when={!isReadOnly()}>
            <button onClick={() => showCenter(true)}>检查 Wiki</button>
            <Show when={stats().features?.markdown_sync_enabled}><button disabled={markdownSyncing()} onClick={() => void syncMarkdown(false)}>{markdownSyncing() ? '校验中…' : '校验 Markdown'}</button></Show>
            <Show when={stats().features?.vector_search_enabled}><button disabled={loading()} onClick={() => void rebuildVectorIndex()}>重建向量</button></Show>
          </Show>
          <button disabled={loading()} onClick={() => void refreshAll()}>{loading() ? '刷新中…' : '刷新'}</button>
          <small>{stats().active_page_count} 页 · {stats().claim_count} 条结论
            <Show when={stats().features?.vector_search_enabled}><br/>向量 {vectorLabel()}</Show>
            <Show when={searchMode()}><br/>检索 {searchMode()}</Show>
            <Show when={stats().active_job_count > 0}><br/>后台任务 {stats().active_job_count}</Show>
          </small>
        </WikiMenu>
        <Show when={promptingPage()}><form class="wk-question" onSubmit={e=>{e.preventDefault(); openWikiChat();}}>
          <input ref={el=>queueMicrotask(()=>el.focus())} aria-label="自然语言操作 Wiki" value={agentPrompt()}
            onInput={e=>setAgentPrompt(e.currentTarget.value)} onKeyDown={e=>{if(e.key==='Escape'&&!e.isComposing)setPromptingPage('');}}
            placeholder={viewMode()==='pages' && selectedPage() ? `询问或操作「${selectedPage()!.title}」` : '例如：当前有几个 Wiki？'} />
          <button type="submit" class="wk-primary" disabled={!agentPrompt().trim()}>转到聊天</button>
          <button type="button" aria-label="关闭提问" class="wk-action" onClick={()=>setPromptingPage('')}>关闭</button>
        </form></Show>
      </header>
      <Show when={fromEvidence()}>
        <div class="wv-crumb"><button type="button" onClick={()=>openEvidenceLibrary({workspace:workspaceId(), restore:true})}>← 返回证据库</button>
          <span>/</span>{viewMode()==='verify'?'测量核验':selectedPage()?.title || '研究 Wiki'}
          <button aria-label="关闭返回提示" onClick={()=>setFromEvidence(false)}>×</button></div>
      </Show>
      </Show>
      <Show when={loading() || searching() || opening()}><div role="status" aria-label="正在读取 Wiki" class="wk-progress"/></Show>
      <Show when={error()}>
        <div role="alert" class="wk-notice"><span>{error()}</span><button onClick={()=>setError('')} aria-label="关闭错误提示">关闭</button></div>
      </Show>
      <Show when={notice()}>
        <div role="status" class="wk-notice"><span>{notice()}</span><button onClick={()=>setNotice('')} aria-label="关闭提示">关闭</button></div>
      </Show>
      <Show when={!stats().enabled}>
        <div class="m-6 rounded-2xl border border-[#f1a02b]/30 bg-[#f1a02b]/8 p-6 text-sm leading-6 text-[#ffc176]">
          当前配置未启用 Paper Wiki。请在 paper-research-workflow 配置中设置 <code>library_wiki_enabled=true</code>，然后重启 TCode Server。
        </div>
      </Show>
      <Show when={visibleJobs().length > 0}>
        <div class="wk-jobs" aria-label="Wiki 任务">
          <For each={visibleJobs()}>{(job) => (
            <div class="wk-job">
              <strong>{job.job_type === 'compile_document' ? '论文抽取' : job.job_type === 'wiki_review' ? 'Agent 审核' : job.job_type === 'wiki_evidence_sync' ? '证据同步' : job.job_type}</strong>
              <span role="status">{job.message || job.status}</span>
              <Show when={['running','queued'].includes(job.status)}>
                <progress aria-label="任务进度" value={job.progress} max={1} />
                <span>{Math.round(job.progress * 100)}%</span>
              </Show>
              <Show when={!isReadOnly() && job.job_type === 'compile_document'}>
                <Show when={['failed','cancelled'].includes(job.status)}>
                  <button class="wiki-inline-link min-h-11" disabled={saving()} onClick={() => void controlCompile({ job_id: job.job_id })}>重新抽取</button>
                </Show>
                <Show when={['running','queued'].includes(job.status) && job.progress < .95}>
                  <button class="wiki-inline-link min-h-11" disabled={saving()} onClick={() => void controlCompile({ cancel: job.job_id })}>取消抽取</button>
                </Show>
              </Show>
            </div>
          )}</For>
        </div>
      </Show>

      <Show when={stats().enabled && viewMode() === 'types' && !isReadOnly()}><WikiEntityTypes workspaceId={workspaceId()} onUpdated={() => { void refreshAll(); }} /></Show>
      <div ref={readingArea} class="wiki-workarea" hidden={!stats().enabled || viewMode() === 'types'}>
      <Show when={props.library && (workspaceId() || 'default')} keyed>{_workspace=>
        <WikiEvidenceCenter workspace={workspaceId()} check={false} active={isActive()}
          focus={props.focusRequest} onFocused={props.onFocused}
          onPage={(pageId,claimId)=>{openResearchWiki({pageId,claimId,workspace:workspaceId(),origin:'evidence'});}}
          activeJob={jobs().find(j=>j.job_type==='wiki_evidence_sync' && ['queued','running'].includes(j.status))}
          onQueued={()=>{void loadJobs().catch(()=>{});}}
          onCloseSource={()=>setSourceRevision(v=>v+1)}
          onSource={record=>{
            startEvidence(); setEvidenceLoading(false);
            setEvidenceData({...emptyEvidencePanelData(), evidence:[record], evidence_state:record.status==='active'?'complete':'inactive'});
            setEvidenceOpen(true);
          }}
          onChanged={()=>{
            setSelectedPage(null);setEvidenceOpen(false);setPdfPreview(undefined);
            window.dispatchEvent(new CustomEvent('tcode-evidence-sources-changed',{detail:{workspace:workspaceId()}}));
            void loadJobs().catch(()=>{});
          }}/>
      }</Show>
      <Show when={stats().enabled && viewMode()==='verify' && !isReadOnly() && JSON.stringify([workspaceId(),reviewClaim(),sourceRevision()])} keyed>{_workspace=>
        <WikiVerification workspace={workspaceId()} active={isActive()} drafts={drafts()}
          onReviewPending={reviewProposals().some(p=>['paper_ingest','paper_extraction'].includes(p.trigger_kind))
            ? ()=>{
              if (!['paper_ingest','paper_extraction'].includes(selectedProposal()?.trigger_kind || '')) setSelectedProposal(null);
              setViewMode('review'); void refreshQueue();
            } : undefined}
          focus={reviewClaim()} onAll={()=>setReviewClaim('')}
          onBack={returnPage()?()=>{void openReference(returnPage());setReturnPage('');setReviewClaim('');}:undefined}
          onEvidence={id=>void openEvidence(id)} onChanged={()=>{
          setSelectedPage(null); void Promise.all([loadStats(), loadProposals(),loadPages(false)]).catch(()=>{});
        }}/>
      }</Show>
      <Show when={stats().enabled && viewMode() === 'pages'}>
        <Show when={!isReadOnly() && autoUpdates().length > 0}>
          <details class="mx-3 mt-2 rounded-xl border border-[#38b46a]/20 bg-[#38b46a]/5 px-3 py-2 text-xs text-[#bdc8d1]">
            <summary class="cursor-pointer text-[#9ee6bb]">最近自动更新 {autoUpdates().length} 条</summary>
            <div class="mt-2 space-y-2">
              <For each={autoUpdates().slice(0, 5)}>{update => (
                <div class="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-[#2a3136] bg-[#11171b]/60 px-3 py-2">
                  <div class="min-w-0">
                    <div><span class="font-semibold">{update.page_title || 'Wiki 页面'}</span> · {update.statement}</div>
                    <div class="mt-0.5 text-[10px] text-[#8b949e]">{update.source_title}{update.source_locator ? ` · ${update.source_locator}` : ''}</div>
                  </div>
                  <Show when={update.can_undo}><button type="button" class="text-[#8ed5ff] hover:underline" disabled={saving()} onClick={() => void undoAutoUpdate(update)}>撤销</button></Show>
                </div>
              )}</For>
            </div>
          </details>
        </Show>
        <div class="paper-wiki-body flex min-h-0 flex-1 overflow-hidden" data-wiki-reader={Boolean(selectedPage())} data-directory-hidden={Boolean(selectedPage())} data-editing={editing()}>
          <aside id="wiki-page-directory" hidden={Boolean(selectedPage())} class="flex min-h-0 flex-1 flex-col bg-[#11171b]/88">
            <div class="wk-directory-head">
              <form class="wk-search" role="search" onSubmit={event=>{event.preventDefault();void searchDirectory();}}>
                <input type="search" aria-label="搜索 Wiki 条目" value={query()} onInput={e=>{setQuery(e.currentTarget.value);if(!query())void searchDirectory();}}
                  placeholder="搜索条目、别名或结论" />
                <button type="submit" disabled={searching()}>{searching()?'搜索中…':'搜索'}</button>
              </form>
              <div class="wk-filters">
                <select aria-label="实体类型" value={pageType()} onChange={event=>{setPageType(event.currentTarget.value);void searchDirectory();}}>
                  <option value="">全部类型</option>
                  <For each={pageTypes()}>{([type,count]) => <option value={type}>{typeLabel(type)} ({count})</option>}</For>
                </select>
                <select aria-label="页面状态筛选" value={pageStatusFilter()} onChange={event=>{setPageStatusFilter(event.currentTarget.value as PageStatusFilter);void searchDirectory();}}>
                  <option value="active">正常页面</option>
                  <option value="archived">仅归档</option>
                  <option value="all">全部页面</option>
                </select>
                <Show when={!isReadOnly() && pageType()}><button class="wk-action" onClick={()=>openShare({ type: 'entity_type', id: pageType(), label: typeLabel(pageType()) })}>共享此类型</button></Show>
                <span role="status">{filteredList() ? `已显示 ${pages().length} 页` : `${stats().active_page_count} 页 · ${stats().claim_count} 条结论`}</span>
              </div>
            </div>
            <div ref={directoryScroll} tabIndex={-1} class="wk-results tcode-scrollbar" aria-busy={searching() || loading()}>
              <Show when={pages().length > 0} fallback={<div class="p-4 text-center text-xs leading-5 text-[#6f7d87]"><Show when={filteredList()} fallback={isReadOnly() ? '当前共享范围内暂无可见页面。' : '当前没有可见页面。导入论文并审核生成的修改后，页面会出现在这里。'}>没有匹配的页面。 <button type="button" class="underline" onClick={() => { setQuery(''); setPageType(''); setPageStatusFilter('active'); void loadPages(false); }}>清除筛选</button></Show></div>}>
                <For each={pages()}>{(page) => (
                  <><button class="wk-result" data-visited={visited().has(page.page_id) ? '' : undefined} title={page.title} onClick={() => openReadingPage(page.page_id, page)}>
                    <span class="wk-result-heading">
                      <strong class="line-clamp-2">{page.title}</strong>
                      <small><span class="wk-entity-type" data-tone={wikiTypeTone(page.page_type)}>{typeLabel(page.page_type)}</span>
                        <Show when={page.status !== 'canonical'}><span>{statusLabel(page.status)}</span></Show>
                      </small>
                    </span>
                    <Show when={page.summary && !page.matched_chunks?.length}><span class="line-clamp-2">{snippet(page.summary)}</span></Show>
                    <Show when={page.matched_chunks?.[0]}>
                      {(chunk) => (
                        <span class="line-clamp-2" title={`${chunk().heading_path || '正文'} · 第 ${chunk().line_start}–${chunk().line_end} 行`}>{snippet(chunk().content)}</span>
                      )}
                    </Show>
                  </button><Show when={(page.matched_chunks?.length || 0) > 1}><details class="px-3 text-xs"><summary>另有 {(page.matched_chunks?.length || 1)-1} 处命中</summary><For each={page.matched_chunks?.slice(1)}>{(c,i) => <button class="block p-2 text-left" onClick={() => openReadingPage(page.page_id,page,i()+1)}>第 {c.line_start} 行 · {snippet(c.content.slice(0,90))}</button>}</For></details></Show></>
                )}</For>
              </Show>
              <Show when={moreOffset() && !query().trim()}><button disabled={appending()} onClick={async () => {
                setAppending(true); try { await loadPages(true, moreOffset()); } catch { setError('暂时无法读取更多页面，请重试。'); } finally { setAppending(false); }
              }}>{appending() ? '正在加载…' : '加载更多页面'}</button></Show>
            </div>
          </aside>

          <main ref={readingScroll} tabIndex={-1} hidden={!selectedPage()} class="tcode-scrollbar min-w-0 flex-1 overflow-y-auto bg-[#0f1418]/72">
            <Show when={editing()} fallback={
              <Show when={selectedPage()} fallback={<div class="flex h-full items-center justify-center p-8 text-center text-sm text-[#6f7d87]">{pages().length ? '从页面目录选择要阅读的内容。' : '尚未选择页面。'}</div>}>
                {(selected) => (
                   <article class="wiki-reading-page wiki-encyclopedia mx-auto max-w-5xl p-5 md:p-8" data-kind={selected().page_type}>
                     <div class="wk-reading-tools">
                       <Show when={!showOriginal()} fallback={
                         <button type="button" class="wk-back" onClick={toggleOriginal}>返回条目</button>
                       }>
                       <button type="button" class="wk-back" onClick={() => void backToWiki()}>{readingTrail().length ? '返回上一篇' : '返回搜索结果'}</button>
                       <nav aria-label="条目目录">
                         <WikiMenu label="目录">
                       <For each={[
                         ['概述', 'wiki-article-header'],
                         ...(selected().article?.references[0]?.abstract ? [['原文摘要', 'wiki-original-abstract']] : []),
                         ...(selected().article?.entities.length ? [['涉及实体', 'wiki-paper-entities']] : []),
                         ...(selected().article?.tables?.length ? [['论文表格', 'wiki-article-tables']] : []),
                         ...(relatedEntities().length ? [['相关实体', 'wiki-entity-relations']] : []),
                         ...(readingText() ? [['正文', 'wiki-article-text']] : []),
                         ...articleSections().map(name => [name, '']),
                         ...(selected().page_type === 'mutation' && selected().status !== 'archived' ? [['活性与动力学', 'wiki-article-measurements']] : []),
                         ...(readingClaims().length ? [['文献结论', 'wiki-article-findings']] : []),
                         ...(backgroundClaims().length || canGenerateBackground() ? [['基础知识', 'wiki-article-background']] : []),
                         ...(fileSources().length ? [['资料文件', 'wiki-article-files']] : []),
                          ...(selected().article?.references.length ? [['参考文献', 'wiki-article-references']] : []),
                       ]}>{([label, anchor]) => <button type="button" onClick={()=>jumpTo(anchor,label)}>{label}</button>}</For>
                         </WikiMenu>
                       </nav>
                       <button type="button" aria-expanded={!!promptingPage()} onClick={toggleQuestion}>询问条目</button>
                       <WikiMenu label="工具">
                         <Show when={!isReadOnly()}>
                           <button onClick={startEdit}>{selected().user_notes ? '编辑笔记' : '添加笔记'}</button>
                           <button onClick={() => openShare({ type:'page', id:selected().page_id, label:selected().title })}>共享</button>
                         </Show>
                         <Show when={readingClaims().length}><button onClick={()=>jumpTo('wiki-article-findings')}>查看证据</button></Show>
                         <Show when={selected().content?.trim()}>
                           <button type="button" onClick={toggleOriginal}>查看完整正文</button>
                         </Show>
                         <Show when={selected().history?.length}><button onClick={()=>jumpTo('wiki-history')}>版本历史</button></Show>
                         <Show when={!isReadOnly()}>
                           <hr/>
                           <button disabled={saving()} onClick={()=>void toggleArchive()}>{selected().status==='archived'?'恢复':'归档'}</button>
                           <Show when={selected().status==='archived'}><button class="wk-danger" disabled={saving()} onClick={openPermanentDelete}>永久删除</button></Show>
                         </Show>
                         <small>版本 {selected().revision} · 更新者：{selected().updated_by || '未记录'}</small>
                       </WikiMenu>
                       </Show>
                     </div>
                     <header id="wiki-article-header" class="wiki-article-header">
                       <h2>{selected().title}</h2>
                       <Show when={selected().status==='archived' || !articleSections().includes(typeLabel(selected().page_type))}>
                         <p class="wiki-article-kind"><span class="wk-entity-type" data-tone={wikiTypeTone(selected().page_type)}>{typeLabel(selected().page_type)}</span>{selected().status==='archived' ? ' · 已归档' : ''}</p>
                       </Show>
                     </header>
                     <Show when={outdatedClaims().length}>
                       <details class="we-reading-alert">
                         <summary>{outdatedClaims().length} 条结论的来源需复核</summary>
                         <For each={outdatedClaims()}>{claim=>
                           <button class="wiki-inline-link" type="button" onClick={()=>void openEvidence(claim)}>
                             {claim.statement}
                           </button>
                         }</For>
                       </details>
                     </Show>
                     <div class="wk-article-content" hidden={showOriginal()}>
                     <Show when={selected().summary}>{text=><p aria-label="简介" class="wiki-article-lead">{prose(text(), true)}</p>}</Show>
                      <Show when={!isReadOnly() && selected().pending_changes?.some(item => item.record_count !== item.background_count)}>
                        <div class="wiki-article-contents" aria-label="本页待审核的资料">
                          <For each={selected().pending_changes?.filter(item => item.record_count !== item.background_count)}>{pending => (
                           <button type="button" class="wiki-inline-link" onClick={() => {
                             setViewMode('review');
                             void selectProposal({ proposal_id: pending.proposal_id }, {pageId:selected().page_id});
                            }}>{pending.record_count} 条待审核资料</button>
                         )}</For>
                       </div>
                     </Show>
                     <WikiEntityProfile prose={prose} statement={statement} claims={introClaims()} references={selected().article?.references} match={match()} pageTitle={selected().title} pageAliases={selected().aliases} onEvidence={claim => void openEvidence(claim)} />
                     <Show when={!isReadOnly() && selected().duplicates?.length}>
                       <details class="wiki-article-section">
                         <summary>疑似重复实体（{selected().duplicates?.length}）</summary>
                         <p>名称相同不代表身份相同。请核对原文、所属对象与编号后再合并。</p>
                         <For each={selected().duplicates}>{item => <div class="border-t py-2">
                           <button role="link" data-wiki-page={item.page_id} class="wiki-inline-link" onClick={event => void followWikiLink(item.page_id, event.currentTarget)}>{item.title} · 查看条目</button>
                           <p>{item.summary || item.page_id}</p>
                           <button disabled={saving() || dirtyNotes()} class="wiki-inline-link min-h-11" onClick={() => void mergeDuplicate(selected(), item)}>合入当前条目并归档原页</button>
                         </div>}</For>
                       </details>
                     </Show>
                     <Show when={comparisons().length}>
                       <details class="wiki-article-section">
                         <summary>跨文献对照（{comparisons().length} 项）</summary>
                         <p>按相同字段或测量条件分组。不同记录可能来自表述、精度或条件差异，请核对原文。</p>
                         <For each={comparisons()}>{([label,rows]) => <section>
                           <h4>{label} · {new Set(rows.map(r => r.value)).size > 1 ? '存在差异，待核对' : '记录一致'}</h4>
                           <For each={rows}>{row => <div>{row.value}　<button class="wiki-inline-link min-h-11" onClick={() => void openEvidence(row.claim)}>
                             {selected().article?.references?.find(r => r.doc_id === row.doc)?.title || row.doc}
                           </button></div>}</For>
                         </section>}</For>
                       </details>
                     </Show>
                     <Show when={relatedEntities().length}>
                       <section id="wiki-entity-relations" class="wiki-article-section" aria-label="相关实体">
                         <h3>相关实体</h3>
                         <ul class="wiki-entity-index">
                           <For each={relatedEntities()}>{relation => (
                             <li>
                               <strong>{relation.predicate}：</strong>
                               <Show when={relation.available && relation.page_id} fallback={<span>{relation.title}</span>}>
                                 <button type="button" role="link" data-wiki-page={relation.page_id!} onClick={event => void followWikiLink(relation.page_id!, event.currentTarget)}>{relation.title}</button>
                               </Show>
                             </li>
                           )}</For>
                         </ul>
                       </section>
                     </Show>
                     <Show when={selected().page_type === 'mutation'}>
                       <WikiEntityProfile prose={prose} statement={statement} claims={profileClaims()} references={selected().article?.references} match={match()} pageTitle={selected().title} pageAliases={selected().aliases} onEvidence={claim => void openEvidence(claim)} />
                       <Show when={selected().status !== 'archived' && selected().page_id} keyed>
                         {pageId => <WikiMeasurements pageId={pageId} revision={selected().revision} workspaceId={workspaceId()} sourceId={sourceId()} references={selected().article?.references} primary onEvidence={claim => void openEvidence(claim)} />}
                       </Show>
                     </Show>
                     </div>
                     <section id="wiki-article-text" class="wiki-article-section" aria-label="正文" hidden={!selectedAgentContent()}>
                       <Show when={showOriginal()}>
                         <h3>完整正文</h3>
                         <Show when={!isReadOnly()}><p class="wk-explanation">选中正文中的名称，再点「补充实体链接」指定跳转目标。</p></Show>
                       </Show>
                       <div ref={readingBody} class="wiki-prose"><MarkdownContent content={selectedAgentContent()} role="assistant" renderKey={`${selected().page_id}:${selected().revision}`} onEvidenceClick={openAgentContentEvidence} wikiMatcher={match()} readableWikiIds={selected().readable_link_ids} onWikiLink={followWikiLink} /></div>
                     <Show when={showOriginal() && !isReadOnly()}>
                        <button type="button" class="mt-2 min-h-9 rounded border px-3 text-xs" onClick={() => {
                          const selection = window.getSelection();
                          const mention = selection?.anchorNode && readingBody?.contains(selection.anchorNode) ? selection.toString().trim() : '';
                          setLinkChoices([]);
                          setLinkEdit({ page: selected(), mention });
                        }}>补充实体链接</button>
                        <Show when={linkEdit()?.page.page_id === selected().page_id && linkEdit()} keyed>{editor => <div>
                          <WikiEntityLinks workspaceId={workspaceId()} initialMention={editor.mention} choices={linkChoices()} onChange={setLinkChoices} load={async text => {
                            const result = await getWikiLinkOptions(`pages/${encodeURIComponent(editor.page.page_id)}`, workspaceId(), text);
                            if (result.revision !== editor.page.revision) throw new Error('正文已更新，请重新打开该条目再补链接。');
                            return result;
                          }} />
                          <div class="flex flex-wrap gap-2">
                            <button type="button" class="min-h-9 rounded border px-3 text-xs" disabled={saving()} onClick={() => setLinkEdit(undefined)}>取消</button>
                            <button type="button" class="min-h-9 rounded border px-3 text-xs disabled:opacity-50" disabled={saving() || !linkChoices().length} onClick={() => void savePageLinks()}>保存所选链接</button>
                          </div>
                        </div>}</Show>
                      </Show>
                     </section>
                     <div class="wk-article-content" hidden={showOriginal()}>
                     <Show when={selected().page_type !== 'mutation'}>
                       <WikiEntityProfile prose={prose} statement={statement} claims={profileClaims()} references={selected().article?.references} match={match()} pageTitle={selected().title} pageAliases={selected().aliases} onEvidence={claim => void openEvidence(claim)} />
                     </Show>
                     <Show when={backgroundClaims().length || canGenerateBackground()}>
                       <details id="wiki-article-background" class="wiki-article-section wiki-article-background">
                         <summary>基础知识 <small role="status" aria-atomic="true">{backgroundStatus()}</small></summary>
                         <Show when={backgroundClaims().length}>
                           <p class="wk-explanation">由模型补充，未经文献核实。</p>
                           <WikiEntityProfile background prose={prose} claims={backgroundClaims()} pageTitle={selected().title} onEvidence={() => {}} />
                         </Show>
                         <Show when={canGenerateBackground()}>
                           <Show when={pendingBackground()} fallback={<>
                             <Show when={!backgroundClaims().length}><p class="wk-explanation">由模型为本条目生成，审核后才会写入 Wiki。</p></Show>
                             <button type="button" class="wk-action wk-background-action" disabled={generatingBackground()}
                               onClick={() => void generateBackground()}>{generatingBackground() ? '正在生成…' : backgroundClaims().length ? '再次生成基础知识' : '生成基础知识'}</button>
                             <Show when={backgroundResult()?.pageId === selected().page_id && backgroundResult()}>{result =>
                               <p class="wk-explanation" role={result().error ? 'alert' : 'status'}>{result().message}</p>
                             }</Show>
                           </>}>{pending =>
                             <button type="button" class="wk-action wk-background-action" onClick={() => {
                               setViewMode('review'); void selectProposal({ proposal_id: pending().proposal_id }, {pageId:selected().page_id});
                             }}>查看待审核建议</button>
                           }</Show>
                         </Show>
                       </details>
                     </Show>
                     <Show when={readingClaims().length > 0}>
                       <section id="wiki-article-findings" class="wiki-article-section">
                         <h3>文献结论与证据</h3>
                         <For each={readingClaims()}>{claim => (
                           <p data-statement={claim.statement}>{statement(claim)}{' '}<Show when={claimSourceLabel(claim)}><span class="wiki-source-kind">{claimSourceLabel(claim)}</span>{' '}</Show>
                             <Show when={claim.evidence_ids?.length} fallback={<small>未附来源</small>}>
                               <sup><button type="button" class="wiki-inline-link" aria-label="查看来源" onClick={() => void openEvidence(claim)}>{'[' + ((selected().article?.references.findIndex(ref=>ref.doc_id===claim.scope?.source_doc_id) ?? -1) + 1 || '来源') + ']'}</button></sup>
                             </Show>
                           </p>
                         )}</For>
                       </section>
                      </Show>
                     <Show when={selected().page_type !== 'mutation' && Boolean(selected().source_doc_ids?.length) && selected().status !== 'archived' && selected().page_id} keyed>
                         {pageId => <WikiMeasurements pageId={pageId} revision={selected().revision} workspaceId={workspaceId()} sourceId={sourceId()} references={selected().article?.references} onEvidence={claim => void openEvidence(claim)} />}
                     </Show>
                     <Show when={selected().page_type === 'paper' && !showOriginal()}>
                       <WikiPaperDetails prose={prose} page={selected()} onOpenPage={followWikiLink} onOpenPdf={openPdfPreview} />
                     </Show>
                     <Show when={fileSources().length}>
                       <section id="wiki-article-files" class="wiki-article-section wiki-reference-list">
                         <h3>资料文件</h3>
                         <ul><For each={fileSources()}>{source => (
                           <li>
                             <button type="button" class="wiki-inline-link" onClick={() => void openEvidence(source.claim)}>{source.title}</button>
                             <Show when={source.locator}><span> · {wikiLocator(source.locator)}</span></Show>
                           </li>
                         )}</For></ul>
                       </section>
                     </Show>
                     <WikiArticleReferences page={selected()} onOpenPage={followWikiLink} onOpenPdf={openPdfPreview} />
                     <Show when={!isReadOnly() && selected().user_notes}>
                       <details id="wiki-personal-notes" class="wiki-more-fields">
                         <summary>我的笔记</summary>
                         <MarkdownContent content={selected().user_notes || ''} role="user" renderKey={`${selected().page_id}:notes:${selected().user_notes_revision || 0}`} />
                       </details>
                     </Show>
                     <Show when={(selected().history || []).length > 0}>
                      <details id="wiki-history" class="wiki-article-section">
                        <summary>版本历史</summary>
                        <div class="mt-3 space-y-2">
                          <For each={historyPageItems()}>{(revision) => (
                            <div class="flex items-center justify-between gap-3 rounded-lg border border-[#2a3136] bg-[#11171b]/60 px-3 py-2 text-xs">
                              <div><span class="font-semibold text-[#bdc8d1]">r{revision.revision}</span><span class="ml-2 text-[#8b949e]">{revision.reason} · {revision.actor} · {revision.created_at}</span></div>
                              <Show when={!isReadOnly() && revision.revision !== selected().revision}><button class="text-[#8ed5ff] hover:underline" onClick={() => void rollback(revision.revision)}>恢复此版本</button></Show>
                            </div>
                          )}</For>
                        </div>
                        <Show when={historyPageCount() > 1}>
                          <div class="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs text-[#8b949e]">
                            <span>第 {historyPageNumber() + 1} / {historyPageCount()} 页 · 每页 {HISTORY_PAGE_SIZE} 个</span>
                            <div class="flex gap-2">
                              <button type="button" class="min-h-8 rounded border border-[#303539] px-3 disabled:cursor-not-allowed disabled:opacity-40" disabled={historyPageNumber() <= 0} onClick={() => setHistoryPage(historyPageNumber() - 1)}>上一页</button>
                              <button type="button" class="min-h-8 rounded border border-[#303539] px-3 disabled:cursor-not-allowed disabled:opacity-40" disabled={historyPageNumber() >= historyPageCount() - 1} onClick={() => setHistoryPage(historyPageNumber() + 1)}>下一页</button>
                            </div>
                          </div>
                        </Show>
                      </details>
                    </Show>
                     </div>
                  </article>
                )}
              </Show>
            }>
              <Portal><div ref={element => { const previous = document.activeElement as HTMLElement | null; queueMicrotask(() => element.focus()); onCleanup(() => previous?.focus()); }} class="wiki-notes-modal fixed inset-0 z-[200] flex items-center justify-center bg-black/70 p-3 md:p-6" role="dialog" aria-modal="true" aria-label="编辑 Wiki 用户笔记" tabindex="-1" onKeyDown={event => {
                if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); if (!saving()) void closeNotes(); }
                if (event.key === 'Tab') {
                  const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled),input,textarea,[contenteditable="true"],[tabindex="0"]')).filter(item => item.getClientRects().length > 0);
                  const first = controls[0]; const last = controls[controls.length - 1];
                  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
                  else if (!event.shiftKey && (document.activeElement === last || document.activeElement === event.currentTarget)) { event.preventDefault(); first?.focus(); }
                }
              }}>
              <div style={{ height: 'min(860px, 92vh)' }} class="wiki-notes-editor tcode-scrollbar max-h-[92vh] w-full max-w-[1200px] overflow-auto rounded-xl border border-[#43414e] bg-[#11171b] p-4 shadow-2xl md:p-6">
                <div class="flex items-center justify-between border-b border-[#2a3136] pb-2"><div class="min-w-0"><div class="text-[9px] uppercase tracking-[0.12em] text-[#a78bfa]">Personal notes · v{selectedPage()?.user_notes_revision || 0}</div><h2 class="mt-0.5 text-base font-semibold text-[#f7fafc]">编辑笔记</h2><p class="wiki-notes-page-title" title={selectedPage()?.title}>{selectedPage()?.title}</p></div><button disabled={saving()} class="shrink-0 text-[11px] text-[#8b949e] hover:text-[#dee3e8]" onClick={() => void closeNotes()}>关闭编辑</button></div>
                <div class="mt-2 rounded-lg border border-[#a78bfa]/25 bg-[#a78bfa]/7 px-3 py-2 text-[11px] leading-4 text-[#b7aacd]">仅保存个人笔记，不修改页面正文、结论或证据。</div>
                <div class="wiki-notes-editor-field mt-3">
                  <p role="status" class="mb-2 text-xs text-[#c4b5fd]">{draftStatus()}</p>
                  <div class="mb-1 text-[11px] text-[#9faeb7]">用户笔记</div>
                  <Show when={editing()}><MarkdownEditor
                    value={editContent()}
                    disabled={saving()}
                    onChange={setEditContent}
                    minHeight={320}
                    renderKey={`${selectedPage()?.page_id || 'notes'}:notes:${selectedPage()?.user_notes_revision || 0}`}
                  /></Show>
                </div>
                <div class="wiki-notes-editor-actions mt-3 flex flex-wrap justify-end gap-2">
                  <button disabled={saving()} onClick={() => void discardDraft()}>丢弃草稿</button>
                  <button disabled={saving()} onClick={() => void closeNotes(true)}>保存草稿并关闭</button>
                  <button class="wk-primary" disabled={saving()} onClick={() => void savePage()}>{saving() ? '保存中…' : '保存笔记'}</button>
                </div>
              </div>
              </div></Portal>
            </Show>
          </main>
        </div>
      </Show>

      <Show when={stats().enabled && viewMode() === 'review'}>
        <div data-open={!!selectedProposal()} class="paper-wiki-body flex min-h-0 flex-1 overflow-hidden wiki-inbox">
          <aside class="w-[340px] shrink-0 border-r border-[#2a3136] bg-[#11171b]/88 p-3">
            <div class="flex items-center justify-between mb-1"><strong>{isReadOnly()?'共享提案':'条目提案'} · {reviewProposals().length}</strong><button onClick={()=>void refreshQueue()}>刷新</button></div>
            <div class="tcode-scrollbar h-[calc(100%-48px)] overflow-y-auto space-y-2">
              <Show when={reviewProposals().length > 0} fallback={<div class="wr-empty">{isReadOnly() ? '该共享范围暂无关联提案。' : compiling() ? '正在生成提案，完成后会自动显示在这里。' : loading() ? '正在读取提案…' : '暂无待审核修改。'}</div>}>
                <Show when={reviewProposals().length>5||queueQuery()}><input type="search" class="min-h-9 w-full rounded border border-[#515b65] bg-transparent px-2 text-sm" aria-label="搜索待审论文" placeholder="搜索论文或提案编号" value={queueQuery()} onInput={e=>{setQueueQuery(e.currentTarget.value);setQueuePage(0);}}/></Show>
                <WikiReviewPager label="提案" total={filteredQueue().length} size={queueSize()} page={queuePage()} move={setQueuePage} resize={setQueueSize}/>
                <Show when={!isReadOnly() && (filteredQueue().length>1 || !!batchIds().size)}>
                  <div class="flex flex-wrap gap-3 text-xs text-[#8ed5ff]">
                    <button class="min-h-8" onClick={()=>setBatchIds(new Set([...batchIds(),...queueSlice().map(p=>p.proposal_id)]))}>全选本页</button>
                    <Show when={batchIds().size}><button class="min-h-8" onClick={()=>setBatchIds(new Set<string>())}>清空</button>
                    <button class="min-h-8" disabled={!batchIds().size||saving()} onClick={()=>void startBatch()}>批量审核（{batchIds().size}）</button></Show>
                  </div>
                </Show>
                <For each={queueSlice()}>{(proposal) => (
                  <div class="flex items-center gap-2">
                  <Show when={!isReadOnly()}><input type="checkbox" aria-label={'选中提案 '+proposal.proposal_id} checked={batchIds().has(proposal.proposal_id)} onChange={e=>toggleSetValue(setBatchIds,proposal.proposal_id,e.currentTarget.checked)}/></Show>
                  <button class={`min-w-0 flex-1 rounded-xl border p-3 text-left ${selectedProposal()?.proposal_id === proposal.proposal_id ? 'border-[#f1a02b]/35 bg-[#f1a02b]/9' : 'border-[#2a3136] bg-[#171c20]/60 hover:border-[#f1a02b]/25'}`} onClick={() => selectProposal(proposal)}>
                    <div class="flex items-center justify-between gap-2"><span class="line-clamp-2 text-xs font-semibold text-[#e6edf3]">{proposal.display_title || proposal.operations?.[0]?.page?.title || (proposal.trigger_kind === 'paper_extraction' ? '论文抽取' : '页面修改建议')}</span><span class={`hidden rounded-full border px-2 py-0.5 text-[9px] ${statusClass(proposal.status)}`}>{statusLabel(proposal.status)}</span></div>
                    <div class="mt-2 text-xs text-[#bdc8d1]">{proposal.operation_count ?? proposal.operations?.length ?? 0} 页 · {proposal.trigger_kind==='paper_ingest' && proposal.claim_change_count===0 ? '仅页面信息' : (proposal.claim_change_count ?? proposal.claim_count ?? '—') + ' 条结论变更'}</div>
                  </button>
                  </div>
                )}</For>
              </Show>
              <div class="wr-secondary">
              <Show when={!isReadOnly()}>
                <details class="py-1 text-xs">
                  <summary class="cursor-pointer text-[#8ed5ff]">导入论文抽取结果</summary>
                  <form class="mt-3 space-y-2" onSubmit={event => { event.preventDefault(); void stageExtraction(event.currentTarget); }}>
                    <label class="block">抽取结果 JSON<input class="mt-1 block max-w-full" type="file" name="extraction" accept=".json" required /></label>
                    <label class="block">对应论文 PDF<input class="mt-1 block max-w-full" type="file" name="pdf" accept=".pdf" required /></label>
                    <button type="submit" class="min-h-9 rounded border px-2 disabled:opacity-50" disabled={importingExtraction()}>{importingExtraction() ? '正在导入…' : '生成待审 Proposal'}</button>
                  </form>
                </details>
              </Show>
              <Show when={!isReadOnly()}>
                <details class="py-2 text-xs text-[#bdc8d1]">
                  <summary class="cursor-pointer">审核历史</summary>
                  <For each={proposals().filter(p=>['applied','rejected','superseded'].includes(p.status))} fallback={<p>最近暂无已处理提案</p>}>{p=>
                    <button class="block w-full border-b border-[#303539] py-3 text-left" onClick={async()=>{
                      const scope=detailScope();
                      try{
                        const item=await getWikiProposal(p.proposal_id,workspaceId());
                        if(scope===detailScope())setHistoryItem({...item,undone:p.undone});
                      }catch{setError('历史详情加载失败');}
                    }}>{p.display_title||p.proposal_id}<br/>{p.undone?'已撤销':statusLabel(p.status)} · {p.reviewed_by} · {p.applied_at?.slice(0,10)}</button>
                  }</For>
                  <Show when={historyItem()}>{item=>
                    <section class="space-y-2 py-3">
                      <button class="text-[#8ed5ff]" onClick={()=>setHistoryItem(undefined)}>关闭批次详情</button>
                      <p>{item().review_comment}</p>
                      <For each={item().status==='applied'?item().applied_operations:item().operations}>{op=>
                        <details><summary class="cursor-pointer py-1">{op.page?.title||op.page_id}</summary>
                          <p>批准前：{item().operations?.find(old=>old.page?.canonical_key===op.page?.canonical_key)?.before?.content||'无原正文'}</p>
                          <p>{item().status==='applied'?'批准后':'提案内容'}：{op.page?.content}</p>
                        </details>
                      }</For>
                      <For each={item().validation?.changes}>{change=>
                        <p><del>{change.before}</del> → <strong>{change.after}</strong></p>
                      }</For>
                      <Show when={item().status==='applied' && ['paper_ingest','measurement_repair'].includes(item().trigger_kind) && !item().undone}>
                        <button class="min-h-9 text-[#ffb6b0]" disabled={saving()} onClick={()=>void undoBatch(item())}>撤销本批批准</button>
                      </Show>
                    </section>}
                  </Show>
                </details>
              </Show>
              <Show when={!isReadOnly()&&moreQueue()}><button class="min-h-9 text-xs text-[#8ed5ff]" disabled={saving()} onClick={()=>void extendQueue()}>加载更早的提案（当前筛选仅限已加载）</button></Show>
              </div>
            </div>
          </aside>
          <main class="tcode-scrollbar min-w-0 flex-1 overflow-y-auto p-4">
            <Show when={selectedProposal()} keyed fallback={<div class="flex h-full items-center justify-center text-sm text-[#6f7d87]">选择提案，开始审核</div>}>
              {(proposal) => {
                const selected = () => proposal;
                const changes = proposal.review_model?.operations[0]?.claim_changes || [];
                const paperOnly = proposal.trigger_kind==='paper_ingest' && proposal.operations?.length===1 &&
                  proposal.operations[0].page?.page_type==='paper' && !changes.length;
                const [measuring, setMeasuring] = createSignal(false);
                let reviewRoot!: HTMLDivElement;
                let claimScroll = 0;
                let claimFocus: HTMLElement | null = null;
                const switchReview = (active:boolean) => {
                  if (active===measuring()) return;
                  const main = reviewRoot.closest('main');
                  if (active) {
                    claimScroll = main?.scrollTop || 0;
                    claimFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
                  }
                  setMeasuring(active);
                  requestAnimationFrame(()=>{
                    if (!main?.isConnected || !reviewRoot.isConnected || active!==measuring()) return;
                    main.scrollTop = active ? 0 : claimScroll;
                    if (!active && claimFocus?.isConnected) claimFocus.focus({preventScroll:true});
                  });
                };
                const singleAnswer = proposal.trigger_kind==='conversation_correction' &&
                  proposal.operations?.length===1 && changes.length===1 &&
                  changes[0].after?.scope?.source_kind==='answer_references';
                return (
                <div class="wr-workspace" ref={reviewRoot} data-measuring={measuring()}>
                  <Show when={fileProposalSummary(selected())}>
                    {summary => <section class="rounded-2xl border border-[#38bdf8]/25 bg-[#38bdf8]/5 p-5">
                      <div class="text-[10px] uppercase tracking-[0.16em] text-[#7bd0ff]">需要你确认</div>
                      <h2 class="mt-1 text-lg font-semibold text-[#f7fafc]">{summary().statement}</h2>
                      <p class="mt-2 text-xs text-[#9faeb7]">来源：{summary().sourceTitle}{summary().sourceLocator ? ` · ${summary().sourceLocator}` : ''}</p>
                      <p class="mt-1 text-xs text-[#ffc176]">{summary().reason}</p>
                      <div class="mt-4 flex flex-wrap gap-2">
                        <button type="button" class="min-h-9 rounded-lg border border-[#38b46a]/30 bg-[#38b46a]/10 px-4 text-xs font-semibold text-[#9ee6bb] disabled:opacity-50" disabled={saving()} onClick={() => void approveFileProposal(selected())}>写入</button>
                        <button type="button" class="min-h-9 rounded-lg border border-[#303539] px-4 text-xs disabled:opacity-50" disabled={saving()} onClick={() => void ignoreFileProposal(selected())}>忽略</button>
                      </div>
                      <p class="mt-3 text-[10px] text-[#6f7d87]">正式 Wiki 还没有改变。</p>
                    </section>}
                  </Show>
                  <div class="wr-heading">
                    <button class="wr-back" onClick={()=>setSelectedProposal(null)}>‹ <span>提案</span>列表</button>
                    <Show when={!isReadOnly() && reviewData() && !paperOnly && !fileProposalSummary(selected())}>
                      <div class="wr-tools">
                        <Show when={!reviewRunning()} fallback={<button disabled={saving()} onClick={()=>void handleReview('cancel')}>停止审核</button>}>
                          <Show when={reviewData()?.policy.mode!=='manual'} fallback={<span>人工审核</span>}>
                            <button class="wk-action" disabled={saving()} onClick={()=>void handleReview('start')}>{reviewData()?.review?.job_id?'继续审核':'Agent 审核'}</button>
                            <WikiMenu label="更多审核操作" compact>
                              <button disabled={saving()||!currentEntry()} onClick={()=>void handleReview('start',{operation_index:currentEntry()?.i,force:true})}>审核当前项</button>
                              <Show when={reviewData()?.review?.job_id}>
                                <button disabled={saving()} onClick={()=>void handleReview('start',{force:true})}>重审全部</button>
                              </Show>
                              <Show when={reviewData()?.policy.mode==='auto' && selected().trigger_kind==='paper_ingest'}>
                                <button disabled={saving()} onClick={async()=>{if(await confirmAction('审核后自动批准已授权类型中全部结论均为低风险的新页面？'))void handleReview('start',{auto:true});}}>审核并批准低风险新条目</button>
                              </Show>
                            </WikiMenu>
                          </Show>
                        </Show>
                      </div>
                    </Show>
                    <details><summary><span>提案</span>详情</summary>
                      <p>{selected().operations?.[0]?.page?.title}</p>
                      <code class="select-all">{selected().proposal_id}</code>
                  <For each={jobs().filter(j => j.result?.proposal_id === selected().proposal_id && j.result.coverage)}>{job =>
                    <p class="mt-3 text-sm">抽取批次：{String((job.result.coverage as { batches?: string }).batches || '无批次记录')}</p>}
                  </For>
                    </details>
                  <Show when={(selected().validation?.warnings || []).length > 0 && !fileProposalSummary(selected())}><details class="wr-warnings">
                    <summary><span>审核</span>提示（{selected().validation?.warnings?.length}）</summary>
                    <ul class="mt-2 list-disc space-y-1 pl-5"><For each={selected().validation?.warnings || []}>{warning => <li>{warning}</li>}</For></ul>
                  </details></Show>
                    <Show when={!isReadOnly() && reviewData() && !fileProposalSummary(selected())}>
                      <details class="wr-extra">
                        <summary>{selected().trigger_kind==='paper_ingest'?'设置与补抽':'审核设置'}</summary>
                        <Show when={reviewData()?.review?.job_id}>
                          <span class="text-xs text-[#bdc8d1]">{reviewData()?.review?.model} · 复用 {reviewData()?.review?.cached} 条 · {reviewData()?.review?.calls||0} 次请求 · 已统计 {reviewData()?.review?.tokens||0} tokens · {reviewData()?.review?.seconds||0}s</span>
                        </Show>


                      <details class="mb-2 text-xs text-[#bdc8d1]">
                        <summary class="cursor-pointer">工作区审核设置</summary>
                        <select class="my-2 min-h-9 bg-[#11171b]" aria-label="审核模式" value={policy().mode}
                          onChange={e=>setPolicy({...policy(),mode:e.currentTarget.value as ReviewPolicy['mode']})}>
                          <option value="manual">人工审核</option><option value="assist">Agent 辅助审核</option><option value="auto">允许低风险自动批准</option>
                        </select>
                        <Show when={policy().mode==='auto'}>
                          <p>仅限低风险新条目及原文唯一匹配的快速归属。数值改动仍需审核。</p>
                          <div class="flex flex-wrap gap-3 py-3"><For each={entityTypes()}>{type=>
                            <label><input type="checkbox" checked={policy().types.includes(type.type_id)}
                              onChange={e=>setPolicy({...policy(),types:e.currentTarget.checked?[...policy().types,type.type_id]:policy().types.filter(t=>t!==type.type_id)})}/> {type.display_name}</label>
                          }</For></div>
                          <label><input type="checkbox" checked={!!policy().auto_files}
                            onChange={e=>setPolicy({...policy(),auto_files:e.currentTarget.checked})}/>
                            明确要求 Agent 写入 Wiki 时，允许向上述类型追加低风险文件结论</label>
                        </Show>
                        <button class="min-h-9 px-3 text-[#8ed5ff]" disabled={saving()} onClick={()=>void handleReview('save',{policy:policy(),authorize:policy().mode==='auto'})}>保存审核策略</button>
                      </details>
                      <Show when={selected().trigger_kind==='paper_ingest'}>
                        <details class="mb-2 text-xs text-[#bdc8d1]">
                          <summary class="cursor-pointer">局部补抽 · 生成独立待审提案</summary>
                          <div class="flex flex-wrap gap-3 text-[#8ed5ff]">
                            <button class="min-h-9" disabled={saving()||!currentEntry()} onClick={()=>supplement('entity')}>当前实体来源</button>
                            <button disabled={saving()} onClick={()=>supplement('tables')}>表格片段</button>
                            <button disabled={saving()} onClick={()=>supplement('unassigned')}>待归属来源</button>
                            <Show when={reviewData()?.retry_count}><button disabled={saving()} onClick={()=>supplement('failed')}>重试失败片段（{reviewData()?.retry_count}）</button></Show>
                          </div>
                        </details>
                      </Show>
                      </details>
                    </Show>
                  </div>
                  <details class="wr-content" open={!fileProposalSummary(selected())} data-answer={singleAnswer}>
                    <summary hidden={!fileProposalSummary(selected())} class="cursor-pointer">查看审核目录</summary>
                    <Show when={!isReadOnly() && reviewData()}>
                      <Show when={risk() || riskCounts()[''] > (riskCounts().unknown || 0)}>
                        <div class="wr-risks">
                          <For each={['', ...Object.keys(riskNames)].filter(level => !level || level === risk() || riskCounts()[level])}>{level =>
                            <button class="min-h-8 rounded px-2" data-risk={level} aria-pressed={risk() === level}
                              onClick={() => { setRisk(level); moveDirectory(0); }}>
                              {riskNames[level] || '全部'} {riskCounts()[level] || 0}
                            </button>
                          }</For>
                        </div>
                      </Show>
                    </Show>
                    <div class="wr-nav">
                    <Show when={!singleAnswer && !paperOnly}>
                      <button class="wr-jump" aria-expanded={showIndex()} onClick={()=>setShowIndex(!showIndex())}>
                        {showIndex()?'收起目录':'切换条目'} · {matchingEntries().length}
                      </button>
                    </Show>
                    <Show when={!isReadOnly() && ['paper_ingest','paper_extraction'].includes(selected().trigger_kind)}>
                      <WikiMeasurementReview proposal={selected()} workspace={workspaceId()} onModeChange={switchReview}
                        disabled={saving() || !!reviewRunning()} hasSelection={!!selectedReviewCount()}
                        allowAgent={!!reviewData() && reviewData()?.policy.mode !== 'manual'}
                        focusId={measurementFocus()} onEvidence={claim => void openProposalEvidence(claim)}
                        onTypes={() => setViewMode('types')} onRevise={reviseMeasurement} />
                    </Show>
                    </div>
                    <div class="wr-split" data-single={singleAnswer || paperOnly}>
                    <Show when={!singleAnswer && !paperOnly}>
                    <div class="wr-index" data-expanded={showIndex()}>
                    <div class="wr-filters">
                      <input class="min-w-0 flex-1 rounded border border-[#515b65] bg-transparent px-2 py-1" aria-label="搜索审核实体" placeholder="查找实体名称"
                        value={reviewQuery()} onInput={e => {setReviewQuery(e.currentTarget.value);moveDirectory(0);}}/>
                      <select class="rounded bg-[#11171b]" aria-label="审核实体类型" value={reviewType()} onChange={e => {setReviewType(e.currentTarget.value);moveDirectory(0);}}>
                        <option value="">全部类型</option>
                        <For each={Array.from(new Set(entries().map(r=>r.type)))}>{type => <option value={type}>{entityTypes().find(t=>t.type_id===type)?.display_name || type}</option>}</For>
                      </select>
                      <select class="rounded bg-[#11171b]" aria-label="变更范围" value={reviewGroup()} onChange={e=>{setReviewGroup(e.currentTarget.value);moveDirectory(0);}}>
                        <option value="">全部变更</option>
                        <For each={['重点条目','其他条目','新增','已有','已选','待归属','待核实','含测量','多条结论','单条或更少']}>{g=><option>{g}</option>}</For>
                      </select>
                    </div>
                    <WikiReviewPager label="实体" total={matchingEntries().length} page={directoryPage()} size={directorySize()} move={moveDirectory} resize={setDirectorySize}/>
                    <Show when={!isReadOnly()}>
                      <div class="wr-select">
                        <button class="min-h-8" onClick={()=>batch(()=>visibleEntries().forEach(r=>toggleReviewOperation(r.i,true)))}>全选本页</button>
                        <WikiMenu label="批量选择">
                        <button class="min-h-8" onClick={()=>batch(()=>matchingEntries().forEach(r=>toggleReviewOperation(r.i,true)))}>全选结果（{matchingEntries().length}）</button>
                        <button class="min-h-8" onClick={()=>batch(()=>matchingEntries().forEach(r=>{
                          const changes=selectableRows(r.i);
                          const header=reviewOperation(r.i);
                          const selected=risk()||(!header?.is_new&&header?.type==='upsert_page'?
                            !header.page_fields_changed||selectedPageFields().has(r.i):selectedOperations().has(r.i));
                          toggleReviewOperation(r.i,!(selected&&changes.every(c=>selectedChangeIds().has(c.change_id))));
                        }))}>反选</button>
                        <button class="min-h-8" onClick={()=>{setSelectedOperations(new Set<number>());setSelectedChangeIds(new Set<string>());setSelectedPageFields(new Set<number>());}}>清空</button>
                        </WikiMenu>
                      </div>
                    </Show>
                    <div class="wr-rows tcode-scrollbar">
                      <For each={visibleEntries()} fallback={<p class="py-4 text-sm">没有匹配的实体，请调整筛选条件。</p>}>{row => {
                        const changes = () => selectableRows(row.i);
                        const count = () => changes().filter(c=>selectedChangeIds().has(c.change_id)).length;
                        const header = () => {
                          if(risk()) return null;
                          const item = reviewOperation(row.i);
                          return item?.is_new || item?.type !== 'upsert_page' ? selectedOperations().has(row.i)
                            : item.page_fields_changed ? selectedPageFields().has(row.i) : null;
                        };
                        const all = () => header() !== false && count() === changes().length && (header() !== null || count()>0);
                        return <div class="flex items-center gap-2 px-2 text-sm" data-current={currentEntry()?.i===row.i}>
                          <Show when={!isReadOnly()}><input type="checkbox" aria-label={'全选实体 '+row.title}
                            ref={el=>createEffect(()=>{el.indeterminate=!all() && (!!header() || count()>0);})}
                            disabled={onlyBlocked(reviewOperation(row.i)) || (!changes().length && header() === null)}
                            checked={all()} onChange={e=>toggleReviewOperation(row.i,e.currentTarget.checked)}/></Show>
                          <button class="flex min-h-10 min-w-0 flex-1 items-center justify-between gap-2 text-left" aria-pressed={currentEntry()?.i===row.i}
                            onClick={()=>{setActiveEntry(row.i);setClaimPage(0);setShowIndex(false);}}>
                            <span class="truncate" title={row.title}>{row.title}</span>
                            <span class="text-xs tabular-nums" title={changes().length ? `共 ${reviewRows(row.i).length} 条变更，可选 ${changes().length} 条，已选 ${count()} 条` : undefined}>{changes().length?(count() ? `已选 ${count()}/${changes().length}` : `可选 ${changes().length}`) :
                              onlyBlocked(reviewOperation(row.i))?'需核验':'页面'}</span>
                          </button>
                        </div>;
                      }}</For>
                    </div>
                    </div>
                    </Show>
                    <div class="wr-detail">
                    <For each={currentEntry() ? [currentEntry()!] : []}>{row => {
                      const operation = row.op, index = () => row.i;
                      const eligible = createMemo(()=>selectableRows(row.i));
                      const checkedCount = () => eligible().filter(c=>selectedChangeIds().has(c.change_id)).length;
                      return (
                      <section class="wr-article">
                         <div class="flex items-center justify-between gap-3"><div><span class="rounded-full border border-[#7bd0ff]/25 bg-[#38bdf8]/8 px-2 py-0.5 text-[9px] text-[#8ed5ff]">{operationLabel(operation)}</span><span class="line-clamp-2 text-sm font-semibold text-[#f7fafc]">{operation.page?.title || (operation as any).before?.title || '未命名页面'}</span></div><span class="text-[10px] text-[#6f7d87]">#{index() + 1}</span></div>
                         <Show when={selected().trigger_kind === 'paper_extraction' && operation.page?.summary && !operation.before}>
                           <p class="mt-2 text-xs leading-5 text-[#d8dee4]">简介：{operation.page?.summary}</p>
                         </Show>
                        <div class="wr-article-actions">
                        <Show when={reviewOperation(index())}>{(review) => <div class="wr-page-choice">
                          <Show when={!onlyBlocked(review()) && (review().type !== 'upsert_page' || review().is_new)}>
                            <label class="flex items-center gap-2">
                              <input type="checkbox" disabled={isReadOnly()} checked={selectedOperations().has(index()) && checkedCount()===eligible().length}
                                ref={el=>createEffect(()=>{el.indeterminate=checkedCount()>0 && checkedCount()<eligible().length;})}
                                onChange={event=>toggleReviewOperation(index(),event.currentTarget.checked)} />
                              <span>{review().is_new ? eligible().length ? `全选可用 ${eligible().length} 条` : '创建这个页面' : '应用这个页面操作'}</span>
                            </label>
                          </Show>
                          <Show when={review().type === 'upsert_page' && !review().is_new && review().page_fields_changed}><label class="flex items-center gap-2"><input type="checkbox" disabled={isReadOnly()} checked={selectedPageFields().has(index())} onChange={(event) => toggleSetValue(setSelectedPageFields, index(), event.currentTarget.checked)} /><span>应用标题、摘要、正文和页面属性修改</span></label></Show>

                        </div>}</Show>
                        <Show when={!singleAnswer && !paperOnly && !isReadOnly() && selected().status === 'pending_review' && operation.page}>
                          <details class="wr-links">
                            <summary class="cursor-pointer text-sm"><span class="sr-only">审核正文</span>实体链接{operation.link_candidates?.length ? ` · ${operation.link_candidates.length} 条建议` : ''}</summary>
                            <MarkdownContent content={operation.page?.content || ''} role="assistant" />
                            <WikiEntityLinks workspaceId={workspaceId()}
                              initialMatches={(operation as any).link_candidates || []}
                              choices={proposalLinks()?.id === selected().proposal_id ? proposalLinks()?.links[index()] || [] : []}
                              onChange={choices => setProposalLinks(previous => ({
                                id: selected().proposal_id,
                                links: { ...(previous?.id === selected().proposal_id ? previous?.links : {}), [index()]: choices },
                              }))}
                              load={async text => {
                                const result = await getProposalLinkOptions(selected().proposal_id, index(), workspaceId(), text);
                                if (result.proposal_hash !== selected().proposal_hash) throw new Error('Proposal 已更新，请重新打开。');
                                return result;
                              }}
                            />
                          </details>
                        </Show>
                        <WikiReviewPager label="结论" total={reviewRows(index()).length} page={claimPage()} size={claimSize()} move={setClaimPage} resize={setClaimSize}/>
                        </div>
                        <Show when={(operation as any).before && ((operation as any).before.summary || '') !== (operation.page?.summary || '')}><div class="mt-3 grid gap-3 md:grid-cols-2"><div class="rounded-xl border border-[#da3633]/18 bg-[#da3633]/5 p-3"><div class="text-[10px] font-semibold uppercase tracking-[0.12em] text-[#ff9c96]">修改前 · r{(operation as any).before?.revision}</div><div class="mt-2 text-xs leading-5 text-[#9faeb7]">{(operation as any).before?.summary || '无摘要'}</div></div><div class="rounded-xl border border-[#38b46a]/18 bg-[#38b46a]/5 p-3"><div class="text-[10px] font-semibold uppercase tracking-[0.12em] text-[#9ee6bb]">修改后</div><div class="mt-2 text-xs leading-5 text-[#bdc8d1]">{operation.page?.summary || '无摘要'}</div></div></div></Show>
                        <Show when={paperOnly}>
                          <div class="wr-paper-only">
                            <strong>仅论文条目</strong>
                            <p>这次没有提取到可审核的结论。批准只会写入页面信息。</p>
                            <Show when={!isReadOnly() && proposal.trigger_doc_ids.length===1}>
                              <button class="wk-action" onClick={()=>openPdfPreview({docId:proposal.trigger_doc_ids[0],title:operation.page?.title})}>查看原文 PDF</button>
                              <button class="wk-action" disabled={saving() || compiling()} onClick={()=>void controlCompile({proposal_id:proposal.proposal_id})}>重新抽取</button>
                            </Show>
                          </div>
                        </Show>
                        <Show when={(reviewOperation(index())?.claim_changes || []).length > 0}>
                          <div class="mt-3 space-y-2">
                            <For each={reviewRows(index()).slice(claimPage()*claimSize(), (claimPage()+1)*claimSize()) || []}>{(change) => {
                              const claim = () => change.after || change.before;
                              const sourceLabel = () => claim() ? claimSourceLabel(claim()!) : '';
                              const fields = Object.entries(claim()?.scope?.profile_fields || {});
                              const quote = String(claim()?.scope?.source_quote || '');
                              const externalQuote = String((claim()?.scope?.external_source as Record<string, unknown> | undefined)?.quote || '');
                              const relation = relationSummary(claim() || {});
                              const canExtract = () => !isReadOnly() && selected().trigger_kind === 'paper_ingest' && change.after?.scope?.source_chunk_id;
                              return <article class="wr-claim"><div class="wr-claim-body">
                                 <input class="mt-1" aria-label={"勾选结论："+(claim()?.statement||"").slice(0,42)} type="checkbox" disabled={isReadOnly() || measurementBlocked(change)} checked={selectedChangeIds().has(change.change_id)} onChange={(event) => {
                                   const checked = event.currentTarget.checked;
                                   toggleSetValue(setSelectedChangeIds, change.change_id, checked);
                                   const item=reviewOperation(index());
                                   if(item?.is_new) {
                                     toggleSetValue(setSelectedOperations,index(),item.claim_changes.some(c=>selectedChangeIds().has(c.change_id)));
                                   }
                                 }} />
                                <div class="min-w-0 flex-1">
                                  <div class="wr-claim-label">
                                    <span data-change={change.kind}>{change.kind === 'added' ? '新增' : change.kind === 'removed' ? '移除' : '修改'}</span>
                                    <Show when={claim()?.scope?.source_kind==='answer_references'}>
                                      <span>聊天整理 · {relation.replace('上下文','背景引用')}</span>
                                    </Show>
                                    <Show when={verdict(change.change_id)}>{v =>
                                      <details data-risk={v().risk}>
                                        <summary>{v().source === 'rule' ? '规则' : 'Agent'} · {riskNames[v().risk]}</summary>
                                        <p>{v().reason}</p>
                                      </details>
                                    }</Show>
                                  </div>
                                  <Show when={change.kind === 'modified'}><div class="mt-2 rounded-lg border border-[#da3633]/15 bg-[#da3633]/5 px-3 py-2 text-[11px] leading-5 text-[#9faeb7]">修改前：{change.before?.statement}</div></Show>
                                  <ReviewStatement text={claim()?.statement || ''} />
                                </div>
                              </div>
                              <div class="wr-claim-actions">
                                <Show when={claim()?.evidence_ids?.length} fallback={
                                  <span>{sourceLabel() ? `${sourceLabel()} · 未对照文献` : '没有关联论文证据'}</span>
                                }>{count =>
                                  <button type="button" onClick={() => void openProposalEvidence(claim() as WikiClaim)}>查看来源（{count()}）</button>
                                }</Show>
                                <Show when={quote || externalQuote || fields.length || relation || canExtract()}>
                                  <details>
                                    <summary>详情</summary>
                                    <Show when={quote}><blockquote aria-label="原文摘录">{quote}</blockquote></Show>
                                    <Show when={externalQuote}>
                                      <blockquote>{externalQuote}<br/>来源：{externalSourceLabel(claim()!)}</blockquote>
                                    </Show>
                                    <Show when={fields.length}>
                                      <dl aria-label="实体资料">
                                        <For each={fields}>{([key, value]) => <><dt>{key}</dt><dd>{String(value)}</dd></>}</For>
                                      </dl>
                                    </Show>
                                    <Show when={relation}><p>关系：{relation}</p></Show>
                                    <Show when={canExtract()}>
                                      <button class="wk-action" disabled={saving()} onClick={() => supplement('claim', change.change_id)}>重新提取</button>
                                    </Show>
                                  </details>
                                </Show>
                              <Show when={!isReadOnly() && measurementBlocked(change)}>
                                <button type="button" disabled={saving() || !!reviewRunning()} onClick={()=>setMeasurementFocus({id:change.change_id})}>
                                  {claim()?.scope?.verification_issue ? '核实测量' : '确认实体归属'}
                                </button>
                              </Show>
                              <Show when={!isReadOnly() && selected().trigger_kind==='paper_ingest' && change.after && !claim()?.scope?.metrics}>
                                <details>
                                  <summary>修订</summary>
                                  <form onSubmit={async event=>{
                                    event.preventDefault();
                                    const form=new FormData(event.currentTarget);
                                    const p=selected();
                                    if(!await confirmAction('保留原始证据并生成新版提案？原提案将保留在历史中，需重新选择和审核。')||selectedProposal()!==p)return;
                                    try{
                                      setSaving(true);
                                      const result=await reviewAction<{proposal_id:string}>(p,workspaceId(),'revise',{
                                        change_id:change.change_id,statement:form.get('statement')||change.after?.statement});
                                      if(selectedProposal()!==p)return;
                                      await loadProposals();
                                      if(selectedProposal()===p)await selectProposal(result);
                                    }catch(e){setError(e instanceof Error?e.message:'修改未保存');}finally{setSaving(false);}
                                  }}>
                                    <textarea class="w-full rounded bg-[#11171b] p-2 text-sm" aria-label="修改待审结论" name="statement" required maxLength={2000} value={change.after?.statement}/>
                                    <button class="min-h-9 text-[#8ed5ff]" disabled={saving()||!!reviewRunning()}>保存为新版提案</button>
                                  </form>
                                </details>
                              </Show></div></article>;
                            }}</For>
                          </div>
                        </Show>
                      </section>
                    );}}</For>
                    </div></div>
                  </details>
                  <Show when={!isReadOnly() && !fileProposalSummary(selected())} fallback={<div class="mt-6 text-xs text-[#8b949e]">{isReadOnly() ? '这是共享只读 Proposal，不能批准或驳回。' : '请在上方确认这条结论。'}</div>}>
                    <details class="wr-note"><summary>备注与驳回</summary>                    <div class="mt-6 grid gap-4 rounded-2xl border border-[#2a3136] bg-[#11171b]/80 p-4 "><label class="text-xs text-[#9faeb7]">批准备注<textarea class="mt-1 h-24 w-full rounded-lg border border-[#303539] bg-[#0f1418] p-3 text-xs text-[#dee3e8] outline-none focus:border-[#38b46a]/45" value={reviewComment()} onInput={(event) => setReviewComment(event.currentTarget.value)} placeholder="可选：记录部分选择的审核判断" /></label><label class="text-xs text-[#9faeb7]">驳回原因<textarea class="mt-1 h-24 w-full rounded-lg border border-[#303539] bg-[#0f1418] p-3 text-xs text-[#dee3e8] outline-none focus:border-[#da3633]/45" value={rejectReason()} onInput={(event) => setRejectReason(event.currentTarget.value)} placeholder="驳回时必填" /></label><Show when={canRewrite(selected())}><label class="text-xs text-[#9faeb7]">LLM 重新生成要求<textarea class="mt-1 h-24 w-full rounded-lg border border-[#303539] bg-[#0f1418] p-3 text-xs text-[#dee3e8] outline-none focus:border-[#7bd0ff]/45" value={regenerationInstructions()} onInput={(event) => setRegenerationInstructions(event.currentTarget.value)} placeholder="例如：删除无 Evidence 的泛化结论，保留底物和温度条件" /></label></Show>
                      <Show when={selected().trigger_kind === 'paper_extraction'}>请修正原始抽取文件后重新导入。</Show>
                      <Show when={selected().trigger_kind === 'conversation_correction'}>请重新核对证据后提交更正。</Show>
                    </div>
                    <div class="flex gap-3 flex-wrap"><Show when={selected().trigger_kind === 'paper_ingest' && selected().trigger_doc_ids.length === 1}>
                      <button class="wiki-inline-link min-h-11" disabled={saving()} onClick={() => void controlCompile({ proposal_id: selected().proposal_id })}>按规则重新抽取</button>
                    </Show><Show when={canRewrite(selected())}><button class="rounded-lg border border-[#38bdf8]/30 bg-[#38bdf8]/10 px-4 py-2 text-xs font-semibold text-[#8ed5ff] disabled:opacity-50" disabled={saving()} onClick={() => void regenerateProposal()}>让 LLM 重新生成</button></Show><button class="rounded-lg border border-[#da3633]/30 bg-[#da3633]/10 px-4 py-2 text-xs font-semibold text-[#ffb6b0] disabled:opacity-50" disabled={saving()} onClick={() => void rejectProposal()}>驳回</button></div></details>
                    <footer class="wr-footer" data-empty={!selectedReviewCount() && !reviewDraftStatus()}><span>{selectedReview().label || '未选择修改'} <Show when={reviewDraftStatus()}>· {reviewDraftStatus()}</Show></span>
                      <button disabled={saving()||!selectedReviewCount()} onClick={()=>void approveProposal()}>{saving()?'处理中…':'批准所选'}</button>
                    </footer>
                  </Show>
                </div>
                );
              }}
            </Show>
          </main>
        </div>
      </Show>

      <Show when={isActive() && viewMode() !== 'types' && (evidenceOpen() || pdfPreview())}>
        <Portal><WikiSourcePane anchor={readingArea} fontSize={fontSize()} pdf={Boolean(pdfPreview())} library={props.library}
          onClose={() => pdfPreview() ? closePdfPreview() : setEvidenceOpen(false)}>
          <Show when={evidenceOpen()}>
            <section class="wiki-evidence-panel tcode-scrollbar" aria-label={props.library ? '证据详情' : '结论证据'} hidden={Boolean(pdfPreview())}>
              <Show when={evidenceData().claim?.statement}>{text => <p class="wk-source-claim">{text()}</p>}</Show>
              <WikiEvidenceDetails />
            </section>
          </Show>
          <Show when={pdfPreview()}>
            {target => <WikiPdfPreview target={target()} workspaceId={workspaceId()} />}
          </Show>
        </WikiSourcePane></Portal>
      </Show>
      </div>


      <Show when={fileSourceOpen()}>
        <WikiFileSourceDialog
          workspaceId={workspaceId()}
          page={selectedPage()}
          pages={pages()}
          initialStatement={fileSourceStatement()}
          onClose={() => setFileSourceOpen(false)}
          onStaged={(result) => {
            setFileSourceOpen(false);
            setNotice(result.status === 'auto_applied' ? `已自动更新 Wiki：${result.statement}` : `已提交审核：${result.statement}`);
            void Promise.all([loadProposals(), loadAutoUpdates(), loadPages()]);
          }}
        />
      </Show>

      <Show when={purgeTarget()}>
        {(target) => (
          <div class="fixed inset-0 z-[130] flex items-center justify-center bg-black/70 p-4" onClick={(event) => { if (!saving() && event.target === event.currentTarget) setPurgeTarget(null); }}>
            <section role="dialog" aria-modal="true" aria-labelledby="wiki-purge-title" class="w-full max-w-lg rounded-2xl border border-[#da3633]/35 bg-[#11171b] p-5 shadow-2xl">
              <div class="flex items-start justify-between gap-4 border-b border-[#2a3136] pb-4">
                <div><div class="text-[10px] font-semibold uppercase tracking-[0.16em] text-[#ff8f87]">不可逆操作</div><h2 id="wiki-purge-title" class="mt-1 text-lg font-semibold text-[#f7fafc]">永久删除 Wiki 页面</h2></div>
                <button type="button" class="text-sm text-[#8b949e] hover:text-[#dee3e8] disabled:opacity-40" disabled={saving()} onClick={() => setPurgeTarget(null)}>关闭</button>
              </div>
              <div class="mt-4 rounded-xl border border-[#da3633]/25 bg-[#da3633]/8 p-4 text-xs leading-5 text-[#ffb6b0]">
                <div class="font-semibold">“{target().title}”删除后无法恢复。</div>
                <div class="mt-2">将清除：页面正文、Claim、用户笔记、全部历史版本、Markdown、搜索索引和相关共享授权。</div>
                <div class="mt-1 text-[#c9a29f]">仍会保留：Paper Library 论文原文和独立 EvidenceStore 记录，因为它们可能被其他页面引用。</div>
              </div>
              <label class="mt-4 block text-xs text-[#9faeb7]">
                输入小写 <code class="font-semibold text-[#ffb6b0]">yes</code> 确认
                <input
                  autofocus
                  class="mt-2 w-full rounded-lg border border-[#3a4045] bg-[#0f1418] px-3 py-2 text-sm text-[#f7fafc] outline-none focus:border-[#da3633]/70"
                  value={purgeConfirmation()}
                  onInput={(event) => setPurgeConfirmation(event.currentTarget.value)}
                  onKeyDown={(event) => { if (event.key === 'Enter' && purgeConfirmation().trim() === 'yes' && !saving()) void permanentlyDeletePage(); }}
                  placeholder="请输入 yes"
                />
              </label>
              <div class="mt-5 flex justify-end gap-2">
                <button type="button" class="rounded-lg border border-[#303539] bg-[#171c20] px-4 py-2 text-xs text-[#9faeb7] disabled:opacity-40" disabled={saving()} onClick={() => setPurgeTarget(null)}>取消</button>
                <button type="button" class="rounded-lg border border-[#da3633]/40 bg-[#da3633]/15 px-4 py-2 text-xs font-semibold text-[#ffb6b0] hover:bg-[#da3633]/25 disabled:cursor-not-allowed disabled:opacity-35" disabled={saving() || purgeConfirmation().trim() !== 'yes'} onClick={() => void permanentlyDeletePage()}>{saving() ? '正在永久删除…' : '确认永久删除'}</button>
              </div>
            </section>
          </div>
        )}
      </Show>

      <WikiSharePanel
        open={shareOpen()}
        workspaceId={workspaceId()}
        entityTypes={entityTypes()}
        initialTarget={shareTarget()}
        onClose={() => setShareOpen(false)}
        onChanged={() => void loadSharedSources()}
      />
    </div>
  );
}
