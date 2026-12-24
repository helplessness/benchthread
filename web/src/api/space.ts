import { capabilities, siteName, siteOrigin, siteUser } from '../siteSession';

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
export type Ticket = { ticket: string; label: string; size: number };

const segment = 512 * 1024;
const userError: Record<string, string> = {
  name_conflict: '已存在同名文件，请换一个名字',
  object_in_use: '有任务正在使用此文件，暂时无法删除',
  quota_exceeded: '站点剩余空间不足',
  too_large: '文件超过站点限制',
  invalid_path: '请使用不含路径的有效文件名',
  authorization_revoked: '访问权限已变化，请刷新文件列表',
  permission_denied: '没有此项文件权限',
  binding_changed: '登录信息已变化，请重新选择文件',
  storage_unavailable: '本站个人文件暂不可用',
};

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
    const message = typeof detail === 'string' && detail.length < 80 && /[\u4e00-\u9fff]/.test(detail)
      ? detail : userError[detail];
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

// Retry only the read-only list. Upload, delete and task submission never pass here.
export async function listSiteFiles(workspace: string, station: Station, offset: number,
  signal: AbortSignal, recovering: () => void): Promise<Page> {
  const until = Date.now() + 90000;
  for (let attempt = 0; ; attempt++) {
    signal.throwIfAborted();
    const client = fileSession(workspace, station, false);
    signal.addEventListener('abort', client.close, { once: true });
    try {
      await client.open();
      signal.throwIfAborted();
      return await client.list(offset);
    } catch (cause) {
      if (signal.aborted || Date.now() >= until ||
        !(cause instanceof TypeError || (cause instanceof DOMException && cause.name === 'NetworkError'))) throw cause;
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
    return (await post(base + op, data, signal)).json();
  };
  const call = desktop ? local : site;

  async function upload(file: File, label: string, progress: (n: number) => void) {
    const checksum = await sha(await file.arrayBuffer());
    const manifest = { kind: 'artifact', name: label,
      files: [{ relative_path: label, size: file.size, sha256: checksum }] };
    // Reselecting the same file after a lost response recovers its exact receipt.
    let id = await sha(new TextEncoder().encode(JSON.stringify([binding, manifest])).buffer);
    type Reservation = { id: string; state: string; received: number[]; manifest?: Receipt['manifest']; ref?: Entry['ref'] };
    let entry = await site<Reservation>('reserve', { manifest, id });
    for (let i = 0; i < 32 && ['deleted', 'abandoned'].includes(entry.state); i++) {
      id = await sha(new TextEncoder().encode(id).buffer);
      entry = await site<Reservation>('reserve', { manifest, id });
    }
    if (['deleted', 'abandoned'].includes(entry.state)) throw Error('请换一个保存名称后重试');
    if (entry.state === 'receiving') {
      let offset = entry.received[0];
      verify(Number.isSafeInteger(offset) && offset >= 0 && offset <= file.size);
      progress(offset);
      while (offset < file.size) {
        const bytes = file.slice(offset, offset + segment);
        const reply = await post(base + 'part', bytes, signal, [binding, id, 0, offset].join('.'));
        offset += bytes.size;
        verify((await reply.json()).received === offset);
        progress(offset);
      }
      entry = await site<Reservation>('seal', { id });
    }
    verify(entry.id === id && entry.state === 'sealed' && entry.manifest?.files[0]?.sha256 === checksum);
    return entry.ref;
  }

  async function download(entry: Receipt, member: number, progress: (n: number) => void) {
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
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = item.relative_path.split('/').pop()!;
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
    remove: (ref: Entry['ref']) => site('delete', { ref }),
    choose: ({ action, ...source }: Selection) => local<Ticket>(action, source),
    confirm: (ticket: string) => local<{ ref: Entry['ref']; state: string }>('confirm', { ticket }),
    progress: (ticket: string) => local<{ transferred: number }>('progress', { ticket }),
    cancel: (ticket: string) => local('cancel', { ticket }),
    upload, download, signal, close: () => control.abort(),
  };
}
