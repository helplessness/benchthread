import { For, Show } from 'solid-js';
import { useClientPlatform } from '../clientPlatform';
import { getInlineFileUrl, isImageFileRef } from '../utils/inlineFiles';
import type { AttachedFile } from '../stores/composer';
import { ZoomableImage } from './ImageLightbox';
import { StudioGlyph } from './StudioGlyph';
import './ChatImages.css';

type ChatImage = { name: string; path: string };

export const hasThumbnail = (file: AttachedFile): file is AttachedFile & ChatImage =>
  !!file.path && !file.excerpt && !file.siteRef && isImageFileRef(file.path);

export default function ChatImages<T extends ChatImage>(props: {
  images: readonly T[];
  workspaceId: string;
  sideSessionId?: string;
  onRemove?: (image: T) => void;
  disabled?: boolean;
}) {
  const desktop = useClientPlatform().surface === 'desktop';
  return <Show when={props.images.length}>
    <div class={props.onRemove ? 'composer-images' : 'sent-images'}
      data-chat-gallery={props.onRemove ? '' : undefined}
      role="group" aria-label={props.onRemove ? '待发送图片' : '消息图片'}>
      <For each={props.images}>{file =>
        <div class="chat-image-tile">
          <ZoomableImage
            src={getInlineFileUrl(file.path, props.workspaceId, desktop, props.sideSessionId)}
            alt={file.name} downloadName={file.name} title={file.name}
            class="chat-image-thumb" loading={props.onRemove ? 'eager' : 'lazy'}
          />
          <Show when={props.onRemove}>
            <button type="button" disabled={props.disabled} class="chat-image-remove" title="删除图片附件" aria-label={`删除图片：${file.name}`}
              onClick={() => props.onRemove?.(file)}><StudioGlyph name="close" size={15}/></button>
          </Show>
        </div>
      }</For>
    </div>
  </Show>;
}
