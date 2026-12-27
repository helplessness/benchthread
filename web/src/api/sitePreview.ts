import type { ViewCheck } from './viewAccess';
import { sameSiteObject } from './computeFiles';
import { installedOwner, tellShell } from '../siteSession';
import { isStructurePath, maxStructureBytes } from '../structure/files';
import { fileSession, stations, type Entry } from './space';

export const textPreviewBytes = 8 * 1024 ** 2;
const pdfBytes = 24 * 1024 ** 2;
export function memberPreviewLabel(name: string, size: number) {
  if (/\.pdf$/i.test(name)) return size <= pdfBytes ? '预览' : '';
  if (isStructurePath(name)) return size <= maxStructureBytes ? '三维查看' : '';
  return size <= textPreviewBytes && /\.(txt|tsv|csv|md|json|xml|ya?ml|log)$/i.test(name) ? '预览' : '';
}

export async function decodeSiteText(blob: Blob) {
  const bytes = await blob.arrayBuffer();
  if (!new Uint8Array(bytes).includes(0)) {
    try { return new TextDecoder('utf-8', {fatal:true}).decode(bytes); }
    catch { /* non-UTF-8 data */ }
  }
}

export type SiteFileSource = {message_id: string} | {ref: Entry['ref']};
type Target = {ref: Entry['ref']; member: number; execution?: string; direct?: boolean};
export type BundleMember = {version: string; index: number; path: string};
type Context = {session_id: string; workspace_id: string; generation: number};
export type SitePreview = {
  version: string;
  text?: string;
  image?: string;
  pdf?: Blob;
  note?: string;
  members?: string[];
  visible: ViewCheck;
  save?: () => Promise<void>;
};

async function resolve(source: SiteFileSource, context: Context, name: string, signal: AbortSignal): Promise<Target | null> {
  if ('ref' in source) return {ref:source.ref, member:0};
  const response = await fetch('/api/v1/workbench', {method:'POST', signal, cache:'no-store', redirect:'error',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'attachment', ...context, message_id:source.message_id, name})});
  if (!response.ok) {
    if (response.status === 409) {
      const issue = await response.json().catch(() => null);
      throw Error(issue?.detail === 'ambiguous_member' ? '有多个同名文件，请在完整结果中按目录查看。'
        : '原文件版本无法核对，请从本站文件重新选择。');
    }
    throw Error('这条消息的文件暂时无法访问。');
  }
  const data = await response.json();
  if (data.result !== null && !data.result?.ref?.version) throw Error('未能确认原文件。');
  return data.result;
}

// A null result is an explicit project path. Failed or stale references never
// fall back to a same-named project file. No bearer, path or Blob enters a tab.
export async function readSitePreview(source: SiteFileSource, context: Context, name: string,
                                      signal: AbortSignal, member?: BundleMember): Promise<SitePreview | null> {
  const target = await resolve(source, context, name, signal);
  const folder = target?.ref.kind === 'artifact_bundle' && !target.execution && !target.direct;
  if (member && (!folder || target?.ref.version !== member.version || !Number.isSafeInteger(member.index) || member.index < 0))
    throw Error('原文件夹已变化，请重新打开。');
  if (!target) return null;
  const index = member?.index ?? target.member;
  const [station] = await stations(context.workspace_id, false);
  signal.throwIfAborted();
  if (!station) throw Error('本站文件暂时不可用。');
  const client = fileSession(context.workspace_id, station, false);
  signal.addEventListener('abort', client.close, {once:true});
  const check = async () => {
    await client.open();
    const data = await client.info(target.ref);
    if (!sameSiteObject(data.ref, target.ref)) throw Error('原文件已变化，请重新选择。');
    if (folder) {
      if (data.name !== name || (member && data.manifest.files[index]?.relative_path !== member.path))
        throw Error('文件夹版本已变化，请重新选择。');
      return data;
    }
    const selected = data.manifest.files[index];
    const exact = name.includes('/') ? selected?.relative_path : selected?.relative_path.split('/').pop();
    if (data.ref.version !== target.ref.version || !selected || exact !== name)
      throw Error('文件版本已变化，请重新选择。');
    return data;
  };
  const entry = await check();
  const visible: ViewCheck = guard => client.visible(entry.ref, guard);
  if (folder && !member)
    return {visible, version: entry.ref.version, members: entry.manifest.files.map(m => m.relative_path)};
  const filename = member?.path ?? name;
  const item = entry.manifest.files[index];
  const result: SitePreview = {visible, version:item.sha256, async save() {
    if ('message_id' in source) {
      const fresh = await resolve(source, context, name, signal);
      if (!fresh || !sameSiteObject(fresh.ref, target.ref) || fresh.member !== target.member)
        throw Error('原消息的文件已变化，请重新选择。');
    }
    await client.download(await check(), index, () => {}, url => {
      if (installedOwner && target.execution) tellShell({kind:'job-download',job:target.execution,
        version:entry.ref.version, member:index,url});
    });
  }};
  const pdf = /\.pdf$/i.test(filename);
  if (item.size > (pdf ? pdfBytes : isStructurePath(filename) ? maxStructureBytes : textPreviewBytes))
    return {...result,note:'文件较大，请下载后查看。'};
  if (/\.(zip|gz|tar|docx?|pptx?|xlsx?)$/i.test(filename)) return {...result,note:'该格式可下载后查看。'};
  const blob = await client.readBlob(entry, index, () => {});
  signal.throwIfAborted();
  if (pdf) return {...result,pdf:blob};
  const raster = /\.(png|jpe?g|gif|webp)$/i.exec(filename);
  if (raster) {
    const type = 'image/' + raster[1].toLowerCase().replace(/^jpg$/, 'jpeg');
    const image = URL.createObjectURL(blob.slice(0,blob.size,type));
    signal.addEventListener('abort', () => URL.revokeObjectURL(image), {once:true});
    return {...result,image};
  }
  // A personal attachment is data. Never execute its HTML or scripts.
  const text = await decodeSiteText(blob);
  signal.throwIfAborted();
  if (text !== undefined) return {...result, text};
  return {...result,note:'暂不支持在线预览，请下载后查看。'};
}
