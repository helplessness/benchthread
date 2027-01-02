import { capabilities, namedSite, siteUser } from '../siteSession';
import { StudioGlyph } from './StudioGlyph';
import { For, Show, createSignal, onCleanup, onMount } from 'solid-js';
import { useClientPlatform } from '../clientPlatform';

type ServiceState = { state: string; url: string; managed?: boolean; missing_local_targets?: number; personal_file_bindings?: number };
type Services = { remote: string; job_protocol?: ServiceState; artifact?: ServiceState; artifacts?: (ServiceState & { service_id: string; name: string; default: boolean })[]; config_file: string; artifact_configured: boolean; dev_local_services: boolean; local_execution: string };

export default function DesktopServices(props: { onOpenSettings: (section: 'mcp' | 'desktop') => void; phone?: boolean }) {
  if (namedSite) return <span class="site-indicator" title={location.origin +
      (capabilities()?.execution ? ' · 隔离执行已启用' : ' · 计算未启用')}>
    <StudioGlyph name="cloud" /><bdi>{location.host}</bdi><bdi>{siteUser()?.tenant_name}</bdi>
  </span>;
  const platform = useClientPlatform();
  const desktop = platform.surface === 'desktop';
  const [status, setStatus] = createSignal<Services>();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  let details: HTMLDetailsElement | undefined;
  let changedDuringRead = false;
  let disposed = false;
  const jobState = () => status()?.job_protocol?.state || status()?.remote || 'checking';
  const missingTargets = () => desktop ? status()?.job_protocol?.missing_local_targets ?? 0 : 0;
  const fileBindings = () => desktop ? status()?.job_protocol?.personal_file_bindings ?? 0 : 0;
  const jobAddress = () => {
    const job = status()?.job_protocol;
    if (job?.managed) return '由桌面端管理';
    if (job?.url) return job.url;
    return jobState() === 'unconfigured' ? '尚未配置地址' : '';
  };
  const artifactState = () => status()?.artifact?.state || (status()?.artifact_configured ? 'checking' : 'unconfigured');
  const artifacts = () => status()?.artifacts?.length ? status()!.artifacts! : [{ service_id: '', name: desktop ? '通用文件服务' : 'Artifact 文件服务', default: Boolean(status()?.artifact?.url), state: artifactState(), url: status()?.artifact?.url || '' }];
  const stateLabel = (state: string) => ({ connected: '已连接', disconnected: '连接失败', invalid: '配置无效', unconfigured: '未配置', checking: '检查中' } as Record<string, string>)[state] || '状态未知';
  const stateTone = (state: string) => state === 'connected' ? 'connected' : ['disconnected', 'invalid'].includes(state) ? 'failed' : state === 'unconfigured' ? 'unconfigured' : 'checking';
  const jobsOnly = () => desktop && jobState() === 'connected' && !status()?.artifact_configured
    && !status()?.artifacts?.length && artifactState() === 'unconfigured';
  const indicator = () => {
    if (busy() || !status()) return 'checking';
    if (!error() && fileBindings() > 0 && jobState() === 'connected'
      && artifacts().some(item => stateTone(item.state) === 'failed')) return 'partial';
    const states = [...(desktop || status()?.job_protocol ? [jobState()] : []), ...artifacts().map(item => item.state)];
    if (error() || states.some(item => ['disconnected', 'invalid'].includes(item))) return 'failed';
    if (missingTargets()) return 'unconfigured';
    if (jobsOnly() || states.every(item => item === 'connected')) return 'connected';
    if (states.includes('checking')) return 'checking';
    return 'unconfigured';
  };
  const summaryLabel = () => {
    if (indicator() === 'partial') return '计算网关已连接，部分文件服务异常';
    if (indicator() === 'failed') return '远程服务连接异常';
    if (indicator() === 'checking') return '正在检查远程服务';
    if (missingTargets()) return '部分异步任务缺少本机执行配置';
    if (indicator() === 'unconfigured') return '远程服务待配置';
    if (!jobsOnly()) return '远程服务已连接';
    return fileBindings() ? '计算网关已连接，MCP 已绑定个人文件服务' : '计算网关已连接，通用文件服务未配置';
  };
  const openSettings = (section: 'mcp' | 'desktop') => {
    if (details) details.open = false;
    props.onOpenSettings(section);
  };
  async function refresh(retry = false) {
    if (busy()) return;
    setBusy(true); setError('');
    try {
      const response = await fetch(platform.serviceStatusUrl(retry), { signal: AbortSignal.timeout(60000) });
      if (!response.ok) throw new Error();
      setStatus(await response.json());
    } catch { setError('无法读取服务状态，请稍后重试。'); }
    finally {
      setBusy(false);
      if (changedDuringRead && !disposed) {
        changedDuringRead = false;
        void refresh();
      }
    }
  }
  onMount(() => {
    void refresh();
    const onConfig = () => {
      if (busy()) changedDuringRead = true;
      else void refresh();
    };
    window.addEventListener('tcode-mcp-config-changed', onConfig);
    const closeOutside = (event: PointerEvent) => {
      if (details?.open && !details.contains(event.target as Node)) details.open = false;
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && details?.open) {
        details.open = false;
        details.querySelector<HTMLElement>('summary')?.focus();
      }
    };
    document.addEventListener('pointerdown', closeOutside, true);
    document.addEventListener('keydown', closeOnEscape);
    onCleanup(() => {
      disposed = true;
      window.removeEventListener('tcode-mcp-config-changed', onConfig);
      document.removeEventListener('pointerdown', closeOutside, true);
      document.removeEventListener('keydown', closeOnEscape);
    });
  });
  return <details ref={details} class="studio-tool-popover desktop-services">
    <summary data-hint="" aria-label={summaryLabel()}><StudioGlyph name="cloud"/>
      <span class={`desktop-service-light is-${indicator()}`} aria-hidden="true" /><span class="sr-only">{summaryLabel()}</span>
      <Show when={props.phone}>远端服务</Show>
    </summary>
    <div>
      <b>远端服务</b>
      <p role="status" class="desktop-service-overview">{error() || (busy() ? '正在检查远程服务…' : indicator() === 'partial'
        ? '计算网关已连接。通用文件服务连接异常，已单独绑定的 MCP 使用各自的文件服务。可在 MCP 设置中测试连接。'
        : jobsOnly()
        ? fileBindings() ? '计算网关已连接。已绑定的 MCP 可使用各自的文件服务，无需配置通用上传。'
          : '计算网关已连接。需要收发文件时，可在 MCP 设置中绑定对应服务。'
        : `${desktop ? 'Job Protocol · ' : ''}${status()?.artifacts?.length ?? (status()?.artifact_configured ? 1 : 0)} 个 Artifact 服务，任务使用其绑定的文件服务。`)}</p>
      <Show when={missingTargets() > 0}>
        <p role="status">本机无法领取 {missingTargets()} 个异步目标的任务。如需在本机领取，请核对运行目录下的 <code>config/mcp_exec_only.json</code> 和执行范围。由其他执行器负责时可忽略。</p>
      </Show>
      <div class="desktop-service-items" role="region" aria-label="远程服务列表" tabIndex={0}>
        <Show when={desktop || status()?.job_protocol}><div>
          <span class={`desktop-service-light is-${stateTone(jobState())}`} aria-hidden="true"/>
          <span><b>Job Protocol</b><small>提交、查询和取消远程计算任务</small>
            <Show when={jobAddress()}>{label => <code title={label()}>{label()}</code>}</Show>
          </span>
          <span class="desktop-service-item-actions"><strong>{stateLabel(jobState())}</strong><button onClick={() => openSettings('mcp')}>设置</button></span>
        </div></Show>
        <Show when={fileBindings() > 0}><div>
          <span aria-hidden="true"/>
          <span><b>MCP 个人文件服务</b><small>在 MCP 设置中测试每个服务的连接</small></span>
          <span class="desktop-service-item-actions"><strong>{fileBindings()} 个已绑定</strong>
            <button aria-label="管理 MCP 个人文件绑定" onClick={() => openSettings('mcp')}>设置</button></span>
        </div></Show>
        <For each={artifacts()}>{item => <div><span class={`desktop-service-light is-${stateTone(item.state)}`} aria-hidden="true"/><span><b>{item.name || '未命名文件服务'}{item.default ? '（普通上传默认）' : ''}</b><small>文件传输服务</small><code title={item.url}>{item.url || '尚未配置地址'}</code></span><span class="desktop-service-item-actions"><strong title="连通性检查不代表当前账号已有目录读取或下载权限">{item.state === 'connected' ? '服务可达' : stateLabel(item.state)}</strong><button aria-label={`配置 ${item.name || '未命名文件服务'}`} onClick={() => openSettings('desktop')}>设置</button></span></div>}</For>
      </div>
      {/* <p>{status()?.dev_local_services ? '开发联调模式：连接这台电脑上已运行的 Job Protocol；桌面不会代为启动计算服务。正式部署需改用服务器地址。' : '远程 MCP 在服务器运行，无需在此电脑启动 Job Protocol 或 Sandbox Runner。'}</p>
      <p>配置位置：Job Protocol 在“设置 → MCP”，Artifact 地址在“设置 → 桌面端”。保存 Artifact 地址后需重启本地服务。</p>
      <Show when={status()?.config_file}><p>配置文件：<code style={{ 'overflow-wrap': 'anywhere' }}>{status()!.config_file}</code></p></Show>
      <p>填写远程地址并启用后，通过应用菜单“重启本地服务”生效。有未结束任务时请勿更换服务器。</p>
      <p>{status()?.local_execution === 'offline-single-process' ? '本地文件工具、单进程命令、离线技能动作及隔离型插件工具已启用原生隔离。插件的宿主导入、本地 MCP 和外部 CLI 暂未开放。' : '本地原生隔离自检未通过，执行已阻断；本地历史及文件界面仍可使用。'}</p> */}
      <button disabled={busy()} onClick={() => void refresh(true)}>重新检查连接</button>
    </div>
  </details>;
}
