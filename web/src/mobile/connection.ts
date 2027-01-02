import { phoneFrames } from './viewSync';
import { createSignal, onCleanup, onMount } from 'solid-js';
import type { PhoneAccess, PhoneOptions } from './access';
import { android, nativeResponse, nativeStream, type AppInfo, type PhoneStream } from './android';

export interface PhoneMessage {
  id: string; role: 'assistant' | 'user'; text: string; time: number; steer?: boolean; queued?: boolean; stopped?: boolean; task?: string;
}
export interface PhoneJob {
  identifier: string; server?: string; tool?: string; status: string;
  accepted_at?: number; updated_at?: number; sync_pending?: boolean; delivery_status?: string; continuation_status?: string; version?: string;
  summary?: string; cancel?: string; app?: string; source?: string;
}
export interface PhoneFile { name: string; key: string; folder: boolean; size: number }
export interface PhoneModel { key: string; title: string; service: string; selected: boolean }
export interface PhoneModels { mode: string; items: PhoneModel[] }
export interface PhoneGroup {
  key: string; title: string; pinned: boolean;
  sessions: { key: string; title: string; time: number; running: boolean; approval: boolean; tasks: PhoneJob[]; incomplete: boolean }[];
}
export type PhoneApproval = {desktop: true} | {desktop?: false; key: string; tool: string; detail: string; task: boolean};
export type PhoneLink = ReturnType<typeof createPhoneConnection>;
export function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
}
export const issue = (error: unknown, fallback = '正在重新连接，请核对后再操作') =>
  error instanceof PhoneError && error.message ? error.message : fallback;
export interface PhoneView {
  delta?:boolean;
  focus?: string; options?: PhoneOptions; locked?: boolean; keepAwake?: boolean; remembered?:boolean;
  approval?: PhoneApproval; steps?: string[]; step?: string; control?: boolean; waitingWindow?: boolean; paused?: boolean; hasFrame?: boolean;
  session: string; title: string; workspace: string; workspace_name?: string; channel: string; revision: number;
  messages: PhoneMessage[]; tasks: PhoneJob[]; older: boolean; incomplete: boolean;
  active: boolean; device: string; expires: number;
  access?: PhoneAccess; reply?: string; can_guide?: boolean; queued?: number; preview?: string; notice?: string;
  official?: { name: string; payer: string; choice: string; available: boolean; percent?: number; low?: boolean };
}
interface RequestProof { request: string; code: string; expires: number; access?: PhoneAccess; options?: PhoneOptions }
export type PhoneOperation = 'send' | 'steer' | 'queue' | 'stop' | 'continue';
export type PhoneReceipt = { action?: PhoneOperation; request: string; status: string; message?: string };
type Phase = 'checking' | 'scan' | 'invite' | 'waiting' | 'connected' | 'offline' | 'denied' | 'closed';

export class PhoneError extends Error {
  constructor(readonly status: number, text: string) { super(text); }
}

export function takeInvitation(url: Location, navigation: History) {
  const token = /^#invite=([A-Za-z0-9_-]{43})$/.exec(url.hash)?.[1];
  if (url.hash || url.search) navigation.replaceState(null, '', '/');
  return token;
}

// A separate transport with no site session, desktop bridge, tool registry or local token storage.
export function createPhoneConnection(initialInvite?: string, beforeView?: (device:string, remembered?:boolean)=>Promise<void>) {
  const [phase, setPhase] = createSignal<Phase>('checking');
  const [view, setView] = createSignal<PhoneView>();
  const [code, setCode] = createSignal('');
  const [grant, setGrant] = createSignal<PhoneAccess>('view');
  const [options, setOptions] = createSignal<PhoneOptions>();
  const [message, setMessage] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [appInfo, setAppInfo] = createSignal<AppInfo>();
  let scanning = false;
  let pickerUntil = 0, pickerTimer = 0;
  let invitation = initialInvite, claim: RequestProof | undefined;
  let epoch = 0, backoff = 0, timer = 0, watchdog = 0, stopped = false;
  let network = new AbortController(), socket: WebSocket | PhoneStream | undefined;

  function reset() {
    epoch++;
    network.abort();
    network = new AbortController();
    window.clearTimeout(timer);
    window.clearTimeout(watchdog);
    const old = socket;
    socket = undefined;
    old?.close();
    setBusy(false);
    return epoch;
  }
  function invalidate(reason: string) {
    reset();
    claim = undefined; invitation = undefined;
    setView(undefined); setCode('');
    setPhase('denied'); setMessage(reason);
  }
  const current = (id: number) => id === epoch && !stopped;
  async function post<T>(action: string, body: Record<string, string> = {}, file?: File): Promise<T> {
    const id = epoch;
    const controller = new AbortController();
    const parent = network.signal;
    const cancel = () => controller.abort();
    parent.addEventListener('abort', cancel, { once: true });
    const binary = action === 'file' || action === 'frame';
    const timeout = window.setTimeout(cancel, file || binary ? 90000 : action === 'app' ? 35000 : 12000);
    try {
      const response = android ? await nativeResponse(action,body,file,controller.signal) : await fetch('/mobile/' + action, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: file ? {
          'Content-Type':'application/octet-stream', 'X-TCode-Mobile':'1', 'X-TCode-Focus':body.focus,
          'X-TCode-Filename':encodeURIComponent(file.name), 'X-TCode-Upload':body.request,
        } : { 'Content-Type': 'application/json', 'X-TCode-Mobile': '1' },
        body: file ?? JSON.stringify(body), signal: controller.signal,
      });
      const result = binary && response.ok ? await response.blob() : await response.json();
      if (!current(id)) throw new Error('stale');
      if (!response.ok) throw new PhoneError(response.status, result.detail);
      return result;
    } finally {
      parent.removeEventListener('abort', cancel);
      clearTimeout(timeout);
    }
  }
  function later(fn: () => void, ms: number) {
    clearTimeout(timer);
    if (!stopped && !document.hidden) timer = window.setTimeout(fn, ms);
  }
  function retry() {
    reset();
    setPhase('offline');
    if (navigator.onLine !== false) later(start, Math.min(15000, 900 * 2 ** Math.min(backoff++, 5)));
  }
  function failed(error: unknown, id: number) {
    if (!current(id)) return;
    if (error instanceof PhoneError && [400, 401, 403, 404, 410].includes(error.status)) {
      invalidate(error.message);
    } else retry();
  }

  function apply(next: PhoneView) {
    const old = view();
    const switched = old && (old.session !== next.session || old.workspace !== next.workspace || old.focus !== next.focus);
    const maySwitch = old && old.options && old.options.scope !== 'session' && old.focus && next.focus && old.focus !== next.focus;
    if (old && (old.device !== next.device || old.access !== next.access || old.channel !== next.channel ||
        JSON.stringify(old.options) !== JSON.stringify(next.options) || (switched && !maySwitch))) {
      invalidate('设备授权已变化，请重新打开连接');
      return;
    }
    setView(next);
    invitation = undefined;
    claim = undefined;
    setMessage(''); setCode(''); setPhase('connected'); setBusy(false);
  }

  async function subscribe(id: number) {
    const frames=phoneFrames();
    const currentView=view();
    const { ticket } = await post<{ticket:string}>('ticket', currentView?.delta ?
      {sync:'delta', ...(currentView.focus ? {focus:currentView.focus} : {})} : {});
    if (!current(id)) return;
    const url = new URL('/mobile/events', location.href);
    url.protocol = 'wss:';
    const connected = android ? nativeStream(ticket,requestId()) : new WebSocket(url, ['tcode-phone-v1', ticket]);
    socket = connected;
    const arm = () => {
      clearTimeout(watchdog);
      watchdog = window.setTimeout(() => { if (current(id)) retry(); }, 12000);
    };
    arm();
    connected.onmessage = (event:{data:string}) => {
      if (!current(id)) return;
      arm(); backoff = 0;
      try {
        const data = JSON.parse(event.data);
        const next=frames(data);
        if (next) apply(next);
      } catch { retry(); }
    };
    connected.onclose = (event:{code:number;reason:string}) => {
      if (!current(id)) return;
      if (event.code === 1012 && event.reason === 'host-suspended') {
        setMessage('电脑已暂停访问，可能正在休眠或切换用户。回到原账户后将自动重连。');
        retry();
      } else if (event.code === 4401) {
        if (android && view()?.remembered) retry();
        else invalidate('连接授权已失效，请在电脑上重新配对');
      }
      else if (event.code === 4409) {
        reset(); setView(undefined); setPhase('closed'); setMessage('另一个页面已打开这条会话。');
      } else retry();
    };
  }

  async function poll() {
    const id = epoch;
    if (!claim || stopped) return;
    try {
      const reply = await post<{approved:boolean}>('poll', { request: claim.request });
      if (!current(id)) return;
      if (!reply.approved) { setPhase('waiting'); later(poll, 1400); return; }
      await post('activate');
      if (current(id)) void start();
    } catch (error) {
      if (error instanceof PhoneError && error.status === 409 && current(id)) void start();
      else failed(error, id);
    }
  }

  async function scan(album=false) {
    if (!android || scanning || busy()) return;
    reset();
    scanning=true; setBusy(true); setMessage('');
    try {
      const info=await android.scan({album});
      if (info.cancelled || stopped) return;
      setAppInfo(info);
      invitation='native';
      setPhase('invite');
    } catch {
      setMessage('未识别配对码，请选择电脑「移动访问」里的远程二维码。');
    } finally { scanning=false; setBusy(false); }
  }
  async function forget() {
    if (!android || busy()) return;
    reset(); setBusy(true);
    try {
      await android.forget();
      setAppInfo(); setView(); setMessage(''); setCode('');
      claim=undefined; invitation=undefined;
      setPhase('scan');
    } catch { setMessage('清除失败，请先在电脑端移除手机。'); }
    finally { setBusy(false); }
  }
  async function start() {
    if (stopped || document.hidden || scanning) return;
    const id = reset();
    try {
      if (android) {
        let info:AppInfo;
        try { info = await android.state(); }
        catch { if (current(id)) invalidate('手机设备记录不可用，请移除后重新扫码。'); return; }
        if (!current(id)) return;
        setAppInfo(info);
        if (info.known) {
          if (info.expired) { invalidate('配对已过期，请重新扫码。'); return; }
          const {state}=await android.connect();
          if (!current(id)) return;
          if (state==='revoked') { await forget(); setMessage('电脑已移除这台手机。'); return; }
          if (state!=='ready') {
            setMessage(state==='locked'?'电脑已锁定，请解锁后重连。':'');
            retry(); return;
          }
          const active=await android.state();
          if (!current(id)) return;
          setAppInfo(active);
        } else if (!info.origin) {
          setPhase('scan'); return;
        } else if (info.invited && !claim) {
          invitation='native'; setPhase('invite'); return;
        }
      }
      const snapshot = await post<PhoneView>('view');
      if (!view() && current(id)) await beforeView?.(snapshot.device,snapshot.remembered);
      if (!current(id)) return;
      apply(snapshot);
      if (current(id)) await subscribe(id);
    } catch (error) {
      if (!current(id)) return;
      if (error instanceof PhoneError && error.status === 401) {
        if (android && appInfo()?.known) { retry(); return; }
        if (view()) return invalidate('这台手机的访问已结束，请重新扫码');
        if (claim) { void poll(); return; }
        if (invitation) { setPhase('invite'); return; }
        invalidate('请用手机相机扫描电脑「设置 → 移动访问」中的二维码。');
      } else failed(error, id);
    }
  }

  async function pair() {
    if (!invitation || busy() || phase() !== 'invite') return;
    const id = epoch;
    const name = android ? 'Android' : /iPhone|iPad|Android/i.exec(navigator.userAgent)?.[0] ?? '手机浏览器';
    setBusy(true);
    try {
      const token = invitation;
      invitation = undefined;
      const pending = await post<RequestProof>('pair', { name, invite: token });
      if (!current(id)) return;
      claim = pending;
      setGrant(pending.access || 'view'); setOptions(pending.options);
      setCode(pending.code);
      setPhase('waiting'); setBusy(false);
      void poll();
    } catch (error) {
      if (current(id)) invalidate(error instanceof PhoneError ? error.message : '请求未确认，请在电脑上刷新二维码');
    }
  }

  async function logout() {
    if (busy()) return;
    const id = reset();
    setBusy(true); setView(undefined); setPhase('closed'); setMessage('正在断开…');
    try {
      await post('logout');
      if (current(id)) {
        if (android) { setAppInfo(); setPhase('scan'); setBusy(false); setMessage('已断开并移除这台手机。'); }
        else invalidate('已移除这台手机。需要连接时，请在电脑上重新扫码。');
      }
    } catch {
      if (current(id)) {
        setMessage('此页已锁定。电脑尚未确认解绑，请在电脑上移除这台手机。');
        setBusy(false);
      }
    }
  }

  function hide() {
    if (scanning) return;
    window.clearTimeout(pickerTimer);
    pickerUntil = 0;
    reset();
    if (view()) setPhase('offline');
  }
  const restore = () => {
    if (phase() !== 'closed' && phase() !== 'denied' && phase() !== 'connected') void start();
  };
  // Opening an Android document picker is a short trip to a system activity,
  // not a network outage. Keep the channel while the user chooses. Do not
  // allow any action while hidden, or reuse it after a long absence.
  function systemPicker() {
    if (android && phase() === 'connected') pickerUntil = Date.now() + 3000;
  }
  const visibility = () => {
    const live = pickerUntil > Date.now();
    window.clearTimeout(pickerTimer);
    if (document.hidden) {
      if (!live || phase() !== 'connected') return hide();
      pickerUntil = Date.now() + 45000;
      pickerTimer = window.setTimeout(hide,45000);
    } else {
      if (pickerUntil && !live) hide();
      pickerUntil = 0;
      restore();
    }
  };
  const networkLost = () => { if (phase() === 'connected' || phase() === 'waiting') retry(); };
  const pageShow = (event: PageTransitionEvent) => { if (event.persisted) restore(); };
  onMount(() => {
    if (android) {
      const sub=Promise.resolve(android.addListener('online',()=>{
        if (stopped || document.hidden || scanning || !view() && !appInfo()?.known) return;
        if (phase()==='connected' || phase()==='offline') void start();
      }));
      onCleanup(()=>{void sub.then(handle=>handle.remove());});
    }
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('pagehide', hide);
    window.addEventListener('pageshow', pageShow);
    window.addEventListener('online', restore);
    window.addEventListener('offline', networkLost);
    void start();
  });
  onCleanup(() => {
    stopped = true;
    window.clearTimeout(pickerTimer);
    reset();
    document.removeEventListener('visibilitychange', visibility);
    window.removeEventListener('pagehide', hide);
    window.removeEventListener('pageshow', pageShow);
    window.removeEventListener('online', restore);
    window.removeEventListener('offline', networkLost);
  });

  async function operation(kind: PhoneOperation | 'receipt', data: Record<string, string>) {
    const snapshot = view();
    if (!snapshot || phase() !== 'connected' || document.hidden || navigator.onLine === false) {
      throw new PhoneError(409, '等电脑重新连接后再操作');
    }
    const id = epoch;
    try {
      return await post<PhoneReceipt>(kind, { ...data, device: snapshot.device,
        ...(snapshot.focus ? {focus:snapshot.focus} : {}) });
    } catch (error) {
      if (current(id)) {
        if (error instanceof PhoneError) {
          if ([401, 403, 410].includes(error.status)) invalidate(error.message);
        } else retry();
      }
      throw error;
    }
  }

  async function resource<T>(action: string, data: Record<string, string> = {}, file?: File): Promise<T> {
    const here = view();
    if (!here || phase() !== 'connected' || document.hidden || navigator.onLine === false)
      throw new PhoneError(409, '等电脑重新连接后再操作');
    const id = epoch;
    try {
      const result = await post<T>(action, { ...data, ...(here.focus ? {focus:here.focus} : {}) }, file);
      if (!current(id) || here.device !== view()?.device ||
          (here.focus !== view()?.focus && !['new','open','delete'].includes(action)))
        throw new PhoneError(409, '会话已切换');
      return result;
    } catch (error) {
      if (current(id) && error instanceof PhoneError && error.status === 401) invalidate('访问已结束，请重新扫码');
      throw error;
    }
  }
  async function deleteSession(key: string, confirmation: string) {
    const id = epoch;
    const result = await resource<{deleted:string; disconnected:boolean}>('delete', { key, confirmation });
    if (!current(id) || result.deleted !== key) throw new PhoneError(409, '请刷新会话列表核对删除结果');
    if (result.disconnected) {
      if (android) await forget();
      else invalidate('已删除唯一授权的会话。可以在电脑上选择新的会话并重新扫码。');
    }
    else if (key === view()?.focus) {
      const next = await post<PhoneView>('view');
      if (current(id) && view()?.focus === key) apply(next);
    }
  }
  async function select(data: { key: string } | { project: string; request: string }) {
    const id = epoch;
    const {focus} = await resource<{focus:string}>('key' in data ? 'open' : 'new', data);
    if (current(id) && view()?.focus !== focus) {
      const next = await post<PhoneView>('view');
      if (current(id) && next.focus === focus) apply(next);
    }
    if (!current(id) || view()?.focus !== focus) throw new PhoneError(409, '请重新核对当前会话');
  }
  return {
    phase, view, code, grant, options, message, busy, pair, logout, reconnect: start, operation, resource, select, deleteSession, systemPicker,
    appInfo, scan, forget,
    history: (before: string) => resource<PhoneView>('view', { before }),
  };
}
