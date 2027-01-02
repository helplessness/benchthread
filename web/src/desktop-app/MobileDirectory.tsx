import { createEffect, createSignal, For, onCleanup, Show } from 'solid-js';
import { confirmAction } from '../components/FeedbackDialog';
import { desktop } from './bridge';
import type { MobileAction, MobileStatus } from './MobileSettings';

export type DirectoryMode = 'independent' | 'cloudflare' | 'existing' | 'official';
type OfficialAction = 'official-request'|'official-activate'|'official-refresh'|'official-rotate'|'official-release';
type Account = { id: string; name: string };
export type DirectoryAction =
  | { action:OfficialAction; configRevision:number }
  | { action:'route-deploy'; method:'login'|'token'|'select'; account?:string }
  | { action:'route-cancel' }
  | { action:'route-check' }
  | { action:'route-check'|'route-save'; mode:'existing'; directory:string; token:string }
  | { action:'route-save'; mode:'independent' };

const labels = { independent:'独立运行', cloudflare:'自建 Cloudflare 寻址', existing:'已有寻址服务器',
  official:'官方托管固定入口（模拟）' };

export default function MobileDirectory(props: {
  state: MobileStatus; disabled:boolean;
  onEdit:(editing:boolean)=>void; onBusy:(active:boolean)=>void; onChange:(state:MobileStatus)=>void;
}) {
  const current = () => props.state.routeMode || 'independent';
  const [mode, setMode] = createSignal<DirectoryMode>(current());
  const [endpoint, setEndpoint] = createSignal('');
  const [credential, setCredential] = createSignal('');
  const [account, setAccount] = createSignal('');
  const [accounts, setAccounts] = createSignal<Account[]>([]);
  const [selected, select] = createSignal('');
  const [running, setRunning] = createSignal('');
  const [message, setMessage] = createSignal('');
  const [problem, setProblem] = createSignal('');
  const [editing, setEditing] = createSignal(false);
  const [oauth, setOauth] = createSignal(false);
  const [advanced, setAdvanced] = createSignal(false);
  const changing = () => current() !== mode() || editing();
  const entry = () => props.state.official;
  const blocked = () => props.disabled || !!running();
  const bound = () => props.state.enabled || props.state.recovering || props.state.devices.length > 0;
  const valid = () => endpoint().trim().startsWith('https://') && !!credential().trim();
  const call = (action:DirectoryAction) => desktop!.mobileAccess!({channel:'quick', ...action} as MobileAction);
  const cancel = () => { void call({action:'route-cancel'}).catch(()=>{}); };
  let closed = false;
  createEffect(() => {
    if (current() === 'official' && mode() !== 'official') choose('official');
  });
  onCleanup(() => {
    closed = true;
    if (oauth() || accounts().length) cancel();
    setCredential('');
    props.onEdit(false);
    props.onBusy(false);
  });
  function choose(next:DirectoryMode, edit=false) {
    if (accounts().length) cancel();
    setAccounts([]); setEditing(edit); setMode(next); setCredential(''); setAdvanced(false); setAccount('');
    setMessage(''); setProblem(''); setEndpoint(edit ? props.state.directory || '' : '');
    props.onEdit(edit || next !== current());
  }
  async function operate(action:DirectoryAction) {
    if (blocked() || closed) return;
    const login = action.action === 'route-deploy' && action.method === 'login';
    const check = action.action === 'route-check';
    props.onBusy(true);
    setMessage(''); setProblem(''); setOauth(login);
    setRunning(login ? '请在系统浏览器确认授权。返回后会自动部署…' : check ? '正在检查连接…' :
      action.action === 'route-deploy' ? '正在部署并检查连接…' : '正在保存设置…');
    try {
      const data = await call(action);
      if (closed || 'cancelled' in data) return;
      if ('accounts' in data) { setAccounts(data.accounts); select(data.accounts[0].id); return; }
      setAccounts([]);
      if ('locked' in data) { setProblem('请在电脑上解锁后重试。'); return; }
      if ('error' in data) {
        if (action.action.startsWith('official-')) {
          // A lost response may already have created a durable pending request.
          const status = await desktop!.mobileAccess!({channel:'quick',action:'status'});
          if (!closed && 'enabled' in status) props.onChange(status);
        }
        setProblem(data.error); return;
      }
      props.onChange(data);
      if (!check) choose(data.routeMode || 'independent');
      if (action.action.startsWith('official-')) {
        if (action.action === 'official-release') setMessage('托管入口已解除，已恢复独立运行。');
        if (action.action === 'official-rotate' && data.official?.ready) setMessage('连接凭据已轮换。');
        return;
      }
      setMessage(check ? '连接正常，发布令牌有效。' : data.directory ? '已连接，配对后可跨网重连。' : '已停用寻址服务。');
    } catch {
      if (!closed) setProblem('暂时无法确认，请检查网络后重试。');
    } finally {
      setRunning(''); setOauth(false); props.onBusy(false);
    }
  }
  async function official(action:OfficialAction) {
    const configRevision = props.state.configRevision;
    if (configRevision === undefined || blocked() || bound()) return;
    if (action === 'official-release' && !await confirmAction('将撤销申请、回收该电脑的托管地址并恢复独立运行。电脑上的会话和任务会保留。',
      {title:'解除托管入口？',confirmLabel:'确认解除'})) return;
    if (action === 'official-rotate' && !await confirmAction('旧连接凭据会立即失效，固定地址保持不变。',
      {title:'轮换连接凭据？',confirmLabel:'确认轮换'})) return;
    await operate({action,configRevision});
  }
  function existing(check=false) {
    void operate({action:check?'route-check':'route-save', mode:'existing',
      directory:endpoint().trim().replace(/\/$/,''), token:credential().trim()});
  }
  return <div class="phone-directory">
    <div class="directory-line">
      <label>跨网重连
        <select aria-label="跨网重连" value={mode()} disabled={blocked() || bound() || current()==='official'}
          onChange={e=>choose(e.currentTarget.value as DirectoryMode)}>
          <For each={Object.entries(labels).filter(([key])=>key!=='official' || props.state.officialAvailable || entry())}>{([key,label])=>
            <option value={key} selected={key===mode()}>{label}</option>}</For>
        </select>
      </label>
      <Show when={!changing() && props.state.directory}>
        <button type="button" class="pair-link" disabled={blocked()} onClick={()=>void operate({action:'route-check'})}>检查连接</button>
      </Show>
      <Show when={changing() && !running()}>
        <button type="button" class="pair-link" disabled={blocked()} onClick={()=>choose(current())}>保留原设置</button>
      </Show>
    </div>
    <Show when={mode()==='independent'}>
      <small>无需账号。电脑换地址后，外网连接可能需要重新扫码。</small>
      <Show when={changing()}>
        <small>此电脑将停止使用原目录。其他设备和服务器上的资源不会被删除。</small>
        <button type="button" class="pair-primary" disabled={blocked()} onClick={()=>void operate({action:'route-save',mode:'independent'})}>停用寻址服务</button>
      </Show>
    </Show>
    <Show when={mode()==='official'}>
      <Show when={entry()} fallback={
        <>
          <small>仅供已获测试授权的账号使用。申请时会提交本机标识摘要，不会开启手机访问。</small>
          <button type="button" class="pair-primary" disabled={blocked()} onClick={()=>void official('official-request')}>申请测试入口</button>
        </>
      }>{item=>
        <>
          <Show when={item().code}>
            <small class="directory-origin">请登录 {item().issuer}/account，在 5 分钟内输入这台电脑的核验码。请勿分享。</small>
            <code class="directory-origin">{item().code}</code>
          </Show>
          <Show when={item().operation}>{reference =>
            <details class="directory-origin">
              <summary>帮助与支持</summary>
              <small>开通记录编号（联系客服时提供）</small>
              <code>{reference()}</code>
            </details>
          }</Show>
          <Show when={!bound()}>
            <div class="directory-line">
              <Show when={item().state==='starting'}>
                <button type="button" class="pair-primary" disabled={blocked()} onClick={()=>void official('official-request')}>重试申请</button>
              </Show>
              <Show when={item().code || item().state==='provisioning' || (item().state==='active' && !item().canRotate)}>
                <button type="button" class="pair-primary" disabled={blocked()} onClick={()=>void official('official-activate')}>核对并激活</button>
              </Show>
              <Show when={item().canRotate}>
                <button type="button" class="pair-link" disabled={blocked()} onClick={()=>void official('official-rotate')}>轮换凭据</button>
              </Show>
              <button type="button" class="pair-link" disabled={blocked()} onClick={()=>void official('official-refresh')}>刷新开通状态</button>
              <button type="button" class="pair-link" disabled={blocked()} onClick={()=>void official('official-release')}>解除托管入口</button>
            </div>
          </Show>
        </>
      }</Show>
    </Show>
    <Show when={mode()!=='independent' && mode()!=='official' && !changing()}>
      <small class="directory-origin">{props.state.directory}</small>
      <Show when={(!bound() || current()==='cloudflare') && !accounts().length && !running()}>
        <button type="button" class="pair-link directory-edit" disabled={blocked()}
          onClick={()=>choose(mode(),true)}>{mode()==='cloudflare'?'更新部署':'更换服务器或令牌'}</button>
      </Show>
    </Show>
    <Show when={mode()==='cloudflare' && changing() && !accounts().length && !running()}>
      <small>{current()==='cloudflare'
        ? '请登录原 Cloudflare 账户。更新会复用现有寻址服务，保留手机配对。'
        : '电脑换地址后，已配对的安卓 App 可以自动找回。寻址服务部署在你的 Cloudflare 账户（Workers 和 D1），不保存会话或文件。'}</small>
      <div class="directory-line">
        <button type="button" class="pair-primary" disabled={blocked()}
          onClick={()=>void operate({action:'route-deploy',method:'login'})}>登录 Cloudflare 并部署</button>
        <small>按现有套餐计量，不会自动升级。</small>
      </div>
      <details class="directory-advanced" open={advanced()}
        onToggle={e=>{ if (e.currentTarget.isConnected) setAdvanced(e.currentTarget.open); }}>
        <summary>高级设置</summary>
        <small>手动使用 API 令牌时，请授予 Workers Scripts 和 D1 编辑权限，保存在本机 <code>~/.config/benchthread/cloudflare.token</code>。无需粘贴到这里。</small>
        <div class="pair-row">
          <label>Cloudflare 账户 ID<input autocomplete="off" spellcheck={false} placeholder="已在本机配置可留空"
            maxlength={32} value={account()} onInput={e=>setAccount(e.currentTarget.value.trim().toLowerCase())}/></label>
          <button type="button" class="pair-primary" disabled={blocked()}
            onClick={()=>void operate({action:'route-deploy',method:'token',account:account()})}>一键部署</button>
        </div>
      </details>
    </Show>
    <Show when={accounts().length && !running()}>
      <div class="pair-row">
        <label>选择 Cloudflare 账户<select value={selected()} onChange={e=>select(e.currentTarget.value)}>
          <For each={accounts()}>{a=><option value={a.id}>{a.name} · {a.id.slice(-6)}</option>}</For>
        </select></label>
        <button type="button" class="pair-primary" disabled={blocked()}
          onClick={()=>void operate({action:'route-deploy',method:'select',account:selected()})}>部署到此账户</button>
      </div>
    </Show>
    <Show when={mode()==='existing' && changing()}>
      <label>寻址服务器地址<input type="url" placeholder="https://routes.example.org" value={endpoint()}
        autocomplete="off" spellcheck={false} disabled={blocked()} onInput={e=>setEndpoint(e.currentTarget.value)}/></label>
      <label>这台电脑的发布令牌<input type="password" autocomplete="off" spellcheck={false} value={credential()}
        placeholder="请使用寻址服务器签发的独立令牌" disabled={blocked()} onInput={e=>setCredential(e.currentTarget.value)}/></label>
      <small>请勿填写 Cloudflare 管理令牌。只向上面的服务器验证发布权限。</small>
      <div class="directory-line">
        <button type="button" class="pair-primary" disabled={!valid() || blocked()} onClick={()=>existing()}>验证并保存</button>
        <button type="button" class="pair-link" disabled={!valid() || blocked()} onClick={()=>existing(true)}>检查连接</button>
      </div>
    </Show>
    <Show when={bound() && !changing()}><small>切换模式前需关闭访问并解绑，再用新设置配对。</small></Show>
    <Show when={running()}>
      <div class="directory-line"><small role="status">{running()}</small>
        <Show when={oauth()}><button type="button" class="pair-link" onClick={cancel}>取消登录</button></Show>
      </div>
    </Show>
    <Show when={problem()}><div class="pair-error" role="alert">{problem()}</div></Show>
    <Show when={message()}><small role="status" class="directory-success">{message()}</small></Show>
  </div>;
}
