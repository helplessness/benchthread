import { createContext, createSignal, type JSX } from 'solid-js';

// Each renderer owns its composer. Keep the old draft intact while the
// desktop is creating or opening a different station session.
export const [switchingSession, setSwitchingSession] = createSignal(false);

export type SessionFilter = 'all' | 'active' | 'attention' | 'completed';

export type SessionCommand = 'rename' | 'archive' | 'delete' | 'research';
export interface StationCommand {
  id: string;
  action: SessionCommand;
  consume: () => void;
}
export interface StationRow {
  id: string;
  title: string;
  workspace?: string;
  sortGroup: string;
  drop: (target: string) => void;
  updated: number;
  current: boolean;
  enabled: boolean;
  running: boolean;
  attention: boolean;
  outcome?: string;
  pinned: boolean;
  move: (step: number) => void;
  canMove: (step: number) => boolean;
  togglePin: () => void;
  select: (action?: SessionCommand) => void;
}
export type RenderStation = (row: StationRow) => JSX.Element;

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
  stations: (query: () => string, filter: () => SessionFilter, render: RenderStation, grouped: () => boolean) => JSX.Element;
  searchRequest: () => number;
}>();
