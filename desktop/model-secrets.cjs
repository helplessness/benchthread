const fs = require('node:fs');
const path = require('node:path');

// Only the main process can decrypt this profile-local vault. Never use the
// Linux basic_text fallback, or write credentials into tcode.json/localStorage.
function modelSecrets(root, safeStorage, instance = '') {
  if (instance && !/^[a-f0-9]{32}$/.test(instance)) throw new Error('本机身份未确认');
  const file = path.join(root, instance ? 'model-secrets.' + instance + '.bin' : 'model-secrets.bin');
  function available() {
    return safeStorage.isEncryptionAvailable() && safeStorage.getSelectedStorageBackend?.() !== 'basic_text';
  }
  function read() {
    if (!fs.existsSync(file)) return {};
    if (!available()) throw new Error('系统密钥存储不可用，请解锁系统钥匙串后重试');
    try {
      const info = fs.lstatSync(file);
      if (!info.isFile() || info.nlink !== 1 || (process.getuid && (info.uid !== process.getuid() || (info.mode & 0o077))))
        throw new Error('不可信的凭据文件');
      return JSON.parse(safeStorage.decryptString(fs.readFileSync(file)));
    }
    catch { throw new Error('无法解锁模型密钥，请检查系统钥匙串'); }
  }
  function write(values) {
    if (!available()) throw new Error('系统密钥存储不可用，未保存密钥');
    fs.mkdirSync(root, { recursive: true });
    const temp = file + '.' + require('node:crypto').randomUUID() + '.tmp';
    fs.writeFileSync(temp, safeStorage.encryptString(JSON.stringify(values)), { mode: 0o600, flag: 'wx' });
    fs.chmodSync(temp, 0o600);
    fs.renameSync(temp, file);
  }
  function saveKey(key, value) {
    if (value === undefined) return; // Keep the saved credential.
    const before = read();
    if (value === '' && !Object.hasOwn(before, key)) return;
    write({...before, [key]: value});
    return before; // Roll back only if the backend explicitly rejects the save.
  }
  const lookup = (name, endpoint) => read()[name + ':' + endpoint] ?? '';
  return { read, write, saveKey, available, lookup };
}
async function requestModelSettings(payload, secrets, cookies, origin, token, send = fetch) {
  const saving = payload.action === 'save';
  const changesGrant = ['subscription_authorize','subscription_revoke','subscription_select',
    'subscription_go_retire','subscription_switch','subscription_site_select','subscription_register_adapter','subscription_forget_adapter'].includes(payload.action);
  const uncertain = {ok:false, message:'保存状态待确认，请重新打开模型设置核对后再操作。'};
  let dispatched = false;
  try {
    const jar = await cookies.get({url:origin});
    const body = {...payload};
    delete body.key_update;
    if (saving && body.api_key !== undefined) {
      body.key_update = body.api_key ? 'stored' : 'cleared';
      delete body.api_key;
    }
    const options = {
      method:'POST', redirect:'error', headers:{'Content-Type':'application/json', Cookie:jar.map(c=>`${c.name}=${c.value}`).join('; '), 'X-TCode-Desktop-Native':token},
      body:JSON.stringify(body), signal:AbortSignal.timeout(30000),
    };
    let before;
    if (saving && payload.api_key !== undefined) {
      if (!/^[a-z0-9-]{1,64}$/.test(payload.id) || typeof payload.api_key !== 'string' || /[\r\n]/.test(payload.api_key) || payload.api_key.length > 8192) throw new Error('密钥或服务标识无效');
      const endpoint = require('node:crypto').createHash('sha256').update(JSON.stringify([
        payload.kind, payload.protocol, String(payload.base_url || '').trim().replace(/\/+$/, ''),
      ])).digest('hex');
      const key = 'TCODE_DESKTOP_MODEL_' + payload.id.replaceAll('-', '_').toUpperCase() + '_KEY';
      before = secrets.saveKey(key + ':' + endpoint, payload.api_key);
    }
    dispatched = true;
    const response = await send(`${origin}/api/desktop/model-settings`, options);
    if (!response.ok) {
      if (saving && (response.status < 400 || response.status >= 500 || response.status === 408)) return uncertain;
      dispatched = false;
      if (before !== undefined) {
        try { secrets.write(before); }
        catch { return {ok:false, message:'模型配置未保存，原密钥恢复失败，请检查系统密钥存储。'}; }
      }
      const value = await response.json().catch(()=>null);
      return {ok:false, message:typeof value?.detail === 'string' ? value.detail : '模型配置未保存，请重试'};
    }
    return {...await response.json(), secure_storage:secrets.available()};
  } catch {
    if (changesGrant && dispatched) return {ok:false, message:'连接已中断。请重新检测，核对当前来源和绑定后再操作。'};
    return saving && dispatched ? uncertain : {ok:false, message:'无法完成模型配置，请检查本地服务和系统密钥存储后重试'};
  }
}

// Never expose subscription_register_adapter on the renderer IPC allowlist.
// Only the native file picker supplies the path. Registration does not run it.
async function chooseClientAdapter(payload, request, dialog, window) {
  const {source, revision} = payload;
  if (payload.action !== 'subscription_choose_adapter' || typeof source !== 'string' || typeof revision !== 'string' ||
      Object.keys(payload).some(k=>!['action','source','revision'].includes(k)))
    return {ok:false, message:'请从本机选择 ACP 适配器。'};
  const list = await request({action:'list'});
  if (list.ok === false) return list;
  const state = list.subscriptions;
  const item = state?.clients.find(c=>c.id === source && c.adapter_pick);
  if (!item || state.revision !== revision || state.grants[source])
    return {ok:false, message:'来源已改变，请重新检测再选择。'};
  const choice = await dialog.showOpenDialog(window, {
    title:'选择 ' + item.name + ' 的 ACP 适配器',
    message:'仅选择可信的独立 ACP 可执行文件。选择不会执行程序或授权使用模型。',
    buttonLabel:'选择适配器', properties:['openFile'],
    ...(process.platform === 'win32' ? {filters:[{name:'可执行文件', extensions:['exe']}]} : {}),
  });
  if (choice.canceled || choice.filePaths.length !== 1) return {...list, canceled:true};
  return request({action:'subscription_register_adapter', source, revision, file:choice.filePaths[0]});
}
module.exports = { modelSecrets, requestModelSettings, chooseClientAdapter };
