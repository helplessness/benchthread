import RELEASE_SYNC from '@jitl/quickjs-wasmfile-release-sync';
import wasmLocation from '@jitl/quickjs-wasmfile-release-sync/wasm?url';
import { newQuickJSWASMModuleFromVariant, newVariant, shouldInterruptAfterDeadline } from 'quickjs-emscripten-core';

// Run in a fresh WASM VM for each event. In particular, never evaluate the
// program in the worker JS realm, where fetch, postMessage and imports exist.
const vm = newQuickJSWASMModuleFromVariant(newVariant(RELEASE_SYNC, { wasmLocation }));
self.onmessage = async ({ data }) => {
  try {
    const engine = await vm;
    const input = JSON.stringify(JSON.stringify(data.input));
    const program = '"use strict"; JSON.stringify((function({values,event,state}){\n'
      + data.script + '\n})(JSON.parse(' + input + ')))';
    const output: unknown = engine.evalCode(program, {
      memoryLimitBytes: 8 * 1024 * 1024,
      maxStackSizeBytes: 256 * 1024,
      shouldInterrupt: shouldInterruptAfterDeadline(Date.now() + 80),
    });
    self.postMessage(typeof output === 'string' && output.length <= 65536 ? output : null);
  } catch { self.postMessage(null); }
};
