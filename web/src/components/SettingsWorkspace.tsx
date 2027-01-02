import { capabilities, namedSite, pageAvailable, siteUser } from '../siteSession';
import { siteTargets, siteDirectTools, type DirectTool, type Target } from '../api/compute';
import { inputTypes } from '../api/computeFiles';
import { resourceSummary } from '../api/resourceCatalog';
import SiteResources from '../web/SiteResources';
import { SettingsFormDialog, confirmAction } from './FeedbackDialog';
import { verificationStageLabels, verificationStageStatus, verificationEffectiveLabel, type VerificationSettings } from '../utils/verificationSettings';
import { For, Index, Show, createEffect, createSignal, onCleanup, onMount } from 'solid-js';
import MCPAndSkillsPanel from './MCPAndSkillsPanel';
import PluginAsyncTargetsSettings from './PluginAsyncTargetsSettings';
import RsiSettings from './RsiSettings';
import MCPFileTransferEditor from './MCPFileTransferEditor';
import DynamicHeadersEditor from './DynamicHeadersEditor';
import type { DynamicHeaders } from '../api/capabilities';
import type { MCPFileTransfer } from '../api/capabilities';
import SiteToolSettings, { toolChanges, type ToolEdits } from './SiteToolSettings';
import { deleteMCPConfig, getMCPConfig, reloadMCPConfig, testMCPConnection, saveMCPConfig, type MCPConfigServer } from '../api/client';
import { ontologyRequest } from '../api/ontology';
import { useClientPlatform } from '../clientPlatform';
import { getAgents, getChatRuntimes, getModels, selectModel, type ModelOption } from '../api/catalog';
import { modelDisplayLabel } from './composer/modelSelection';
import { autoSwarmAvailability } from '../utils/schedulerCapabilities';
import SchedulerOptions from './composer/SchedulerOptions';
import { sessionStore } from '../stores/session';
import { announcePreferenceChange, preferenceKeys, readBooleanPreference, readPreference, savePreference } from '../utils/userPreferences';
import { agentDisplayLabel } from './composer/executionLabels';
import { canvasPreference, type CanvasStyle } from '../api/canvas';
import WebModelSettings from './WebModelSettings';
import FeishuSettings from './FeishuSettings';
import ResearchSettings from './ResearchSettings';
import WebSearchSettings from './WebSearchSettings';
import WebStorageSettings from './StorageSettings';
import AccountSecuritySettings from './AccountSecuritySettings';
import { listTenantMembers, type AuthUser, type TenantMember } from '../api/auth';
import PersonalArtifactBinding from './PersonalArtifactBinding';

import { availableSettingsSections, settingsGroups, type SettingsSection } from '../utils/settingsSections';

import { SettingsIcon } from './SettingsIcon';
import './SettingsDesign.css';

type HeaderRow = { name: string; value: string };

export default function SettingsWorkspace(props: {
  initialSection?: SettingsSection;
  onOpenTasks?:()=>void;
  onOpenResearch?:()=>void;
  section?: SettingsSection;
  onSectionChange?: (section: SettingsSection) => void;
  workspaceId?: string;
  account?: AuthUser;
  onPasswordSaved?: () => void;
} = {}) {
  const platform = useClientPlatform();
  const desktop = platform.surface === 'desktop';
  const ModelSettings = platform.ModelSettings;
  const StorageSettings = platform.StorageSettings || WebStorageSettings;
  const MobileSettings = platform.MobileSettings;
  const InternetContentSettings = platform.InternetContentSettings;
  const [localSection, setLocalSection] = createSignal<SettingsSection>(props.initialSection || 'mcp');
  const siteAdmin = () => Boolean(namedSite && siteUser()?.site_admin && (capabilities()?.site_mcp || capabilities()?.site_direct));
  const ordinaryMcp = () => !namedSite || Boolean(siteUser()?.site_admin && capabilities()?.execution);
  const manageMcp = () => siteAdmin() || ordinaryMcp();
  const permitted = (key: SettingsSection) => key === 'mobile' ? Boolean(!namedSite && MobileSettings) : !namedSite || (key === 'mcp' ? pageAvailable(key) :
    !['feishu', 'rsi', 'research'].includes(key) &&
    (siteUser()?.site_admin || !['websearch', 'desktop', 'internet-content'].includes(key))
  );
  const section = () => permitted(props.section ?? localSection()) ? (props.section ?? localSection()) : 'general';
  const setSection = (next: SettingsSection) => {
    if (next === 'models') setModelPanel('sources');
    if (props.onSectionChange) props.onSectionChange(next);
    else setLocalSection(next);
  };
  const [query, setQuery] = createSignal('');
  let providers: HTMLDetailsElement | undefined;
  const [modelPanel, setModelPanel] = createSignal<'sources'|'services'|'execution'>('sources');
  const modelTabs = [['sources','模型来源'],['services','我的模型'],['execution','执行设置']] as const;
  let focusDecision = false;
  const revealDecision = () => {
    if (!focusDecision) return;
    const target = content?.querySelector<HTMLElement>('[data-service-kind="decision"]');
    if (!target) return;
    focusDecision = false;
    target.scrollIntoView({block:'center'});
    target.querySelector('button')?.focus({preventScroll:true});
  };
  const modelsChanged = () => {
    window.dispatchEvent(new Event('tcode:model-source-changed'));
    announcePreferenceChange();
    void getModels(sessionStore.currentSessionId() || undefined, props.workspaceId)
      .then(data => { setModels(data.models); setSelectedModel(data.current_model); })
      .catch(() => setStatus('模型列表刷新失败，请重新打开设置'));
  };
  const showDecisions = () => {
    setQuery('');
    setSection('models');
    if (ModelSettings) {
      focusDecision = true;
      setModelPanel('services');
      queueMicrotask(revealDecision);
      return;
    }
    queueMicrotask(() => {
      if (!providers?.isConnected) return;
      providers.open = true;
      providers.querySelector<HTMLElement>('[data-service-kind="decision"]')?.scrollIntoView({block:'center'});
    });
  };
  let settingsSearch!: HTMLInputElement;
  const clearSearch = () => { setQuery(''); settingsSearch.focus(); };
  createEffect(() => {
    if (props.section === undefined) setLocalSection(props.initialSection || 'mcp');
  });
  const [compact, setCompact] = createSignal(localStorage.getItem('tcode.settings.compact') === '1');
  const [notify, setNotify] = createSignal(localStorage.getItem('tcode.settings.notify') !== '0');
  const [inAppNotify, setInAppNotify] = createSignal(localStorage.getItem('tcode.settings.inAppNotify') !== '0');
  const [reduceMotion, setReduceMotion] = createSignal(localStorage.getItem('tcode.settings.reduceMotion') === '1');
  const [composerPredictions, setComposerPredictions] = createSignal(readBooleanPreference(preferenceKeys.composerPredictions, true));
  const [generateIntelligentUI, setGenerateIntelligentUI] = createSignal(true);
  const [canvasStyle, setCanvasStyle] = createSignal<CanvasStyle | 'default'>('default');
  const [canvasDefault, setCanvasDefault] = createSignal<CanvasStyle>('clay');
  const [canvasPreferenceReady, setCanvasPreferenceReady] = createSignal(false);
  const [defaultMcpMode, setDefaultMcpMode] = createSignal<'auto' | 'direct' | 'async'>((localStorage.getItem('tcode.settings.mcpMode') as 'auto' | 'direct' | 'async') || 'async');
  const [reasoning, setReasoning] = createSignal<'minimal'|'low'|'medium'|'high'>(readPreference(preferenceKeys.reasoning, 'medium'));
  const [scheduler, setScheduler] = createSignal<'supervisor'|'chain'|'swarm'|'auto_swarm_builder'>(readPreference(preferenceKeys.scheduler, 'supervisor'));
  const [schedulerCapabilities, setSchedulerCapabilities] = createSignal<Record<string, unknown>>();
  const autoSwarm = () => autoSwarmAvailability(schedulerCapabilities());
  const [defaultAgent, setDefaultAgent] = createSignal<string>(readPreference(preferenceKeys.agent, 'build'));
  const [agents, setAgents] = createSignal<{ name: string; description?: string }[]>([]);
  const [officeAnimations, setOfficeAnimations] = createSignal(readBooleanPreference(preferenceKeys.officeAnimations, true));
  const [officePauseInactive, setOfficePauseInactive] = createSignal(readBooleanPreference(preferenceKeys.officePauseInactive, true));
  const [officeRememberZoom, setOfficeRememberZoom] = createSignal(readBooleanPreference(preferenceKeys.officeRememberZoom, true));
  const [structureAgent, setStructureAgent] = createSignal(readBooleanPreference(preferenceKeys.structureAgent, false));
  const [structureAgentStatus, setStructureAgentStatus] = createSignal(readBooleanPreference(preferenceKeys.structureAgentStatus, true));
  const [structureRepresentation, setStructureRepresentation] = createSignal<'cartoon'|'ball-and-stick'|'molecular-surface'|'spacefill'|'line'>(readPreference(preferenceKeys.structureRepresentation, 'cartoon'));
  const [structureRememberScene, setStructureRememberScene] = createSignal(readBooleanPreference(preferenceKeys.structureRememberScene, true));
  const [structureMeasurementPrecision, setStructureMeasurementPrecision] = createSignal<'1'|'2'|'3'>(readPreference(preferenceKeys.structureMeasurementPrecision, '3'));
  const [models, setModels] = createSignal<ModelOption[]>([]);
  const [selectedModel, setSelectedModel] = createSignal('');
  const [ontologyPolicy, setOntologyPolicy] = createSignal({ public: true, private: true });
  const [learningEnabled, setLearningEnabled] = createSignal(true);
  const [resultVerification, setResultVerification] = createSignal(true);
  const [verificationMode, setVerificationMode] = createSignal<'light' | 'standard' | 'strict'>('standard');
  const [resultVerificationReady, setResultVerificationReady] = createSignal(false);
  const [savedVerification, setSavedVerification] = createSignal<VerificationSettings>();
  const [learningEditable, setLearningEditable] = createSignal(true);
  type ArtifactEntry = { service_id: string; name: string; url: string; token_env: string; targets: string; auth_mode?: 'personal-tokens' };
  const emptyArtifact: ArtifactEntry = { service_id: '', name: '', url: '', token_env: '', targets: '' };
  const [personalAvailable, setPersonalAvailable] = createSignal(false);
  const [myBindings, setMyBindings] = createSignal<string[]>([]);
  const [savedBindings, setSavedBindings] = createSignal<string[]>([]);
  const [artifactServices, setArtifactServices] = createSignal<ArtifactEntry[]>([]);
  const [defaultArtifact, setDefaultArtifact] = createSignal('');
  const [artifactDraft, setArtifactDraft] = createSignal<{ original?: ArtifactEntry; entry: ArtifactEntry; useAsDefault: boolean }>();
  const removedBindings = () => savedBindings().filter(id =>
    !artifactServices().some(entry => entry.service_id === id && entry.auth_mode === 'personal-tokens'));
  function updateBinding(id: string, bound: boolean) {
    const update = (ids: string[]) => [...ids.filter(key => key !== id), ...(bound ? [id] : [])];
    setMyBindings(update);
    setSavedBindings(update);
  }
  const isDefaultArtifact = (entry?: ArtifactEntry) => Boolean(entry?.service_id && entry.service_id === defaultArtifact());
  const editArtifact = (original?: ArtifactEntry) => {
    setStatus('');
    setArtifactDraft({ original, entry: original || emptyArtifact, useAsDefault: isDefaultArtifact(original) });
  };
  const [artifactSaving, setArtifactSaving] = createSignal(false);
  const [artifactEditable, setArtifactEditable] = createSignal(true);
  type ArtifactCheck = { state: string; reason: string; tested_at?: string };
  const [artifactChecks, setArtifactChecks] = createSignal(new Map<ArtifactEntry, ArtifactCheck>());
  async function testArtifact(entry: ArtifactEntry) {
    const setCheck = (check: ArtifactCheck) => setArtifactChecks(previous => new Map(previous).set(entry, check));
    setCheck({ state: 'checking', reason: '' });
    try {
      const response = await fetch('/api/artifact-services/test', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service_id: entry.service_id, url: entry.url, token_env: entry.token_env }),
      });
      if (!response.ok) throw new Error('test unavailable');
      const check = await response.json();
      if (artifactServices().includes(entry)) setCheck(check);
    } catch {
      if (artifactServices().includes(entry)) setCheck({ state: 'failed', reason: '无法测试，请检查登录权限或后端连接。' });
    }
  }
  const artifactConfigUrl = platform.artifactConfigUrl;
  const updateArtifact = (patch: Partial<ArtifactEntry>) =>
    setArtifactDraft(draft => draft && { ...draft, entry: { ...draft.entry, ...patch } });
  const [desktopConfigAvailable, setDesktopConfigAvailable] = createSignal(false);
  const [servers, setServers] = createSignal<MCPConfigServer[]>([]);
  const [serviceQuery, setServiceQuery] = createSignal('');
  const matchingServices = () => {
    const text = serviceQuery().trim().toLowerCase();
    return text ? servers().filter(server => server.name.toLowerCase().includes(text)) : servers();
  };
  const boundFileServers = () => mcpListState() === 'ready' ? servers().filter(server => server.personal_artifact) : [];
  const [mcpListState, setMcpListState] = createSignal<'loading' | 'ready' | 'failed'>('loading');
  const [canEdit, setCanEdit] = createSignal(false);
  const [configFile, setConfigFile] = createSignal('');
  const [editing, setEditing] = createSignal<string | null>(null);
  const [name, setName] = createSignal('');
  const [url, setUrl] = createSignal('');
  const [transport, setTransport] = createSignal<'streamable-http' | 'sse'>('streamable-http');
  const [invocationMode, setInvocationMode] = createSignal<'auto' | 'direct' | 'async'>('direct');
  const [fileTransfer, setFileTransfer] = createSignal<MCPFileTransfer | null>(null);
  const [personalFiles, setPersonalFiles] = createSignal(false);
  const [personalToken, setPersonalToken] = createSignal('');
  const [policySource, setPolicySource] = createSignal<MCPConfigServer>();
  const [toolEdits, setToolEdits] = createSignal<ToolEdits>({});
  const [connection, setConnection] = createSignal<'ordinary'|'async'|'direct'>('ordinary');
  const stationMcp = () => connection() !== 'ordinary';
  const [siteToken, setSiteToken] = createSignal('');
  const [access, setAccess] = createSignal<string[]>(['*']);
  const [members, setMembers] = createSignal<TenantMember[]>();
  const [memberError, setMemberError] = createSignal(false);
  async function loadMembers() {
    const user = siteUser();
    if (!siteAdmin() || !user) return;
    setMemberError(false);
    try {
      const rows = await listTenantMembers(user.tenant_id);
      if (siteUser() === user) setMembers(rows.filter(row => row.user_status === 'active' && row.membership_status === 'active'));
    } catch { setMemberError(true); }
  }
  const [enabled, setEnabled] = createSignal(true);
  const [connectTimeout, setConnectTimeout] = createSignal(10000);
  const [timeout, setTimeout] = createSignal(30000);
  const [headers, setHeaders] = createSignal<HeaderRow[]>([]);
  const [dynamicHeaders, setDynamicHeaders] = createSignal<DynamicHeaders>({});
  const [existingHeaders, setExistingHeaders] = createSignal<string[]>([]);
  const [status, updateStatus] = createSignal('');
  const [statusSuccess, setStatusSuccess] = createSignal(false);
  const setStatus = (message: string) => { setStatusSuccess(false); updateStatus(message); };
  const savedStatus = (message: string) => { updateStatus(message); setStatusSuccess(true); };
  const [busy, setBusy] = createSignal(false);

  const loadMcp = async () => {
    try {
      const data = await getMCPConfig(props.workspaceId);
      setServers(data.servers.filter(row => ordinaryMcp() || row.site_async || row.site_direct)); setCanEdit(data.can_edit); setConfigFile(data.config_file); setMcpListState('ready');
    } catch (error) { setMcpListState('failed'); setStatus(error instanceof Error ? error.message : 'MCP 配置加载失败'); }
  };
  onMount(() => {
    void getChatRuntimes(sessionStore.currentSessionId() || undefined, props.workspaceId).then(data => {
      setSchedulerCapabilities(data.runtimes.find(item => item.runtime_id === 'tcode-native')?.capabilities);
      if (!autoSwarm().available && scheduler() === 'auto_swarm_builder') setScheduler('supervisor');
    }).catch(() => {
      setSchedulerCapabilities(undefined);
      if (scheduler() === 'auto_swarm_builder') setScheduler('supervisor');
    });
    if (!namedSite) {
      void fetch('/api/config/result-verification').then(async response => {
        const data = await response.json();
        if (!response.ok) throw new Error('结果验证设置加载失败');
        setResultVerification(data.enabled); setVerificationMode(data.mode || 'standard'); setResultVerificationReady(true);
        setSavedVerification(data);
      }).catch(error => setStatus(error instanceof Error ? error.message : '结果验证设置加载失败'));
      void canvasPreference().then(value => {
        setGenerateIntelligentUI(value.enabled);
        setCanvasStyle(value.style || 'default'); setCanvasDefault(value.default_style); setCanvasPreferenceReady(true);
      }).catch(error => setStatus(error instanceof Error ? error.message : '智能 UI 设置加载失败'));
    } else setCanvasPreferenceReady(true);
    if (manageMcp()) void loadMcp();
    void getModels(sessionStore.currentSessionId() || undefined, props.workspaceId).then(data => { setModels(data.models); setSelectedModel(data.current_model); }).catch(() => setStatus('模型配置暂不可用'));
    void getAgents(sessionStore.currentSessionId() || undefined, props.workspaceId).then(data => {
      const available = Array.isArray(data) ? data.filter(item => item?.name) : [];
      setAgents(available);
      if (!available.some(item => item.name === defaultAgent())) setDefaultAgent(available.some(item => item.name === 'build') ? 'build' : (available[0]?.name || 'build'));
    }).catch(() => setStatus('Agent 列表暂不可用'));
    if (!permitted('desktop')) return;
    fetch(artifactConfigUrl).then(async response => {
      if (!response.ok) throw new Error('配置接口不可用');
      const data = await response.json();
      const services = data.artifact_services || (data.artifact_service_url ? { default: { url: data.artifact_service_url } } : {});
      setArtifactServices(Object.entries(services).map(([service_id, value]) => {
        const entry = value as Partial<ArtifactEntry>;
        return { service_id, name: entry.name || service_id, url: entry.url || '', token_env: entry.token_env || '', auth_mode: entry.auth_mode,
          targets: Object.entries(data.artifact_target_services || {}).filter(([, id]) => id === service_id).map(([target]) => target).join(', ') };
      }));
      setDefaultArtifact(data.artifact_default_service_id ?? (data.artifact_service_url ? 'default' : ''));
      setArtifactEditable(data.can_edit !== false);
      setPersonalAvailable(data.personal_available === true);
      setMyBindings(data.personal_bound || []);
      setSavedBindings(data.personal_saved || []);
      setDesktopConfigAvailable(true);
    }).catch(() => setStatus('远端服务配置暂不可用'));
  });
  createEffect(() => {
    const workspace = props.workspaceId;
    const sessionId = sessionStore.currentSessionId();
    if (!workspace) return;
    void ontologyRequest<{ public: boolean; private: boolean }>(workspace, '/source-policy')
      .then(policy => setOntologyPolicy({ public: policy.public, private: policy.private }))
      .catch(() => setStatus('本体知识源设置暂不可用'));
    if (!sessionId) return;
    const params = new URLSearchParams({ session_id: sessionId, workspace_id: workspace });
    void fetch(`/api/config/learning?${params}`).then(async response => {
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(String(data.detail || '本地经验学习设置加载失败'));
      setLearningEnabled(Boolean(data.enabled));
      setLearningEditable(data.editable !== false);
    }).catch(error => setStatus(error instanceof Error ? error.message : '本地经验学习设置加载失败'));
  });

  const saveLocal = async () => {
    if (!canvasPreferenceReady() || busy()) return;
    setBusy(true);
    setStatus('正在保存…');
    try {
    if (!namedSite) {
      const saved = await canvasPreference({ style: canvasStyle() === 'default' ? null : canvasStyle() as CanvasStyle, enabled: generateIntelligentUI() });
      setGenerateIntelligentUI(saved.enabled);
      setCanvasDefault(saved.default_style);
    }
    localStorage.setItem('tcode.settings.compact', compact() ? '1' : '0');
    localStorage.setItem('tcode.settings.reduceMotion', reduceMotion() ? '1' : '0');
    document.documentElement.dataset.compact = compact() ? 'true' : 'false';
    document.documentElement.dataset.reduceMotion = reduceMotion() ? 'true' : 'false';
    savedStatus('常规偏好已保存');
    announcePreferenceChange();
    } catch (error) { setStatus(error instanceof Error ? error.message : '常规偏好保存失败'); }
    finally { setBusy(false); }
  };
  const saveComposerPredictions = (enabled: boolean) => {
    try {
      savePreference(preferenceKeys.composerPredictions, enabled);
      setComposerPredictions(enabled);
      announcePreferenceChange();
    } catch {
      setStatus('下一条消息建议设置保存失败');
    }
  };
  const saveNotifications = () => {
    localStorage.setItem('tcode.settings.notify', notify() ? '1' : '0');
    localStorage.setItem('tcode.settings.inAppNotify', inAppNotify() ? '1' : '0');
    window.dispatchEvent(new CustomEvent('tcode:settings-changed'));
    savedStatus('通知偏好已保存');
  };
  const saveArtifacts = async (entries: ArtifactEntry[], defaultId: string) => {
    if (artifactSaving() || !artifactEditable()) return;
    const services: Record<string, { name: string; url: string; token_env: string; auth_mode?: string }> = Object.create(null);
    const routes: Record<string, string> = Object.create(null);
    for (const item of entries) {
      const id = item.service_id.trim();
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(id) || id in services) { setStatus('服务 ID 无效或重复，请使用 1–64 位字母、数字、点、下划线或连字符。'); return; }
      services[id] = { name: item.name.trim() || id, url: item.url.trim(), token_env: item.token_env.trim(), auth_mode: item.auth_mode };
      for (const target of item.targets.split(/[,，\n]/).map(value => value.trim()).filter(Boolean)) {
        if (target === '*') { setStatus('请填写具体的 MCP 名称，或留空。'); return; }
        if (target in routes) { setStatus(`MCP ${target} 只能绑定一个 Artifact 服务。`); return; }
        routes[target] = id;
      }
    }
    if (defaultId && !(defaultId in services)) { setStatus('请选择默认 Artifact 服务。'); return; }
    setArtifactSaving(true); setStatus('正在保存…');
    try {
      const response = await fetch(artifactConfigUrl, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ artifact_services: services, artifact_default_service_id: defaultId, artifact_target_services: routes }) });
      const data = await response.json().catch(() => ({}));
      if (response.ok) {
        setArtifactServices(entries);
        setDefaultArtifact(defaultId);
        setArtifactDraft(undefined);
        savedStatus(`Artifact 配置已保存，重启${desktop ? '本地服务' : 'BenchThread 服务'}后生效；请先等待运行中的任务结束。`);
      }
      else setStatus(String(data.detail || '保存失败'));
    } catch { setStatus('保存失败，请检查本地服务连接；当前编辑内容已保留。'); }
    finally { setArtifactSaving(false); }
  };
  const saveArtifactDraft = () => {
    const draft = artifactDraft();
    if (!draft) return;
    const { original, useAsDefault } = draft;
    const entry = { ...draft.entry, service_id: draft.entry.service_id.trim(), url: draft.entry.url.trim() };
    const entries = original ? artifactServices().map(item => item === original ? entry : item) : [...artifactServices(), entry];
    const defaultId = useAsDefault ? entry.service_id : isDefaultArtifact(original) ? '' : defaultArtifact();
    void saveArtifacts(entries, defaultId);
  };
  const removeArtifact = async (entry: ArtifactEntry) => {
    if (!await confirmAction(`移除“${entry.name || entry.service_id}”的连接配置？远端文件会保留。`, { confirmLabel: '移除配置' })) return;
    await saveArtifacts(artifactServices().filter(item => item !== entry), isDefaultArtifact(entry) ? '' : defaultArtifact());
  };
  const saveExecution = async () => {
    savePreference(preferenceKeys.mcpMode, defaultMcpMode());
    savePreference(preferenceKeys.agent, defaultAgent());
    savePreference(preferenceKeys.reasoning, reasoning());
    savePreference(preferenceKeys.scheduler, scheduler());
    const currentSessionId = sessionStore.currentSessionId();
    if (currentSessionId) {
      sessionStore.updateSessionReasoningEffort(currentSessionId, reasoning());
      sessionStore.updateSessionSchedulerMode(currentSessionId, scheduler());
    } else {
      sessionStore.setSelectedReasoningEffort(reasoning());
      sessionStore.setSelectedSchedulerMode(scheduler());
    }
    setBusy(true); setStatus('正在保存…');
    try {
      const response = await fetch('/api/config/result-verification', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: resultVerification(), mode: verificationMode() }),
      });
      if (!response.ok) throw new Error('结果验证设置保存失败');
      const saved: VerificationSettings = await response.json();
      setSavedVerification(saved);
      setResultVerification(saved.enabled); setVerificationMode(saved.mode);
      if (selectedModel()) await selectModel(selectedModel(), sessionStore.currentSessionId() || undefined, props.workspaceId);
      announcePreferenceChange();
      savedStatus('模型与执行偏好已保存，立即用于当前任务和后续新任务');
    } catch (error) { setStatus(error instanceof Error ? error.message : '保存失败'); }
    finally { setBusy(false); }
  };
  const saveCollaboration = () => {
    savePreference(preferenceKeys.officeAnimations, officeAnimations()); savePreference(preferenceKeys.officePauseInactive, officePauseInactive()); savePreference(preferenceKeys.officeRememberZoom, officeRememberZoom());
    announcePreferenceChange(); savedStatus('协作偏好已保存并生效');
  };
  const saveStructure = () => {
    savePreference(preferenceKeys.structureAgent, structureAgent()); savePreference(preferenceKeys.structureAgentStatus, structureAgentStatus()); savePreference(preferenceKeys.structureRepresentation, structureRepresentation()); savePreference(preferenceKeys.structureRememberScene, structureRememberScene()); savePreference(preferenceKeys.structureMeasurementPrecision, structureMeasurementPrecision());
    announcePreferenceChange(); savedStatus('三维结构偏好已保存并生效');
  };
  const saveKnowledge = async () => {
    const sessionId = sessionStore.currentSessionId();
    if (!props.workspaceId || !sessionId) { setStatus('请先选择工作区并新建任务'); return; }
    setBusy(true); setStatus('正在保存…');
    try {
      await ontologyRequest(props.workspaceId, '/source-policy', ontologyPolicy());
      if (learningEditable()) {
        const params = new URLSearchParams({ session_id: sessionId, workspace_id: props.workspaceId });
        const response = await fetch(`/api/config/learning?${params}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: learningEnabled() }) });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(String(data.detail || '本地经验学习设置保存失败'));
      }
      announcePreferenceChange();
      savedStatus('本体知识与本地经验学习设置已保存，无需重启');
    }
    catch (error) { setStatus(error instanceof Error ? error.message : '保存失败'); }
    finally { setBusy(false); }
  };
  const resetEditor = () => {
    setPolicySource(undefined); setToolEdits({});
    setAccess(['*']); setSiteToken(''); setConnection(!siteAdmin() ? 'ordinary' : capabilities()?.site_mcp ? 'async' : 'direct'); setMembers(undefined);
    setMemberError(false); setPersonalToken(''); setPersonalFiles(false); setEditing(null); setName(''); setUrl(''); setTransport('streamable-http'); setInvocationMode('direct'); setEnabled(true); setConnectTimeout(10000); setTimeout(30000); setHeaders([]); setDynamicHeaders({}); setFileTransfer(null); setExistingHeaders([]); };
  const mcpDraftState = () => JSON.stringify([
    name(), url(), transport(), invocationMode(), enabled(), connectTimeout(), timeout(),
    connection(), siteToken(), access(), toolEdits(),
    headers().filter(row => row.name || row.value), dynamicHeaders(), fileTransfer(), personalFiles(), personalToken(),
  ]);
  const [initialMcpState, setInitialMcpState] = createSignal('');
  const queueOnly = () => servers().some(server => server.name === editing() && server.job_protocol_only);
  const editServer = (server?: MCPConfigServer) => {
    setStatus('');
    if (!server) { resetEditor(); setInitialMcpState(mcpDraftState()); setEditing(''); return; }
    setPolicySource(server.site_async ? server : undefined); setToolEdits({});
    setConnection(server.site_direct ? 'direct' : server.site_async ? 'async' : 'ordinary');
    setAccess(server.members || ['*']);
    setSiteToken('');
    if (stationMcp() && !access().includes('*')) void loadMembers();
    setPersonalFiles(Boolean(server.personal_artifact)); setPersonalToken('');
    setEditing(server.name); setName(server.name); setUrl(server.url); setTransport(server.transport); setInvocationMode(server.invocation_mode); setEnabled(server.enabled);
    setConnectTimeout(server.connect_timeout); setTimeout(server.timeout); setExistingHeaders(server.header_names); setHeaders([]); setFileTransfer(server.file_transfer || null); setDynamicHeaders(server.dynamic_headers || {});
    if (server.job_protocol_only) { setInvocationMode('async'); setTransport('streamable-http'); setFileTransfer(null); }
    setInitialMcpState(mcpDraftState());
  };
  const saveServer = async () => {
    if (busy()) return;
    const serverName = editing() || name().trim();
    if (!serverName || !url().trim()) { setStatus('请填写服务名称和地址'); return; }
    setBusy(true); setStatus(stationMcp() && editing() ? '正在保存…' : '正在保存并连接…');
    try {
      if (stationMcp()) {
        if (!access().length) { setStatus('请选择可使用的成员'); return; }
        await saveMCPConfig(serverName, {
          ...(connection() === 'direct' ? {site_direct: true as const} :
            {site_async: true as const, ...toolChanges(policySource(), toolEdits())}),
          url: url().trim(), enabled: enabled(), members: access(),
          token: siteToken().trim() || undefined, create_only: !editing(),
        });
        resetEditor(); await loadMcp(); savedStatus('站点 MCP 已保存');
        return;
      }
      const secretHeaders = Object.fromEntries(headers().filter(row => row.name.trim() && row.value).map(row => [row.name.trim(), row.value]));
      if (desktop && personalFiles() && personalToken().trim()) secretHeaders.Authorization = 'Bearer ' + personalToken().trim();
      await saveMCPConfig(serverName, { url: url().trim(), transport: transport(), invocation_mode: invocationMode(), submit_via: 'job-protocol-mcp', enabled: enabled(), connect_timeout: connectTimeout(), timeout: timeout(), headers: secretHeaders, dynamic_headers: dynamicHeaders(), file_transfer: fileTransfer(), ...(!editing() ? { create_only: true } : {}), ...(desktop ? {personal_artifact: personalFiles()} : {}) }, props.workspaceId);
      const adapterRequired = fileTransfer()?.receiver === 'server_paths';
      const statusText = queueOnly() ? '服务已保存。请测试异步接入，确认 Job Protocol 已登记此服务。'
        : adapterRequired ? '配置已保存，但文件传输尚未接通：需要服务器适配器' : 'MCP 已保存，连接配置已重新加载（未提交计算）';
      resetEditor(); await loadMcp(); savedStatus(statusText);
    } catch (error) { setStatus(error instanceof Error ? error.message : '保存失败'); }
    finally { setBusy(false); }
  };
  const removeServer = async (serverName: string) => {
    if (!await confirmAction(`删除 MCP“${serverName}”？`)) return;
    setBusy(true);
    try { await deleteMCPConfig(serverName, props.workspaceId); resetEditor(); await loadMcp(); setStatus('MCP 已删除'); }
    catch (error) { setStatus(error instanceof Error ? error.message : '删除失败'); }
    finally { setBusy(false); }
  };
  const addHeader = () => setHeaders(rows => [...rows, { name: '', value: '' }]);
  const updateHeader = (index: number, field: keyof HeaderRow, value: string) => setHeaders(rows => rows.map((row, i) => i === index ? { ...row, [field]: value } : row));
  const tip = (text: string) => <span class="settings-tip" tabindex="0" title={text} aria-label={`提示：${text}`} onClick={event=>event.preventDefault()}>i<span role="tooltip">{text}</span></span>;
  const toggle = (label: string, detail: string, value: boolean, setter: (next: boolean) => void, disabled = false, tipText = '') => <label class="settings-toggle"><span><b>{label}{tipText ? tip(tipText) : null}</b><small>{detail}</small></span><input type="checkbox" checked={value} disabled={disabled} onChange={event=>setter(event.currentTarget.checked)}/><i aria-hidden="true"/></label>;
  const selectRow = (label: string, detail: string, control: unknown, tipText = '') => <label class="settings-select-row"><span><b>{label}{tipText ? tip(tipText) : null}</b><small>{detail}</small></span>{control as any}</label>;
  const visibleSections = () => {
    const value = query().trim().toLowerCase();
    const available = availableSettingsSections(Boolean(props.account), Boolean(props.workspaceId), Boolean(MobileSettings))
      .filter(item => permitted(item.id))
      .map(item => item.id === 'account' && props.account?.desktop_default
        ? { ...item, label: '本机工作区', detail: '本机数据与当前系统用户' } : item);
    return value ? available.filter(item => `${item.label}${item.detail}${item.group}`.toLowerCase().includes(value)) : available;
  };
  const ontologyMode = () => ontologyPolicy().public ? ontologyPolicy().private ? 'both' : 'public' : ontologyPolicy().private ? 'private' : 'none';
  const setOntologyMode = (mode: string) => setOntologyPolicy({ public: mode === 'public' || mode === 'both', private: mode === 'private' || mode === 'both' });

  let content: HTMLElement | undefined;
  createEffect(() => {
    section();
    setStatus('');
    if (content) content.scrollTop = 0;
  });

  function SiteTools() {
    const [targets, setTargets] = createSignal<Target[]>();
    const [direct, setDirect] = createSignal<DirectTool[]>([]);
    const count = () => targets() && targets()!.length + direct().length;
    const [failed, setFailed] = createSignal(false);
    const [loading, setLoading] = createSignal(false);
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    async function load() {
      if (loading() || controller.signal.aborted) return;
      setLoading(true);
      setFailed(false);
      try {
        const [next, immediate] = await Promise.all([
          capabilities()?.compute ? siteTargets(controller.signal) : [],
          capabilities()?.site_direct ? siteDirectTools(controller.signal) : [],
        ]);
        if (!controller.signal.aborted) { setTargets(next); setDirect(immediate); }
      } catch {
        if (!controller.signal.aborted) {
          setTargets(undefined);
          setFailed(true);
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    onMount(() => void load());
    return <>
      <div class="mcp-list-head">
        <h3 class="service-list-title">本站可用工具 <span aria-live="polite">{count()}</span></h3>
        <button type="button" class="settings-link" disabled={loading()} aria-label="刷新工具列表"
          onClick={() => void load()}>{loading() ? '刷新中…' : failed() ? '重试' : '刷新'}</button>
      </div>
      <section class="service-list" aria-label="本站可用工具" aria-busy={loading()}>
        <Show when={targets()} fallback={<p class="service-empty" role="status">
          {failed() ? '暂时无法读取工具，请重试。' : '正在读取工具…'}
        </p>}>
          <Show when={count() === 0}><p class="service-empty">当前账号暂无可用工具。</p></Show>
          <Show when={targets()?.some(t => t.catalog) && (direct()?.length || targets()?.some(t => !t.catalog))}>
            <h4 class="service-list-title">本站自带服务</h4>
          </Show>
          <For each={direct()}>{tool =>
            <article class="service-row"><div class="service-summary">
              <h4>{tool.title}<small>{tool.files ? '直连 · 保存文件' : '直连'}</small></h4>
              <p>{tool.service}</p>
            </div></article>
          }</For>
          <For each={targets()?.filter(t => !t.catalog)}>{target =>
            <article class="service-row"><div class="service-summary">
              <h4>{target.label}</h4>
              <Show when={inputTypes([target]).join('、')}>{types => <p>支持附件 {types()}</p>}</Show>
            </div></article>
          }</For>
          <Show when={targets()?.some(t => t.catalog)}>
            <h4 class="service-list-title">账号授权的计算服务</h4>
            <For each={targets()?.filter(t => t.catalog)}>{target =>
              <article class="service-row"><div class="service-summary">
                <h4>{target.catalog!.label}</h4>
                <p>{resourceSummary(target.catalog!)}</p>
                <Show when={inputTypes([target]).join('、')}>{types => <p>支持附件 {types()}</p>}</Show>
              </div></article>
            }</For>
          </Show>
        </Show>
      </section>
      <Show when={count()}><p class="settings-muted">在会话中描述需求，Agent 会选择工具。<Show when={targets()?.length}>异步任务进度可在「远程计算」查看。</Show></p></Show>
    </>;
  }

  function McpServiceRow(props: { server: MCPConfigServer }) {
    const server = props.server;
    const [testing, setTesting] = createSignal(false);
    const [check, setCheck] = createSignal<{ ok: boolean; message: string }>();
    async function test() {
      if (statusSuccess()) setStatus('');
      setTesting(true); setCheck(undefined);
      try {
        const result = await testMCPConnection(server.name);
        const message = server.site_direct ? '连接正常 · 已核对直连工具' : server.site_async ? '连接正常 · 已核对工具，未提交任务'
          : result.check === 'discovery_only' ? `已连接 · 发现 ${result.tools} 个公开工具`
          : result.check === 'published_jobs' ? '文件服务已连通 · 网关已识别后台工具 · 未提交任务'
          : result.check === 'job_protocol_contract' ? 'Job Protocol 已识别执行契约 · 未提交任务' : `连接正常 · 发现 ${result.tools} 个工具`;
        setCheck({ ok: true, message });
      } catch (error) {
        setCheck({ ok: false, message: error instanceof Error ? error.message : '连接测试失败' });
      } finally { setTesting(false); }
    }
    return <article class="service-row" aria-label={server.name}>
      <div class="service-summary">
        <h4>{server.name}<small>{server.enabled ? '已启用' : '已停用'}</small></h4>
        <p>{server.managed_message || server.url}</p>
        <small>{server.editable === false ? '平台托管' : server.job_protocol_only && server.invocation_mode !== 'async' ? '需改为异步执行' : server.invocation_mode === 'direct' ? '直接调用' : server.invocation_mode === 'async' ? '异步任务 · Job Protocol' : '自动判断'}</small>
        <Show when={server.site_async || server.site_direct}><p>{server.members?.includes('*') ? '本空间全部成员' : `已授权 ${server.members?.length ?? 0} 人`} · {server.tools?.map(tool => server.tool_policies?.[tool]?.paused ? tool + '（已暂停）' : tool).join('、')}</p></Show>
        <Show when={server.personal_artifact}><p>个人文件已绑定</p></Show>
        <Show when={server.file_transfer}><p>{server.file_transfer_status === 'adapter_required' ? '文件传输需要服务器适配器' : server.file_transfer_status === 'registered' ? '文件传输已注册，读取需授权' : server.file_transfer_status === 'disabled' ? '文件传输已停用' : '文件传输待启用，请编辑后保存'}</p></Show>
      </div>
      <div class="service-actions">
        <button type="button" class="service-test" disabled={!canEdit() || !server.enabled || testing()} title={!server.enabled ? '启用服务后可测试连接' : server.job_protocol_only ? '通过 Job Protocol 验证异步契约，不提交任务' : '验证 MCP 握手与工具发现'} onClick={()=>void test()}>{testing() ? '测试中…' : server.job_protocol_only ? '测试异步接入' : '测试连接'}</button>
        <Show when={server.editable !== false && canEdit()}><button type="button" onClick={()=>editServer(server)}>编辑</button></Show>
      </div>
      <Show when={check()}>{result=><p class="service-result" data-state={result().ok ? 'connected' : 'failed'} role="status">{result().message}</p>}</Show>
    </article>;
  }

  return <div class="settings-workspace">
    <nav class="settings-nav" aria-label="设置分类">
      <h1>设置</h1>
      <label class="settings-search">
        <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/></svg>
        <input ref={settingsSearch} type="search" value={query()} onInput={event=>setQuery(event.currentTarget.value)}
          onKeyDown={event => {
            if (event.isComposing || !query()) return;
            if (event.key === 'Escape') { event.stopPropagation(); event.preventDefault(); clearSearch(); }
            if (event.key === 'Enter' && visibleSections().length) {
              event.preventDefault(); setSection(visibleSections()[0].id);
            }
          }} placeholder="搜索设置" aria-label="搜索设置"/>
      </label>
      <div class="settings-category-list">
        <For each={settingsGroups}>{group=><Show when={visibleSections().some(item=>item.group===group)}>
          <div class="settings-nav-group">
            <h2>{group}</h2>
            <For each={visibleSections().filter(item=>item.group===group)}>{item=>
              <button type="button" aria-current={section()===item.id ? 'page' : undefined} onClick={()=>setSection(item.id)}>
                <SettingsIcon name={item.id}/><span>{item.id==='models' && !ModelSettings ? '模型与执行' : item.label}</span>
              </button>
            }</For>
          </div>
        </Show>}</For>
        <Show when={!visibleSections().length}><div class="settings-empty">
          <p role="status">没有匹配的设置</p>
          <button type="button" onClick={clearSearch}>清除搜索</button>
        </div></Show>
      </div>
      <div class="settings-compact-nav">
        <span>{visibleSections().find(item=>item.id===section())?.group ?? '搜索结果'}</span>
        <select class="settings-category-picker" aria-label="设置分类"
          value={visibleSections().some(item=>item.id===section()) ? section() : ''}
          disabled={!visibleSections().length}
          onChange={event=>{if (event.currentTarget.value) setSection(event.currentTarget.value as SettingsSection);}}>
          <Show when={!visibleSections().some(item=>item.id===section())}>
            <option value="" disabled>{visibleSections().length ? '选择匹配的设置' : '没有匹配的设置'}</option>
          </Show>
          <For each={settingsGroups}>{group=><Show when={visibleSections().some(item=>item.group===group)}>
            <optgroup label={group}><For each={visibleSections().filter(item=>item.group===group)}>{item=>
              <option value={item.id} selected={section()===item.id}>{item.label}</option>
            }</For></optgroup>
          </Show>}</For>
        </select>
      </div>
    </nav>
    <main class="settings-main" ref={content}>
      <Show when={section() === 'account' && props.account}>{user =>
        <AccountSecuritySettings user={user()} onPasswordSaved={() => props.onPasswordSaved?.()} />
      }</Show>
      <Show when={section()==='storage'}><StorageSettings/></Show>
      <Show when={section()==='general'}>
        <div class="settings-page">
          <h2>常规</h2>
          <div class="settings-section">
            <h3>外观</h3>
            <section class="settings-group">
              <Show when={!namedSite}>
                {toggle('生成智能 UI','关闭后，新请求以普通方式回答，已有图解和交互页面仍可查看。',generateIntelligentUI(),setGenerateIntelligentUI,!canvasPreferenceReady() || busy())}
                {selectRow('智能 UI 风格','应用于图解和交互页面；不会重写已有图的配色或几何。',<select aria-label="智能 UI 风格" value={canvasStyle()} disabled={!canvasPreferenceReady() || busy()} onChange={event => setCanvasStyle(event.currentTarget.value as CanvasStyle | 'default')}><option value="default">跟随默认（{canvasDefault() === 'clay' ? '粘土拟态' : '清爽说明书'}）</option><option value="clay">粘土拟态</option><option value="manual">清爽说明书</option></select>)}
              </Show>
              {toggle('紧凑布局','缩小导航、列表与面板的间距，在同一屏显示更多内容。',compact(),setCompact)}
              {toggle('减少界面动效','关闭非必要的过渡与动画，状态反馈仍会保留。',reduceMotion(),setReduceMotion,false,'同时影响办公室人物动画、侧边栏悬停放大和页面过渡，不会隐藏任务运行状态。')}
            </section>
            <button class="settings-save" disabled={busy() || !canvasPreferenceReady()} onClick={saveLocal}>保存更改</button>
          </div>
          <Show when={!namedSite}>
            <div class="settings-section">
              <h3>聊天输入</h3>
              <section class="settings-group">
                {toggle('显示下一条消息建议','主会话和侧聊可随回复一起生成建议。输入框为空时，按 Tab 填入草稿，按 Esc 忽略。',composerPredictions(),saveComposerPredictions)}
              </section>
            </div>
          </Show>
        </div>
      </Show>
      <Show when={section()==='research'}><ResearchSettings workspaceId={props.workspaceId} desktop={desktop} onOpenTasks={props.onOpenTasks} onOpenResearch={props.onOpenResearch}/></Show>
      <Show when={section()==='notifications'}><div class="settings-page"><h2>通知</h2><div class="settings-section"><h3>任务提醒</h3><section class="settings-group"><Show when={desktop}>{toggle('系统通知','异步任务完成、失败或取消时发送桌面系统通知。',notify(),setNotify,false,'需要操作系统授予 BenchThread 通知权限，仅桌面端可用。')}</Show>{toggle('应用内提醒','在窗口右下角显示最多三条任务完成卡片。',inAppNotify(),setInAppNotify)}</section></div><button class="settings-save" onClick={saveNotifications}>保存更改</button><Show when={permitted('research')}><button type="button" class="settings-save" onClick={() => setSection('research')}>设置科研动态提醒</button></Show></div></Show>
      <Show when={section()==='models'}><div class="settings-page settings-models-page">
        <h2>{ModelSettings ? '订阅与模型' : '模型与执行'}</h2>
        <Show when={ModelSettings}>
          <div class="settings-panes" role="group" aria-label="模型设置">
            <For each={modelTabs}>{item=>
              <button type="button" aria-pressed={modelPanel()===item[0]}
                onClick={()=>{setModelPanel(item[0]);setStatus('');}}>{item[1]}</button>
            }</For>
          </div>
          {ModelSettings && <Show when={modelPanel()!=='execution'}>
            <ModelSettings panel={modelPanel()==='services'?'services':'sources'} onSources={()=>setModelPanel('sources')}
              onServicesReady={revealDecision} onChanged={modelsChanged}/>
          </Show>}
        </Show>
        <Show when={!ModelSettings || modelPanel()==='execution'}>
        <Show when={!namedSite} fallback={
          <section class="settings-section">
            <p>可用模型由本站管理员配置。不同空间的权限分别生效。</p>
            <SiteResources compact />
            <ul><For each={models()} fallback={<li>暂无可用模型，请联系本站管理员。</li>}>{model =>
              <li>{modelDisplayLabel(model)}</li>
            }</For></ul>
          </section>
        }>
        <p>设置当前任务和后续新任务的默认模型与运行方式。</p>
        <div class="settings-section"><h3>模型</h3><section class="settings-group">
          <Show when={models().length}>{selectRow('默认文本模型','保存后立即切换当前任务，并写入当前工作区配置。',<select value={selectedModel()} disabled={busy()} onChange={event=>setSelectedModel(event.currentTarget.value)}><For each={models()}>{model=><option value={model.id}>{modelDisplayLabel(model)}</option>}</For></select>,'切换模型不会中断正在生成的回复，下一次发送开始使用新模型。')}</Show>
          {selectRow('默认推理强度','可在聊天输入框旁为单次任务覆盖。',<select value={reasoning()} onChange={event=>setReasoning(event.currentTarget.value as any)}><option value="minimal">最低</option><option value="low">低</option><option value="medium">中</option><option value="high">高</option></select>,'推理强度越高，复杂任务通常更稳，但响应时间和 token 消耗可能增加。')}
        </section></div>
        <div class="settings-section"><h3>任务调度</h3><section class="settings-group">
          <Show when={agents().length}>{selectRow('默认 Agent 模式','用于后续新建任务，不改变当前任务。',<select value={defaultAgent()} onChange={event=>setDefaultAgent(event.currentTarget.value)}><For each={agents()}>{agent=><option value={agent.name}>{agentDisplayLabel(agent.name)}</option>}</For></select>,'这是新建任务的起始 Agent。进入任务后，仍可在输入区切换 Agent，不会反向修改此默认值。')}</Show>
          {selectRow('默认调度方式','用于后续新任务，当前任务也会同步更新。',<select value={scheduler()} onChange={event=>setScheduler(event.currentTarget.value as any)}><SchedulerOptions autoSwarm={autoSwarm()} /></select>,'部分 Agent 会固定自己的调度方式，此时该默认值会被 Agent 配置覆盖。')}
          <Show when={!autoSwarm().available}><p class="text-xs leading-5 text-[#9faeb7]" role="status">自动群体构建不可用：{autoSwarm().reason}</p></Show>
          {selectRow('新 MCP 默认调用方式','添加 MCP 时预先选择，单个连接仍可覆盖。',<select value={defaultMcpMode()} onChange={event=>setDefaultMcpMode(event.currentTarget.value as any)}><option value="async">异步任务</option><option value="auto">自动判断</option><option value="direct">直接调用</option></select>,'长时间计算建议使用异步任务，关闭窗口后远程任务仍可继续。')}
        </section></div>
        <div class="settings-section"><h3>结果验证</h3><section class="settings-group">
          {toggle('结果验证（额外消耗 Token）','控制系统自动追加的验证；Agent 主动调用和 Workflow 明确指定的审核不受影响，仍可能消耗 Token。',resultVerification(),setResultVerification,!resultVerificationReady() || busy(),'关闭：跳过 Outcome Planner 的模型规划、Outcome Guard 验证、Worker 完成后的自动 Critic / Verifier 审查及工具重试的 Critic 模型判断；保留格式、权限、安全和重复调用等基础检查。Agent 主动委派的 Critic / Verifier，以及用户或 Workflow 明确指定的审核步骤仍会执行，可能消耗 Token。开启：恢复系统自动验证；最终结果验证按下方档位提供参考置信度和局限，未通过也会交付回答，不要求确认。')}
          {selectRow('验证档位','轻量：主要目标，0 次修复；标准：全部任务要求，最多 1 次；严格：逐项证据与冲突，最多 2 次。',<select aria-label="验证档位" value={verificationMode()} disabled={!resultVerification() || !resultVerificationReady() || busy()} onChange={event=>setVerificationMode(event.currentTarget.value as 'light' | 'standard' | 'strict')}><option value="light">轻量</option><option value="standard">标准</option><option value="strict">严格</option></select>,'轻量：只审查首个主要语义验收项，送审回答最多 1.2 万字符、6 条证据，模型输出预算上限 1024 Token、单次最长 30 秒，不自动修复。标准（默认）：审查全部任务要求，最多 4.8 万字符、20 条证据、2048 Token、60 秒，最多修复 1 次。严格：要求模型逐项给出结论，并检查已声明的文件大小或摘要，最多 6.4 万字符、40 条证据、4096 Token、90 秒，最多修复 2 次。部署配置和任务自身上限可能更低。所有档位均仅供参考，不自动重跑计算。')}
        </section>
        <section class="settings-group" aria-label="验证实际生效状态">
          <div class="settings-select-row"><span><strong>{verificationEffectiveLabel(savedVerification())}</strong><small>以下为服务端已保存配置，不代表每个任务都会调用验证模型。</small></span></div>
          <For each={Object.entries(verificationStageLabels)}>{([key, label]) => <div class="settings-select-row"><span>{label}</span><span>{verificationStageStatus(savedVerification()?.effective?.stages[key])}</span></div>}</For>
          <Show when={savedVerification() && (savedVerification()!.enabled !== resultVerification() || savedVerification()!.mode !== verificationMode())}><p class="settings-footnote">有未保存的更改，实际生效状态将在保存后更新。</p></Show>
          <Show when={savedVerification()?.effective?.policy}>{policy => <p class="settings-footnote">
            常规验证单次输出上限为 {policy().max_tokens} Token。Worker 审查最长 {policy().timeout} 秒，最多修订回答文字 {policy().repairs} 次，不重跑工具或改派。
            <Show when={policy().source_review}>{limits =>
              <>使用共享推理预算的模型交叉核对多份材料或复算记录时，每次最多 {limits().max_tokens} Token，最长 {limits().timeout} 秒。</>
            }</Show>
            部署或任务限制可能进一步降低预算。
          </p>}</Show>
          <p class="settings-footnote">Workflow 最终追加验证仅在流程声明完成验收时触发。主动委派和 Workflow 指定审核仍保留。状态未知时请刷新设置页面。</p>
        </section><p class="settings-footnote">三个档位均只提供参考，不阻塞继续使用。自动修复只利用已有结果，并受任务自身上限约束，不自动重跑计算。设置保存到当前账户，已发出的请求不会被中断。</p></div>
        <button class="settings-save" disabled={busy() || !resultVerificationReady()} onClick={()=>void saveExecution()}>保存更改</button>
        </Show>
        </Show>
        <Show when={!ModelSettings && (!namedSite || siteUser()?.site_admin)}>
        <details ref={providers} class="settings-service-details settings-provider-details">
          <summary>管理模型供应商</summary>
          <Show when={!desktop}><WebModelSettings onChanged={modelsChanged}/></Show>
        </details>
        </Show>
      </div></Show>
      <Show when={section()==='mobile'}>{MobileSettings && <MobileSettings sessionId={sessionStore.currentSessionId() || undefined}/>}</Show>
      <Show when={section()==='feishu'}><FeishuSettings workspaceId={props.workspaceId}/></Show>
      <Show when={section()==='websearch'}><WebSearchSettings/></Show>
      <Show when={section()==='internet-content'}>{InternetContentSettings ? <InternetContentSettings workspaceId={props.workspaceId}/> : <div class="settings-page"><h2>互联网渠道</h2><p>请在 BenchThread 桌面端管理渠道。</p></div>}</Show>
      <Show when={section()==='collaboration'}><div class="settings-page"><h2>协作与 Agent</h2><p>控制协作办公室的默认表现，以及多 Agent 任务的界面行为。</p>
        <div class="settings-section"><h3>协作办公室</h3><section class="settings-group">
          {toggle('默认播放办公室动画','进入协作办公室时播放人物与状态动画。',officeAnimations(),setOfficeAnimations,false,'只控制视觉动画，不会暂停 Agent 任务。')}
          {toggle('非活动页面暂停动画','办公室不在当前页面时停止动画，降低 CPU 与 GPU 占用。',officePauseInactive(),setOfficePauseInactive,false,'页面回到前台后会继续动画，Agent 在后台照常运行。')}
          {toggle('记住办公室缩放','按当前任务保存最后一次缩放比例。',officeRememberZoom(),setOfficeRememberZoom)}
        </section></div>
        <div class="settings-note"><strong>即时生效</strong><span>保存后，已经打开的协作办公室会立即采用新的动画设置。</span></div>
        <button class="settings-save" onClick={saveCollaboration}>保存更改</button>
      </div></Show>
      <Show when={section()==='structure'}><div class="settings-page"><h2>三维结构</h2><p>设置 Mol* 查看器与 Agent 协作时的默认行为。</p>
        <div class="settings-section"><h3>Agent 操作</h3><section class="settings-group">
          {toggle('默认允许 Agent 操作视图','允许 Agent 读取结构状态并执行选择、聚焦、旋转和测距。',structureAgent(),setStructureAgent,false,'这是能力授权。关闭后，Agent 不能读取当前结构、选区或控制相机。')}
          {toggle('显示 Agent 操作视图','显示连接状态、接管按钮和当前授权开关。',structureAgentStatus(),setStructureAgentStatus,false,'只控制操作栏是否显示，不会单独改变授权状态。')}
        </section></div>
        <div class="settings-section"><h3>显示与视角</h3><section class="settings-group">
          {selectRow('默认结构表示','新打开且没有保存视角的结构使用此表示方式。',<select value={structureRepresentation()} onChange={event=>setStructureRepresentation(event.currentTarget.value as any)}><option value="cartoon">Cartoon</option><option value="ball-and-stick">球棍</option><option value="molecular-surface">分子表面</option><option value="spacefill">空间填充</option><option value="line">线框</option></select>,'如果该结构已保存过视角，会优先恢复保存的表示方式。')}
          {toggle('记住每个结构的视角','自动保存相机、选区和表示方式，下次打开同一结构时恢复。',structureRememberScene(),setStructureRememberScene,false,'视角按当前用户、工作区、会话和结构文件摘要保存在本机。')}
          {selectRow('测距小数位数','控制 Å 距离的显示精度。',<select value={structureMeasurementPrecision()} onChange={event=>setStructureMeasurementPrecision(event.currentTarget.value as any)}><option value="1">1 位</option><option value="2">2 位</option><option value="3">3 位</option></select>,'只改变数值的显示位数，不改变 Mol* 内部的测量精度。')}
        </section></div>
        <div class="settings-note settings-note-important"><strong>隐私提示</strong><span>允许 Agent 操作视图后，Agent 可以读取当前结构与选区，但结构坐标不会因此上传到外部网站。</span></div>
        <button class="settings-save" onClick={saveStructure}>保存更改</button>
      </div></Show>
      <Show when={section()==='rsi'}>
        <RsiSettings workspace={props.workspaceId} session={sessionStore.currentSessionId() || undefined}
          onShowDecisions={desktop && ModelSettings ? showDecisions : undefined}
          onLearningEnabled={() => setLearningEnabled(true)} />
      </Show>
      <Show when={section()==='knowledge'}><div class="settings-page"><h2>本体知识</h2><p>选择当前工作区允许 Agent 检索的已发布本体知识。</p>
        <div class="settings-section"><h3>本体知识源</h3><section class="settings-group">
          {selectRow('默认知识源','公共与私有范围可以组合使用，也可以完全关闭。',<select value={ontologyMode()} disabled={busy() || !props.workspaceId} onChange={event=>setOntologyMode(event.currentTarget.value)}><option value="public">仅公共本体</option><option value="private">仅当前工作区私有本体</option><option value="both">公共与私有本体</option><option value="none">不使用本体知识源</option></select>,'该设置只影响当前工作区。私有知识不会自动发布到公共本体。')}
        </section><Show when={!props.workspaceId}><p class="settings-footnote">选择工作区后可修改本体知识源。</p></Show></div>
        <Show when={learningEditable()}><div class="settings-section"><h3>本地经验</h3><section class="settings-group">
          {toggle('本地经验学习','从已完成任务中总结经验，帮助后续任务改进。',learningEnabled(),setLearningEnabled,!learningEditable() || busy(),'经验仅保存在当前工作区本地，不会训练或修改模型，也不会自动上传。关闭后停止生成和使用学习经验，但不删除已有记录。')}
        </section></div></Show>
        <button class="settings-save" disabled={busy() || !props.workspaceId || !sessionStore.currentSessionId()} onClick={()=>void saveKnowledge()}>保存更改</button>
        <button type="button" class="rsi-link" onClick={()=>{ setQuery(''); setSection('rsi'); }}>管理 RSI 自我改进</button>
      </div></Show>
      <Show when={section()==='mcp'}><div class="settings-page settings-page-wide service-page">
        <div class="settings-title-row"><div><h2>MCP 服务</h2></div><Show when={canEdit()}><button class="settings-save service-add" onClick={()=>editServer()}>添加 MCP</button></Show></div>
        <Show when={namedSite && (capabilities()?.compute || capabilities()?.site_direct) && !siteAdmin()}><SiteTools/></Show>
        <Show when={manageMcp()}>
        <div class="mcp-list-head">
          <h3 class="service-list-title">已配置服务 <Show when={mcpListState()==='ready'}><span aria-live="polite">{serviceQuery().trim() ? matchingServices().length + ' / ' : ''}{servers().length}</span></Show></h3>
          <Show when={mcpListState() === 'ready' && (servers().length > 5 || serviceQuery())}>
            <input type="search" aria-label="筛选 MCP 服务" placeholder="按服务名筛选" value={serviceQuery()} onInput={e => setServiceQuery(e.currentTarget.value)} />
          </Show>
        </div>
        <section class="service-list" aria-label="MCP 服务列表">
          <Show when={mcpListState()==='ready'} fallback={<p class="service-empty">{mcpListState()==='failed' ? '无法读取服务列表。' : '正在读取服务…'}</p>}>
            <For each={matchingServices()} fallback={<p class="service-empty">
              <Show when={serviceQuery().trim()} fallback={<>暂无 MCP 服务。{canEdit() && '点击「添加 MCP」连接第一个服务。'}</>}>
                未找到匹配的服务。<button type="button" class="settings-link" onClick={() => setServiceQuery('')}>清除筛选</button>
              </Show>
            </p>}>{server=><McpServiceRow server={server}/>}</For>
          </Show>
        </section>
        <Show when={editing() !== null}><SettingsFormDialog title={editing() ? `编辑 ${editing()}` : '添加 MCP'} dirty={mcpDraftState() !== initialMcpState()} busy={busy()} onClose={resetEditor} onSave={() => void saveServer()}>{requestClose => <fieldset class="settings-form settings-editor-fields mcp-editor" disabled={busy()}>
          <Show when={!editing() && siteAdmin() && (ordinaryMcp() || capabilities()?.site_mcp && capabilities()?.site_direct)}>
            <label>接入方式<select value={connection()}
              onChange={e => { setConnection(e.currentTarget.value as ReturnType<typeof connection>); setSiteToken(''); }}>
              <Show when={capabilities()?.site_mcp}><option value="async">站点异步任务</option></Show>
              <Show when={capabilities()?.site_direct}><option value="direct">站点直连</option></Show>
              <Show when={ordinaryMcp()}><option value="ordinary">普通 MCP</option></Show>
            </select></label>
          </Show>
          <Show when={!stationMcp()} fallback={
            <>
              <Show when={connection() === 'direct'}><p class="settings-muted">结果直接回到对话，文件保存在当前成员的本站文件中。</p></Show>
              <details class="site-connection" open={!editing()}>
                <summary>连接与成员 <Show when={editing()}><small>{access().includes('*') ? '全部成员' : '指定成员'}</small></Show></summary>
                <label>服务名称<input value={name()} disabled={Boolean(editing())} onInput={e=>setName(e.currentTarget.value)} placeholder="MCP 发布的名称"/></label>
                <label>MCP 地址<input value={url()} spellcheck={false} onInput={e=>setUrl(e.currentTarget.value)} placeholder="https://host.example/mcp"/></label>
                <small class="settings-muted">同机服务可填 http://127.0.0.1:端口/mcp，内网 HTTPS 需部署者授权。</small>
                <label>服务令牌<input type="password" autocomplete="new-password" value={siteToken()}
                  onInput={e=>setSiteToken(e.currentTarget.value)} placeholder={editing() ? '地址不变可留空' : '由服务提供者生成'}/></label>
                <label>谁可以使用<select value={access().includes('*') ? 'all' : 'selected'} onChange={e => {
                  const all = e.currentTarget.value === 'all';
                  setAccess(all ? ['*'] : []);
                  if (!all) void loadMembers();
                }}><option value="all">本空间全部成员</option><option value="selected">指定成员</option></select></label>
                <Show when={!access().includes('*')}>
                  <div class="site-mcp-members" role="group" aria-label="可使用的成员">
                    <Show when={members()} fallback={<Show when={memberError()} fallback="读取成员中…">
                      <button type="button" class="settings-link" onClick={() => void loadMembers()}>重新读取成员</button>
                    </Show>}>
                      <For each={members()}>{member =>
                        <label><input type="checkbox" checked={access().includes(member.user_id)} onChange={e =>
                          setAccess(e.currentTarget.checked ? [...access(), member.user_id] : access().filter(id => id !== member.user_id))}/>
                          {member.name ? `${member.name} · ${member.email}` : member.email}
                        </label>
                      }</For>
                    </Show>
                  </div>
                </Show>
              </details>
              <Show when={editing()}>{toggle('启用此 MCP',connection() === 'direct' ? '停用后成员将无法再调用。' : '停用后应用授权失效。仅暂停新任务请展开下方工具。',enabled(),setEnabled)}</Show>
              <Show when={policySource()}>{server =>
                <SiteToolSettings server={server()} edits={toolEdits()} onEdit={setToolEdits} />
              }</Show>
            </>
          }>
          <div class="mcp-form-grid"><label>服务名称<input value={name()} disabled={Boolean(editing())} onInput={e=>setName(e.currentTarget.value)} placeholder="例如 literature-search"/></label><label>传输方式<select value={transport()} disabled={queueOnly()} onChange={e=>setTransport(e.currentTarget.value as 'streamable-http'|'sse')}><option value="streamable-http">Streamable HTTP</option><option value="sse">SSE</option></select></label></div>
          <label>MCP 地址<input value={url()} onInput={e=>setUrl(e.currentTarget.value)} placeholder="https://mcp.example.com/mcp"/></label>
          <label>调用方式<select value={invocationMode()} disabled={queueOnly()} onChange={e=>setInvocationMode(e.currentTarget.value as 'auto'|'direct'|'async')}><option value="auto">自动判断（遵循服务器策略）</option><option value="direct">直接调用</option><option value="async">异步执行（通过 Job Protocol）</option></select></label>
          <Show when={queueOnly()}><p class="settings-muted">此服务仅通过 Job Protocol 执行。保存后请在列表里测试异步接入；测试不会提交计算。</p></Show>
          <Show when={!queueOnly() && invocationMode()==='async'}><p class="settings-callout">自定义服务可在下方配置文件传输；读取和计算仍遵循现有授权。</p><MCPFileTransferEditor value={fileTransfer()} onChange={setFileTransfer} disabled={busy()} connection={() => ({name: name(), url: url(), transport: transport(), headers: Object.fromEntries(headers().filter(r => r.name.trim() && r.value).map(r => [r.name.trim(), r.value]))})}/></Show>
          <Show when={invocationMode() !== 'async' && fileTransfer()}><p role="alert">请先切回异步执行并关闭输入文件传输，再改为直接调用。</p></Show>
          <Show when={desktop}>
            {toggle('绑定个人文件', '仅在服务提供了个人文件令牌时开启；不会开放计算工具直连。', personalFiles(), value => { setPersonalFiles(value); setPersonalToken(''); }, busy())}
            <Show when={personalFiles()}><label>个人访问令牌<input type="password" autocomplete="new-password" value={personalToken()} onInput={e=>setPersonalToken(e.currentTarget.value)} placeholder={existingHeaders().some(h=>h.toLowerCase()==='authorization')?'已保存，留空保留':'填写服务提供者签发的 Token'}/></label>
              <p class="settings-muted">保存时验证同一地址下的文件服务。聊天中可按服务名称列出和下载自己的文件。</p></Show>
          </Show>{toggle('启用此 MCP','关闭后保留配置，但不会连接或暴露工具。',enabled(),setEnabled)}<details><summary>高级设置</summary><div class="mcp-form-grid"><label>连接超时（毫秒）<input type="number" value={connectTimeout()} onInput={e=>setConnectTimeout(Number(e.currentTarget.value))}/></label><label>调用超时（毫秒）<input type="number" value={timeout()} onInput={e=>setTimeout(Number(e.currentTarget.value))}/></label></div><Show when={existingHeaders().length}><p class="settings-muted">已保存的请求头：{existingHeaders().join('、')}。留空会保留原值。</p></Show><For each={headers()}>{(row,index)=><div class="mcp-header-row"><input aria-label={`请求头名称 ${index()+1}`} value={row.name} onInput={e=>updateHeader(index(),'name',e.currentTarget.value)} placeholder="Header 名称"/><input type="password" aria-label={`请求头值 ${index()+1}`} autocomplete="new-password" value={row.value} onInput={e=>updateHeader(index(),'value',e.currentTarget.value)} placeholder="值（保存后不回显）"/><button onClick={()=>setHeaders(rows=>rows.filter((_,i)=>i!==index()))}>移除</button></div>}</For><p class="settings-muted">固定值直接填写；环境变量使用 <code>{'${ENV_NAME}'}</code>，可与 Bearer 前缀组合，凭据不提供给 Agent。</p><button class="settings-link" onClick={addHeader}>添加固定值／环境变量请求头</button><DynamicHeadersEditor value={dynamicHeaders()} onChange={setDynamicHeaders} disabled={busy()}/></details>
          </Show>
          <Show when={status()}><p role="status">{status()}</p></Show><footer class="feedback-dialog-actions"><Show when={editing()}>{serverName=><button class="service-remove" disabled={busy()} onClick={()=>void removeServer(serverName())}>删除服务</button>}</Show><button type="button" disabled={busy()} onClick={requestClose}>取消</button><button type="button" class="feedback-primary" disabled={busy()} onClick={()=>void saveServer()}>{stationMcp() && editing() ? '保存设置' : '保存并连接'}</button></footer></fieldset>}</SettingsFormDialog></Show>
        <Show when={ordinaryMcp()}><PluginAsyncTargetsSettings workspaceId={props.workspaceId}/><details class="settings-service-details"><summary>高级：配置文件与重新加载</summary><div class="settings-config-path" title={configFile()}>MCP 配置文件：{configFile() || '读取中…'} <Show when={canEdit()}><button onClick={()=>void reloadMCPConfig().then(()=>setStatus('MCP 连接已重新加载')).catch(error=>setStatus(error.message))}>重新加载</button></Show></div></details><details class="settings-service-details"><summary>高级：连接诊断与代理路由</summary><div class="settings-embedded-panel"><MCPAndSkillsPanel embedded width={640}/></div></details></Show>
        </Show>
      </div></Show>
      <Show when={section()==='desktop'}><div class="settings-page settings-page-wide service-page">
        <div class="settings-title-row"><div><h2>Artifact 文件服务</h2></div>
          <Show when={desktopConfigAvailable() && artifactEditable()}><button class="settings-save service-add" disabled={artifactSaving() || artifactServices().length >= 64} onClick={() => editArtifact()}>添加服务</button></Show>
        </div>
        <Show when={boundFileServers().length > 0}>
          <h3 class="service-list-title">通过 MCP 绑定 <span>{boundFileServers().length}</span></h3>
          <section class="service-list" aria-label="通过 MCP 绑定的文件服务">
            <For each={boundFileServers()}>{server => <article class="service-row">
              <div class="service-summary"><h4>{server.name}<small>{server.enabled ? '已绑定' : 'MCP 已停用'}</small></h4></div>
              <Show when={canEdit() && server.editable !== false}><div class="service-actions"><button type="button" onClick={() => { setSection('mcp'); editServer(server); }}>管理绑定</button></div></Show>
            </article>}</For>
          </section>
        </Show>
        <Show when={desktopConfigAvailable()} fallback={<p class="service-empty">{status() || '正在读取配置…'}</p>}>
        <h3 class="service-list-title">独立文件服务 <span>{artifactServices().length}</span></h3>
        <Show when={!artifactEditable()}><p class="settings-muted">服务地址由部署管理员管理；个人令牌由你自己绑定。</p></Show>
        <section class="service-list" aria-label="Artifact 服务配置列表">
          <Index each={artifactServices()} fallback={<p class="service-empty">暂无独立文件服务。</p>}>{entry => <article class="service-row">
            <div class="service-summary"><h4>{entry().name || entry().service_id || '新文件服务'}
              <Show when={entry().service_id && entry().service_id === defaultArtifact()}><small>普通上传默认</small></Show>
            </h4><p>{entry().url}</p><Show when={entry().targets}><p>绑定 MCP · {entry().targets}</p></Show></div>
            <div class="service-actions">
              <Show when={!entry().auth_mode}><button type="button" class="service-test" disabled={artifactSaving() || !artifactEditable() || !entry().service_id || !entry().url || artifactChecks().get(entry())?.state === 'checking'} onClick={() => void testArtifact(entry())}>{artifactChecks().get(entry())?.state === 'checking' ? '测试中…' : '测试连接'}</button></Show>
              <Show when={artifactEditable()}><button type="button" disabled={artifactSaving()} onClick={() => editArtifact(entry())}>编辑</button></Show>
            </div>
            <Show when={artifactChecks().get(entry())}>{check=><p class="service-result" role="status" data-state={check().state}>
              {({ connected: '连接正常', reachable: '可达 · 认证未验证', failed: '测试失败', checking: '测试中…' } as Record<string,string>)[check().state] || '未验证'}{check().reason && ` · ${check().reason}`}
              <Show when={check().tested_at}>{time=><time dateTime={time()}>{new Date(time()).toLocaleTimeString()}</time>}</Show>
            </p>}</Show>
            <Show when={personalAvailable() && entry().auth_mode ? entry() : undefined} keyed>{item =>
              <PersonalArtifactBinding id={item.service_id} url={item.url} bound={myBindings().includes(item.service_id)} saved={savedBindings().includes(item.service_id)}
                changed={bound => updateBinding(item.service_id, bound)}/>
            }</Show>
          </article>}</Index>
        </section>
        <Show when={personalAvailable() && removedBindings().length > 0}>
          <h3 class="service-list-title">已失效的个人绑定</h3>
          <For each={removedBindings()}>{id => <PersonalArtifactBinding id={id} bound={false} saved
            changed={bound => updateBinding(id, bound)} />}</For>
        </Show>
        <Show when={artifactDraft()}>{draft => {
          let form!: HTMLFormElement;
          const entry = () => draft().entry;
          const dirty = () => JSON.stringify(entry()) !== JSON.stringify(draft().original || emptyArtifact)
            || draft().useAsDefault !== isDefaultArtifact(draft().original);
          return <SettingsFormDialog title={draft().original ? '编辑文件传输服务' : '添加文件传输服务'} dirty={dirty()}
            busy={artifactSaving()} onClose={() => setArtifactDraft(undefined)} onSave={() => form.requestSubmit()}>
            {requestClose => <form ref={form} class="settings-form" onSubmit={event => { event.preventDefault(); saveArtifactDraft(); }}>
              <fieldset class="settings-editor-fields" disabled={artifactSaving() || !artifactEditable()}>
                <label>服务 ID<input autofocus required value={entry().service_id} onInput={e => updateArtifact({ service_id: e.currentTarget.value })} placeholder="例如 store-eu" /></label>
                <label>显示名称<input value={entry().name} onInput={e => updateArtifact({ name: e.currentTarget.value })} /></label>
                <label>服务地址<input required type="url" value={entry().url} onInput={e => updateArtifact({ url: e.currentTarget.value })} placeholder="https://artifacts.example.com" /></label>
                <Show when={personalAvailable()}><label class="settings-editor-check"><input type="checkbox" checked={!!entry().auth_mode}
                  onChange={e => updateArtifact({ auth_mode: e.currentTarget.checked ? 'personal-tokens' : undefined })} />按 Web 登录账号绑定个人令牌（仅同步文件）</label></Show>
                <label>凭据环境变量名（个人模式请留空）<input value={entry().token_env} onInput={e => updateArtifact({ token_env: e.currentTarget.value })} placeholder="ARTIFACT_STORE_TOKEN" /></label>
                <label>绑定的 MCP 名称（逗号分隔，可选）<input value={entry().targets} onInput={e => updateArtifact({ targets: e.currentTarget.value })} /></label>
                <label class="settings-editor-check"><input type="checkbox" disabled={!entry().service_id.trim()} checked={draft().useAsDefault}
                  onChange={e => setArtifactDraft(value => value && { ...value, useAsDefault: e.currentTarget.checked })} />用作普通上传的默认服务</label>
                <p class="service-hint">{entry().auth_mode ? '保存并重启 Web 后，每位用户可在此绑定自己的令牌。' : '服务 ID 用于定位已有文件。共享凭据取自服务进程的环境变量。'}</p>
                <Show when={status()}><p role="status">{status()}</p></Show>
                <footer class="feedback-dialog-actions">
                  <Show when={draft().original}>{original => <button type="button" class="service-remove" onClick={() => void removeArtifact(original())}>移除配置</button>}</Show>
                  <button type="button" onClick={requestClose}>取消</button>
                  <button type="submit" class="feedback-primary">{artifactSaving() ? '保存中…' : '保存服务'}</button>
                </footer>
              </fieldset>
            </form>}
          </SettingsFormDialog>;
        }}</Show>
        </Show></div></Show>
      <Show when={status() && section()!=='research'}><div class="settings-status" data-success={statusSuccess()} role="status"><Show when={statusSuccess()}><svg class="tcode-success-check" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="m7 12 3 3 7-7"/></svg></Show>{status()}</div></Show>
    </main>
  </div>;
}
