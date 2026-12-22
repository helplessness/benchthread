import { Show, createMemo, createSignal, onCleanup } from 'solid-js';
import { renderSVG } from 'uqr';

type Registration = { id: string; url: string; expires_at: number; expires_in?: number; interval: number; expected_app?: string };
type Poll = { app_id: string; interval: number };

export function createFeishuScan(request: (path: string, method: string, body?: unknown) => Promise<any>,
  appId: () => string) {
  const [item, setItem] = createSignal<Registration>();
  const [authorized, setAuthorized] = createSignal('');
  const [loading, setLoading] = createSignal(false);
  const [issue, setIssue] = createSignal('');
  const [seconds, setSeconds] = createSignal(0);
  let pollTimer = 0, tick = 0, revision = 0;

  function reset(cancel = true) {
    revision++;
    window.clearTimeout(pollTimer);
    window.clearInterval(tick);
    const current = item();
    if (current && cancel) void request('/registrations/' + current.id, 'DELETE').catch(() => {});
    setItem(undefined); setAuthorized(''); setIssue(''); setLoading(false);
  }
  onCleanup(() => reset());
  async function begin() {
    reset();
    const current = revision;
    setLoading(true);
    try {
      const app = appId().trim();
      if (app && !/^cli_[A-Za-z0-9_-]+$/.test(app)) throw new Error('请先核对 App ID，或清空后扫码选择应用。');
      const result: Registration = await request('/registrations', 'POST', app ? { app_id: app } : undefined);
      if (revision !== current) {
        void request('/registrations/' + result.id, 'DELETE').catch(() => {});
        return;
      }
      setItem(result);
      const expires = result.expires_in ? Date.now() / 1000 + result.expires_in : result.expires_at;
      const countdown = () => {
        const remaining = Math.ceil(expires - Date.now() / 1000);
        if (remaining <= 0) { reset(); setIssue('授权已过期，请重新扫码。'); }
        else setSeconds(remaining);
      };
      const poll = async () => {
        if (revision !== current) return;
        try {
          const status: Poll = await request('/registrations/' + result.id + '/poll', 'POST');
          if (revision !== current) return;
          setIssue('');
          if (status.app_id) { setAuthorized(status.app_id); return; }
          pollTimer = window.setTimeout(poll, status.interval * 1000);
        } catch (e) {
          if (revision !== current) return;
          if (e instanceof Error && 'status' in e && [400, 401, 403, 404, 409, 410].includes(Number(e.status))) {
            reset(); setIssue(e.message); return;
          }
          setIssue('暂时无法确认授权状态，将自动重试。');
          pollTimer = window.setTimeout(poll, 5000);
        }
      };
      tick = window.setInterval(countdown, 1000);
      pollTimer = window.setTimeout(poll, result.interval * 1000);
      countdown();
    } catch (e) {
      if (revision === current) setIssue(e instanceof Error ? e.message : '无法生成二维码，请重试。');
    } finally { if (revision === current) setLoading(false); }
  }
  return { item, authorized, loading, issue, seconds, reset, begin };
}

export default function FeishuScan(props: { scan: ReturnType<typeof createFeishuScan>; configured: boolean }) {
  const scan = props.scan;
  const code = createMemo(() => {
    const url = scan.item()?.url;
    return url && !scan.authorized() ? 'data:image/svg+xml;charset=utf-8,' +
      encodeURIComponent(renderSVG(url, { ecc: 'M', border: 4 })) : '';
  });
  const clock = () => Math.floor(scan.seconds() / 60) + ':' + String(scan.seconds() % 60).padStart(2, '0');
  return <div class="feishu-scan">
    <Show when={scan.item()} fallback={
      <div class="feishu-actions">
        <button class={props.configured ? 'btn' : 'btn feishu-primary'} type="button" disabled={scan.loading()} onClick={() => void scan.begin()}>
          {scan.loading() ? '正在获取二维码…' : scan.issue() ? '重新获取二维码' : '扫码接入飞书'}
        </button>
        <span class="settings-muted">{props.configured ? '默认授权下方应用。换应用请先清空 App ID，保存前不会更改现有连接。' : '已有机器人可先填 App ID，再扫码授权。也可以手动填写凭据。'}</span>
      </div>
    }>
      <div class="feishu-scan-content">
        <Show when={code()}><img alt="飞书应用授权二维码" width="196" height="196" src={code()} /></Show>
        <div>
          <Show when={scan.authorized()} fallback={<>
            <strong>用飞书「扫一扫」授权</strong>
            <p>先切换到应用所属组织。{scan.item()?.expected_app
              ? <>本次只接入 <code>{scan.item()?.expected_app}</code>。</> : '扫码后选择已有应用或创建应用。'}
              确认后等本页显示「授权成功」。请勿转发二维码或链接。</p>
            <p>等待飞书授权 · 剩余 {clock()}</p>
            <a href={scan.item()?.url} target="_blank" rel="noopener noreferrer">在浏览器中继续授权 ↗</a>
          </>}>
            <strong role="status">授权成功 · {scan.authorized()}</strong>
            <p>请核对应用和任务工作区，在 {clock()} 内保存并验证鉴权。密钥仅由服务端处理。</p>
          </Show>
          <div class="feishu-actions">
            <button type="button" onClick={() => scan.reset()}>取消扫码</button>
            <Show when={!scan.authorized()}><button type="button" onClick={() => void scan.begin()}>刷新二维码</button></Show>
          </div>
        </div>
      </div>
    </Show>
    <Show when={scan.issue()}><p class="feishu-error" role="alert">{scan.issue()}</p></Show>
  </div>;
}
