// Run with Electron from the desktop directory. Only provider replies and the native dialog answer are fixtures.
const { app, dialog, ipcMain } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const instances = require('../test-instance.cjs');
const createInstance = instances.createTestInstance;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const reviewed = [];
const networkRequests = [];
const toolResults = new Map();
let external, linkedProject, fixture, promptInFlight;
let fullDialogs = 0;
let cancelFullDialog = false;
let releaseFullTurn;
let fullTurnInFlight;
const heldFullTurn = new Promise(resolve => { releaseFullTurn = resolve; });
let releaseTurn;
const heldTurn = new Promise(resolve => { releaseTurn = resolve; });
let releaseReviewTurn;
let reviewPromptInFlight;
const heldReviewTurn = new Promise(resolve => { releaseReviewTurn = resolve; });
let releasePermissionChange;
let permissionChangeWaiting;
const heldPermissionChange = new Promise(resolve => { releasePermissionChange = resolve; });
let releaseAutomaticReview;
const heldAutomaticReview = new Promise(resolve => { releaseAutomaticReview = resolve; });

let failFirstPermissionRead = true;
const installHandler = ipcMain.handle.bind(ipcMain);
ipcMain.handle = (channel, handler) => installHandler(channel, channel === 'desktop:chat-permissions' ? (event, sessionId, mode) => {
  if (mode === undefined && failFirstPermissionRead) {
    failFirstPermissionRead = false;
    throw Error('Fixture permission read failure');
  }
  return handler(event, sessionId, mode);
} : handler);

const provider = http.createServer(async (req, res) => {
  if (req.method === 'GET' && req.url?.startsWith('/permission-test/')) {
    networkRequests.push(req.url);
    res.end('LOCAL_NETWORK_MARKER');
    return;
  }
  if (req.method !== 'POST') { res.writeHead(404); res.end(); return; }
  try {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const request = JSON.parse(Buffer.concat(chunks));
    const messages = request.messages || [];
    const tail = messages.at(-1);
    const userIndex = messages.findLastIndex(item => item.role === 'user');
    const user = JSON.stringify(messages[userIndex]?.content || '');
    const tools = (request.tools || []).map(tool => tool.function?.name);
    const content = JSON.stringify(messages);
    let text = '测试已结束。', call;
    if (content.includes('You are a separate approval reviewer')) {
      const evidence = JSON.parse(tail.content);
      const name = evidence.action.arguments.command?.includes('/permission-test/')
        ? 'network' : path.basename(evidence.action.arguments.path || '');
      reviewed.push(name);
      if (name === 'review.txt') await heldAutomaticReview;
      text = JSON.stringify({decision: name === 'review-deny.txt' ? 'deny' : 'approve', reason: 'Fixture decision for the named test file.'});
    } else if (tools.length) {
      const cases = ['DENY_PATH', 'ASK_PATH', 'REVIEW_PATH', 'REVIEW_DENY', 'FULL_PATH', 'FULL_CMD',
        'HELD_TURN', 'STEER_PATH', 'QUEUED_PATH', 'CHILD_PATH', 'DELEGATE_PATH',
        'CHILD_FULL', 'DELEGATE_FULL', 'ASK_NET', 'REVIEW_NET', 'FULL_NET', 'LIVE_REVIEW', 'SIDE_PATH',
        'PROJECT_READ', 'PROJECT_EXEC', 'GOAL_AUTH', 'HELD_FULL_TURN'];
      const label = cases.filter(value => user.includes(value)).sort((a,b) => user.indexOf(a)-user.indexOf(b))[0];
      const toolMessages = messages.slice(userIndex + 1);
      const catalogCalls = new Set(toolMessages.flatMap(item => item.tool_calls || [])
        .filter(item => item.function?.name === 'capability_catalog').map(item => item.id));
      const lastTool = toolMessages.findLast(item => item.role === 'tool' && !catalogCalls.has(item.tool_call_id));
      if (label && lastTool) {
        toolResults.set(label, JSON.stringify(lastTool.content));
        text = 'DONE_' + label;
      } else if (label === 'HELD_TURN') {
        promptInFlight = true;
        await heldTurn;
        call = ['read', {filePath: path.join(external, 'steer.txt')}];
      } else if (label === 'HELD_FULL_TURN') {
        fullTurnInFlight = true;
        await heldFullTurn;
        text = 'DONE_' + label;
      } else if (label === 'LIVE_REVIEW') {
        reviewPromptInFlight = true;
        await heldReviewTurn;
        call = ['read', {filePath: path.join(external, 'live-review.txt')}];
      } else if (label?.startsWith('DELEGATE_')) {
        call = tools.includes('task')
          ? ['task', {description:'Verify one fixture file', prompt:
              (label === 'DELEGATE_FULL' ? 'CHILD_FULL' : 'CHILD_PATH')+' 请用 read 读取临时文件。',
              subagent_type:'general', wait:true}]
          : ['capability_catalog',{action:'activate',tool_ids:['task']}];
      } else if (['FULL_CMD','PROJECT_EXEC','GOAL_AUTH'].includes(label)) {
        const file = label === 'PROJECT_EXEC' ? 'project.txt' : path.join(external,'full-cmd.txt');
        call = tools.includes('exec') ? ['exec', {argv:['/bin/cat', file]}]
          : tools.includes('bash') ? ['bash', {command:'/bin/cat '+file}]
          : ['capability_catalog',{action:'activate',tool_ids:['exec']}];
      } else if (label?.endsWith('_NET')) {
        const url = 'http://127.0.0.1:'+provider.address().port+'/permission-test/'+label;
        call = tools.includes('exec') ? ['exec', {argv:['/usr/bin/curl','-fsS',url]}]
          : tools.includes('bash') ? ['bash', {command:'/usr/bin/curl -fsS '+url}]
          : ['capability_catalog',{action:'activate',tool_ids:['exec']}];
      } else if (label && tools.includes('read')) {
        const file = {DENY_PATH:'ask', ASK_PATH:'ask', REVIEW_PATH:'review', REVIEW_DENY:'review-deny', FULL_PATH:'full',
          STEER_PATH:'steer', QUEUED_PATH:'queued', CHILD_PATH:'child', CHILD_FULL:'child-full', SIDE_PATH:'side'}[label];
        if (label === 'PROJECT_READ') call = ['read', {filePath:'project.txt'}];
        else if (file) call = ['read', {filePath:path.join(external, file+'.txt')}];
      }
      if (label && !call) text = 'DONE_' + label;
    }
    const invocation = call && {id:'call_'+require('node:crypto').randomUUID(),type:'function',
      function:{name:call[0],arguments:JSON.stringify(call[1])}};
    const message = invocation
      ? {role:'assistant',tool_calls:[invocation]}
      : {role:'assistant',content:text};
    const base = {id:'fixture',created:1,model:'permissions-fixture'};
    const finish_reason = invocation ? 'tool_calls' : 'stop';
    if (request.stream) {
      res.writeHead(200, {'Content-Type':'text/event-stream'});
      const emit = (delta, finish_reason) => res.write('data: '+JSON.stringify({...base,
        object:'chat.completion.chunk',choices:[{index:0,delta,finish_reason}]})+'\n\n');
      emit(invocation ? {...message,tool_calls:[{...invocation,index:0}]} : message, null);
      emit({},finish_reason);
      res.end('data: [DONE]\n\n');
    } else {
      res.writeHead(200, {'Content-Type':'application/json'});
      res.end(JSON.stringify({...base,choices:[{index:0,message,finish_reason}]}));
    }
  } catch (error) {
    console.error('Fixture provider:', error.message);
    res.end();
  }
});

instances.createTestInstance = (...args) => {
  fixture = createInstance(...args);
  external = path.join(fs.realpathSync(fixture.root), 'external-files');
  fs.mkdirSync(external);
  linkedProject = path.join(fs.realpathSync(fixture.root), 'linked-project');
  fs.mkdirSync(linkedProject);
  fs.writeFileSync(path.join(linkedProject,'project.txt'), 'STORED_MARKER_project');
  for (const name of ['ask','review','review-deny','full','full-cmd','steer','queued','child','child-full','live-review','side']) {
    fs.writeFileSync(path.join(external,name+'.txt'), 'STORED_MARKER_'+name);
  }
  const config = fixture.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(config,{recursive:true});
  fs.writeFileSync(path.join(config,'tcode.json'),JSON.stringify({
    model:'fixture/permissions-fixture',
    provider:{fixture:{npm:'@ai-sdk/openai-compatible',name:'权限测试模型',
      options:{baseURL:'http://127.0.0.1:'+provider.address().port+'/v1',apiKey:'fixture'},
      models:{'permissions-fixture':{name:'权限测试模型'}}}},
  }),{mode:0o600});
  return fixture;
};

dialog.showMessageBox = async (_window, options) => {
  if (options.message === '允许工作区读写所选文件夹？') return {response:1};
  assert.equal(options.message, '为此会话启用完全访问？');
  assert.equal(options.type, 'warning');
  assert.equal(options.defaultId, options.cancelId);
  assert.match(options.detail, /工作区以外的文件/);
  assert.match(options.detail, /「只读」设置无法限制宿主机命令/);
  if (cancelFullDialog) return {response:0};
  fullDialogs++;
  if (fullDialogs === 1) {
    permissionChangeWaiting = true;
    await heldPermissionChange;
  }
  return {response:1};
};
dialog.showOpenDialog = async (_window, options) => {
  assert.equal(options.title, '选择工作区的本地文件夹');
  return {canceled:false, filePaths:[linkedProject]};
};

let started = false;
const timeout = setTimeout(() => { console.error('Desktop permissions fixture timed out'); app.exit(1); },110_000);
app.on('browser-window-created', (_event, win) => win.webContents.on('did-finish-load', async () => {
  if (started || !win.webContents.getURL().endsWith('/desktop.html')) return;
  started = true;
  const run = (fn, ...args) => win.webContents.executeJavaScript('('+fn+')(...'+JSON.stringify(args)+')');
  const until = async (name, find) => {
    for (let attempt=0; attempt<200; attempt++) {
      const found = await find();
      if (found) return found;
      await sleep(125);
    }
    throw Error(name+'\n'+await run(() => document.body.innerText.slice(-1800)));
  };
  const click = selector => until(selector, () => run(value => {
    const element = [...document.querySelectorAll(value)].find(item => item.getClientRects().length && !item.disabled);
    if (element) element.click();
    return Boolean(element);
  }, selector));
  const button = name => until(name, () => run(text => {
    const element = [...document.querySelectorAll('button')].find(item => item.getClientRects().length &&
      !item.disabled && item.textContent.trim() === text);
    if (element) element.click();
    return Boolean(element);
  }, name));
  const draft = (message, enter=false) => until('composer input', () => run((text, pressEnter) => {
    const input = [...document.querySelectorAll('textarea[aria-label="消息输入"]')].find(item => item.getClientRects().length);
    if (!input) return false;
    input.value = text;
    input.dispatchEvent(new Event('input',{bubbles:true}));
    if (pressEnter) input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
    return true;
  }, message, enter));
  const send = async message => {
    await draft(message);
    await click('button[aria-label="发送消息"]');
  };
  const modeSelector = 'select[aria-label="权限模式"]';
  const mode = expected => until('permission '+expected, () => run((selector, value) => {
    const select = document.querySelector(selector);
    return !!select && !select.disabled && select.value === value;
  },modeSelector,expected));
  const startModeChange = async value => {
    await click(modeSelector);
    await run((selector, nextMode) => {
      const select = document.querySelector(selector);
      select.value = nextMode;
      select.dispatchEvent(new Event('change',{bubbles:true}));
    },modeSelector,value);
  };
  const selectMode = async value => { await startModeChange(value); await mode(value); };
  const permissionColor = full => until(`full access color: ${full}`, () => run((selector, expected) => {
    const select = document.querySelector(selector);
    if (!select?.getClientRects().length || document.querySelector('[data-full-access-warning]')) return false;
    const sample = document.createElement('span');
    sample.style.color = 'var(--tcode-danger)';
    select.after(sample);
    const red = getComputedStyle(sample).color;
    sample.remove();
    return (getComputedStyle(select).color === red) === expected;
  },modeSelector,full));
  const done = label => until('done '+label, () => run(value => document.body.innerText.includes('DONE_'+value) &&
    !document.querySelector('button[title="中止当前回合及其执行中的工作"]'),label));
  const approve = (file, child=false, scope='body', choice='允许一次') => until('manual approval '+file, () => run((target, isChild, root, decision) => {
    const panel = document.querySelector(root)?.querySelector('.permission-request');
    if (!panel) return false;
    const args = JSON.parse(panel.querySelector('pre').textContent);
    if (!args.path?.endsWith('/'+target+'.txt') && !args.command?.endsWith('/'+target)) return false;
    const fields = [...panel.querySelectorAll('dd')].filter(item => item.getClientRects().length);
    if (!fields.some(item => item.textContent === (args.path || args.command))) throw Error('Missing visible approval scope');
    if (isChild && !args.source_session_id) throw Error('Missing child approval source');
    const buttons = [...panel.querySelectorAll('button')];
    if (buttons.some(item => item.textContent.trim() === '始终允许')) throw Error('Escalation can only be approved once');
    const action = buttons.find(item => item.textContent.trim() === decision);
    if (!action || action.disabled) return false;
    action.click();
    return true;
  },file,child,scope,choice));
  const marker = (label, name) => assert.match(toolResults.get(label) || '', new RegExp('STORED_MARKER_'+name));
  try {
    await button('新建任务');
    await until('workspace dialog', () => run(() => {
      const input = document.querySelector('#new-task-workdir');
      if (!input) return false;
      input.value = 'permission-fixture';
      input.dispatchEvent(new Event('input',{bubbles:true}));
      return true;
    }));
    await button('添加并创建任务');
    await until('permission read failure disables send', () => run(() => {
      const select = document.querySelector('select[aria-label="权限模式"]');
      return select?.selectedOptions[0]?.textContent === '权限未确认' &&
        document.querySelector('button[aria-label="发送消息"]').disabled;
    }));
    const preservedDraft = 'Sending must wait until permissions can be read.';
    await until('focus the real composer', () => run(() => {
      const input = document.querySelector('textarea[aria-label="消息输入"]');
      if (!input?.getClientRects().length) return false;
      input.focus();
      return document.activeElement === input;
    }));
    win.webContents.insertText(preservedDraft);
    await until('draft has been entered', () => run(text => {
      const input = document.querySelector('textarea[aria-label="消息输入"]');
      return input.value === text && document.querySelector('button[aria-label="发送消息"]').disabled;
    },preservedDraft));
    await button('重新读取权限');
    await mode('ask');
    await until('permission read failure preserves draft', () => run(text =>
      !document.querySelector('button[aria-label="发送消息"]').disabled &&
      document.querySelector('textarea[aria-label="消息输入"]').value === text,preservedDraft));
    await draft('');
    console.log('PASS: A failed permission read visibly offers a retry and preserves the draft');
    const direct = await run(async () => (await fetch('/api/desktop/chat-permissions?session_id=fixture&mode=full',{method:'PUT'})).status);
    assert.equal(direct,403,'renderer HTTP must not be able to enable Full access directly');
    cancelFullDialog = true;
    await startModeChange('full');
    await mode('ask');
    await permissionColor(false);
    cancelFullDialog = false;
    await send('ASK_PATH');
    await approve('ask');
    await done('ASK_PATH');
    marker('ASK_PATH','ask');
    const hidden = !win.isVisible();
    await send('DENY_PATH');
    await approve('ask',false,'body','拒绝');
    await done('DENY_PATH');
    assert(toolResults.has('DENY_PATH') && !toolResults.get('DENY_PATH').includes('STORED_MARKER_ask'));
    if (hidden) assert(!win.isVisible());
    console.log('PASS: same external path, once=1 reject=1, denied marker=0, completion rendered, hidden=' + hidden);
    await send('ASK_NET 用 exec 或 bash 访问测试 HTTP 端点。');
    await approve('ASK_NET');
    await done('ASK_NET');
    assert.match(toolResults.get('ASK_NET') || '', /LOCAL_NETWORK_MARKER/);
    console.log('PASS: Ask requires an exact one-time approval for an external file');
    await selectMode('review');
    await send('REVIEW_PATH');
    await until('visible automatic review', () => run(() => {
      const notice = document.querySelector('[data-desktop-approval-status]');
      return Boolean(notice?.getClientRects().length && notice.textContent === '正在自动审批');
    }));
    releaseAutomaticReview();
    await done('REVIEW_PATH');
    marker('REVIEW_PATH','review');
    await send('REVIEW_DENY');
    await done('REVIEW_DENY');
    assert.match(toolResults.get('REVIEW_DENY') || '', /Fixture decision for the named test file/);
    assert(!toolResults.get('REVIEW_DENY').includes('STORED_MARKER_review-deny'));
    await send('REVIEW_NET 用 exec 或 bash 访问测试 HTTP 端点。');
    await done('REVIEW_NET');
    assert.match(toolResults.get('REVIEW_NET') || '', /LOCAL_NETWORK_MARKER/);
    assert.deepEqual(reviewed,['review.txt','review-deny.txt','network']);
    console.log('PASS: Separate reviewer approves or denies the same file access boundary');
    await click('button[aria-label="编辑消息"]');
    await startModeChange('full');
    await until('native confirmation pending', () => permissionChangeWaiting);
    await draft('Do not send until the permission change is acknowledged.');
    assert(await run(() => document.querySelector('button[aria-label="发送消息"]').disabled));
    await until('history edit disabled while changing permissions', () => run(() => {
      const editor = document.querySelector('.user-message-editor');
      const submit = [...(editor?.querySelectorAll('button') || [])].find(item => item.textContent === '发送');
      return Boolean(submit?.disabled && editor.textContent.includes('等待桌面权限确认'));
    }));
    await button('取消');
    await draft('');
    releasePermissionChange();
    await mode('full');
    assert.equal(fullDialogs,1);
    await permissionColor(true);
    await send('FULL_PATH');
    await done('FULL_PATH');
    marker('FULL_PATH','full');
    await send('FULL_CMD 请用 exec 执行本机命令，读取这个临时文件。');
    await done('FULL_CMD');
    marker('FULL_CMD','full-cmd');
    await send('FULL_NET 用 exec 或 bash 访问测试 HTTP 端点。');
    await done('FULL_NET');
    assert.match(toolResults.get('FULL_NET') || '', /LOCAL_NETWORK_MARKER/);
    assert.deepEqual(networkRequests,['ASK_NET','REVIEW_NET','FULL_NET'].map(value => '/permission-test/'+value));
    console.log('PASS: Full permits external file and real host exec without a per-call approval');
    await send('HELD_FULL_TURN');
    await until('held full access turn', () => fullTurnInFlight);
    await selectMode('ask');
    await until('active full access after selecting ask', () => run(() =>
      document.querySelector('[data-desktop-permission-turn]')?.textContent.replace(/\s+/g,' ').trim() === '当前轮 完全访问 · 下一轮 请求批准'));
    await permissionColor(false);
    releaseFullTurn();
    await done('HELD_FULL_TURN');
    await permissionColor(false);
    await send('HELD_TURN');
    await until('held model request', () => promptInFlight);
    await selectMode('full');
    const visiblePermissionTransition = () => run(() => {
      const note = document.querySelector('[data-desktop-permission-turn]');
      const rect = note?.getBoundingClientRect();
      return rect?.width > 0 && rect.height > 0 && rect.right <= innerWidth &&
        note.textContent.replace(/\s+/g,' ').trim() === '当前轮 请求批准 · 下一轮 完全访问';
    });
    await until('current and next permission', visiblePermissionTransition);
    win.setSize(980,680);
    await until('current and next permission at minimum window size', async () =>
      await run(() => innerWidth === 980) && await visiblePermissionTransition());
    await permissionColor(true);
    console.log('PASS: Full access is red in the permission selector without a separate warning row');
    win.setSize(1440,960);
    await draft('STEER_PATH',true);
    await click('button[data-testid="confirm-staged-guidance"]');
    await until('steer accepted', () => run(() => !document.querySelector('[data-guidance-staging]')));
    await draft('QUEUED_PATH');
    await click('button[title="明确作为下一轮消息执行"]');
    await until('queue accepted', () => run(() =>
      document.body.innerText.includes('QUEUED_PATH') &&
      ![...document.querySelectorAll('textarea')].some(item => item.value === 'QUEUED_PATH')));
    releaseTurn();
    await approve('steer');
    await done('QUEUED_PATH');
    marker('STEER_PATH','steer');
    marker('QUEUED_PATH','queued');
    console.log('PASS: Steering retains the active sandbox while queued work takes the selected mode');
    await selectMode('ask');
    await send('LIVE_REVIEW');
    await until('live reviewer request', () => reviewPromptInFlight);
    await selectMode('review');
    releaseReviewTurn();
    await done('LIVE_REVIEW');
    marker('LIVE_REVIEW','live-review');
    assert.equal(reviewed.at(-1),'live-review.txt');
    console.log('PASS: Switching reviewer applies to subsequent approval requests in the running turn');
    await selectMode('ask');
    await send('DELEGATE_PATH 请调用 task，启动一个通用子代理处理这个独立子任务。');
    await approve('child',true);
    await done('DELEGATE_PATH');
    marker('CHILD_PATH','child');
    await selectMode('full');
    await send('DELEGATE_FULL 请调用 task，启动一个通用子代理处理这个独立子任务。');
    await done('DELEGATE_FULL');
    marker('CHILD_FULL','child-full');
    console.log('PASS: Native task child inherits Ask or Full, with interactive approvals shown on the parent');
    await selectMode('ask');
    await click('button[aria-label="打开侧边聊天"]');
    await until('side chat composer', () => run(() => {
      const input = document.querySelector('textarea[aria-label="侧聊问题"]');
      if (!input || input.disabled) return false;
      input.value='SIDE_PATH 请读取测试文件';
      input.dispatchEvent(new Event('input',{bubbles:true}));
      return true;
    }));
    await click('[data-testid="side-chat-panel"] button[type="submit"][aria-label="发送消息"]');
    await approve('side',false,'.side-chat-messages');
    await done('SIDE_PATH');
    marker('SIDE_PATH','side');
    console.log('PASS: Side chat requests and receives approval in its own panel');
    await button('新建任务');
    await click('button.task-create-local-workspace');
    await button('添加文件夹');
    await until('linked project name', () => run(() => {
      const input = document.querySelector('.project-create-form input[placeholder="输入工作区名称"]');
      if (!input || input.disabled) return false;
      input.value = 'linked-project';
      input.dispatchEvent(new Event('input',{bubbles:true}));
      return true;
    }));
    await button('创建工作区');
    await until('select linked workspace', () => run(() => {
      const label = [...document.querySelectorAll('.task-workdir-row label')].find(item =>
        item.textContent.includes('linked-project'));
      if (!label) return false;
      label.click();
      return label.querySelector('input')?.checked;
    }));
    await button('创建任务');
    await until('linked workspace session', () => run(() =>
      !document.querySelector('#new-task-heading') &&
      document.querySelector('.studio-breadcrumb')?.textContent.includes('linked-project')));
    await mode('ask');
    await selectMode('full');
    await send('PROJECT_READ 请使用 read 读取项目内的相对路径 project.txt。');
    await done('PROJECT_READ');
    marker('PROJECT_READ','project');
    await send('PROJECT_EXEC 请使用 exec 读取同一个相对路径 project.txt。');
    await done('PROJECT_EXEC');
    marker('PROJECT_EXEC','project');
    console.log('PASS: Full file and command tools use the same linked project directory');
    await run(() => {
      const fetchOriginal = window.fetch;
      window.fetch = async (input, options) => {
        const response = await fetchOriginal(input,options);
        const url = typeof input === 'string' ? input : input.url;
        if (options?.method === 'POST' && url.includes('/api/sessions/') && url.endsWith('/goal')) {
          const request = JSON.parse(options.body);
          window.permissionGoalReceipt = {url, workspace:request.workspace_id,
            body:await response.clone().json(), status:response.status};
        }
        return response;
      };
    });
    await run(() => {
      const trigger = document.querySelector('summary[aria-label="展开目标模式"]');
      if (trigger?.getClientRects().length && !trigger.parentElement.open) trigger.click();
    });
    await until('goal switch enabled', () => run(() => {
      const toggle = document.querySelector('input[aria-label="目标模式"]:enabled');
      if (!toggle?.getClientRects().length) return false;
      toggle.click();
      return toggle.checked;
    }));
    await until('goal permission scope warning', () => run(() => {
      const notice = [...document.querySelectorAll('[data-composer] p')].find(item =>
        item.textContent === '目标模式的执行操作仍需在「结果审查」中批准。');
      return Boolean(notice?.getClientRects().length);
    }));
    await permissionColor(true);
    await send('GOAL_AUTH 请用 exec 读取一次测试文本作为此轮目标的证据。');
    const goal = await until('goal startup', () => run(() => window.permissionGoalReceipt));
    assert(goal.status >= 200 && goal.status < 300);
    assert.equal(goal.body.goal.desktop_permission_mode,'full');
    const pending = await until('goal is waiting', () => run(async route => {
      const reply = await fetch(route);
      const data = await reply.json();
      return data.goal?.status === 'needs_input' ? data.goal : null;
    },goal.url+'?workspace_id='+encodeURIComponent(goal.workspace)));
    assert.match(pending.reason, /结果审查/);
    const review = await until('goal execution review', () => run(async goalId => {
      const reply = await fetch('/api/human-review/queue?status=pending_review');
      const queue = await reply.json();
      return queue.reviews?.find(item => item.tool_server === 'tcode-native' &&
        item.review_data?.goal_tool_execution?.goal_id === goalId);
    },goal.body.goal.id));
    assert(['exec','bash'].includes(review.tool_name));
    assert.match(JSON.stringify(review.tool_args), /full-cmd\.txt/);
    assert(!toolResults.get('GOAL_AUTH')?.includes('STORED_MARKER_full-cmd'));
    console.log('PASS: Goal receives desktop mode and still requires its own execution authorization');
    app.exit(0);
  } catch (error) {
    console.error(error.stack);
    app.exit(1);
  } finally {
    clearTimeout(timeout);
    releaseTurn();
    releaseFullTurn();
    releaseReviewTurn();
    releasePermissionChange();
    releaseAutomaticReview();
    provider.closeAllConnections();
    provider.close();
  }
}));

provider.listen(0,'127.0.0.1', () => {
  process.argv.push('--test-instance');
  require('../main.cjs');
});
