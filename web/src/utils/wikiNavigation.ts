export type ResearchFocus = {
  workspace?: string;
  sideSessionId?: string;
  pageId?: string;
  claimId?: string;
  proposalId?: string;
  review?: boolean;
  saveText?: string;
  answerIds?: string[];
  evidenceId?: string;
  docId?: string;
  check?: boolean;
  origin?: 'wiki' | 'evidence' | 'library' | 'chat';
  verify?: boolean;
  reviewClaim?: string;
  restore?: boolean;
};

export function openEvidenceLibrary(detail: ResearchFocus = {}) {
  window.dispatchEvent(new CustomEvent('tcode-open-evidence-library', {detail}));
}

export function openResearchWiki(detail: ResearchFocus = {}) {
  window.dispatchEvent(new CustomEvent('tcode-open-paper-wiki', {detail}));
}
