const { contextBridge, ipcRenderer } = require('electron');
if (process.isMainFrame) contextBridge.exposeInMainWorld('computerPreview', Object.freeze({
  source: key => ipcRenderer.invoke('computer-preview:source', key),
  changed: key => ipcRenderer.send('computer-preview:changed', key),
  action: (action, detail) => ipcRenderer.invoke('computer-preview:action', action, detail),
  onState: callback => ipcRenderer.on('computer-preview:state', (_event, state) => callback(state)),
}));
