import { For, Show, createSignal, onCleanup, onMount } from 'solid-js';
import { siteRequest } from '../siteSession';
import { confirmAction } from '../components/FeedbackDialog';

type Target = { id: string; label: string; files: boolean; cancel: boolean };
type Grant = { id: string; name: string; expires: number; permissions: string[]; targets: string[] };
type Inventory = { targets: Target[]; clients: Grant[]; endpoint: string };
type Issued = { id: string; token: string };

const path = 'v1/integrations';

export default function IntegrationAccess() {
  const [index, setIndex] = createSignal<Inventory>();
  const [issued, setIssued] = createSignal<Issued>();
  const [busy, setBusy] = createSignal(false);
  const [problem, setProblem] = createSignal('');
  const [target, choose] = createSignal('');
  const selected = () => index()?.targets.find(t => t.id === target());
  let closed = false;
  let panel: HTMLDetailsElement | undefined;

  async function run(action?: () => Promise<Issued | undefined>) {
    if (busy()) return;
    setBusy(true); setProblem(''); setIssued();
    try {
      const data = await action?.();
      if (closed) return;
      if (panel?.open) setIssued(data);
      setIndex(await siteRequest<Inventory>(path));
    } catch {
      setProblem('未能确认授权状态。请刷新列表后核对，不要重复创建。');
    } finally { setBusy(false); }
  }
  onMount(() => void run());
  onCleanup(() => { closed = true; setIssued(); });

  async function change(item: Grant, rotate: boolean) {
    const label = rotate ? '更换令牌' : '撤销授权';
    if (!await confirmAction(item.name + ' 的原令牌将立即失效。已受理的任务可在本站核对。',
      { title: label, confirmLabel: label })) return;
    await run(async () => {
      const url = path + '/' + encodeURIComponent(item.id);
      if (rotate) return siteRequest<Issued>(url + '/rotate', {});
      await siteRequest(url, undefined, 'DELETE');
    });
  }

  return <Show when={index()?.targets.length || index()?.clients.length || problem()}>
    <details ref={panel} class="site-block site-integrations" onToggle={e => { if (!e.currentTarget.open) setIssued(); }}>
      <summary>第三方 MCP 客户端</summary>
      <p class="site-subtle">仅用于外部应用。本站和桌面无需填写令牌。授权限定在当前账号与空间。</p>
      <bdi class="site-origin">{index()?.endpoint}</bdi>
      <Show when={problem()}><p role="alert" class="site-error">{problem()}
        <button type="button" disabled={busy()} onClick={() => void run()}>刷新列表</button></p></Show>
      <Show when={issued()}>{info => <div class="site-stack">
        <label>令牌仅显示一次，请在受信的应用中保管
          <input readonly autocomplete="off" spellcheck={false} value={info().token} onClick={e => e.currentTarget.select()}/>
        </label>
        <button onClick={() => setIssued()}>隐藏令牌</button>
      </div>}</Show>
      <For each={index()?.clients}>{item => <div class="site-row">
        <span><bdi>{item.name}</bdi><small>{item.targets.join(', ')} · {new Date(item.expires * 1000).toLocaleDateString('zh-CN')} 到期</small>
          <small>{['查询', item.permissions.includes('submit') && '提交', item.permissions.includes('files') && '应用文件',
            item.permissions.includes('cancel') && '取消'].filter(Boolean).join(' · ')}</small></span>
        <button disabled={busy()} onClick={() => void change(item, true)}>更换令牌</button>
        <button class="site-danger" disabled={busy()} onClick={() => void change(item, false)}>撤销授权</button>
      </div>}</For>
      <Show when={index()?.targets.length && !issued()}>
        <form class="site-stack" onSubmit={e => {
          e.preventDefault();
          const values = new FormData(e.currentTarget);
          void run(() => siteRequest<Issued>(path, { name: values.get('name'), targets: [target()],
            permissions: values.getAll('permissions'), days: Number(values.get('days')) }));
        }}>
          <label>应用名称<input name="name" maxlength={60} required placeholder="例如，研究组脚本"/></label>
          <div class="site-row">
            <label>计算工具<select required value={target()} onChange={e => choose(e.currentTarget.value)}>
              <option value="">选择本站工具</option>
              <For each={index()?.targets}>{t => <option value={t.id}>{t.label} · {t.id}</option>}</For>
            </select></label>
            <label>有效期<select name="days"><option value="1">1 天</option><option value="7">7 天</option><option value="30">30 天</option></select></label>
          </div>
          <Show keyed when={selected()}>{t => <>
            <small>默认只能查询此应用的任务。可按需授予以下权限。</small>
            <label class="site-check"><input type="checkbox" name="permissions" value="submit"/>提交新任务，计入我的用量</label>
            <Show when={t.files}><label class="site-check">
              <input type="checkbox" name="permissions" value="files" required/>访问应用自己的上传与结果文件（此工具必需）</label></Show>
            <Show when={t.cancel}><label class="site-check"><input type="checkbox" name="permissions" value="cancel"/>取消此应用的任务</label></Show>
          </>}</Show>
          <button type="submit" class="site-primary" disabled={busy() || !selected()}>创建授权</button>
        </form>
      </Show>
    </details>
  </Show>;
}
