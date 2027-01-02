import { describe, expect, it } from 'vitest';
import { clampImageScale, imageDownloadUrl, lightboxDownloadName } from './ImageLightbox';

describe('图片灯箱辅助逻辑', () => {
  it('下载保留工作区参数和会话媒体范围，不把外链视为本地文件', () => {
    const origin = 'http://127.0.0.1:9000';
    const query = '?path=%2Fworkspace%2Fproject-inputs%2Fa+b.png&workspace_id=demo';
    expect(imageDownloadUrl('/api/files/inline' + query, origin)).toBe(origin + '/api/files/download' + query);
    expect(imageDownloadUrl('/api/media/a?session_id=s', origin)).toBe(origin + '/api/media/a?session_id=s');
    expect(imageDownloadUrl('https://example.org/api/files/inline' + query, origin)).toBe('');
    expect(imageDownloadUrl('http://[', origin)).toBe('');
    expect(imageDownloadUrl('file:///etc/picture.png', origin)).toBe('');
    expect(imageDownloadUrl('', origin)).toBe('');
  });
  it('把缩放限制在安全范围内', () => {
    expect(clampImageScale(0.01)).toBe(0.25);
    expect(clampImageScale(2)).toBe(2);
    expect(clampImageScale(20)).toBe(8);
    expect(clampImageScale(Number.NaN)).toBe(1);
  });

  it('优先使用显式文件名并安全回退 URL 文件名', () => {
    expect(lightboxDownloadName({ src: '/api/media/asset-1', downloadName: 'figures/a107n.png' })).toBe('a107n.png');
    expect(lightboxDownloadName({ src: '/api/evidence/1/images/0?workspace_id=ws', alt: '证据图' })).toBe('0');
    expect(lightboxDownloadName({ src: '' })).toBe('image');
    expect(lightboxDownloadName({ src: 'data:image/png;base64,AABBCC==' })).toBe('image');
  });
});

