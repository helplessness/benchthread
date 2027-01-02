import { namedSite, workspaceStorage } from '../siteSession';
import { createSignal } from 'solid-js';
import type { SessionExcerpt } from '../api/sessionExcerpt';
import { desktopPrincipal, editorFor, forgetEditor } from './desktopDraft';
import { generateId } from '../utils/id';
import { desktopDraftText, isFindingFeedback, readDesktopDraft } from '../components/composer/findingDraft';

export type AttachedFile = {
  id: string;
  name: string;
  path?: string;
  displayPath?: string;
  selectionSummary?: string;
  referenceTarget?: {workspace: string; hit: import('../api/globalSearch').SearchHit; experiment?:boolean};
  file?: File;
  uploadSha256?: string;
  mode: 'path' | 'content';
  content?: string;
  siteRef?: import('../api/space').Entry['ref'];
  source?: 'upload' | 'mention' | 'excerpt' | 'smart';
  excerpt?: SessionExcerpt;
  sessionId?: string;
  portableRef?: { kind: 'artifact'; artifact_id: string } | { kind: 'artifact_bundle'; bundle_id: string };
};
export type StructureRef = {
  id: string; label: string; path: string; sha256: string; workspaceId: string; sessionId: string;
  jobId?: string; artifactRoot?: string;
  model_index: number; chain: string; residue_number: number; insertion_code: string; name: string; operator: string;
};
export type RoundRef = { experiment_id: string; run_id: string; research_id: string };
export type ComposerDraft = { roundRef?: RoundRef; text: string; files: AttachedFile[]; structureRefs?: StructureRef[]; selectedSkills?: string[] };
export type FailedSubmission = ComposerDraft & { id: string; error: string };
export type StagedGuidance = ComposerDraft & { id: string; targetTurn?: string; mode: 'steer' | 'queue' };
type GuidanceSubmission = ComposerDraft & { id: string; mode: 'steer' | 'queue' };
type ComposerPrediction = { messageId: string; text: string };
export type ResearchChatAsset = {
  asset_id: string;
  pack_id?: string;
  imported_at?: string;
  title: string;
  source_research_id?: string;
};

function researchAssets(raw: unknown): ResearchChatAsset[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter(item => typeof item?.asset_id === 'string' && item.asset_id.trim()).slice(0, 3)
    .map(item => ({
      asset_id: item.asset_id.trim(),
      pack_id: String(item.pack_id || '').trim() || undefined,
      imported_at: String(item.imported_at || '').trim() || undefined,
      title: String(item.title || '').trim() || '导入研究资料',
      source_research_id: String(item.source_research_id || '').trim() || undefined,
    }));
}

type Entry = ComposerDraft & {
  researchSelection?: { workspace: string; assets: ResearchChatAsset[] };
  sendRevision?: number;
  failed?: FailedSubmission;
  guidance?: GuidanceSubmission;
  stagedGuidance?: StagedGuidance[];
  prediction?: ComposerPrediction;
};
const [entries, setEntries] = createSignal<Record<string, Entry>>({});
const [pendingFiles, setPendingFiles] = createSignal(false);
const prefix = 'tcode-composer-v1:';
// The visible sessions list changes on archive, trash and reconnect. None of
// those is proof of permanent deletion. Keep only the owner of a draft here.
const owners = new Map<string, { workspace: string; generation: number }>();
const sideParents = new Map<string, string>();
const retired = new Set<string>();

export function composerIdentity(): string {
  if (desktopPrincipal()) return desktopPrincipal();
  try { return workspaceStorage().getItem('tcode_agent_identity_scope') || 'local'; }
  catch { return 'local'; }
}

export function composerKey(sessionId: string | null): string {
  return JSON.stringify([composerIdentity(), sessionId || 'new']);
}

export function sideDraftKey(parentId: string, sideId: string) {
  const key = composerKey(sideId || 'side-new:' + parentId);
  if (parentId && !retired.has(key)) sideParents.set(key, composerKey(parentId));
  return key;
}

function forgetKeys(keys: Set<string>) {
  if (!keys.size) return;
  for (const [side, parent] of sideParents) if (keys.has(parent)) keys.add(side);
  for (const key of keys) {
    retired.add(key); // a late upload or save callback cannot resurrect this draft
    forgetEditor(key);
    owners.delete(key);
    sideParents.delete(key);
    try {
      workspaceStorage().removeItem(prefix + key);
      workspaceStorage().removeItem('tcode-side-chat-v1:' + key);
    } catch { /* The live cache must still be cleared. */ }
  }
  setEntries(previous => {
    const next = { ...previous };
    for (const key of keys) delete next[key];
    return next;
  });
}

function sanitizeFiles(files: unknown, key: string): AttachedFile[] {
  const sessionId = JSON.parse(key)[1];
  return Array.isArray(files) ? files.filter(file => file && typeof file === 'object'
    && (file.source !== 'smart' || (file.mode === 'content' && typeof file.content === 'string' && !!file.content
      && (file.selectionSummary === undefined || typeof file.selectionSummary === 'string')
      && !file.path && !file.portableRef && !file.excerpt && typeof file.id === 'string'))
    && (file.source !== 'excerpt' && !file.excerpt || file.source === 'excerpt' && file.mode === 'content'
      && !file.path && !file.portableRef && typeof file.content === 'string'
      && typeof file.excerpt?.locator?.sha256 === 'string' && typeof file.excerpt?.annotation === 'string'
      && typeof file.excerpt?.display_path === 'string')
    && file.sessionId === sessionId && typeof file.name === 'string'
    && (typeof file.path === 'string' || typeof file.content === 'string'
        || namedSite && ['artifact', 'artifact_bundle'].includes(file.siteRef?.kind) && typeof file.siteRef.version === 'string')) : [];
}

function sanitizeStructureRefs(refs: unknown, key: string): StructureRef[] {
  const sessionId = JSON.parse(key)[1];
  return Array.isArray(refs) ? refs.filter(ref => ref && typeof ref === 'object'
    && ref.sessionId === sessionId && typeof ref.id === 'string' && typeof ref.label === 'string'
    && typeof ref.path === 'string' && typeof ref.sha256 === 'string' && ref.sha256.length === 64
    && typeof ref.workspaceId === 'string' && typeof ref.chain === 'string'
    && Number.isInteger(ref.model_index) && Number.isInteger(ref.residue_number)).slice(0, 8) : [];
}

function sanitizeStagedGuidance(items: unknown, key: string): StagedGuidance[] {
  return Array.isArray(items) ? items.flatMap((item) => {
    if (!item || typeof item !== 'object') return [];
    const candidate = item as Partial<StagedGuidance>;
    if (typeof candidate.id !== 'string' || typeof candidate.text !== 'string'
      || !['steer', 'queue'].includes(String(candidate.mode || ''))) return [];
    return [{
      id: candidate.id,
      targetTurn: typeof candidate.targetTurn === 'string' ? candidate.targetTurn : undefined,
      mode: candidate.mode as 'steer' | 'queue',
      text: candidate.text,
      files: sanitizeFiles(candidate.files, key),
      structureRefs: sanitizeStructureRefs(candidate.structureRefs, key),
    }];
  }).slice(-12) : [];
}

export const composerDrafts = {
  // Installed Web drafts live only in this document. On the local desktop
  // text (including authored review notes) is autosaved. Files remain transient.
  setPendingFiles,
  track(session: string, workspace: string, generation: number | undefined) {
    if (!session || !workspace || !generation || !Number.isSafeInteger(generation) || generation < 1) return;
    const key = composerKey(session);
    if (!retired.has(key) && !owners.has(key)) owners.set(key, {workspace, generation});
  },
  forgetSessions(ids: string[]) {
    forgetKeys(new Set(ids.filter(Boolean).map(composerKey)));
  },
  retireWorkspace(workspace: string, generation: number | undefined, sessions?: Set<string>) {
    if (!workspace || !generation || !Number.isSafeInteger(generation) || generation < 1) return;
    const identity = composerIdentity();
    const keys = new Set<string>();
    for (const [key, ref] of owners) {
      if (ref.workspace !== workspace || ref.generation !== generation) continue;
      const [owner, id] = JSON.parse(key);
      if (owner === identity && (!sessions || sessions.has(id))) keys.add(key);
    }
    forgetKeys(keys);
  },
  volatileInput(): boolean {
    if (pendingFiles()) return true;
    const identity = composerIdentity();
    return Object.entries(entries()).some(([key, value]) =>
      JSON.parse(key)[0] === identity && Boolean(
        !desktopPrincipal() && value.text.trim() || value.files.length || value.structureRefs?.length ||
        value.stagedGuidance?.length || value.failed || value.guidance || value.roundRef
      ));
  },
  get(key: string): Entry {
    const cached = entries()[key];
    if (cached) return cached;
    if (retired.has(key) || desktopPrincipal() || key.startsWith('["desktop/')) return { text: '', files: [], structureRefs: [] };
    try {
      const value = JSON.parse(workspaceStorage().getItem(prefix + key) || '{}');
      return {
        text: typeof value.text === 'string' ? value.text : '',
        researchSelection: typeof value.researchSelection?.workspace === 'string' && Array.isArray(value.researchSelection.assets)
          ? { workspace: value.researchSelection.workspace, assets: researchAssets(value.researchSelection.assets) } : undefined,
        roundRef: value.roundRef && ['experiment_id','run_id','research_id'].every(k => typeof value.roundRef[k] === 'string') ? value.roundRef : undefined,
        selectedSkills: Array.isArray(value.selectedSkills) ? value.selectedSkills.filter((name: unknown) => typeof name === 'string').slice(0, 8) : [],
        files: sanitizeFiles(value.files, key),
        structureRefs: sanitizeStructureRefs(value.structureRefs, key),
        failed: value.failed && typeof value.failed.text === 'string'
          ? { ...value.failed, files: sanitizeFiles(value.failed.files, key), structureRefs: sanitizeStructureRefs(value.failed.structureRefs, key) } : undefined,
        guidance: value.guidance && typeof value.guidance.id === 'string'
          && typeof value.guidance.text === 'string'
          && ['steer', 'queue'].includes(value.guidance.mode)
          ? { ...value.guidance, files: sanitizeFiles(value.guidance.files, key), structureRefs: sanitizeStructureRefs(value.guidance.structureRefs, key) } : undefined,
        stagedGuidance: sanitizeStagedGuidance(value.stagedGuidance, key),
        prediction: typeof value.prediction?.messageId === 'string' && typeof value.prediction?.text === 'string'
          ? { messageId: value.prediction.messageId, text: value.prediction.text } : undefined,
      };
    } catch { return { text: '', files: [], structureRefs: [] }; }
  },
  // A list refresh may still carry the previous server selection. An explicit
  // removal (including the last chip) is a draft change just like an addition.
  selectedResearch(key: string, workspace: string, saved: unknown) {
    const draft = this.get(key).researchSelection;
    return draft?.workspace === workspace ? draft.assets : researchAssets(saved);
  },
  syncResearch(key: string, workspace: string, saved: unknown) {
    const draft = this.get(key).researchSelection;
    if (draft?.workspace !== workspace || !Array.isArray(saved)) return;
    const current = researchAssets(saved);
    if (current.length === draft.assets.length && current.every((item, i) =>
      item.asset_id === draft.assets[i].asset_id && item.source_research_id === draft.assets[i].source_research_id)) {
      this.update(key, { researchSelection: undefined });
    }
  },
  restoreText(key: string, text: string) {
    if (retired.has(key) || JSON.parse(key)[0] !== desktopPrincipal()) return;
    const value = { ...this.get(key), text };
    const editor = editorFor(key);
    if (editor && !editor.id) {
      const draft = readDesktopDraft(text, editor.workspace, editor.session);
      value.text = draft.text;
      value.files = value.files.filter(file => !isFindingFeedback(file));
      if (draft.file) value.files.push(draft.file);
    }
    setEntries(previous => ({ ...previous, [key]: value }));
  },
  update(key: string, patch: Partial<Entry>): void {
    if (retired.has(key)) return;
    if ((desktopPrincipal() || key.startsWith('["desktop/')) && JSON.parse(key)[0] !== desktopPrincipal()) return;
    const previous = this.get(key);
    const value = { ...previous, ...patch };
    if (namedSite && ['text', 'files', 'roundRef', 'selectedSkills', 'structureRefs', 'researchSelection'].some(k => k in patch)) {
      value.sendRevision = (previous.sendRevision || 0) + 1;
    }
    setEntries(previous => ({ ...previous, [key]: value }));
    if (desktopPrincipal()) {
      const editor = editorFor(key);
      if (editor) {
        const file = value.files.find(isFindingFeedback);
        if (typeof patch.text === 'string' || file !== previous.files.find(isFindingFeedback)) {
          editor.edit(editor.id ? value.text : desktopDraftText(value.text, file, editor.workspace, editor.session));
        }
      }
      return;
    }
    try {
      // Binary File objects stay in memory; durable references are revalidated
      // by the session-owned file/artifact boundary when submitted.
      workspaceStorage().setItem(prefix + key, JSON.stringify(value, (name, field) => name === 'file' ? undefined : field));
    } catch { /* A full/disabled browser store must not erase the live draft. */ }
  },
  accepted(key: string, sent: ComposerDraft): void {
    if (desktopPrincipal()) return;
    const current = this.get(key);
    if (current.text === sent.text && JSON.stringify(current.files) === JSON.stringify(sent.files)
      && JSON.stringify(current.structureRefs || []) === JSON.stringify(sent.structureRefs || [])) {
      this.update(key, { text: '', files: [], structureRefs: [], failed: undefined });
    }
  },
  guidanceRequest(key: string, sent: ComposerDraft, mode: 'steer' | 'queue', newId: string): string {
    const previous = this.get(key).guidance;
    if (previous && previous.mode === mode && previous.text === sent.text
      && JSON.stringify(previous.files) === JSON.stringify(sent.files)
      && JSON.stringify(previous.structureRefs || []) === JSON.stringify(sent.structureRefs || [])) return previous.id;
    this.update(key, { guidance: { ...sent, mode, id: newId } });
    return newId;
  },
  guidanceAccepted(key: string, id: string): void {
    const current = this.get(key);
    if (current.guidance?.id === id) {
      this.update(key, { guidance: undefined, failed: current.failed?.id === id ? undefined : current.failed });
    }
  },
  stageGuidance(key: string, sent: ComposerDraft, mode: 'steer' | 'queue', id: string, targetTurn?: string): string {
    const current = this.get(key);
    this.update(key, {
      text: '',
      files: [],
      structureRefs: [],
      stagedGuidance: [...(current.stagedGuidance || []), { ...sent, mode, id, targetTurn }].slice(-12),
    });
    return id;
  },
  removeStagedGuidance(key: string, id: string): void {
    const current = this.get(key);
    this.update(key, {
      stagedGuidance: (current.stagedGuidance || []).filter(item => item.id !== id),
    });
  },
  restoreStagedGuidance(key: string, id: string): void {
    const current = this.get(key);
    const staged = (current.stagedGuidance || []).find(item => item.id === id);
    if (!staged) return;
    this.update(key, {
      text: [staged.text, current.text].filter(Boolean).join('\n\n'),
      files: [...staged.files, ...current.files.filter(file => !staged.files.some(old => old.id === file.id))],
      structureRefs: [
        ...(staged.structureRefs || []),
        ...(current.structureRefs || []).filter(ref => !(staged.structureRefs || []).some(old => old.id === ref.id)),
      ],
      stagedGuidance: (current.stagedGuidance || []).filter(item => item.id !== id),
    });
  },
  restoreFailed(key: string): false | void {
    const current = this.get(key);
    if (!current.failed) return;
    const failed = current.failed;
    if (failed.roundRef) {
      if (current.text || current.files.length || current.roundRef || current.structureRefs?.length || current.selectedSkills?.length) return false;
      this.update(key, { text: failed.text, files: failed.files, structureRefs: failed.structureRefs,
        roundRef: failed.roundRef, selectedSkills: failed.selectedSkills, failed: undefined });
      return;
    }
    this.update(key, {
      text: current.text === failed.text ? current.text : [failed.text, current.text].filter(Boolean).join('\n\n'),
      files: [...failed.files, ...current.files.filter(file => !failed.files.some(old => old.id === file.id))],
      structureRefs: [...(failed.structureRefs || []), ...(current.structureRefs || []).filter(ref => !(failed.structureRefs || []).some(old => old.id === ref.id))],
      failed: undefined,
    });
  },
};

// Keep the editable question separate from the immutable data the user selected.
// Use the draft's existing per-session persistence, queue, retry and remove paths.
export function addSmartReference(sessionId: string, request: string, name: string, content: string, description?: string) {
  const key = composerKey(sessionId);
  const draft = composerDrafts.get(key);
  const question = request.trim().replace(/^\//, '问题：/');
  const duplicate = draft.files.some(file => file.source === 'smart' && file.content === content);
  const append = question && draft.text !== question && !draft.text.endsWith('\n\n' + question);
  composerDrafts.update(key, {
    text: append ? [draft.text, question].filter(Boolean).join('\n\n') : draft.text,
    files: duplicate ? draft.files : [...draft.files, {
      id: generateId(), sessionId, source: 'smart', name, mode: 'content', content, selectionSummary: description,
    }],
  });
}
