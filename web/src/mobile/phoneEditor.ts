import { createEffect, createSignal, on, onCleanup } from 'solid-js';
import { PhoneError, requestId, type PhoneFile, type createPhoneConnection, type PhoneOperation, type PhoneReceipt, type PhoneView } from './connection';

type PhoneLink = ReturnType<typeof createPhoneConnection>;
type Pending = { id: string; kind: PhoneOperation; text?: string; reply?: string; task?: string; files?: PhoneFile[] };
export type PhoneDraft = { text:string; files:PhoneFile[]; pending?:Pending };
export type Drafts = Map<string, PhoneDraft>;
const labels: Record<string, string> = {
  accepted: '电脑已接收', merged: '已并入本轮', queued: '已排队', consumed: '已开始下一轮',
  stopping: '正在停止本轮回复', stopped: '本轮回复已停止', completed: '本轮已完成',
  rejected: '未发送，请核对当前会话', unapplied: '这条消息未执行，请在电脑上核对',
  failed: '回复中断，请查看原会话',
};
export function createPhoneEditor(link: PhoneLink, view: () => PhoneView, onContinue: () => void, drafts: Drafts,
  changed:(urgent?:boolean)=>Promise<void> = async()=>{}) {
  const key = 'phone.pending.' + view().device + (view().focus ? '.' + view().focus : '');
  const savedDraft = drafts.get(key);
  const [draft, setDraft] = createSignal(savedDraft?.text ?? '');
  const [files, setFiles] = createSignal<PhoneFile[]>(savedDraft?.files ?? []);
  const [waiting, setWaiting] = createSignal(false);
  const [uncertain, setUncertain] = createSignal(false);
  const [notice, setNotice] = createSignal('');
  const [noticeTask, setNoticeTask] = createSignal('');
  const [stopping, setStopping] = createSignal('');
  const [sent, setSent] = createSignal(0);
  let pending: Pending | undefined = savedDraft?.pending;
  if (pending) setUncertain(true);
  let disposed = false, hide = 0, check = 0, attempts = 0;
  const online = () => link.phase() === 'connected';
  const blocked = () => waiting() || uncertain() || !online();
  function save(urgent=false) {
    if (draft() || files().length || pending) drafts.set(key, {text:draft(), files:files(), pending});
    else drafts.delete(key);
    return changed(urgent);
  }
  createEffect(on([draft,files],()=>{void save();},{defer:true}));
  function remember(op?: Pending) {
    pending = op;
    try {
      // Only an opaque request number and verb in sessionStorage.
      if (op) sessionStorage.setItem(key, JSON.stringify({ id: op.id, kind: op.kind }));
      else sessionStorage.removeItem(key);
    } catch { /* Private browsing may allow only in-memory recovery. */ }
    return save(true);
  }
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (saved && /^[a-f0-9]{32}$/.test(saved.id) && ['send', 'steer', 'queue', 'stop', 'continue'].includes(saved.kind)) {
      if (pending?.id !== saved.id) pending = { id: saved.id, kind: saved.kind };
      setUncertain(true);
    }
  } catch { /* A corrupted record never authorizes a send. */ }

  function say(message: string, sticky = false, task = '') {
    clearTimeout(hide);
    setNoticeTask(task);
    setNotice(message);
    if (!sticky) hide = window.setTimeout(() => setNotice(''), 2800);
  }
  function settle(op: Pending, receipt: PhoneReceipt) {
    if (receipt.request !== op.id || receipt.action !== op.kind ||
        !Object.prototype.hasOwnProperty.call(labels, receipt.status)) return false;
    clearTimeout(check); setUncertain(false);
    const accepted = !['rejected', 'unapplied'].includes(receipt.status);
    if (accepted && op.text !== undefined && op.text === draft()) setDraft('');
    if (accepted && op.files?.length) setFiles(current => current.filter(f => !op.files?.some(sent => sent.key === f.key)));
    // Commit the settled receipt and cleared input together, even if the app
    // goes into the background immediately after delivery.
    void remember();
    if (accepted && op.kind === 'continue') onContinue();
    if (accepted && op.kind !== 'stop') setSent(n => n + 1);
    if (receipt.status === 'stopping') {
      if (op.reply && op.reply === view().reply) {
        setStopping(op.reply);
        say(labels.stopping);
      } else say('上一轮回复已结束');
    } else if (accepted && receipt.status === 'accepted' && op.kind !== 'steer') {
      // The message and stream are their own acknowledgement.
      say('');
    } else {
      say(op.kind === 'steer' && receipt.status === 'accepted' ? '已收到追加内容' : labels[receipt.status],
          !accepted || receipt.status === 'failed', op.kind === 'continue' && !accepted ? op.task : '');
    }
    return true;
  }
  function unknown() {
    setUncertain(true);
    say('未确认是否送达，已暂停发送', true);
    clearTimeout(check);
    if (online() && attempts < 3) check = window.setTimeout(verify, 700 * 2 ** attempts++);
  }
  async function verify() {
    const op = pending;
    if (!op || !online() || waiting() || disposed) return;
    clearTimeout(check);
    setWaiting(true);
    try {
      const receipt = await link.operation('receipt', { request: op.id });
      if (!disposed && pending === op && !settle(op, receipt)) unknown();
    } catch {
      if (!disposed && pending === op) unknown();
    } finally { setWaiting(false); }
  }
  function reviewed() {
    if (waiting()) return;
    clearTimeout(check); remember(); setUncertain(false); say('已解除暂停，没有重发消息');
  }
  async function send(kind: PhoneOperation, observed: string, task?: string) {
    if (blocked() || pending) return;
    const current = view();
    const content = ['send', 'steer', 'queue'].includes(kind) ? draft() : undefined;
    if (content !== undefined && !content.trim()) return;
    const target = kind === 'continue' ? current.tasks.find(j => j.identifier === task)?.version
      : kind === 'send' ? String(current.revision) : current.reply;
    if (!observed || observed !== target || ((kind === 'send' || kind === 'continue') && current.active)) {
      say('会话已有更新，请核对后再操作'); return;
    }
    if (kind === 'stop' && stopping() === observed) return;
    if (current.official && kind !== 'stop' &&
        (kind !== 'send' || !current.official.available || files().length)) {
      say(current.official.available ? '当前模型仅支持文字，请在电脑上处理附件或任务。' : '模型暂不可用，请在电脑上核对。');
      return;
    }
    if ((kind === 'queue' || kind === 'steer') && files().length) {
      say('附件将随下一条新消息发送，请等本轮结束，或先移除附件'); return;
    }
    const op = { id: requestId(), kind, text: content, task, reply: current.reply, files: kind === 'send' ? files() : [] };
    const retained=remember(op); attempts = 0; setWaiting(true); say('');
    const fields: Record<string, string> = { request: op.id };
    if (kind === 'send' && current.official) fields.model_choice = current.official.choice;
    if (content !== undefined) fields.message = content;
    if (op.files.length) fields.files = JSON.stringify(op.files.map(f => f.key));
    if (kind === 'continue' || kind === 'send') fields.revision = String(current.revision);
    else fields.reply = observed;
    if (kind === 'continue') { fields.task = task!; fields.version = observed; }
    try {
      await retained;
      if (disposed || link.view()?.focus!==current.focus) return;
      const result = await link.operation(kind, fields);
      if (!disposed && !settle(op, result)) unknown();
    } catch (error) {
      if (disposed) return;
      if (error instanceof PhoneError && error.status < 500) {
        remember(); say(error.message || '会话已变化，请重新核对', false, task);
      } else unknown();
    } finally { setWaiting(false); }
  }
  createEffect(on(online, ready => {
    if (ready && pending && uncertain()) { attempts = 0; void verify(); }
  }));
  createEffect(on(() => view().reply, reply => {
    if (stopping() && stopping() !== reply) {
      setStopping('');
      if (notice() === labels.stopping) say('上一轮回复已结束');
    } else if (!reply && notice() === labels.queued) say('');
  }));
  onCleanup(() => {
    disposed = true; clearTimeout(hide); clearTimeout(check);
    if (!link.view()) {
      try { sessionStorage.removeItem(key); } catch { /* memory only */ }
      drafts.clear();
    } else void save(true);
  });
  const status = (task = '') => uncertain() || task === noticeTask() ? notice() : '';
  function attach(item: PhoneFile): boolean {
    if (files().some(f => f.key === item.key)) return true;
    if (files().length >= 6) { say('一次最多添加 6 个附件'); return false; }
    if (item.size > 25*1024**2 || item.size + files().reduce((n,f) => n + f.size, 0) > 50*1024**2) {
      say('单个附件最多 25 MB，合计最多 50 MB'); return false;
    }
    setFiles([...files(), item]);
    return true;
  }
  const remove = (item: PhoneFile) => setFiles(current => current.filter(f => f.key !== item.key));
  return { draft, setDraft, files, attach, remove, say, send, verify, reviewed, blocked, waiting, uncertain, status, sent, stopping };
}

export type PhoneEditor = ReturnType<typeof createPhoneEditor>;
