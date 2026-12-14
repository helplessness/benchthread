import { GIFEncoder, applyPalette, quantize } from 'gifenc';

export function createGifFrameEncoder(width: number, height: number) {
  const encoder = GIFEncoder();
  return {
    writeFrame(rgba: Uint8ClampedArray, delay: number) {
      if (rgba.length !== width * height * 4) throw Error('导出帧尺寸不一致');
      // gifenc reads the whole backing buffer, so isolate a frame passed as a view.
      const pixels = rgba.byteOffset === 0 && rgba.byteLength === rgba.buffer.byteLength ? rgba : rgba.slice();
      const palette = quantize(pixels, 256);
      encoder.writeFrame(applyPalette(pixels, palette), width, height, { palette, delay, repeat: -1, dispose: 2 });
      if (encoder.bytesView().length > 24 * 1024 * 1024) throw Error('GIF超过24MB，请缩短动画或简化图形');
    },
    finish() {
      encoder.finish();
      return encoder.bytes();
    },
  };
}
