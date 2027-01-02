import { createSignal, Show } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import type { PhoneLink } from './connection';
import { android } from './android';

// This screen stays inside the installed shell. The QR is read by Android,
// never copied into navigation history or an editable address field.
export function Pairing(props: {link:PhoneLink}) {
  return <>
    <div class="pm-illustration" aria-hidden="true">
      <svg viewBox="0 0 260 136" fill="none">
        <circle cx="130" cy="69" r="65" fill="#edf7f2"/>
        <path d="M9 120H251" stroke="#cce3d8" stroke-linecap="round"/>
        <g stroke="#0e5945" stroke-width="2.6" stroke-linejoin="round">
          <rect x="32" y="32" width="141" height="83" rx="8" fill="white"/>
          <path d="M23 110H182Q181 120 172 120H33Q24 120 23 110Z" fill="#cde9de"/>
          <rect x="158" y="23" width="54" height="97" rx="11" fill="#fcfffd"/>
          <path d="M179 30h12m-12 83h12" stroke-linecap="round"/>
        </g>
        <g fill="#0b684d">
          <path fill-rule="evenodd" d="M85 53h15v15H85zM89 57v7h7v-7zM105 53h15v15h-15zM109 57v7h7v-7zM85 73h15v15H85zM89 77v7h7v-7z"/>
          <path d="M105 73h6v5h-6zM115 73h5v9h-5zM105 82h9v6h-9zM117 85h3v3h-3z"/>
          <circle cx="185" cy="70" r="15"/>
        </g>
        <path d="M178 70l5 5 9-10" stroke="white" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M114 32Q150 2 184 20" stroke="#399777" stroke-width="2" stroke-dasharray="3 6" stroke-linecap="round"/>
        <path d="M221 45h9m-4-4v9m-182-34h8m-4-4v8" stroke="#5aaf8d" stroke-width="2" stroke-linecap="round"/>
      </svg>
    </div>
    <h1>连接你的电脑</h1>
    <p>在电脑上打开「设置 → 移动访问」<br/>开启远程访问，扫描配对码。</p>
    <Show when={props.link.message()}><p class="pm-warning" role="status">{props.link.message()}</p></Show>
    <button class="pm-primary pm-scan" disabled={props.link.busy()} onClick={()=>void props.link.scan()}>
      <StudioGlyph name="focus" size={20}/>扫码连接电脑
    </button>
    <button class="pm-other" disabled={props.link.busy()} onClick={()=>void props.link.scan(true)}>从相册识别二维码</button>
  </>;
}

export function LocatePhone(props:{link:PhoneLink}) {
  const [editing,setEditing]=createSignal(false);
  const [tag,setTag]=createSignal('');
  const [note,setNote]=createSignal('');
  async function find() {
    const label=tag().toLowerCase().trim().replace(/^https:\/\//,'').replace(/\.trycloudflare\.com\/?$/,'');
    if (!/^[a-z0-9-]{1,63}$/.test(label)) { setNote('请粘贴电脑显示的完整临时地址');return; }
    try {
      await android!.suggest({tag:label});
      setNote('正在核对原电脑，连接成功后会自动返回。');
      void props.link.reconnect();
    } catch { setNote('地址不可用，请在电脑「移动访问」中核对。'); }
  }
  return <Show when={props.link.appInfo()?.known && props.link.appInfo()?.origin.endsWith('.trycloudflare.com')}>
    <Show when={editing()} fallback={<button class="pm-other" onClick={()=>setEditing(true)}>电脑地址变了？</button>}>
      <section class="pm-find">
        <p>先试试同一 Wi-Fi 自动发现。仍未找到时，粘贴电脑「移动访问」的新地址，无需解绑。</p>
        <input type="url" aria-label="新的临时地址" autocomplete="off" autocapitalize="none" spellcheck={false}
          placeholder="https://….trycloudflare.com" value={tag()} onInput={e=>{setTag(e.currentTarget.value);setNote('');}}/>
        <Show when={note()}><small role="status">{note()}</small></Show>
        <div class="pm-confirm-row"><button class="pm-action" onClick={()=>setEditing(false)}>取消</button>
          <button class="pm-primary" disabled={!tag().trim()} onClick={find}>查找电脑</button></div>
      </section>
    </Show>
  </Show>;
}

export function ForgetPhone(props:{link:PhoneLink}) {
  const [confirm,setConfirm] = createSignal(false);
  return <Show when={confirm()} fallback={<button class="pm-other" onClick={()=>setConfirm(true)}>更换电脑</button>}>
    <div class="pm-forget">
      <p>将清除这台手机上的配对和草稿。电脑上的会话仍会保留，离线时请另在电脑上移除旧设备。</p>
      <div class="pm-confirm-row"><button class="pm-action" onClick={()=>setConfirm(false)}>取消</button>
        <button class="pm-primary pm-danger" onClick={props.link.forget}>清除并重新扫码</button>
      </div>
    </div>
  </Show>;
}
