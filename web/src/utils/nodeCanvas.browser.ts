// emf-converter reaches its Node fallback only if both browser canvas APIs
// are absent. Report an unsupported renderer without trying to load native code.
export function createCanvas(): never {
  throw new Error('当前环境不支持画布预览。');
}
