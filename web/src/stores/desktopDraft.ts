import { createSignal } from 'solid-js';
import { generateId } from '../utils/id';

type Kind = 'chat' | 'goal' | 'guidance' | 'side';
type Pending = { request_id: string; revision: number; kind: Kind; text: string };
type Snapshot = {
  workspace_id: string; session_id: string; draft_id: string; generation: number;
  revision: number; context: string; text: string; drafts: string[]; pending: Pending[];
  decision?: { result: string; revision: number };
};
export type TextReservation = Pending & { context: string; headers: Record<string, string> };
type Change = {
  action: 'save' | 'clear' | 'prepare' | 'confirm' | 'unsent' | 'discard';
  request_id?: string; expected_revision?: number; kind?: Kind; digest?: string; text?: string;
};
let principal = '';
const editors = new Map<string, DesktopEditor>();
export function bindDesktopEditor(user: string) {
  if (principal === user) return;
  for (const editor of editors.values()) editor.dispose();
  editors.clear();
  principal = user;
}
export const desktopPrincipal = () => principal;
export const editorFor = (key: string) => editors.get(key);
export function forgetEditor(key: string) {
  editors.get(key)?.dispose();
  editors.delete(key);
}
export function openSessionEditor(key: string, workspace: string, sid: string,
  restore: (text: string) => void, initial?: string, draftId = '') {
  if (!principal || !workspace || !sid) return;
  const old = editors.get(key);
  if (old?.workspace === workspace && old.session === sid && old.id === draftId) return old;
  old?.dispose();
  const editor = new DesktopEditor(workspace, sid, restore, draftId);
  editors.set(key, editor);
  if (initial) editor.edit(initial);
  return editor;
}

class Rejected extends Error {}
type Operation = Pick<Snapshot, 'workspace_id' | 'session_id' | 'generation' | 'draft_id' | 'context'> & {
  operation_id: string;
};
async function post(body: object): Promise<Snapshot> {
  const response = await fetch('/api/desktop/drafts', {
    method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body), signal: AbortSignal.timeout(12000),
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    if (response.status >= 500) throw Error('保存结果待核实');
    throw new Rejected(typeof detail === 'string' ? detail : '保存失败');
  }
  return response.json();
}

async function digest(text: string) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, '0')).join('');
}

export class DesktopEditor {
  private readonly actor = principal;
  private readonly state = createSignal<Snapshot>();
  private readonly feedback = createSignal('正在读取本机草稿');
  private readonly busyState = createSignal(false);
  private readonly warning = createSignal('');
  private chain: Promise<unknown> = Promise.resolve();
  private timer?: ReturnType<typeof setTimeout>;
  private dirty = false;
  private text = '';
  private closed = false;
  private stamp = 0;
  private uncertain?: { op: Operation; stamp: number; action: Change['action']; request?: string };
  readonly snapshot = this.state[0];
  readonly status = this.feedback[0];
  readonly busy = this.busyState[0];
  readonly notice = this.warning[0];
  get version() { return this.stamp; }

  constructor(readonly workspace: string, readonly session: string,
    private readonly restore: (text: string) => void, readonly id = '') {
    void this.load();
  }
  private check() {
    if (!this.actor || this.actor !== principal || this.closed) throw Error('窗口已切换');
  }
  dispose() { this.closed = true; clearTimeout(this.timer); }
  private enqueue<T>(work: () => Promise<T>) {
    const next = this.chain.then(() => { this.check(); return work(); });
    this.chain = next.catch(() => {});
    return next;
  }
  private async load() {
    try {
      await this.enqueue(async () => {
        const next = await post({ workspace_id: this.workspace, session_id: this.session, draft_id: this.id });
        this.check();
        if (next.workspace_id !== this.workspace || next.session_id !== this.session
          || (this.id && this.id !== next.draft_id) || !next.context || !next.draft_id || !next.generation) throw Error();
        this.state[1](next);
        if (!this.dirty) {
          this.text = next.text;
          this.restore(this.text);
          this.feedback[1](this.text ? '已保存到本机' : '');
        } else if (next.text && next.text !== this.text) {
          // Local input arrived before the read. Never overwrite either version.
          this.warning[1]('本机另有已保存的草稿，请先核对。');
          this.feedback[1]('未保存');
        }
      });
    } catch { this.feedback[1]('本机草稿未读取，编辑未保存'); }
  }
  async retry() {
    if (!this.snapshot()) await this.load();
    if (this.dirty || this.uncertain) await this.flush().catch(() => {});
  }
  useSaved() {
    const saved = this.snapshot();
    if (!saved || this.uncertain || this.closed) return;
    clearTimeout(this.timer);
    this.stamp++;
    this.dirty = false;
    this.restore(this.text = saved.text);
    this.warning[1]('');
    this.feedback[1]('已恢复本机草稿');
  }
  edit(text: string) {
    if (this.closed) return;
    this.stamp++;
    this.text = text;
    this.dirty = true;
    this.feedback[1]('保存中…');
    clearTimeout(this.timer);
    this.timer = setTimeout(() => void this.flush().catch(() => {}), 240);
  }
  private apply(op: Operation, next: Snapshot) {
    this.check();
    if (op.context !== next.context || op.draft_id !== next.draft_id || op.workspace_id !== next.workspace_id
      || op.session_id !== next.session_id || op.generation !== next.generation) throw Error('草稿范围已变化');
    this.state[1](next);
    this.uncertain = undefined;
    if (!next.decision || next.decision.revision !== next.revision) {
      this.warning[1]('本机草稿已在其他窗口修改，请先核对。');
      throw Error('草稿已在其他窗口修改');
    }
    return next;
  }
  private async decision(op: Operation) {
    try {
      return await post({...op, action: 'decision'});
    } catch (error) {
      if (error instanceof Rejected && error.message === 'operation_unknown') this.uncertain = undefined;
      this.feedback[1]('保存结果待核实，请重试');
      throw error;
    }
  }
  private async resolve() {
    const prior = this.uncertain;
    if (!prior) return;
    const {op, stamp, action} = prior;
    const next = await this.decision(op);
    this.apply(op, next);
    if (stamp !== this.stamp) return;
    if (action === 'save' || action === 'clear') {
      this.dirty = false;
      this.feedback[1](this.text ? '已保存到本机' : '');
    } else if (action === 'prepare') {
      // We lost the reservation response before opening a socket. Never
      // turn "retry save" into a send, or resend as a fresh operation.
      this.stamp++;
      const item = next.pending.find(p => p.request_id === prior.request);
      if (!item) throw Error('发送待核实');
      const restored = await this.change({action: 'unsent', request_id: item.request_id,
        kind: item.kind, expected_revision: item.revision});
      if (!this.dirty && this.stamp === stamp + 1) this.restore(this.text = restored.text);
      this.feedback[1]('未发送，已保留本机原稿');
    } else if (next.decision?.result === 'restored' && !this.dirty) {
      this.restore(this.text = next.text);
      this.feedback[1]('未发送，已保留本机原稿');
    } else if (!this.dirty) this.feedback[1](this.text ? '已保存到本机' : '');
  }
  private async change(change: Change) {
    if (this.uncertain) throw Error('请先核实上一次保存');
    const prev = this.snapshot();
    if (!prev) throw Error('尚未读取草稿');
    const { workspace_id, session_id, generation, draft_id, context, revision } = prev;
    const op = { workspace_id, session_id, generation, draft_id, context, operation_id: generateId() };
    const stamp = this.stamp;
    let next: Snapshot;
    try {
      next = await post({ ...op, expected_revision: revision, ...change });
    } catch (error) {
      if (error instanceof Rejected) {
        if (error.message === 'draft_conflict' && ['save','clear','prepare'].includes(change.action)) {
          const latest = await post({workspace_id, session_id, draft_id});
          this.check();
          if (latest.context === context) {
            this.state[1](latest);
            this.warning[1]('本机稿件已变更，请先核对。');
          }
        }
        throw error;
      }
      // A lost response is ambiguous. Keep the same ID if even the
      // decision lookup fails. The next edit must resolve it first.
      this.uncertain = { op, stamp, action: change.action, request: change.request_id };
      next = await this.decision(op);
    }
    return this.apply(op, next);
  }
  async flush(force = false) {
    clearTimeout(this.timer);
    return this.enqueue(async () => {
      try {
        if (this.uncertain) await this.resolve();
        if (!this.dirty && !force) return;
        const version = this.stamp;
        if (this.notice()) throw Error('请核对已保存的草稿');
        await this.change({ action: this.text || force ? 'save' : 'clear', text: this.text });
        if (version === this.stamp) {
          this.dirty = false;
          this.feedback[1](this.text ? '已保存到本机' : '');
        }
      } catch (error) {
        this.feedback[1]('未保存，请保留当前文字');
        throw error;
      }
    });
  }
  async prepare(kind: Kind, message: string, request_id: string, valid: () => boolean): Promise<TextReservation> {
    if (this.busy()) throw Error('正在保存本次提交');
    this.busyState[1](true);
    const version = this.stamp;
    const current = () => valid() && version === this.stamp;
    try {
      const hash = await digest(message);
      if (!current()) throw Error();
      await this.flush(!this.snapshot()?.revision || !this.text);
      return await this.enqueue(async () => {
        if (!current() || this.dirty || this.text !== this.snapshot()?.text) throw Error();
        const next = await this.change({ action: 'prepare', request_id, kind, text: this.text, digest: hash });
        const item = next.pending.find(p => p.request_id === request_id);
        if (!item) throw Error();
        if (!current()) {
          await this.change({ action: 'unsent', request_id, expected_revision: item.revision, kind });
          throw Error();
        }
        this.text = '';
        this.stamp++;
        this.feedback[1]('');
        this.restore('');
        return { ...item, context: next.context, headers: {
          'X-TCode-Draft-Request': request_id, 'X-TCode-Draft-Context': next.context,
        } };
      });
    } catch {
      throw Error('本机草稿未保存或已经变化，请核对后再发。');
    } finally { this.busyState[1](false); }
  }
  async confirmSide(item: Pending) {
    // Only query the original proof. A background turn may persist later.
    for (const ms of [250, 1000, 3000, 8000]) {
      await new Promise(resolve => setTimeout(resolve, ms));
      if (this.closed || !this.snapshot()?.pending.some(p => p.request_id === item.request_id)
        || await this.settle(item)) return;
    }
  }
  // A slow side turn may commit its first message after confirmSide's last
  // poll. A reply is a cue to check the same proof, never proof by itself.
  async checkSideReply(requestId: string) {
    const item = this.snapshot()?.pending.find(p => p.kind === 'side' && p.request_id === requestId);
    if (item) await this.settle(item);
  }
  async settle(item: Pending, action: 'confirm' | 'unsent' | 'discard' = 'confirm') {
    return this.enqueue(async () => {
      if (this.uncertain) await this.resolve();
      if (action === 'unsent' && this.dirty) return false;
      const version = this.stamp;
      const next = await this.change({ action, request_id: item.request_id,
        kind: item.kind, expected_revision: item.revision });
      if (next.decision?.result === 'restored' && !this.dirty && this.stamp === version) {
        this.text = next.text;
        this.restore(this.text);
        this.feedback[1]('未发送，已保留本机原稿');
      }
      // The reservation may have been accepted while the editor rechecked
      // it. Only a restored receipt permits retracting the local chat echo.
      return action !== 'unsent' || next.decision?.result === 'restored';
    }).catch(() => false);
  }
}
