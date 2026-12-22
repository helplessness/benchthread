import { createSignal, Show } from 'solid-js';
import { SettingsFormDialog, showFeedback } from './FeedbackDialog';
import { changeAccountPassword, type AuthUser } from '../api/auth';

function PasswordDialog(props: { email: string; onClose: () => void; onSaved: () => void }) {
  const [current, setCurrent] = createSignal('');
  const [next, setNext] = createSignal('');
  const [confirm, setConfirm] = createSignal('');
  const [error, setError] = createSignal('');
  const [saving, setSaving] = createSignal(false);
  let form!: HTMLFormElement;

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (saving()) return;
    if (next() !== confirm()) {
      setError('两次输入的新密码不一致');
      return;
    }
    setSaving(true);
    setError('');
    try {
      await changeAccountPassword(current(), next());
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '保存失败，请重试');
      return;
    } finally {
      setSaving(false);
    }
    props.onSaved();
    await showFeedback('下次登录这个账号时，请使用新密码。', { title: '密码已保存', tone: 'success' });
  }

  return <SettingsFormDialog title="修改密码" eyebrow={props.email}
    dirty={!!(current() || next() || confirm())} busy={saving()} onClose={props.onClose} onSave={() => form.requestSubmit()}>
    {requestClose => <form ref={form} class="settings-form" onSubmit={save}>
      <label>当前密码<input type="password" autocomplete="current-password" required autofocus
        value={current()} onInput={event => setCurrent(event.currentTarget.value)} /></label>
      <label>新密码<input type="password" autocomplete="new-password" required minlength={12}
        placeholder="至少 12 个字符"
        value={next()} onInput={event => setNext(event.currentTarget.value)} /></label>
      <label>确认新密码<input type="password" autocomplete="new-password" required
        value={confirm()} onInput={event => setConfirm(event.currentTarget.value)} /></label>
      <Show when={error()}><p role="alert">{error()}</p></Show>
      <footer class="feedback-dialog-actions">
        <button type="button" disabled={saving()} onClick={requestClose}>取消</button>
        <button class="feedback-primary" type="submit" disabled={saving()}>保存密码</button>
      </footer>
    </form>}
  </SettingsFormDialog>;
}

export default function AccountSecuritySettings(props: { user: AuthUser; onPasswordSaved: () => void }) {
  const [editing, setEditing] = createSignal(false);
  return <section class="settings-page">
    <h2>{props.user.desktop_default ? '本机工作区' : '账号与安全'}</h2>
    <div class="settings-group">
      <div class="settings-select-row"><span><b>{props.user.desktop_default ? '保存在这台电脑' : '当前账号'}</b><small>{props.user.desktop_default ? '当前系统用户可直接打开此工作区，无需登录。' : props.user.email}</small></span></div>
      <Show when={!props.user.desktop_default && props.user.password_mode}>
        <div class="settings-select-row">
          <span><b>登录密码</b><small>用于登录当前账号</small></span>
          <button class="settings-save" onClick={() => setEditing(true)}>修改密码</button>
        </div>
      </Show>
    </div>
    <Show when={editing()}>
      <PasswordDialog email={props.user.email}
        onClose={() => setEditing(false)} onSaved={() => { setEditing(false); props.onPasswordSaved(); }} />
    </Show>
  </section>;
}
