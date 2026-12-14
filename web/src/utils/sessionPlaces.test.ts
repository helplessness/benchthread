import { describe, expect, it } from 'vitest';
import type { Session } from '../stores/session';
import type { ComposerDraft } from '../stores/composer';
import {
  filterSessionChoices, hasSessionDraft, prepareContinuation, projectOf, researchLink,
  sessionPlaceKey, SessionPlaces, sessionTitle,
} from './sessionPlaces';

const ordinary: Session = {
  session_id: 'a', workspace_id: 'office', title: '核对清单', mode: 'general',
  messages: [], created_at: 1, updated_at: 2, metadata: { mode: 'research', research_id: 'old' },
};
const research: Session = { ...ordinary, session_id: 'b', title: '校准前后', mode: 'research', research_id: 'drift' };
const project = { workspaceId: 'office', researchId: 'drift' };

describe('session choices', () => {
  it('uses only a confirmed link and honors explicit unbinding', () => {
    expect(researchLink(ordinary)).toBe('');
    expect(researchLink({metadata: ordinary.metadata})).toBe('old');
    expect(researchLink({...research, research_id: ''})).toBe('');
    expect(projectOf(research)).toEqual(project);
    expect(projectOf({...research, is_archived: true})).toBeUndefined();
    expect(sessionTitle({...ordinary, title: '', messages: [{id:'m', role:'user', content:'摘要\n内容'}]})).toBe('摘要');
  });
  it('keeps unrelated workspaces, archived sessions and side chats out of the selected project', () => {
    const other = { ...research, session_id: 'c', workspace_id: 'team' };
    const sessions = [ordinary, research, other, {...research, is_archived:true}, {...research, archive_locked:true},
      {...research, metadata:{parent_session_id:'a'}}];
    expect(filterSessionChoices(sessions, 'all', '')).toEqual([ordinary, research, other]);
    expect(filterSessionChoices(sessions, 'general', '')).toEqual([ordinary]);
    expect(filterSessionChoices(sessions, 'research', '')).toEqual([research, other]);
    expect(filterSessionChoices(sessions, 'project', '', project)).toEqual([research]);
    expect(filterSessionChoices(sessions, 'project', '')).toEqual([]);
    expect(filterSessionChoices(sessions, 'all', ' 校准  lab ', undefined, id => id === 'team' ? 'Lab' : '办公室')).toEqual([other]);
  });
  it('isolates positions across identities, workspaces, sessions and projects and evicts stale state', () => {
    const key = sessionPlaceKey('user', research);
    const store = new SessionPlaces<number>(2);
    store.remember(key, 280);
    expect(sessionPlaceKey('user', {...research, is_archived:true})).toBe('');
    for (const alternate of [sessionPlaceKey('other', research), sessionPlaceKey('user', {...research, workspace_id:'b'}),
      sessionPlaceKey('user', {...research, session_id:'a'}), sessionPlaceKey('user', {...research, mode:'general'}),
      sessionPlaceKey('user', {...research, research_id:'new'})]) expect(store.get(alternate)).toBeUndefined();
    store.remember('second', 1); store.remember(key, 420); store.remember('third', 2);
    expect(store.get('second')).toBeUndefined();
    expect(store.get(key)).toBe(420);
    store.retain(new Set(['third']));
    expect(store.get(key)).toBeUndefined();
    expect(store.get('third')).toBe(2);
  });
});

describe('explicit research continuation', () => {
  const ref = {research_id:'drift', experiment_id:'experiment', run_id:'run'};
  const draft: ComposerDraft = {text:'原草稿', files:[], selectedSkills:['skill']};
  it('proposes a non-destructive patch and does not duplicate the same suggestion', () => {
    const request = {...project, prompt:' 核对原文。 ', roundRef:ref};
    const patch = prepareContinuation(draft, request);
    expect(patch).toEqual({text:'原草稿\n\n核对原文。', roundRef:ref});
    expect(prepareContinuation({...draft, ...patch}, request)).toEqual(patch);
    expect(draft.text).toBe('原草稿');
    expect(hasSessionDraft({...draft, text:''})).toBe(true);
    expect(hasSessionDraft({text:' ', files:[], roundRef:ref})).toBe(true);
    expect(hasSessionDraft({text:' ', files:[]})).toBe(false);
  });
  it('does not change the project or replace a prior run in a draft', () => {
    expect(() => prepareContinuation(draft, {...project, roundRef:{...ref, research_id:'other'}})).toThrow(/课题/);
    expect(() => prepareContinuation({...draft, roundRef:ref}, {...project, roundRef:{...ref, run_id:'other'}})).toThrow(/另一轮/);
    expect(prepareContinuation({...draft, roundRef:ref}, project).roundRef).toEqual(ref);
  });
});
