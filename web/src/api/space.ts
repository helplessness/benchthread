import { capabilities, installedOwner, resumeInstalledPage, siteName, siteOrigin, siteReadDeadline, siteUser } from '../siteSession';

export type Station = {
  site: string; binding: string; label: string; account: string; tenant: string; origin: string;
};
export type Space = {
  binding: string; limit: number; service_id: string; space_id: string; actions: string[];
  roots?: { id: string; label: string }[];
};
export type Entry = {
  object_id: string; name: string; size: number; count: number; ref: Record<string, string>;
};
export type Member = { relative_path: string; size: number; sha256: string };
export type Receipt = Entry & { copies?: Record<number, string>; manifest: { files: Member[] } };
export type Page = { entries: Entry[]; next: number | null };
export type Selection = {
  action: 'save' | 'delete' | 'upload'; label: string; root?: string; member?: number;
  file?: string; ref?: Entry['ref'];
};
export type Ticket = { ticket: string; label: string; size: number; reuse?: boolean };

const segment = 512 * 1024;
const userError: Record<string, string> = {
  name_conflict: '已存在同名文件，请换一个名字',
  object_unavailable: '文件已移除或没有访问权限',
  object_in_use: '有任务正在使用此文件，暂时无法删除',
  quota_exceeded: '站点剩余空间不足',
  too_large: '文件超过站点限制',
  invalid_path: '请使用不含路径的有效文件名',
  authorization_revoked: '访问权限已变化，请刷新文件列表',
  permission_denied: '没有此项文件权限',
  binding_changed: '登录信息已变化，请重新选择文件',
  storage_unavailable: '本站个人文件暂不可用',
};

// Directory order from a native picker varies by filesystem and browser.
// Use Unicode scalar order across the review, upload, and worker. Arrays of
// individually selected files keep the order specified by the user.
function pathOrder(left: string, right: string) {
  for (let i = 0; i < Math.min(left.length, right.length); i++) {
    const diff = left.codePointAt(i)! - right.codePointAt(i)!;
    if (diff) return diff;
  }
  return left.length - right.length;
}

// Only a directory explicitly selected in the file picker can become a
// bundle. Reject mixed roots or hidden members before the first request.
export function folderSelection(files: File[]) {
  const root = files[0]?.webkitRelativePath?.split('/')[0];
  const paths = files.map(file => file.webkitRelativePath || '');
  const total = files.reduce((n, f) => n + f.size, 0);
  if (!root || files.length > 1024 || total > 500 * 1024 ** 2 ||
      files.some(f => f.size > 64 * 1024 ** 2))
    throw Error('请选择一个文件夹，最多 1024 个文件，单个 64 MB，合计 500 MB 以内。');
  const unique = new Set<string>();
  paths.forEach((path, i) => {
    const parts = path.split('/');
    const normalized = path.normalize('NFC').toLowerCase();
    if (parts.length < 2 || parts[0] !== root || parts[parts.length - 1] !== files[i].name ||
        parts.some(p => !p || p.startsWith('.') || /[\\:\u0000-\u001f]/.test(p)) || unique.has(normalized))
      throw Error('请移除隐藏文件、重名或路径异常的文件，再选择该文件夹。');
    unique.add(normalized);
  });
  const ordered = [...files].sort((a,b) => pathOrder(a.webkitRelativePath,b.webkitRelativePath));
  return {root, total, files: ordered, paths: ordered.map(f => f.webkitRelativePath.slice(root.length + 1))};
}

class FileUnavailable extends Error {}

export class FileNameConflict extends Error {
  constructor() { super(userError.name_conflict); }
}

async function post(url: string, body: object, signal?: AbortSignal, fragment?: string) {
  const response = await fetch(url, {
    method: 'POST', signal, cache: 'no-store', redirect: 'error',
    headers: fragment
      ? { 'Content-Type': 'application/octet-stream', 'X-Artifact-Part': fragment }
      : { 'Content-Type': 'application/json' },
    body: fragment ? body as Blob : JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    if (response.status === 409 && detail === 'name_conflict') throw new FileNameConflict();
    const message = typeof detail === 'string' && detail.length < 80 && /[\u4e00-\u9fff]/.test(detail)
      ? detail : userError[detail];
    if (response.status === 403 || response.status === 404 || detail === 'binding_changed')
      throw new FileUnavailable(message || userError.object_unavailable);
    if ([408, 502, 503, 504].includes(response.status) && !userError[detail])
      throw new DOMException(message || '站点连接暂不可用，请稍后重试', 'NetworkError');
    throw Error(message || '文件操作未完成，请刷新后重试');
  }
  return response;
}

export async function stations(workspace: string, desktop: boolean): Promise<Station[]> {
  if (desktop) {
    const res = await post('/api/desktop/space', { workspace_id: workspace, action: 'sites' });
    return (await res.json()).sites;
  }
  const user = siteUser();
  if (!user?.tenant_id || !capabilities()?.files) return [];
  return [{ site: '', binding: '', origin: siteOrigin(), label: siteName() || location.hostname,
    tenant: user.tenant_name || user.tenant_id, account: user.email }];
}

export function networkFailure(error: unknown) {
  return error instanceof TypeError ||
    error instanceof DOMException && ['NetworkError', 'TimeoutError'].includes(error.name);
}

// A retry here must be an observation (open, inspect, receipt or list).
export async function readSite<T>(signal: AbortSignal, read: (guard: AbortSignal) => Promise<T>): Promise<T> {
  for (let attempt = 0; ; ++attempt) {
    signal.throwIfAborted();
    try {
      const value = await read(AbortSignal.any([signal, siteReadDeadline(9000)]));
      signal.throwIfAborted();
      return value;
    } catch (error) {
      if (signal.aborted || attempt || !networkFailure(error)) throw error;
      // A heartbeat can interrupt a read-only POST. Join the identity check
      // before its only retry. Never retry an upload, save or deletion here.
      if (installedOwner && !await resumeInstalledPage()) throw error;
    }
  }
}

export async function listSiteFiles(workspace: string, station: Station, offset: number,
  owner: AbortSignal, recovering: () => void): Promise<Page> {
  // Close the current client even if the list request itself never resolves.
  const signal = AbortSignal.any([owner, AbortSignal.timeout(90000)]);
  for (let attempt = 0; ; attempt++) {
    signal.throwIfAborted();
    const client = fileSession(workspace, station, false);
    signal.addEventListener('abort', client.close, { once: true });
    try {
      await client.open();
      signal.throwIfAborted();
      const page = await client.list(offset);
      signal.throwIfAborted();
      return page;
    } catch (cause) {
      signal.throwIfAborted();
      if (!networkFailure(cause)) throw cause;
    } finally {
      signal.removeEventListener('abort', client.close);
      client.close();
    }
    recovering();
    await new Promise<void>((resolve, reject) => {
      function cancelled() { clearTimeout(timer); reject(signal.reason); }
      const timer = setTimeout(() => {
        signal.removeEventListener('abort', cancelled);
        resolve();
      }, Math.min(1000 * (attempt + 1), 5000));
      if (signal.aborted) cancelled();
      else signal.addEventListener('abort', cancelled, { once: true });
    });
  }
}

async function sha(buffer: ArrayBuffer) {
  const bytes = await crypto.subtle.digest('SHA-256', buffer);
  return Array.from(new Uint8Array(bytes), n => n.toString(16).padStart(2, '0')).join('');
}

function verify(ok: boolean) {
  if (!ok) throw Error('文件校验未通过，请重新选择');
}

// One page, one immutable identity. No transport headers, credentials or file
// handles are persisted by the view or passed from one station to another.
export function fileSession(workspace: string, station: Station, desktop: boolean) {
  const target = { site: station.site, binding: station.binding };
  const control = new AbortController();
  const { signal } = control;
  let binding = '';
  const base = '/api/v1/space/';
  const local = async <T>(action: string, options = {}): Promise<T> => {
    const res = await post('/api/desktop/space', {
      workspace_id: workspace, target, channel: binding, action, ...options,
    }, action === 'cancel' ? undefined : signal);
    return res.json();
  };
  const site = async <T>(op: string, values = {}): Promise<T> => {
    const data = op === 'open' ? values : { ...values, binding };
    if (op === 'open' || op === 'receipt' || op === 'stat' || op === 'list') {
      return readSite(signal, async guard => (await post(base + op, data, guard)).json());
    }
    return (await post(base + op, data, signal)).json();
  };
  const call = desktop ? local : site;

  async function upload(source: File | File[], label: string, progress: (n: number) => void, reuseIdentical = false) {
    const folder = Array.isArray(source) ? folderSelection(source) : undefined;
    const files = Array.isArray(source) ? folder!.files : [source];
    const members: Member[] = [];
    for (const [i, file] of files.entries()) {
      signal.throwIfAborted();
      members.push({ relative_path: folder ? folder.paths[i] : label,
        size: file.size, sha256: await sha(await file.arrayBuffer()) });
    }
    const manifest = { kind: folder ? 'artifact_bundle' : 'artifact', name: label, files: members };
    const matches = (other?: Member[]) => other?.length === members.length &&
      members.every((m, i) => other[i].relative_path === m.relative_path &&
        other[i].size === m.size && other[i].sha256 === m.sha256);
    // Reselecting the same file after a lost response recovers its exact receipt.
    let id = await sha(new TextEncoder().encode(JSON.stringify([binding, manifest])).buffer);
    type Reservation = { id: string; state: string; received: number[]; manifest?: Receipt['manifest']; ref?: Entry['ref'] };
    // A missing ACK is not permission to repeat a write. Recover exactly
    // this owner's deterministic transfer and its committed byte offset.
    const recover = async (error: unknown) => {
      if (signal.aborted || !networkFailure(error)) throw error;
      const saved = await site<Reservation>('receipt', { id });
      verify(saved.id === id);
      return saved;
    };
    const reserve = () => site<Reservation>('reserve', { manifest, id }).catch(recover);
    let entry: Reservation;
    try {
      entry = await reserve();
      for (let i = 0; i < 32 && ['deleted', 'abandoned'].includes(entry.state); i++) {
        id = await sha(new TextEncoder().encode(id).buffer);
        entry = await reserve();
      }
    } catch (error) {
      if (!reuseIdentical || !(error instanceof FileNameConflict)) throw error;
      // Desktop and Web channels can have different transfer ids. Reuse only
      // a current, verifiable reference in this same personal space.
      const found = await site<Page>('list', {name:label});
      const fileEntry = found.entries.find(e =>
        e.name === label && e.size === (folder?.total ?? files[0].size) &&
        e.count === members.length && e.ref.kind === manifest.kind);
      if (!fileEntry) throw error;
      const {ref} = fileEntry;
      const info = await site<Receipt>('stat', {ref});
      // Old directory receipts may be in native picker order. Compare full
      // records by path only for reuse. In-flight offsets remain index-bound.
      const prior = folder ? [...info.manifest.files].sort((a,b) => pathOrder(a.relative_path,b.relative_path))
        : info.manifest.files;
      if (!ref.version || info.ref.version !== ref.version || info.name !== label || !matches(prior)) throw error;
      verify((await site<{ valid:boolean }>('verify', {ref})).valid === true);
      signal.throwIfAborted();
      return ref;
    }
    if (['deleted', 'abandoned'].includes(entry.state)) throw Error('请换一个保存名称后重试');
    if (entry.state === 'receiving') {
      verify(entry.received.length === files.length);
      let previous = 0;
      uploadParts: for (const [index, file] of files.entries()) {
        let offset = entry.received[index];
        verify(Number.isSafeInteger(offset) && offset >= 0 && offset <= file.size);
        progress(previous + offset);
        let step = segment, stalled = 0;
        while (offset < file.size) {
          const bytes = file.slice(offset, offset + step);
          try {
            const reply = await post(base + 'part', bytes, signal, [binding, id, index, offset].join('.'));
            const ack = await reply.json();
            verify(ack.id === id && ack.received === offset + bytes.size);
          } catch (error) {
            const saved = await recover(error);
            if (saved.state === 'sealed') { entry = saved; break uploadParts; }
            verify(saved.state === 'receiving' && saved.received.length === files.length);
            const received = saved.received[index];
            if (received === offset && stalled++ < 2) {
              step = Math.max(1024, Math.floor(bytes.size / 2));
              continue;
            }
            verify(received === offset + bytes.size);
          }
          offset += bytes.size;
          stalled = 0;
          step = Math.min(segment, step * 2);
          progress(previous + offset);
        }
        previous += file.size;
      }
      if (entry.state !== 'sealed') entry = await site<Reservation>('seal', { id }).catch(recover);
    }
    verify(entry.id === id && entry.state === 'sealed' && matches(entry.manifest?.files));
    return entry.ref;
  }

  async function readBlob(entry: Receipt, member: number, progress: (n: number) => void) {
    const item = entry.manifest.files[member];
    verify(item.size >= 0 && item.size <= 64 * 1024**2);
    const parts: ArrayBuffer[] = [];
    let offset = 0;
    do {
      const response = await post(base + 'read', { binding, ref: entry.ref, index: member, offset }, signal);
      const buf = await response.arrayBuffer();
      verify(buf.byteLength === Math.min(segment, item.size - offset));
      parts.push(buf);
      offset += buf.byteLength;
      progress(offset);
    } while (offset < item.size);
    const blob = new Blob(parts, { type: 'application/octet-stream' });
    verify(await sha(await blob.arrayBuffer()) === item.sha256);
    verify((await site<{ valid: boolean }>('verify', { ref: entry.ref })).valid === true);
    signal.throwIfAborted();
    return blob;
  }

  async function download(entry: Receipt, member: number, progress: (n: number) => void,
    onDownload?: (url: string) => void) {
    const item = entry.manifest.files[member];
    const blob = await readBlob(entry, member, progress);
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = item.relative_path.split('/').pop()!;
    onDownload?.(link.href);
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  }
  return {
    async open() {
      const space = await call<Space>('open');
      binding = space.binding;
      return space;
    },
    list: (offset = 0) => call<Page>('list', { offset }),
    info: (ref: Entry['ref']) => call<Receipt>('stat', { ref }),
    async visible(ref: Entry['ref'], guard: AbortSignal) {
      try {
        const response = await post(base + 'verify', {binding, ref}, AbortSignal.any([signal, guard]));
        return (await response.json()).valid === true;
      } catch (error) {
        if (error instanceof FileUnavailable) return false;
        throw error;
      }
    },
    remove: (ref: Entry['ref']) => site('delete', { ref }),
    choose: ({ action, ...source }: Selection) => local<Ticket>(action, source),
    confirm: (ticket: string) => local<{ ref: Entry['ref']; state: string; reused?: boolean }>('confirm', { ticket }),
    progress: (ticket: string) => local<{ transferred: number }>('progress', { ticket }),
    cancel: (ticket: string) => local('cancel', { ticket }),
    upload, download, readBlob, signal, close: () => control.abort(),
  };
}
