import { For, Match, Show, Switch, createSignal } from 'solid-js';
import { GoFields } from './GoAuxiliary';
import FeedbackDialog from '../components/FeedbackDialog';
import { accountLabel, allowanceNotice, CODEX, GO, type ClientSource, type SourceGrant, type SourceReview } from './clientSources';
import { Capabilities, Quotas, SourceMark, UsageHelp } from './SourceDetails';

export default function SourceConsent(props: {
  client: ClientSource;
  grant?: SourceGrant;
  issue: string;
  busy: boolean;
  close: () => void;
  run: (source: string, payload: Record<string, unknown>) => Promise<SourceReview | undefined>;
}) {
  const [review, setReview] = createSignal<SourceReview>();
  const [model, setModel] = createSignal('');
  const [retry, setRetry] = createSignal(false);
  const [embedding, setEmbedding] = createSignal('');
  const [decision, setDecision] = createSignal('');
  const [protection, setProtection] = createSignal('');
  const local = () => props.client.mode === 'local';
  const go = () => props.client.id === GO;
  const linked = () => props.client.mode === 'client';
  const inspect = async () => {
    const info = await props.run(props.client.id, {action: 'subscription_inspect', allow_read: true,
      ...(linked() ? {allow_launch: true, launch_id: props.client.launch_id} : {})});
    if (!info) return;
    const previous = info.changed ? undefined : props.grant;
    const same = review()?.tag === info.tag;
    setProtection(''); setRetry(false);
    const pick = (kind: keyof SourceReview['models'], value = '') => info.models[kind].includes(value) ? value : '';
    setModel((same && pick('chat', model())) || pick('chat', previous?.model) || pick('chat', info.recommended)
      || info.models.chat.find(m => info.vision.includes(m)) || info.models.chat[0]);
    setEmbedding(pick('embedding', same ? embedding() : previous?.embedding));
    setDecision(pick('decision', same ? decision() : previous?.decision));
    setReview(info);
  };
  const authorize = async () => {
    await props.run(props.client.id, {action: 'subscription_authorize', ticket: review()?.ticket,
      allow_inference: true, model: model(), ...(linked() ? {included_only: protection()==='included'} : {}), ...(go() ? { balance_disabled: protection() === 'manual',
        embedding: embedding(), decision: decision() } : {})});
    // A review ticket is single-use. A failed authorization must be rechecked
    // explicitly, but keep the choice visible while the user fixes the problem.
    setRetry(true); setProtection('');
  };
  return <FeedbackDialog title={props.client.name} eyebrow={review() ? '确认模型与范围' : '连接本机客户端'}
    closeButton icon={<SourceMark id={props.client.id}/>} busy={props.busy} onClose={props.close}>
    <div class="source-consent">
      <Show when={review()} fallback={<>
        <Show when={linked()} fallback={<>
        <h3>{local() ? '允许读取已加载的模型？' : '允许查看账号与剩余额度？'}</h3>
        <p>{local() ? '只访问 ' + props.client.address + '，列出已加载的模型。不会启动服务或下载模型。'
          : go() ? '读取本机 OpenCode V2 选中的登录，向 OpenCode 核对工作区、Go 配额和可用模型。'
          : '启动独立的 Codex CLI 进程，通过官方接口核对 ChatGPT 登录、套餐、额度和模型。'}</p>
        <p>这一步只读取信息。你可以在下一步选择模型或取消，不会发起推理。</p>
        <Show when={!local()}><p class="source-advice">{go() ? '请先在 OpenCode 登录，并在对应工作区关闭 Use balance。'
          : '请先在 Codex CLI 选择使用 ChatGPT 登录。仅支持能核实套餐内额度的个人订阅。'}</p></Show>
        </>}>
          <h3>允许启动 {props.client.name} 并检查连接？</h3>
          <p>{props.client.note}。这一步不发送任务，不会替你登录或切换服务。</p>
          <div class="source-command">
            <small>{props.client.transport} · 本机程序</small>
            <code>{[props.client.executable, ...(props.client.argv || [])].join(' ')}</code>
            <Show when={props.client.profile}>{folder=><>
              <small>专用用户目录</small><code>{folder()}</code>
              <p>仅使用该目录中的客户端配置。如未登录，请在独立环境完成登录，再回来检查连接。</p>
            </>}</Show>
          </div>
          <p>使用独立工作目录，不转交工作区路径或 API 环境变量。客户端可能自行联网、读取登录、加载设置或创建空会话。请仅允许信任的程序。</p>
        </Show>
      </>}>{info => <>
        <p class="source-identity">{accountLabel(info())}</p>
        <Quotas data={info()}/>
        <Show when={linked()}>
          <UsageHelp id={props.client.id}/>
          <Show when={props.client.transport === 'Claude Code CLI'}><p>以下为官方模型别名，可用范围取决于你的套餐。</p></Show>
        </Show>
        <Show when={info().changed}><p class="source-alert">检测到不同的账号或工作区。继续授权会替换原有绑定。</p></Show>
        <Show when={info().blocked}><p role="alert" class="source-alert">{allowanceNotice(info())}</p></Show>
        <label class="source-field">任务模型
          <select disabled={props.busy} value={model()} onChange={e=>{setModel(e.currentTarget.value); if (linked()) setProtection('');}}>
            <For each={info().models.chat}>{id=><option value={id} selected={id===model()}>{id}</option>}</For>
          </select>
        </label>
        <Capabilities translated={linked()} vision={info().vision.includes(model())} tools={info().tools?.includes(model()) === true} window={info().windows?.[model()]}/>
        <Show when={go() && (info().models.embedding.length || info().models.decision.length)}>
          <GoFields catalog={info().models} value={{embedding:embedding(),decision:decision()}} disabled={props.busy}
            change={value=>{setEmbedding(value.embedding); setDecision(value.decision);}}/>
        </Show>
        <p>此桌面的主对话、子任务和辅助请求将使用此来源。继续原任务可能发送历史消息、图片和工具结果。授权期间可手动切换模型。</p>
        <details class="source-extra">
          <summary>工具、插件与权限</summary>
          <p>沿用 BenchThread 已启用的 Skill、插件和 MCP 服务，继续按工作台权限审批。不会导入客户端自带插件或授予电脑控制权限。</p>
          <p>独立插件和 MCP 服务的联网与费用由各自服务控制。</p>
        </details>
        <Switch>
          <Match when={go()}>
            <div class="source-advice">
              <label><input type="radio" name="protection" checked={protection()==='manual'} disabled={props.busy}
                onChange={()=>setProtection('manual')}/>
                <span>我已核对本工作区关闭了 Use balance</span></label>
              <small>有效期 24 小时。用量耗尽时暂停，期间请保持此开关关闭。</small>
              <label><input type="radio" name="protection" checked={protection()==='budget'} disabled={props.busy}
                onChange={()=>setProtection('budget')}/>
                <span>使用官方零支出预算校验</span></label>
              <small>需要读取预算的权限。未能核实时阻止调用。</small>
            </div>
          </Match>
          <Match when={props.client.id === CODEX}>
            <p class="source-advice">{info().vision.includes(model()) ? '模型声明支持图片。看屏仍需独立授权。' : '仅支持文本，无法看屏。'}不提供向量检索和硬预算后台研究。仅允许标准速度，点数或套餐状态不明时暂停。授权有效期 24 小时。</p>
          </Match>
          <Match when={linked()}>
            <div class="source-advice">
              <label><input type="checkbox" checked={protection()==='included'} disabled={props.busy}
                onChange={e=>setProtection(e.currentTarget.checked ? 'included' : '')}/>
                <span>我已核实此客户端只使用本人的套餐，只选套餐内模型，未配置其他 API，已关闭额外付费、自动回退和独立工具执行。</span></label>
              <small>仅授权 1 小时。工作台无法代查客户端的付款设置。不能确认时请取消。</small>
              <small>保留工作台工具审批。模型按完整步骤回复，不提供独立向量、快速判断或硬预算后台研究。</small>
            </div>
          </Match>
          <Match when={local()}>
            <div class="source-advice">
              <p>请确认服务由你管理且未启用云端转发。需要原生工具支持。向量检索和硬预算后台研究不可用。</p>
              <Show when={(info().windows?.[model()] || 0) <= 16384}>
                <small>{info().windows?.[model()] ? '当前上下文较小。' : '服务未报告当前上下文大小。'}平台指令与工具需要额外空间。如遇容量限制，请在客户端增大窗口后重新授权。</small>
              </Show>
            </div>
          </Match>
        </Switch>
      </>}</Show>
      <Show when={props.issue}><p class="source-alert" role="alert">{props.issue}</p></Show>
      <footer class="source-actions">
        <button type="button" disabled={props.busy} onClick={props.close}>取消</button>
        <Show when={review()} fallback={
          <button type="button" class="source-primary" disabled={props.busy} onClick={() => void inspect()}>
            {props.busy ? '正在读取…' : linked() ? '允许检查连接' : local() ? '允许读取模型' : '允许读取账号与额度'}
          </button>
        }>
          <Show when={!retry() && !review()?.blocked} fallback={
            <button type="button" disabled={props.busy} class="source-primary" onClick={()=>void inspect()}>
              {props.busy ? '正在核对…' : '重新核对'}
            </button>
          }>
            <button type="button" class="source-primary" disabled={props.busy || !model() || ((go() || linked()) && !protection())}
              onClick={() => void authorize()}>{props.busy ? '正在核对…' : '授权并使用'}</button>
          </Show>
        </Show>
      </footer>
    </div>
  </FeedbackDialog>;
}
