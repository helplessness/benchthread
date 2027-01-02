const { contextBridge, ipcRenderer } = require('electron');

function subscribe(channel, callback) {
  const listener = (_event, payload) => callback(payload);
  ipcRenderer.on(channel, listener);
  return () => ipcRenderer.removeListener(channel, listener);
}

// Previews and MCP frames never receive native capabilities.
if (process.isMainFrame) {
  contextBridge.exposeInMainWorld('tcodeDesktop', Object.freeze({
    storage: action => ipcRenderer.invoke('desktop:storage', action),
    taskReceipts: () => ipcRenderer.invoke('desktop:task-receipts'),
    updateTaskReceipt: (key, value) => ipcRenderer.invoke('desktop:task-receipts', key, value),
    siteAccount: payload => ipcRenderer.invoke('desktop:site-account', payload),
    benchThread: payload => ipcRenderer.invoke('desktop:benchthread', payload),
    ...(['darwin','win32','linux'].includes(process.platform) &&
      { mobileAccess: payload => ipcRenderer.invoke('desktop:mobile-access', payload) }),
    setTheme: theme => ipcRenderer.invoke('desktop:set-theme', theme),
    openProject: () => ipcRenderer.invoke('desktop:open-project'),
    selectProjectFolders: draftId => ipcRenderer.invoke('desktop:select-project-folders', draftId),
    createProject: payload => ipcRenderer.invoke('desktop:create-project', payload),
    discardProjectFolders: draftId => ipcRenderer.invoke('desktop:discard-project-folders', draftId),
    addProjectFolder: workspaceId => ipcRenderer.invoke('desktop:add-project-folder', workspaceId),
    projectFolders: (workspaceId, change) => ipcRenderer.invoke('desktop:project-folders', workspaceId, change),
    projectInput: workspaceId => ipcRenderer.invoke('desktop:project-input', workspaceId),
    modelSettings: payload => ipcRenderer.invoke('desktop:model-settings', payload),
    chatPermissions: (sessionId, mode) => ipcRenderer.invoke('desktop:chat-permissions', sessionId, mode),
    workspace: (workspaceId, action) => ipcRenderer.invoke('desktop:workspace', { workspaceId, action }),
    openFile: (workspaceId, path, chooseApp = false) => ipcRenderer.invoke('desktop:open-file', { workspaceId, path, chooseApp }),
    revealFile: (workspaceId, path) => ipcRenderer.invoke('desktop:reveal-file', { workspaceId, path }),
    resolveFile: (workspaceId, path) => ipcRenderer.invoke('desktop:resolve-file', { workspaceId, path }),
    copyFilePath: (workspaceId, path) => ipcRenderer.invoke('desktop:copy-file-path', { workspaceId, path }),
    copyText: text => ipcRenderer.invoke('desktop:copy-text', text),
    copyImage: png => ipcRenderer.invoke('desktop:copy-image', png),
    saveFile: resource => ipcRenderer.invoke('desktop:save-file', resource),
    onDownloadResult: callback => subscribe('desktop:download-result', callback),
    notify: event => ipcRenderer.invoke('desktop:notify', event),
    notifyResearch: value => ipcRenderer.invoke('desktop:research-notice', value),
    researchNotificationAccess: request => ipcRenderer.invoke('desktop:research-notification-access',
      request === true && navigator.userActivation?.isActive === true),
    dismissTaskNotice: id => ipcRenderer.invoke('desktop:dismiss-task-notice', id),
    browserControl: (session, action) => ipcRenderer.invoke('desktop:browser-control', { session, action }),
    browserInput: (session, input) => ipcRenderer.invoke('desktop:browser-input', { session, input }),
    browserPanel: (session, command) => ipcRenderer.invoke('desktop:browser-panel', { session, command }),
    onBrowserNewTab: callback => subscribe('desktop:browser-new-tab', callback),
    computerPreview: () => ipcRenderer.invoke('desktop:computer-preview'),
    computerStatus: () => ipcRenderer.invoke('desktop:computer-status'),
    computerOpenPermission: permission => ipcRenderer.invoke('desktop:computer-permission', permission),
    computerRefreshPermissions: () => ipcRenderer.invoke('desktop:computer-permission-refresh'),
    computerControl: action => ipcRenderer.invoke('desktop:computer-control', action),
    computerSetEnabled: enabled => ipcRenderer.invoke('desktop:computer-enabled', enabled),
    computerGrant: grant => ipcRenderer.invoke('desktop:computer-grant', grant),
    computerReject: approval => ipcRenderer.invoke('desktop:computer-reject', approval),
    onComputerStatus: callback => subscribe('desktop:computer-status', callback),
    computerPanelRequest: () => ipcRenderer.invoke('desktop:computer-panel-request'),
    computerPanelAck: requestId => ipcRenderer.invoke('desktop:computer-panel-ack', requestId),
    onComputerPanelOutside: callback => subscribe('desktop:computer-panel-outside', () => callback()),
    onComputerPanelOpen: callback => subscribe('desktop:computer-panel-open', callback),
    onNotification: callback => subscribe('desktop:notification-click', callback),
  }));
}
