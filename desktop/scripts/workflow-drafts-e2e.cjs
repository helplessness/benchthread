// From desktop after a web build:
// node scripts/launch-test.cjs --fixture workbench-layout-e2e.cjs --sidebars --workflow-drafts
// Real renderer, local APIs and isolated stores. No valid run or model calls.
const assert = require('node:assert/strict');
const smoke = require('../../tcode_agent/workflow/templates/workflow_smoke_test.json');

module.exports = async function checkDrafts({run,until,visible,click,capture,field,openFeature,noXOverflow}) {
  const api = (path, data, method = data ? 'POST' : 'GET') => run(async (path, data, method) => {
    const response = await fetch('/api/' + path, {
      method, headers:{'Content-Type':'application/json'}, body:data ? JSON.stringify(data) : undefined,
    });
    if (!response.ok) throw Error(path + ' ' + response.status);
    return response.json();
  }, path, data, method);
  const [session] = (await api('sessions')).sessions;
  const scope = {session_id:session.session_id, workdir_name:session.workdir_name};
  assert.ok(scope.session_id);
  const query = '?' + new URLSearchParams(scope);
  const list = async () => (await api('workflow/drafts' + query)).drafts;
  const runs = async () => (await api('workflow/runs' + query)).runs;
  const template = structuredClone(smoke);
  template.stages[0].input_contract = {required:['input_csv', {name:'count', type:'integer'},
    {field:'flag', type:'boolean'}, {field:'request', source:'user_request'}]};
  const {draft} = await api('workflow/drafts', {...scope, goal:'核对记录', template});
  assert.equal((await runs()).length, 0);

  const panel = '.bench-workflow';
  const editor = panel + ' .workflow-temporary-json';
  const button = panel + ' .workflow-temporary-actions button';
  const input = key => panel + ' .workflow-draft-inputs input[aria-label="' + key + '"]';
  const value = s => run(s => document.querySelector(s)?.value, s);
  const press = async (s,t='') => {
    await visible(s,t);
    await run((s,t) => [...document.querySelectorAll(s)].find(e => !t || e.textContent.trim() === t)
      .scrollIntoView({block:'center',behavior:'instant'}), s,t);
    // Wait for the compositor to hit-test the newly scrolled element.
    await run(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true)))));
    await click(s,t);
  };

  await openFeature('自动化','运行时');
  await visible(input('input_csv'));
  assert.equal(await run(s => document.querySelectorAll(s).length,panel+' .workflow-draft-inputs input'), 3);

  const composer = '[data-composer] textarea';
  const messageCount = async () => (await api('sessions/' + scope.session_id)).messages.length;
  const messagesBefore = await messageCount();
  await field(composer, '保留我的草稿');
  await press(panel+' .workflow-dag-node');
  await press('.workflow-dag-inspector .execution-question button', '询问此节点');
  const ref = '.composer-smart-ref';
  await visible(ref);
  assert.equal(await value(composer), '保留我的草稿');
  const snapshot = await run(s => document.querySelector(s+' blockquote').textContent, ref);
  assert.ok(snapshot.includes(draft.draft_id) && snapshot.includes(template.stages[0].stage_id));
  assert.ok(snapshot.includes('"revision"') && !snapshot.includes('allowed_tools'));
  await press('.workflow-dag-inspector .execution-question button', '询问此节点');
  assert.equal(await run(s => document.querySelectorAll(s).length,ref), 1);
  await noXOverflow('.workflow-dag-inspector');
  await capture('draft-node-question');
  await press(ref+' [title="移除引用"]');
  assert.equal(await value(composer),'保留我的草稿');
  await field(composer,'');
  await press('.workflow-dag-inspector button','返回流程图');
  assert.equal(await messageCount(),messagesBefore);
  assert.equal((await runs()).length,0);
  console.log('PASS node question uses one removable reference, preserves draft and never sends or runs');
  await press('.workflow-temporary-meta>details:not(.workflow-draft-history)>summary','编辑完整节点契约');
  const read = async () => (await list()).find(row => row.draft_id === draft.draft_id);
  const versions = async () => (await api('workflow/drafts/'+draft.draft_id+'/versions'+query)).versions;
  const invalid = structuredClone(draft.template);
  invalid.stage_defaults = {validators:['invalid']};
  invalid.stages[0].success_checks = 'ok';
  const raw = JSON.stringify(invalid,null,2);
  await field(editor,raw);
  await visible('.workflow-draft-save','已保留未完成');
  const recovered = await read();
  assert.equal(recovered.editor.json_text,raw);
  assert.match(recovered.editor.error,/stage_defaults\.validators/);
  assert.equal((await versions()).length,1);
  assert.equal((await runs()).length,0);
  console.log('PASS invalid node definitions are recoverable without a new version or run');
  const local = structuredClone(draft.template);
  local.stages[0].label = '我的修改';
  const source = JSON.stringify(local,null,2);
  await field(editor,source);
  await field(input('count'),'0');
  await field(input('flag'),'false');
  await press(button,'保存并运行');
  await visible(panel,'请补充');
  assert.equal((await runs()).length,0);
  await field(input('input_csv'),'data.csv');
  const refresh = panel + ' [aria-label="刷新流程"]';
  await press(refresh);
  await visible(refresh);
  assert.equal(await value(editor),source);
  assert.equal(await value(input('flag')),'false');
  assert.equal(await value(input('count')),'0');
  await noXOverflow('.workflow-draft-inputs');
  await capture('draft-local');
  await visible('.workflow-draft-save','已自动保存');
  const savedA = await read();
  assert.equal(savedA.template.stages[0].label,local.stages[0].label);
  assert.deepEqual(savedA.editor.inputs,{count:'0',flag:'false',input_csv:'data.csv'});
  assert.equal((await versions()).length,2);
  console.log('PASS required fields, manual refresh, local JSON, zero and false');

  const {draft: sibling} = await api('workflow/drafts', {...scope, goal:'另一个任务', template});
  await press(refresh);
  const select = async id => {
    await until(() => run(id => {
      const picker = document.querySelector('#workflow-draft-select');
      if (!picker || picker.disabled || ![...picker.options].some(o => o.value === id)) return false;
      picker.value = id;
      picker.dispatchEvent(new Event('change', {bubbles:true}));
      return true;
    }, id), 'select draft');
    await visible(input('input_csv'));
    assert.equal(await value('#workflow-draft-select'),id);
  };
  await select(sibling.draft_id);
  assert.equal(await value(input('count')),'');
  assert.equal(await value(input('flag')),'');
  await field(input('input_csv'),'other.csv');
  await select(draft.draft_id);
  assert.equal(await value(editor),source);
  assert.equal(await value(input('input_csv')),'data.csv');
  assert.equal(await value(input('count')),'0');
  assert.equal(await value(input('flag')),'false');
  console.log('PASS switching drafts preserves edits and keeps inputs separate');

  // Keep an unfinished edit, then let a second client win. No timing assumption
  // about the debounce is needed: start from the acknowledged unfinished text.
  const partial = source.slice(0,-1);
  await field(editor,partial);
  await visible('.workflow-draft-save','已保留未完成的编辑');
  assert.equal((await versions()).length,2);
  const before = await read();
  assert.equal(before.editor.json_text,partial);
  const other = structuredClone(draft.template);
  other.stages[0].label = '另一窗口的修改';
  await api('workflow/drafts/'+draft.draft_id,{...scope,template:other,name:draft.name,inputs:{},expected_revision:before.revision},'PUT');
  await press(refresh);
  await visible('.workflow-draft-warning','草稿已在其他窗口更新');
  assert.equal(await value(editor),partial);
  assert.equal(await run(s => document.querySelector(s).readOnly,editor),true);
  assert.equal(await run(s => [...document.querySelectorAll(s)].some(e=>!e.disabled && e.textContent.includes('运行')),button),false);
  await capture('draft-conflict');
  await press(button,'载入已保存版本');
  await click('.feedback-dialog button','取消');
  assert.equal(await value(editor),partial);
  await press(button,'载入已保存版本');
  await click('.feedback-dialog button','放弃修改并载入');
  await until(async()=>JSON.parse(await value(editor)).stages[0].label === other.stages[0].label,'remote draft');
  assert.equal(await value(input('count')),'');
  await field(editor,source);
  await press(button,'保存编辑');
  await visible('.workflow-temporary-meta','已手动保存');
  const saved = (await list()).find(row => row.draft_id === draft.draft_id);
  assert.equal(saved.template.stages[0].label,local.stages[0].label);
  assert.equal(saved.revision,before.revision+2);
  assert.equal((await runs()).length,0);
  console.log('PASS conflicting update, explicit reload, save-only, no run created');

  const history = '.workflow-draft-history';
  await press(history+'>summary','历史版本');
  await visible(history+' p','另一窗口的修改');
  await noXOverflow(history);
  await press(history+' button','恢复此版本');
  await click('.feedback-dialog button','取消');
  assert.equal((await read()).revision,saved.revision);
  await press(history+' button','恢复此版本');
  await click('.feedback-dialog button','恢复为新版本');
  await visible('.workflow-draft-save','恢复为修订');
  const restored = await read();
  assert.equal(restored.revision,saved.revision+1);
  assert.equal(restored.definition.restored_from,before.revision+1);
  assert.equal(restored.template.stages[0].label,'另一窗口的修改');
  assert.equal((await versions()).length,5);
  assert.equal((await runs()).length,0);
  await capture('draft-restored');
  console.log('PASS history preview, cancel and restore as a new revision without scheduling');

  // A refresh may observe a committed PUT before the editor receives its reply.
  // Delay only the first reply, keeping the actual writes and reads intact.
  await run(() => {
    const original = window.fetch;
    window.releaseWorkflowSave = () => { window.fetch = original; };
    window.fetch = async (...args) => {
      const response = await original.apply(window,args);
      if (response.ok && new URL(response.url).pathname.endsWith('/autosave')) {
        window.fetch = original;
        await new Promise(resolve => { window.releaseWorkflowSave = resolve; window.workflowSaveHeld = true; });
      }
      return response;
    };
  });
  const latest = structuredClone(restored.template);
  try {
    latest.stages[0].label = '已写入，响应未到';
    await field(editor,JSON.stringify(latest,null,2));
    await until(() => run(() => window.workflowSaveHeld), 'first save reached server');
    await press(refresh);
    await visible(refresh);
    assert.equal(await run(s => document.querySelector(s).readOnly,editor),false);
    latest.stages[0].label = '刷新后继续编辑';
    await field(editor,JSON.stringify(latest,null,2));
  } finally {
    await run(() => {
      window.releaseWorkflowSave();
      delete window.releaseWorkflowSave;
      delete window.workflowSaveHeld;
    });
  }
  await visible('.workflow-draft-save','已自动保存');
  const current = await read();
  assert.equal(current.revision,restored.revision+2);
  assert.equal(current.template.stages[0].label,latest.stages[0].label);
  assert.equal(JSON.parse(await value(editor)).stages[0].label,latest.stages[0].label);
  assert.equal((await runs()).length,0);
  console.log('PASS late save response preserves typing across refresh');
};
