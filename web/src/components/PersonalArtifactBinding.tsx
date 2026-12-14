import { Show, createSignal } from 'solid-js';
import { SettingsFormDialog } from './FeedbackDialog';

export default function PersonalArtifactBinding(props: { id: string; url?: string; bound: boolean; saved: boolean; changed: (value: boolean) => void }) {
  const [busy, setBusy] = createSignal(false);
  const [message, setMessage] = createSignal('');
  const [editing, setEditing] = createSignal(false);
  const [token, setToken] = createSignal('');
  let form!: HTMLFormElement;
  const closeEditor = () => { setEditing(false); setToken(''); setMessage(''); };
  async function submit(remove: boolean) {
    if (busy()) return;
    setBusy(true); setMessage('');
    try {
      const response = await fetch('/api/artifact-services/personal/' + encodeURIComponent(props.id), {
        method: remove ? 'DELETE' : 'PUT', headers: { 'Content-Type': 'application/json' },
        body: remove ? undefined : JSON.stringify({token: token().trim(), expected_url: props.url}),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请求失败');
      props.changed(data.bound);
      closeEditor();
      setMessage(remove ? '已解除本账号绑定，远端文件保留。' : '服务已验证，本账号的绑定已生效。');
    } catch (e) { setMessage(e instanceof Error ? e.message : '请求失败，请重试。'); }
    finally { setBusy(false); }
  }
  const title = () => props.bound ? '更新文件服务令牌' : '绑定个人文件服务';
  return <div class="settings-form">
    <fieldset disabled={busy()}><legend>{props.url ? '我的文件服务' : props.id} · {props.bound ? '已绑定' : props.saved ? (props.url ? '地址已变更' : '配置已移除') : '未绑定'}</legend>
      <Show when={props.url}><button type="button" onClick={() => { setMessage(''); setEditing(true); }}>{title()}</button></Show>
      <Show when={props.saved}><button type="button" onClick={() => void submit(true)}>解除我的绑定</button></Show>
    </fieldset>
    <Show when={!editing() && message()}><p role="status">{message()}</p></Show>
    <Show when={editing()}><SettingsFormDialog title={title()} dirty={!!token()} busy={busy()}
      onClose={closeEditor} onSave={() => form.requestSubmit()}>
      {requestClose => <form ref={form} class="settings-form" onSubmit={event => { event.preventDefault(); void submit(false); }}>
        <fieldset class="settings-editor-fields" disabled={busy()}>
          <label>个人令牌<input type="password" required maxLength={512} autocomplete="off" autofocus
            value={token()} onInput={event => setToken(event.currentTarget.value)} /></label>
          <p class="service-hint">仅当前登录账号使用此令牌。</p>
          <Show when={message()}><p role="alert">{message()}</p></Show>
          <footer class="feedback-dialog-actions">
            <button type="button" onClick={requestClose}>取消</button>
            <button type="submit" class="feedback-primary">{busy() ? '验证中…' : '验证并保存'}</button>
          </footer>
        </fieldset>
      </form>}
    </SettingsFormDialog></Show>
  </div>;
}
