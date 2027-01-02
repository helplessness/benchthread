import type { DownloadResult } from '../clientPlatform';
import type { SourceGrant, SourceReview, SubscriptionState } from './clientSources';
export type DesktopPermissionMode = 'ask' | 'review' | 'full';

export type BrowserCommand = { action: 'attach' | 'detach' | 'close' | 'state' | 'menu' | 'navigate' | 'back' | 'forward' | 'reload' | 'zoom' | 'fit' | 'quick' | 'find' | 'print' | 'screenshot' | 'clear-data' | 'downloads-enabled' | 'reveal-download'; bounds?: { x: number; y: number; width: number; height: number }; url?: string; factor?: number; text?: string; pageToken?: string; forward?: boolean; enabled?: boolean; preview?: boolean; id?: string };
export type BrowserState = { url: string; title: string; loading: boolean; error?: string; failedURL?: string; preview?: string; canGoBack: boolean; canGoForward: boolean; zoom: number; pageToken?: string; quickResult?: string; fitWidth?: boolean; history?: { url: string; title: string; time: number }[]; downloads?: { id: string; name: string; state: string; received: number; total: number }[]; downloadsEnabled?: boolean; attached?: boolean };

interface BrowserBridge {
  panel?: (session: string, command: BrowserCommand) => Promise<BrowserState>;
  control?: (session: string, action: 'takeover' | 'release' | 'return_login' | 'cancel_login' | 'status') => Promise<{ success: boolean; control_mode: 'agent' | 'human'; waiting_login?: boolean }>;
  input?: (session: string, input: { action: 'observe' | 'click' | 'scroll' | 'key' | 'text'; x?: number; y?: number; deltaX?: number; deltaY?: number; key?: string; text?: string }) => Promise<{ success: boolean; screenshot?: string }>;
  onNewTab?: (callback: (url: string) => void) => () => void;
}

export type ComputerState = {
  available: boolean; enabled?: boolean; status: string; driver_generation?: number; control_epoch?: number;
  remembered_apps?: string[];
  action_budget?: { used: number; limit: number };
  active_scope?: { purpose: string; display_name: string; target_label: string; file_root?: string; expires_at: number; remaining_actions: number } | null;
  permissions?: { status: string; accessibility: boolean | null; screen_recording: boolean | null; identity_verified: boolean; attribution: string; host_bundle_id: string; direct_capture_status?: string; host_accessibility?: boolean | null; host_screen_recording?: boolean | null; runtime_mismatch?: boolean };
  pending_approval?: { approval_id: string; revision?: number; task_id: string; operation: string; app?: { bundle_id?: string }; window?: Record<string, unknown>; delivery_mode: string; parameter_digest: string; action_summary?: Record<string, unknown>; expires_at?: number } | null;
};
export type ProjectFolderSet = {revision: number; default_id: string | null; roots: {id: string; path: string; name: string; access: 'ro'|'rw'; available: boolean}[]};
export type ProjectFolderChoice = { id: string; path: string; name: string };
import type { BenchAction, BenchResult, ResourceAction, ResourcePackage } from './benchThread';
import type { SiteAction, SiteResult } from './SiteConnections';
import type { MobileAction, MobileResult } from './MobileSettings';
type DesktopBridge = {
  storage?: (action: 'summary' | 'cache' | 'logs' | 'legacy' | 'reveal') =>
    Promise<{cache?: number; logs?: number | null; legacy?: number; partial?: boolean}>;
  setTheme?: (theme: 'light' | 'dark') => Promise<void>;
  openProject?: () => Promise<{ name: string } | null>;
  selectProjectFolders?: (draftId?: string) => Promise<{ draftId: string; folders: ProjectFolderChoice[] } | null>;
  createProject?: (payload: { draftId: string; name: string; defaultId: string; folders: { id: string; access: 'ro'|'rw' }[] })
    => Promise<{ name: string; warning?: string } | null>;
  discardProjectFolders?: (draftId: string) => Promise<void>;
  addProjectFolder?: (workspaceId: string) => Promise<string | null>;
  projectFolders?: (workspaceId: string, change?: {id: string; action: 'ro'|'rw'|'default'|'remove'; revision: number}) => Promise<ProjectFolderSet>;
  projectInput?: (workspaceId: string) => Promise<string | null>;
  chatPermissions?: (sessionId: string, mode?: DesktopPermissionMode) => Promise<{
    mode: DesktopPermissionMode; active_mode: DesktopPermissionMode | null;
  }>;
  benchThread?: {
    (payload: BenchAction): Promise<BenchResult>;
    (payload: ResourceAction): Promise<{packages?:ResourcePackage[]; installed?:boolean; error?:string}>;
  };
  siteAccount?: (payload: SiteAction) => Promise<SiteResult>;
  mobileAccess?: (payload: MobileAction) => Promise<MobileResult>;
  modelSettings?: (payload: Record<string, unknown>) => Promise<{ok?: boolean; text_verified?: boolean; message?: string; services?: DesktopModelService[]; default_chat?: string; default_embedding?: string; default_decision?: string; secure_storage?: boolean; embedding_local_only?: boolean; subscriptions?: SubscriptionState; review?: SourceReview; active_grant?: SourceGrant; revision?: string; site_catalog?: {groups: import('../components/composer/BenchModelPicker').StationGroup[]; epoch:string}; site_ref?: string}>;
  browserPanel?: BrowserBridge['panel'];
  onBrowserNewTab?: BrowserBridge['onNewTab'];
  workspace: (workspaceId: string, action: 'finder' | 'terminal') => Promise<void>;
  revealFile: (workspaceId: string, path: string) => Promise<void>;
  resolveFile: (workspaceId: string, path: string) => Promise<{ path: string }>;
  openFile: (workspaceId: string, path: string, chooseApp?: boolean) => Promise<void>;
  copyFilePath: (workspaceId: string, path: string) => Promise<{ path: string }>;
  copyText?: (text: string) => Promise<{ success: boolean }>;
  copyImage?: (png: Uint8Array) => Promise<void>;
  saveFile: (resource: { path: string; workspaceId?: string; jobId?: string; root?: string }) => Promise<void>;
  onDownloadResult?: (callback: (result: DownloadResult) => void) => () => void;
  taskReceipts?: () => Promise<Record<string, string>>;
  updateTaskReceipt?: (key: string, value: string | null) => Promise<void>;
  notify: (event: { id: string; title: string; body: string }) => Promise<boolean>;
  researchNotificationAccess?: (request:boolean)=>Promise<import('../api/researchControl').NativeAccess>;
  notifyResearch?: (event:{id:string;purpose:string})=>Promise<import('../api/researchControl').PopupReceipt>;
  dismissTaskNotice?: (id: string) => Promise<void>;
  browserControl?: BrowserBridge['control'];
  browserInput?: BrowserBridge['input'];
  onNotification: (callback: (id: string) => void) => () => void;
  computerPreview?: () => Promise<{ image: string; app: string; observed_at?: number } | null>;
  computerStatus?: () => Promise<ComputerState>;
  computerOpenPermission?: (permission: 'accessibility' | 'screen_recording') => Promise<{ success: boolean }>;
  computerRefreshPermissions?: () => Promise<ComputerState>;
  computerSetEnabled?: (enabled: boolean) => Promise<ComputerState>;
  computerControl?: (action: 'pause' | 'takeover' | 'emergency_stop' | 'forget_apps') => Promise<ComputerState>;
  computerGrant?: (grant: { approval_id: string; task_id: string; operation: string; parameter_digest: string; remember_control?: boolean; remember_app?: boolean; allow_foreground?: boolean; duration?: 'ten_minutes' | 'task'; local_preview?: boolean; navigation?: boolean; single_message?: { recipient: string; text: string } }) => Promise<{ success: boolean; state: ComputerState }>;
  computerReject?: (approval: { approval_id: string; parameter_digest: string }) => Promise<ComputerState>;
  onComputerStatus?: (callback: (state: ComputerState) => void) => () => void;
  computerPanelRequest?: () => Promise<{ request_id: number | null; reason?: 'permissions' | 'approval' }>;
  computerPanelAck?: (requestId: number) => Promise<{ success: boolean }>;
  onComputerPanelOutside?: (callback: () => void) => () => void;
  onComputerPanelOpen?: (callback: (request: { request_id: number; reason?: 'permissions' | 'approval' }) => void) => () => void;
};
declare global { interface Window { tcodeDesktop?: DesktopBridge } }
export const desktop = typeof window === 'undefined' ? undefined : window.tcodeDesktop;
export type DesktopModelService = {id:string;name:string;kind:'chat'|'embedding'|'decision';protocol:'openai_compatible'|'ollama'|'anthropic'|'typesafe'|'openrouter'|'vjev';base_url:string;models:string[];key_saved?:boolean;goal_rsi?:boolean};
if (desktop && typeof document !== 'undefined') document.documentElement.dataset.desktop = 'true';
