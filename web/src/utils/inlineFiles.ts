import { isOfficeFile, isZipFile } from './filePreview';
import type { ToolCall } from '../stores/session';

const WORKSPACE_FILE_EXTENSION_PATTERN = /\.(?:png|jpe?g|webp|gif|bmp|pdf|txt|md|json|csv|tsv|html?|css|scss|js|jsx|ts|tsx|py|sh|ya?ml|xml|sql|pdb|cif|mmcif|sdf|mol2)(?:[?#].*)?$/i;
const IMAGE_FILE_EXTENSION_PATTERN = /\.(?:png|jpe?g|webp|gif|bmp)(?:[?#].*)?$/i;
const STANDALONE_IMAGE_PATH_PATTERN = /^(?:(?:\/workspace)?\/|\.{1,2}\/)?[A-Za-z0-9_.@%+~()-]+(?:\/[A-Za-z0-9_.@%+~()-]+)*\.(?:png|jpe?g|webp|gif|bmp)(?:[?#][^\s]*)?$/i;

export const isLocalFileRef = (value: string) => {
  const text = String(value || '').trim();
  if (!text) return false;
  if (/^(?:https?:|data:|blob:|mailto:|#)/i.test(text)) return false;
  // A format hint in a reply (e.g. .yaml or *.sdf) is not a file to open.
  if (/^\*?\.[a-z0-9]+$/i.test(text) || /^[^?#]*\*/.test(text)) return false;
  return (
    text.startsWith('/')
    || text.startsWith('./')
    || text.startsWith('../')
    || /^(?:artifacts|project-inputs|upload)\/[^\s]/.test(text)
    || isOfficeFile(text)
    || isZipFile(text)
    || WORKSPACE_FILE_EXTENSION_PATTERN.test(text)
  );
};

export const isImageFileRef = (value: string) => (
  isLocalFileRef(value) && IMAGE_FILE_EXTENSION_PATTERN.test(String(value || '').trim())
);

export const normalizeInlineFilePath = (path: string, managedPaths = false) => {
  const text = String(path || '').trim();
  // On desktop these absolute references identify managed bytes, not the default project folder.
  if (managedPaths
      && (text.startsWith('/workspace/project-inputs/') || text.startsWith('/workspace/artifacts/jobs/')
          || text.startsWith('/workspace/artifacts/local/'))) return text;
  // Sandbox tools expose the current host workspace at /workspace. The file API
  // resolves from that host workspace, so only the virtual sandbox root is removed.
  return text.startsWith('/workspace/') ? text.slice('/workspace/'.length) : text;
};

export function publishedFileAliases(tools: readonly ToolCall[]) {
  const aliases = new Map<string, string>();
  const ambiguous = new Set<string>();
  for (const tool of tools) {
    const metadata = tool.metadata;
    const job = metadata?.sandbox_job_id;
    const outputs = metadata?.published_outputs;
    if (tool.state !== 'completed' || tool.error || metadata?.sandbox !== true
        || typeof job !== 'string' || !/^native-[a-f0-9]{32}$/.test(job) || !Array.isArray(outputs)) continue;
    const prefix = `artifacts/local/${job}/`;
    for (const output of outputs) {
      if (typeof output?.path !== 'string') continue;
      const path = normalizeInlineFilePath(output.path);
      if (!path.startsWith(prefix)) continue;
      const relative = path.slice(prefix.length);
      if (relative.split('/').some(part => !part || part === '.' || part === '..')) continue;
      const target = `/workspace/${path}`;
      if (aliases.has(relative) && aliases.get(relative) !== target) ambiguous.add(relative);
      aliases.set(relative, target);
    }
  }
  for (const path of ambiguous) aliases.delete(path);
  return aliases;
}

export const getInlineFileUrl = (path: string, workspaceId = '', managedPaths = false, sideSessionId?: string) => {
  const search = new URLSearchParams({ path: normalizeInlineFilePath(path, managedPaths) });
  if (sideSessionId) search.set('side_session_id', sideSessionId);
  const normalizedWorkspaceId = String(workspaceId || '').trim();
  if (normalizedWorkspaceId) search.set('workspace_id', normalizedWorkspaceId);
  return `/api/files/inline?${search.toString()}`;
};

export const toInlineHref = (value: string, workspaceId = '', managedPaths = false, sideSessionId?: string) => {
  const text = String(value || '').trim();
  if (!isLocalFileRef(text)) return text;
  const url = getInlineFileUrl(text, workspaceId, managedPaths, sideSessionId);
  return isZipFile(text) ? url.replace('/api/files/inline?', '/api/files/download?') : url;
};

const markdownImageTarget = (path: string) => (
  /\s/.test(path) ? `<${path}>` : path
);

const escapeMarkdownImageAlt = (value: string) => (
  String(value || '图片').replace(/([\\[\]])/g, '\\$1')
);

/** Build a local-image Markdown fragment that survives spaces in workspace paths. */
export const toInlineImageMarkdown = (path: string, alt = '图片') => {
  const target = String(path || '').trim();
  if (!isImageFileRef(target)) return '';
  return `![${escapeMarkdownImageAlt(alt)}](${markdownImageTarget(target)})`;
};

/** Only lift composer-generated attachments out of the collapsible message.
 * Keep the stored Markdown intact for editing, copying and replay. */
export function splitImageAttachments(content: string) {
  const images: { name: string; path: string }[] = [];
  if (!content.includes('### File: ') || !content.includes('![')) return { text: content, images };
  const lines = content.split(/\r?\n/);
  const body: string[] = [];
  let fence = '';
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const marker = /^ {0,3}(`{3,}|~{3,})/.exec(line)?.[1];
    if (marker) {
      if (!fence) fence = marker;
      else if (marker.startsWith(fence) && line.trim() === marker) fence = '';
    }
    if (!fence && line.startsWith('### File: ') && (!i || !lines[i - 1]) && lines[i + 1] === '' && !lines[i + 3]) {
      const name = line.slice('### File: '.length);
      const prefix = `![${escapeMarkdownImageAlt(name)}](`;
      const md = lines[i + 2] || '';
      if (md.startsWith(prefix) && md.endsWith(')')) {
        const path = md.slice(prefix.length, -1).replace(/^<(.*)>$/, '$1');
        if (md === toInlineImageMarkdown(path, name)) {
          images.push({ name, path });
          i += 3;
          continue;
        }
      }
    }
    body.push(line);
  }
  return { text: images.length ? body.join('\n').trimEnd() : content, images };
}

const standaloneImagePath = (line: string) => {
  let candidate = String(line || '').trim();
  if (!candidate || candidate.startsWith('![') || candidate.startsWith('[')) return '';
  candidate = candidate.replace(/^[-*+]\s+/, '').trim();
  if (candidate.startsWith('`') && candidate.endsWith('`') && candidate.length > 2) {
    candidate = candidate.slice(1, -1).trim();
  }
  return isImageFileRef(candidate) && STANDALONE_IMAGE_PATH_PATTERN.test(candidate)
    ? candidate
    : '';
};

/**
 * Compatibility for agents that put a complete image path on its own line but
 * forget the Markdown image marker. Existing Markdown and fenced code stay intact.
 */
export const autoEmbedStandaloneImagePaths = (content: string) => {
  let inFence = false;
  return String(content || '')
    .split('\n')
    .map((line) => {
      if (/^\s*```/.test(line)) {
        inFence = !inFence;
        return line;
      }
      if (inFence) return line;
      const path = standaloneImagePath(line);
      if (!path) return line;
      const name = normalizeInlineFilePath(path).split('/').pop() || '图片';
      return toInlineImageMarkdown(path, name);
    })
    .join('\n');
};
