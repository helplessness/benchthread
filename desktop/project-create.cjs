const fs = require('node:fs/promises');
const { constants } = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');

const openDirectory = folder => fs.open(folder, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
const readIdentity = async directory => {
  const { dev, ino } = await directory.stat({ bigint: true });
  return [String(dev), String(ino)];
};

function installProjectCreationHandlers({ ipcMain, dialog, window, authorize, projectRequests }) {
  let draft;
  let navigation = 0;
  let busy = false;
  window.webContents.on('did-start-navigation', (_event, _url, isInPlace, isMainFrame) => {
    if (isMainFrame && !isInPlace) {
      navigation++;
      draft = undefined;
    }
  });

  function requireDraft(id) {
    if (!draft || id !== draft.id) throw new Error('文件夹选择已过期，请取消后重新打开创建窗口');
    draft.request.check();
    return draft;
  }

  ipcMain.handle('desktop:select-project-folders', async (event, id) => {
    authorize(event);
    if (busy) throw new Error('正在处理工作区目录，请稍候');
    busy = true;
    const document = navigation;
    try {
      const current = id ? requireDraft(id) : {
        id: randomUUID(), workspaceId: `ws-${randomUUID().replaceAll('-', '').slice(0, 24)}`,
        request: await projectRequests(true), folders: new Map(),
      };
      const selection = await dialog.showOpenDialog(window, {
        title: '选择工作区的本地文件夹', properties: ['openDirectory', 'multiSelections'],
      });
      if (selection.canceled || !selection.filePaths.length) return null;
      const selected = new Map();
      for (const folder of selection.filePaths) {
        const directory = await openDirectory(folder).catch(() => { throw new Error(`无法访问文件夹：${folder}。请重新选择`); });
        try {
          const identity = await readIdentity(directory);
          const key = identity.join(':');
          selected.set(key, current.folders.get(key) || {
            id: randomUUID(), path: folder, name: path.basename(folder) || folder, identity,
          });
        } finally { await directory.close(); }
      }
      current.request.check();
      if (document !== navigation || (id && draft !== current)) throw new Error('创建窗口已关闭，请重新选择');
      for (const [key, folder] of selected) current.folders.set(key, folder);
      draft = current;
      return { draftId: current.id, folders: [...selected.values()].map(({ id, name, path }) => ({ id, name, path })) };
    } finally { busy = false; }
  });

  ipcMain.handle('desktop:discard-project-folders', (event, id) => {
    authorize(event);
    if (draft?.id === id) draft = undefined;
  });

  ipcMain.handle('desktop:create-project', async (event, payload) => {
    authorize(event);
    if (busy) throw new Error('正在处理工作区目录，请稍候');
    const current = requireDraft(payload?.draftId);
    const name = typeof payload.name === 'string' ? payload.name.trim() : '';
    if (!name || name.length > 100 || !Array.isArray(payload.folders) || !payload.folders.length ||
        payload.folders.length > current.folders.size) throw new Error('请输入工作区名称并选择本地文件夹');
    const candidates = new Map([...current.folders.values()].map(folder => [folder.id, folder]));
    const selected = payload.folders.map(choice => {
      const folder = candidates.get(choice?.id);
      if (!folder || !['ro', 'rw'].includes(choice.access)) throw new Error('文件夹或访问权限无效，请重新选择');
      candidates.delete(choice.id);
      return { ...folder, access: choice.access };
    });
    const primaryIndex = selected.findIndex(folder => folder.id === payload.defaultId);
    if (primaryIndex < 0) throw new Error('请选择默认文件夹');
    selected.unshift(...selected.splice(primaryIndex, 1));

    busy = true;
    const opened = [];
    try {
      for (const folder of selected) {
        const directory = await openDirectory(folder.path).catch(() => { throw new Error(`文件夹已不可用：${folder.name}。请移除后重新选择`); });
        opened.push(directory);
        if ((await readIdentity(directory)).join(':') !== folder.identity.join(':')) {
          throw new Error(`文件夹已被替换：${folder.name}。请移除后重新选择`);
        }
      }
      const writable = selected.filter(folder => folder.access === 'rw');
      if (writable.length) {
        requireDraft(current.id);
        const { response } = await dialog.showMessageBox(window, {
          type: 'question', message: '允许工作区读写所选文件夹？',
          detail: `「${name}」中的所有会话都可以读写以下原文件夹：\n${writable.map(folder => folder.path).join('\n')}`,
          buttons: ['取消', '允许读写并创建'], defaultId: 0, cancelId: 0,
        });
        if (response !== 1) return null;
      }
      requireDraft(current.id);
      const result = await current.request('/api/desktop/projects/create', 'POST', {
        workspace_id: current.workspaceId, name,
        folders: selected.map(({ path, identity, access }) => ({ path, identity, access })),
      });
      if (draft === current) draft = undefined;
      return result;
    } finally {
      await Promise.allSettled(opened.map(directory => directory.close()));
      busy = false;
    }
  });
}

module.exports = { installProjectCreationHandlers };
