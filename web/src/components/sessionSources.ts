import { createContext, type JSX } from 'solid-js';

export type SessionFilter = 'all' | 'active' | 'attention' | 'completed';

// The installed shell supplies station groups in the existing session scroller.
// Web and single-site session lists keep their native behavior.
export const SessionSources = createContext<{
  combined: () => boolean;
  onLocal: () => void;
  homeAction: () => void;
  historyAction: () => void;
  currentLocal: () => boolean;
  currentSite?: () => string;
  localOpen: () => boolean;
  home: JSX.Element;
  stations: (query: () => string, filter: () => SessionFilter) => JSX.Element;
  searchRequest: () => number;
}>();
