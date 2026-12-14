import { createEffect, createMemo, createSignal, on } from 'solid-js';
import { sessionStore, type Session } from './session';
import { projectOf, inProject, sessionPlaceKey, SessionPlaces, type SessionTab } from '../utils/sessionPlaces';

export type BatchLocation = { experimentId: string; recordId: string; batchId: string; revision: number; sha256?: string };
export type SessionReading = {
  file?: { path: string; version: string; top: number };
  source?: { id: string; version: string; tab: string; top: number };
  lists?: Partial<Record<SessionTab, { top: number; version: string }>>;
  batch?: BatchLocation;
  comparison?: [string, string];
};

// Session state is deliberately local to this app instance. The same project
// may have many conversations and even two windows with different views.
export function createSessionPlaces(identity: () => string) {
  const tabs = new SessionPlaces<SessionTab>();
  const readings = new SessionPlaces<SessionReading>();
  const [tabVersion, setTabVersion] = createSignal(0);
  const [recent, setRecent] = createSignal<string[]>([]);
  const current = () => sessionStore.currentSession();
  const keyFor = (session?: Session | null) => sessionPlaceKey(identity(), session);
  const key = createMemo(() => keyFor(current()));
  const project = createMemo(() => projectOf(current()));
  const related = createMemo(() => {
    const scope = project();
    return scope ? sessionStore.sessions().filter(session => inProject(session, scope)) : [];
  });
  const liveKeys = createMemo(() => new Set(sessionStore.sessions().map(keyFor).filter(Boolean)));
  const reading = createMemo(() => {
    const scope = key();
    const value = readings.get(scope) || {};
    readings.remember(scope, value);
    return value;
  });
  createEffect(() => { tabs.retain(liveKeys()); readings.retain(liveKeys()); });
  createEffect(on(key, value => {
    if (!value) return;
    setRecent(previous => [value, ...previous.filter(item => item !== value && liveKeys().has(item))].slice(0, 12));
  }));
  const previous = createMemo(() => {
    const last = recent().find(item => item !== key() && liveKeys().has(item));
    return last ? sessionStore.sessions().find(item => keyFor(item) === last) : undefined;
  });
  const tabFor = (session?: Session | null): SessionTab => {
    tabVersion();
    return tabs.get(keyFor(session)) || 'task';
  };
  const tab = createMemo(() => tabFor(current()));
  const select = (value: SessionTab) => {
    if (!key() || !project() && value !== 'task' || tab() === value) return;
    tabs.remember(key(), value);
    setTabVersion(n => n + 1);
  };
  return { key, keyFor, liveKeys, reading, project, related, previous, tabFor, tab, select };
}

export type SessionPlaceStore = ReturnType<typeof createSessionPlaces>;
