const { contextBridge, ipcRenderer } = require('electron');
if (process.isMainFrame) contextBridge.exposeInMainWorld('computerPreview', Object.freeze({
  source: key => ipcRenderer.invoke('computer-preview:source', key),
  changed: (key, stream, at) => ipcRenderer.send('computer-preview:changed', key, stream, at),
  action: (action, detail) => ipcRenderer.invoke('computer-preview:action', action, detail),
  onState: callback => ipcRenderer.on('computer-preview:state', (_event, state) => callback(state)),
}));
