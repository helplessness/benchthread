import { createGifFrameEncoder } from './gifEncoder';

// Platform-owned encoder only. Generated content never runs in this worker.
let encoder: ReturnType<typeof createGifFrameEncoder> | undefined;
self.onmessage = event => {
  try {
    const value = event.data;
    if (value.type === 'init') {
      encoder = createGifFrameEncoder(value.width, value.height);
    } else if (!encoder) {
      throw Error('GIF编码器尚未初始化');
    } else if (value.type === 'frame') {
      encoder.writeFrame(new Uint8ClampedArray(value.rgba), value.delay);
    } else if (value.type === 'finish') {
      const bytes = encoder.finish().buffer;
      self.postMessage({ bytes }, { transfer: [bytes] });
      return;
    }
    self.postMessage({ ok: true });
  } catch (error) {
    self.postMessage({ error: error instanceof Error ? error.message : 'GIF编码失败' });
  }
};
