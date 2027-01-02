import { createSignal, Show } from 'solid-js';
import { externalIdentity, leavePage, siteRequest } from '../siteSession';

export default function ExternalAccount(props: { login?: boolean; disabled: boolean }) {
  const provider = externalIdentity();
  if (!provider) return null;
  const [notice, setNotice] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [unlink, setUnlink] = createSignal(false);
  const waiting = () => busy() || props.disabled;

  async function proceed(form?: HTMLFormElement) {
    if (waiting()) return;
    // Solid disables controls immediately. A disabled input is omitted by FormData.
    const password = form && String(new FormData(form).get('confirm_site_password') || '');
    form?.reset();
    setBusy(true);
    setNotice('');
    try {
      if (form && unlink()) {
        await siteRequest('auth/external/unlink', { password });
        leavePage();
        return;
      }
      const request = props.login ? { intent: 'login' } : { intent: 'link', password };
      const { authorize } = await siteRequest<{ authorize: string }>('auth/external/start', request);
      const url = new URL(authorize);
      if (url.protocol !== 'https:' || url.origin !== provider!.issuer ||
          url.pathname !== '/authorize' || url.username || url.password) {
        throw Error('授权地址与本站登记的服务不一致。');
      }
      location.assign(url.href);
    } catch (error) {
      setNotice(error instanceof Error ? error.message : '无法连接，请重试。');
      setBusy(false);
    }
  }

  const problem = () => <Show when={notice()}><p class="site-error" role="alert">{notice()}</p></Show>;
  if (props.login) return <div class="site-stack site-block">
    <button type="button" disabled={waiting()} onClick={() => void proceed()}>
      {busy() ? '正在打开授权页…' : '使用已关联的账号登录'}
    </button>
    <small>首次关联请先用本站密码登录，在「账号与空间」中操作。</small>
    <bdi class="site-origin">{provider.issuer}</bdi>
    {problem()}
  </div>;

  return <details class="site-block">
    <summary>外部账号 · {provider.external_session ? '已登录' : provider.linked ? '已保存关联' : '未关联'}</summary>
    <bdi class="site-origin">{provider.issuer}</bdi>
    <div class="site-actions">
      <a href={provider.issuer + '/account'} target="_blank" rel="noopener noreferrer">管理账号、组织与登录设备</a>
    </div>
    <Show when={!provider.external_session}>
      <form class="site-stack" onSubmit={event => {
        event.preventDefault();
        void proceed(event.currentTarget);
      }}>
        <small>{unlink()
          ? '解除后，使用此外部账号登录的本站会话将失效。本站密码和工作区资料保留。'
          : '验证本站密码后，在授权页确认要关联的账号。相同邮箱不会自动合并。'}</small>
        <label>本站密码<input required type="password" name="confirm_site_password"
          autocomplete="current-password" maxlength={1024} disabled={waiting()} /></label>
        {problem()}
        <div class="site-actions">
          <button type="submit" class="site-primary" disabled={waiting()}>
            {unlink() ? '确认解除关联' : '验证并继续关联'}
          </button>
          <Show when={provider.linked}>
            <button type="button" disabled={waiting()} onClick={() => {
              setNotice('');
              setUnlink(!unlink());
            }}>{unlink() ? '取消' : '解除关联'}</button>
          </Show>
        </div>
      </form>
    </Show>
  </details>;
}
