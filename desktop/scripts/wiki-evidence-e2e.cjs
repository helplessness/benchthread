// Full source Desktop acceptance with an empty, offline, isolated profile.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const {app} = require('./test-electron.cjs');
const instances = require('../test-instance.cjs');
const create = instances.createTestInstance;
const root = path.resolve(__dirname,'../..');
const calls = [];
let paperId = '', chatMode = false, reviewMode = false;
const reviewCalls = [];
let holdReview = false;
const pendingReviews = [];
const chatCalls = [];
const model = http.createServer(async (req, res)=>{
  if(req.url!=='/v1/chat/completions'){ res.writeHead(404);res.end();return; }
  let raw='';
  for await (const part of req) raw+=part;
  const body=JSON.parse(raw);
  if(chatMode || reviewMode){
    (reviewMode ? reviewCalls : chatCalls).push(body);
    const base={id:'offline-answer',created:1,model:'offline'};
    const message={role:'assistant',content:'样品 Alpha 的两次读数有差异。[evidence:'+paperId+']\n\n原表记录了前后读数。[evidence:'+paperId+'] [evidence:note:1]'};
    if(reviewMode){
      const user=body.messages.filter(m=>m.role==='user').map(m=>JSON.stringify(m.content)).join(' ');
      const ids=[...new Set(user.match(/change-[a-f0-9]{24}/g)||[])];
      if(holdReview) await new Promise(resolve=>pendingReviews.push({resolve,ids}));
      const mixed=user.includes('档案附录');
      message.content=JSON.stringify(ids.length ? {items:ids.map((id,i)=>mixed&&(i||ids.length<10)
        ? {id,risk:'medium',reason:'版本信息未核实。'} : {id,risk:'low',reason:'与资料一致。'})}
        : {index:0,reason:'目录别名一致，请核对两者的使用范围。'});
    }
    if(body.stream){
      res.writeHead(200,{'Content-Type':'text/event-stream'});
      for(const [delta,finish_reason] of [[message,null],[{},'stop']]){
        res.write('data: '+JSON.stringify({...base,object:'chat.completion.chunk',
          choices:[{index:0,delta,finish_reason}]})+'\n\n');
      }
      res.end('data: [DONE]\n\n');
    }else{
      res.writeHead(200,{'Content-Type':'application/json'});
      res.end(JSON.stringify({...base,object:'chat.completion',choices:[{index:0,message,finish_reason:'stop'}]}));
    }
    return;
  }
  calls.push(body);
  const answer={index:0,reason:'样品组所在原始行直接列出 Alpha。',corrections:[]};
  res.writeHead(200,{'Content-Type':'application/json'});
  res.end(JSON.stringify({id:'offline-turn',object:'chat.completion',created:1,model:'offline',
    usage:{prompt_tokens:610,completion_tokens:36,total_tokens:646},
    choices:[{index:0,message:{role:'assistant',content:JSON.stringify(answer)},finish_reason:'stop'}]}));
});
let profile, started = false;
instances.createTestInstance = (temp, env) => {
  profile = create(temp, env);
  const config = profile.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(config, {recursive:true});
  fs.writeFileSync(path.join(config,'tcode.json'),JSON.stringify({
    model:'fixture/offline',embeddings:{enabled:false},
    provider:{fixture:{npm:'@ai-sdk/openai-compatible',options:{
      baseURL:'http://127.0.0.1:'+model.address().port+'/v1',apiKey:'fixture-only',
    },models:{offline:{name:'本地验收模型'}}}},
  }),{flag:'wx'});
  fs.writeFileSync(path.join(config,'plugins.json'),JSON.stringify({plugins:[
    {name:'paper-research-workflow',enabled:true,config:{library_wiki_enabled:true,
      library_wiki_vector_search_enabled:false,library_wiki_markdown_sync_enabled:false}}
  ]}),{flag:'wx'});
  Object.assign(profile.environment, {TCODE_DESKTOP_PAUSE_REMOTE_SERVICES:'1',
    TCODE_EVIDENCE_BACKGROUND_INDEX:'0', TCODE_EVIDENCE_SEMANTIC_SEARCH:'0'});
  return profile;
};
const timeout = setTimeout(()=>{ console.error('Timed out'); app.exit(1); }, 180000);

async function exercise(stage, workspaceId) {
  const wait = async (fn, message) => {
    for (let i=0; i<140; i++) {
      if (fn()) return fn();
      await new Promise(r=>setTimeout(r,80));
    }
    throw Error(message || String(fn));
  };
  const find = (selector, text='') => [...document.querySelectorAll(selector)].find(el =>
    el.getClientRects().length && el.textContent.includes(text));
  const get = (s,text) => wait(()=>find(s,text), s+' '+text);
  const click = async (s,t) => (await wait(()=>{
    const el = find(s,t);
    return el && !el.matches(':disabled,[aria-disabled="true"]') && el;
  }, 'Not clickable: '+s+' '+(t||''))).click();
  const change = (el,val,event='change') => {
    el.value=val; el.dispatchEvent(new Event(event,{bubbles:true}));
  };
  const ensure = (v,msg)=>{if(!v)throw Error(msg);};
  const firstScreen = async (element, panel, fraction=.42) => {
    const box=(await get(element)).getBoundingClientRect();
    const bounds=(await get(panel)).getBoundingClientRect();
    ensure(box.top>=bounds.top-2 && box.top-bounds.top<bounds.height*fraction && box.bottom<=bounds.bottom+1,
      element+' is buried below the controls: '+[Math.round(box.top-bounds.top),Math.round(bounds.height)]);
  };
  if (stage==='start') {
    // Keep the full run's requests for the status assertions below.
    performance.setResourceTimingBufferSize(4000);
    // The isolated fixture counts model calls made by Wiki actions. A composer
    // prediction can otherwise finish after the chat answer is already visible.
    localStorage.setItem('tcode.settings.composerPredictions','0');
    window.dispatchEvent(new Event('tcode:settings-changed'));
    await click('.studio-rail [aria-label="研究库"]');
    const nav=await get('.studio-resource-nav');
    const wiki=await get('.studio-resource-nav [aria-label^="研究 Wiki"]');
    ensure(wiki.getBoundingClientRect().bottom<=nav.getBoundingClientRect().bottom+2,'Wiki outside navigation');
    await click('.studio-resource-nav [aria-label^="证据库"]');
    await get('.we-row');
    await firstScreen('.we-row','.we-center',.34);
    return;
  }
  if (stage==='open') {
    const search = await get('.we-center input[type=search]');
    change(search,'Alpha','input');
    await click('.we-row button','Before');
    await get('.we-detail');
    return;
  }
  if(stage==='save'){
    await click('.we-row:has(.we-detail) .we-record button[aria-label="收藏证据"]');
    await get('.we-modes button','我的收藏 · 1');
    await click('.we-modes button','我的收藏');
    await get('.we-count','共 1 条证据');
    await click('.we-row button','Before');
    await get('.we-detail');
    return;
  }
  if (stage==='status') {
    const submit = async (target,note) => {
      await click('.we-detail button','更改状态');
      change(await get('.we-form select'),target);
      const btn = await get('.we-form button[type=submit]');
      ensure(btn.disabled,'Must require a reason');
      change(await get('.we-form textarea'),note,'input');
      btn.click();
      await click('.feedback-dialog[open] .feedback-primary','确认变更');
      await get('.we-status','变更原因已记录');
    };
    await submit('retracted','撤回测试');
    await get('.we-meta','已撤回');
    await submit('active','核对后恢复');
    await click('.we-detail summary','变更记录');
    await get('.we-history','核对后恢复');
    await get('.we-history','撤回测试');
    await click('.we-ref','阅读记录');
    await get('.we-cell-wrap mark','24');
    await get('.wk-source-record','第 1 行');
    return;
  }
  if (stage==='darkSource' || stage==='restoreSource') {
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone='+(stage==='darkSource'?'dark':'light')+']');
    await get('.we-cell-wrap mark','24');
    const pane=await get('.wiki-source-pane'), workspace=await get('.paper-wiki-workspace');
    ensure(getComputedStyle(pane).backgroundColor===getComputedStyle(workspace).backgroundColor,
      'Detached source did not inherit the active reading surface');
    return;
  }
  if (stage==='collapseSource') {
    await click('button[aria-label="收起右侧面板"]');
    await get('button[aria-label="展开右侧面板"]');
    ensure(!find('.wiki-source-pane'),'Source pane remained after hiding the inspector');
    await click('button[aria-label="展开右侧面板"]');
    await get('.we-cell-wrap mark','24');
    return;
  }
  if (stage==='pdf') {
    await click('.wk-source-record button','打开原文 PDF');
    await get('.wiki-pdf-preview-page','已高亮原文');
    return;
  }
  if (stage==='sync') {
    await click('.wk-source-header button');
    await click('.wk-source-header button');
    await click('.wv-crumb button','返回证据库');
    await get('.we-modes [aria-pressed=true]','我的收藏');
    ensure((await get('.we-center input[type=search]')).value==='Alpha','Search not retained');
    await click('.we-modes button','来源记录');
    await click('.we-filter-btn','筛选');
    const select = await get('.we-filters select','Reading notes');
    change(select,select.options[1].value);
    await get('.we-paper');
    await click('.we-paper button','恢复来源图像');
    await click('.feedback-dialog[open] .feedback-primary','开始处理');
    await get('.we-status','同步了');
    await click('.we-modes button','检查 Wiki');
    await get('.we-count','待核对');
    return;
  }
  if (stage==='reopen') {
    await click('.we-modes button','来源记录');
    const search = await get('.we-center input[type=search]');
    change(search,':table:table_1_page_2','input');
    await click('.we-row button','Before');
    await click('.we-ref','阅读记录');
    await get('.we-cell-wrap mark','24');
    await get('.wk-source-figures img');
    const images = [...document.querySelectorAll('.wk-source-figures img')];
    ensure(images.length===2,'Missing page or table after rebuild');
    for (const image of images) {
      image.scrollIntoView({block:'center'});
      await image.decode();
      ensure(image.naturalWidth>1, 'Unreadable recovered image');
      const res=await fetch(image.currentSrc,{cache:'no-store'});
      ensure(res.ok && res.headers.get('content-type')?.startsWith('image/'),'Original no longer available');
    }
    return;
  }
  if(stage==='verify'){
    await click('.studio-resource-nav [aria-label^="研究 Wiki"]');
    await click('.wiki-view-tabs button','待审核');
    await click('.wiki-view-tabs button','测量核验');
    await firstScreen('.wv-summary','.wv-screen');
    await click('.wv-screen button','一起预览原文匹配项');
    await get('.wv-changes','After');
    await click('.wv-preview button','取消选择');
    await click('.wv-summary','Alpha');
    await get('.wv-reading','本组全选');
    await firstScreen('.wv-row','.wv-screen',.55);
    await click('.wv-row button','行 1');
    await get('.we-cell-wrap mark','24');
    await click('.wiki-source-close','关闭证据');
    await click('.wv-reading .we-line input[type=checkbox]');
    await click('.wv-preview button','预览修订');
    await get('.wv-changes','After');
    ensure(!find('.wv-summary'),'Preview should not obscure interactive rows');
    await click('.wv-preview button','返回调整');
    ensure(!(await get('.wv-reading .wv-row')).hidden,'Missing rows on return');
    await click('.wv-preview button','预览修订');
    return;
  }
  if(stage==='undo'){
    await click('.wv-preview button','确认修订');
    await click('.feedback-dialog[open] .feedback-primary','确认修订');
    await get('.we-status','已修订 2 条');
    await get('.wv-screen .we-empty');
    await click('.wv-screen .we-status button','撤销最近修订');
    await click('.feedback-dialog[open] .feedback-primary');
    await get('.wv-summary','Alpha');
    return;
  }
  if(stage==='fromArticle'){
    await click('.wiki-view-tabs button','知识条目');
    await click('.wk-result','对照读数');
    const heading=await get('.wiki-data-appendix summary');
    if(!heading.closest('details').open) heading.click();
    await click('.wiki-data-appendix .wiki-inline-link','待归属');
    await get('.wv-screen h2','核验当前测量');
    await get('.wv-reading','Alpha');
    ensure(document.querySelectorAll('.wv-reading .wv-row').length===1,'Focused claim scope');
    await click('.wv-screen button','返回原条目');
    await get('.wiki-data-appendix summary');
    return;
  }
  if(stage==='agent' || stage==='cache'){
    await click('.wiki-view-tabs button','待审核');
    await click('.wiki-view-tabs button','测量核验');
    await get('.wv-summary','样品组');
    await click('.wv-tools button','Agent 核对 1 组');
    await get('.wv-reason','原始行直接列出 Alpha');
    await click('.wv-basis summary','核对所用原文');
    await get('.wv-basis p','列名');
    await get('.wv-screen .we-status',stage==='agent'?'646 tokens':'复用 1 组');
    ensure(!find('.wv-preview'),'Assistant must not preapprove a suggestion');
    if(stage==='agent') await click('.wiki-view-tabs button','知识条目');
    else {
      await click('.wv-reason button','填入建议');
      await get('.wv-row','归属 → Alpha');
    }
    return;
  }
  if(stage==='draft'){
    await click('.wiki-view-tabs button','知识条目');
    await click('.wiki-view-tabs button','测量核验');
    await click('.wv-summary','未提交');
    await get('.wv-row','归属 → Alpha');
    ensure(!find('.wv-preview'),'Draft must not imply approval');
    await click('.wv-reading button','还原本条');
    ensure(!find('.wv-summary','未提交'),'Discard did not clear the draft');
    return;
  }
  if(stage==='sharePanel'){
    await click('.wiki-view-tabs button','知识条目');
    await click('button[aria-label="更多操作"]');
    await click('.wk-pop button','共享管理');
    const dialog=await get('dialog.wiki-share-drawer[open]');
    await get('.wiki-share-drawer [aria-label="共享范围"]');
    ensure(dialog.contains(document.activeElement),'Share panel did not receive keyboard focus');
    const body=await get('.wiki-share-body');
    ensure(body.scrollWidth <= body.clientWidth+1,'Share panel overflow');
    body.scrollTop=body.scrollHeight;
    const close=await get('.wiki-share-drawer [aria-label="关闭共享面板"]');
    ensure(close.getBoundingClientRect().top >= 0,'Share controls scrolled out of view');
    body.scrollTop=0;
    return;
  }
  if(stage==='dismissShare'){
    await click('.wiki-share-drawer [aria-label="关闭共享面板"]');
    await wait(()=>!find('dialog.wiki-share-drawer[open]'),'Dismiss sharing without changing access');
    return;
  }
  if(stage==='library'){
    await click('.studio-resource-nav [aria-label^="资料库"]');
    await click('.resource-library-categories button','文献');
    await click('.resource-library-source > button:last-child','证据');
    await get('.we-count, .we-paper','Reading notes');
    await get('.we-paper button','同步证据');
    await click('.studio-resource-nav [aria-label^="资料库"]');
    await click('.resource-library-row','Reading notes');
    const item=await get('.paper-library-preview .ev-pin [aria-label="收藏证据"]');
    item.scrollIntoView({block:'center'});
    item.click();
    await get('.paper-library-preview .ev-pin','已收藏');
    await click('.paper-library-preview .ev-pin button','证据库');
    await get('.we-pinned .we-detail','已收藏');
    return;
  }
  if(stage==='chat'){
    const input=await get('[data-composer] textarea[placeholder]');
    change(input,'请概括样品 Alpha 两次记录的差异。','input');
    await wait(()=>input.closest('form').querySelector('button[type=submit]:enabled'));
    input.closest('form').querySelector('button[type=submit]').click();
    await get('[data-message-result-body]','原表记录了前后读数');
    const keeper=await get('button[aria-label="收藏与整理"]');
    await get('.message-keeper span','收藏与整理');
    const bar=keeper.closest('.message-receipt-actions');
    ensure(bar.scrollWidth<=bar.clientWidth+1,'Answer actions overflow');
    const original=bar.style.width;
    bar.style.width='195px';
    ensure(!find('.message-keeper span')&&keeper.clientWidth>=30&&bar.scrollWidth<=bar.clientWidth+1,
      'Narrow answer actions did not fall back to accessible icon: '+
      [getComputedStyle(keeper.querySelector('span')).display,keeper.clientWidth,bar.scrollWidth,bar.clientWidth]);
    bar.style.width=original;
    await get('.message-keeper span','收藏与整理');
    return;
  }
  if(stage==='chatSource'){
    await click('[data-message-result-body] button.evidence-source-btn','查看来源');
    await get('.evidence-title','Reading notes');
    ensure((await get('.evidence-title')).textContent.trim()==='Reading notes','Internal locator in title');
    await get('.evidence-locator','第 2 页 · 表 1');
    await get('.evidence-quote td','24');
    return;
  }
  if(stage==='chatImage'){
    const first=await get('.evidence-tabs [aria-selected=true]','原文');
    first.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));
    await get('.evidence-tabs [aria-selected=true]','图片');
    const image=await get('.evidence-image-button img');
    await image.decode();
    image.click();
    await get('[aria-label="图片大图预览"] img');
    window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
    ensure(!find('[aria-label="图片大图预览"]')&&find('.evidence-title'),'Closing the image closed the citation');
    return;
  }
  if(stage==='chatGraph'){
    await click('.evidence-tabs button','关联');
    await get('.evidence-tab-content','个节点');
    return;
  }
  if(stage==='switchTask'){
    const session=await get('.session-row[aria-current=true]');
    const id=session.dataset.sessionId;
    await click('button','新建任务');
    await click('.task-workdir-row input[name=workdir]');
    await click('button','创建任务');
    await wait(()=>find('.session-row[aria-current=true]')?.dataset.sessionId!==id && find('.session-row[aria-current=true]'));
    ensure(!find('.evidence-title')&&!find('.companion-tab button','来源证据'),'A citation leaked into the next task');
    await click('.session-row[data-session-id="'+id+'"]');
    await get('.evidence-title','Reading notes');
    await get('.evidence-tabs [aria-selected=true]','关联');
    await get('[data-message-result-body]','原表记录了前后读数');
    return;
  }
  if(stage==='collect'){
    await click('button[aria-label="收藏与整理"]');
    await get('.ak-source','示例资料 1');
    ensure(document.querySelectorAll('.ak-source').length===2,'Duplicate citations were not merged');
    await get('.ak-source td','24');
    await click('.ak-main','收藏到证据库 · 2');
    await get('.ak-sheet [role=status]','已收藏 2 条');
    return;
  }
  if(stage==='compose'){
    await click('.ak-mode','整理到 Wiki');
    await click('.ak-page','阅读记录');
    const note=await get('.ak-sheet textarea');
    ensure(!note.value.includes('[evidence:'),'Raw receipt in note');
    change(note,'两次原始读数存在差异。','input');
    await click('.ak-source input[type=checkbox]:enabled');
    ensure((await get('.ak-source select')).value==='context_only','Default must not assert support');
    await click('.ak-source button','展开原文');
    await get('.ak-quote[data-expanded=true]','归档末记。');
    await click('.ak-source button','收起原文');
    ensure(note.value==='两次原始读数存在差异。'&&!!find('.ak-source select'),'Source inspection lost work');
    await click('.ak-mode','收藏原文');
    await get('.ak-main','查看证据');
    await click('.ak-mode','整理到 Wiki');
    ensure((await get('.ak-source select')).value==='context_only','Switching modes lost a source');
    await click('button[aria-label="关闭收藏与整理"]');
    await get('.feedback-dialog[open]','放弃结论修改');
    await click('.feedback-dialog[open] button','取消');
    ensure((await get('.ak-sheet textarea')).value==='两次原始读数存在差异。','Accidental close lost edits');
    return;
  }
  if(stage==='stage'){
    await click('.ak-main','提交 Wiki 审核');
    await wait(()=>!find('.ak-sheet'));
    const claim=await get('.wr-claim','两次原始读数存在差异。');
    await get('.wr-claim-label','聊天整理 · 背景引用');
    ensure(!find('.paper-wiki-workspace','无摘要'),'Identical summaries should not take up space');
    ensure(!claim.querySelector('input').checked,'Chat addition was pre-approved');
    ensure(!claim.querySelector('.wr-expand'),'Short statement offered expansion');
    ensure(!find('.wr-index')&&!find('.wr-jump'),'Single answer should not have a directory');
    await firstScreen('.wr-claim','.paper-wiki-workspace',.34);
    return;
  }
  if(stage==='accept'){
    await click('.wr-claim-actions button','查看来源');
    await get('.wiki-source-pane','Alpha');
    await click('.wiki-source-pane button','关闭证据');
    const row=await get('.wr-claim','两次原始读数存在差异。');
    row.querySelector('input').click();
    await get('.wr-footer','已选 1 项');
    await click('.wr-footer button','批准所选');
    await get('.feedback-dialog[open]','1 条结论变更');
    await click('.feedback-dialog[open] .feedback-primary');
    await wait(()=>!row.isConnected);
    await click('.wiki-view-tabs button','知识条目');
    await click('.wk-result','阅读记录');
    await get('.wk-article-content','两次原始读数存在差异。');
    await click('[data-wiki-section="补充资料"] button[aria-label="查看来源"]');
    await get('.wiki-source-pane td','24');
    await get('.wiki-source-pane td','36');
    ensure(!find('.wiki-source-pane','示例资料 1'),'Unselected source leaked into the new claim');
    await click('.wiki-source-pane button','关闭证据');
    return;
  }
  if(stage==='notes'){
    await click('.wiki-reading-page button','工具');
    await click('.wk-pop button','添加笔记');
    const editor=await get('.wiki-notes-modal .cm-content');
    editor.focus();
    document.execCommand('insertText',false,'独立笔记 901');
    await get('.wiki-notes-modal','草稿已自动保存');
    await click('.wiki-notes-modal button','关闭编辑');
    await click('.feedback-dialog[open] button','取消');
    await click('.wiki-notes-modal button','保存草稿并关闭');
    await wait(()=>!find('.wiki-notes-modal'));
    ensure(!find('#wiki-personal-notes'),'A draft was published');
    await click('.wiki-reading-page button','工具');
    await click('.wk-pop button','添加笔记');
    await get('.wiki-notes-modal .cm-content','独立笔记 901');
    await click('.wiki-notes-editor-actions button','保存笔记');
    await get('#wiki-personal-notes[open]','独立笔记 901');
    await get('.wk-article-content','两次原始读数存在差异。');
    return;
  }
  if(stage==='archive'){
    await click('.wiki-reading-page button','工具');
    await click('.wk-pop button','归档');
    await get('.wk-notice','可以随时恢复');
    if(find('.wiki-reading-page button','返回搜索结果'))await click('.wiki-reading-page button','返回搜索结果');
    const select=await get('select[aria-label="页面状态筛选"]');
    change(select,'archived');
    await wait(()=>find('.wk-result','阅读记录')?.textContent.includes('已归档'));
    await click('.wk-result','阅读记录');
    await get('.wiki-article-kind','已归档');
    await click('.wiki-reading-page button','工具');
    await click('.wk-pop button','恢复');
    await get('.wk-notice','页面已恢复');
    if(find('.wiki-reading-page button','返回搜索结果'))await click('.wiki-reading-page button','返回搜索结果');
    change(await get('select[aria-label="页面状态筛选"]'),'active');
    await wait(()=>find('.wk-result','阅读记录')&&!find('.wk-result','阅读记录').textContent.includes('已归档'));
    await click('.wk-result','阅读记录');
    await get('.wk-article-content','两次原始读数存在差异。');
    await click('#wiki-personal-notes summary');
    await get('#wiki-personal-notes[open]','独立笔记 901');
    return;
  }
  if(stage==='noSource'){
    window.dispatchEvent(new CustomEvent('tcode-save-to-wiki',{detail:{text:'待整理的观察。'}}));
    await get('.ak-mode[aria-pressed=true]','整理到 Wiki');
    await click('.ak-page','阅读记录');
    await get('.ak-body','我的收藏');
    const submit=await get('.ak-main','提交 Wiki 审核');
    ensure(submit.disabled,'Uncited answers may not be submitted');
    await get('.ak-source','Reading notes');
    await click('.ak-link','从文件选取原文');
    const picker=await get('input[type=file][accept*=".csv"][accept*=".xlsx"]');
    const files=new DataTransfer();
    files.items.add(new File(['Name,Mass\nSampleA,50\nSampleB,80\n'],'weights.csv',{type:'text/csv'}));
    picker.files=files.files;picker.dispatchEvent(new Event('change',{bubbles:true}));
    await get('dialog details button','SampleB');
    ensure(find('dialog button','提交审核')?.disabled,'Multi-row file silently selected a row');
    await click('dialog details button','SampleB');
    await get('dialog button','请 Agent 起草');
    ensure((await get('#wiki-file-claim')).value==='待整理的观察。','An explicit selection replaced user text');
    await click('dialog button[aria-label="关闭资料文件"]');
    await click('.ak-source input:enabled');
    ensure(!submit.disabled,'A saved, locatable source can be attached');
    await click('button[aria-label="关闭收藏与整理"]');
    return;
  }
  if(stage==='discover'){
    // The empty state can render from cache before opening the tab finishes
    // loading jobs. Finish this read before seeding the notification fixture.
    const opened=performance.now();
    await click('.wiki-view-tabs button','待审核');
    await wait(()=>performance.getEntriesByType('resource').some(entry=>
      entry.startTime>=opened && new URL(entry.name).pathname==='/api/paper-wiki/jobs' &&
      entry.responseStatus===200),'Review tab did not load jobs');
    await get('.wr-empty','暂无待审核修改');
    return;
  }
  if(stage==='running'){
    const signal = workspace => window.dispatchEvent(new CustomEvent('tcode-wiki-progress',{detail:{workspace}}));
    signal('not-this-workspace');
    await new Promise(r=>setTimeout(r,250));
    ensure(!find('.wk-job'),'Cross-workspace notification revealed a job');
    signal(workspaceId);
    await get('.wk-job','校对资料中');
    await get('.wr-empty','完成后会自动显示');
    return;
  }
  if(stage==='failedJob'){
    await get('.wk-job','任务中断');
    await get('.wk-job button','重新抽取');
    ensure(!find('.wk-job button','取消抽取'),'A terminal job is still cancellable');
    return;
  }
  if(stage==='pending'){
    await click('.wiki-view-tabs button','知识条目');
    await get('.wiki-reading-page button','返回搜索结果');
    window.dispatchEvent(new CustomEvent('tcode-wiki-progress',{detail:{workspace:workspaceId,settled:true}}));
    await click('.wiki-article-contents button','1 条待审核资料');
    await get('.wr-claim','单独定位的变更');
    await get('.wr-article','阅读记录');
    await get('.wr-jump','17');
    const excerpt = await get('.wr-statement','单独定位的变更');
    await get('.wr-expand','展开全文');
    const short = excerpt.clientHeight;
    ensure(short < excerpt.scrollHeight,'Expansion control offered for an untruncated statement');
    await click('.wr-expand','展开全文');
    await wait(()=>excerpt.clientHeight>short && excerpt.clientHeight===excerpt.scrollHeight);
    await click('.wr-expand','收起');
    await wait(()=>excerpt.clientHeight===short);
    return;
  }
  if(stage==='paperOnly'){
    await click('.wr-back');
    await click('.wiki-inbox aside button','仅书目信息示例');
    await get('.wr-paper-only','没有提取到可审核的结论');
    ensure(!find('.wr-tools')&&!find('.wr-jump')&&!find('.wr-links'),'Empty article offered irrelevant review actions');
    const retry=await get('.wr-paper-only button','重新抽取');
    ensure(!retry.disabled,'Retry is unavailable');
    await click('.wr-paper-only button','查看原文 PDF');
    await get('.wiki-pdf-preview iframe');
    await click('.wiki-source-close','关闭预览');
    return;
  }
  if(stage==='queueRollover'){
    const detail = await get('.wr-paper-only');
    window.dispatchEvent(new CustomEvent('tcode-wiki-progress',{detail:{workspace:workspaceId,settled:true}}));
    await get('.wiki-view-tabs button','待审核 100+');
    ensure(find('.wr-paper-only')===detail,'Refreshing the first batch closed a previously loaded older proposal');
    await click('.wr-back');
    await click('.wiki-inbox aside button','加载更早的提案');
    await get('.wiki-view-tabs button','待审核 103');
    return;
  }
  if(stage==='reviewQueue'){
    await click('.wiki-view-tabs button','实体类型');
    await get('.wk-types');
    await click('.wiki-view-tabs button','待审核');
    await click('.wr-queue-head button','刷新');
    await get('.wr-source-main','目录索引');
    await get('.wr-source-main','2 批已合并');
    await get('.wr-source-main','1 处分歧');
    ensure([...document.querySelectorAll('.wr-source-main')].filter(e=>e.textContent.includes('资料目录')).length===1,'More than one card per source');
    return;
  }
  if(stage==='reviewBatchConfirm'){
    const boxes=[...document.querySelectorAll('.wr-source-row input')].filter(e=>e.getClientRects().length);
    boxes.slice(0,2).forEach(box=>box.click());
    const action=await get('.wr-queue-head button','Agent 审核');
    action.click();
    const dialog=await get('.feedback-dialog[open]','2 份提案');
    ensure(action.dataset.hint.includes(dialog.innerText.match(/\d+ 条结论/)[0]),'Hint disagrees with confirmation');
    await click('.feedback-dialog[open] button','取消');
    await click('.wr-queue-head button','清空');
    return;
  }
  if(stage==='reviewConfirm'){
    await click('.wr-source-main','馆藏清单');
    await click('.wr-tools .wr-agent','Agent 审核并入库');
    const dialog=await get('.feedback-dialog[open]','13 条结论');
    ensure(dialog.textContent.includes('逐条写入 Wiki') && dialog.textContent.includes('整批撤销') && dialog.textContent.includes('模型额度'),'Missing review warning');
    ensure(document.activeElement?.textContent==='取消','Review confirmation should focus Cancel');
    return;
  }
  if(stage==='reviewCancel'){
    await wait(()=>!find('.feedback-dialog[open]'));
    ensure(!find('.wr-live'),'Dismissing the confirmation started the review');
    await click('.wr-tools .wr-agent','Agent 审核并入库');
    await click('.feedback-dialog[open] button','取消');
    return;
  }
  if(stage==='reviewBusy'){
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','仅审核，不入库');
    await click('.feedback-dialog[open] .feedback-primary','开始审核');
    await get('.wr-live','剩余 13 条');
    await get('.wr-live','第 1/2 批');
    ensure(!find('.wr-claim-label [data-risk]')&&!find('.wr-tools .wr-agent'),'Showed a premature result or duplicate start');
    await wait(()=>find('.wr-live-clock')?.textContent!=='0:00');
    ensure(find('.wr-live progress')?.value===0,'Progress moved without a response');
    await click('.wr-claim input');
    return;
  }
  if(stage==='reviewPartial'){
    await get('.wr-live','剩余 3 条');
    await get('.wr-live','第 2/2 批');
    await get('.wr-risks button','未审核 3');
    await get('.wr-risks button','需要确认 10');
    await get('.wr-claim-label [data-risk=medium]');
    const progress=await get('.wr-live progress');
    ensure(progress.value===10 && progress.max===13,'Wrong live progress');
    ensure(!find('.wr-approve-low') && find('.wr-claim input:checked'),'Lost user selection or allowed early publication');
    await firstScreen('.wr-claim','.wiki-inbox main',.48);
    return;
  }
  if(stage==='reviewStop'){
    await click('.wr-live button','停止');
    await get('.wr-outcome','已停止');
    await get('.wr-tools .wr-agent','Agent 审核并入库');
    await get('.wr-risks button','未审核 3');
    ensure(find('.wr-claim input:checked'),'Stopping lost user selection');
    return;
  }
  if(stage==='reviewOffline'){
    await get('.wr-live','进度同步中断');
    ensure(find('.wr-live','剩余 3 条') && find('.wr-claim input:checked'),'Lost live state while offline');
    return;
  }
  if(stage==='reviewReconnected'){
    await get('.wr-live','等待模型');
    ensure(find('.wr-live','剩余 3 条') && find('.wr-claim input:checked'),'Reconnected to the wrong review');
    return;
  }
  if(stage==='reviewNarrow'){
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone=dark]');
    const live=await get('.wr-live','剩余 3 条');
    const pane=live.closest('.paper-wiki-workspace');
    pane.style.maxWidth='375px';
    document.documentElement.dataset.reduceMotion='true';
    await wait(()=>live.clientWidth>0 && live.clientWidth<=375);
    ensure(live.scrollWidth<=live.clientWidth+1,'Progress overflow in narrow sidebar');
    ensure(find('.wr-live button').getBoundingClientRect().right<=live.getBoundingClientRect().right,'Stop clipped');
    await firstScreen('.wr-claim','.wiki-inbox main',.5);
    return;
  }
  if(stage==='reviewRestore'){
    (await get('.wr-live')).closest('.paper-wiki-workspace').style.removeProperty('max-width');
    delete document.documentElement.dataset.reduceMotion;
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone=light]');
    return;
  }
  if(stage==='reviewResume'){
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','仅审核剩余项');
    await get('.feedback-dialog[open]','剩余 3 条');
    await click('.feedback-dialog[open] .feedback-primary','开始审核');
    await get('.wr-live','剩余 3 条');
    await get('.wr-live','第 1/1 批');
    await click('.wr-back');
    await get('.wr-source-main','剩余 3 条');
    await click('.wr-source-main','馆藏清单');
    await get('.wr-live','剩余 3 条');
    await click('.wr-risks button','未审核 3');
    await wait(()=>document.querySelectorAll('.wr-claim').length===3);
    return;
  }
  if(stage==='reviewDone'){
    await get('.wr-outcome','已审核 · 尚未入库');
    await get('.wr-claim-label [data-risk=medium]');
    ensure(!find('.wr-live')&&!find('.wr-risks button','未审核'),'Last batch was not reconciled');
    ensure(document.querySelectorAll('.wr-claim input:checked').length===1,'Reloaded draft selection changed');
    ensure(!find('.wr-approve-low'),'A numerical claim should not be promoted automatically');
    return;
  }
  if(stage==='reviewScope'){
    for(const [option,scope] of [['审核当前条目','当前条目 13 条'],['重新审核全部','重新审核全部 13 条']]){
      await click('.wr-heading button[aria-label="更多审核操作"]');
      await click('.wk-pop button',option);
      await get('.feedback-dialog[open]',scope);
      await click('.feedback-dialog[open] button','取消');
    }
    ensure(!find('.wr-live'),'A cancelled re-review started');
    return;
  }
  if(stage==='reviewAutoWarning'){
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','审核设置');
    change(await get('.wr-panel select[aria-label="审核模式"]'),'auto');
    await click('.wr-panel label','方法');
    await click('.wr-panel button','保存设置');
    await click('.feedback-dialog[open] .feedback-primary');
    await wait(()=>!find('.feedback-dialog[open]') && find('.wr-panel button:enabled','保存设置'));
    await click('.wr-panel button[aria-label="关闭审核选项"]');
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','审核并批准低风险新条目');
    await get('.feedback-dialog[open][data-tone=danger]','直接写入 Wiki');
    return;
  }
  if(stage==='reviewAutoCancel'){
    await click('.feedback-dialog[open] button','取消');
    await get('.wr-outcome','尚未入库');
    ensure(!find('.wr-live'),'Auto approval started after cancellation');
    return;
  }
  if(stage==='reviewDelegate'){
    await click('.wr-tools .wr-agent','Agent 审核并入库');
    await get('.feedback-dialog[open]','13 条结论');
    await click('.feedback-dialog[open] .feedback-primary','开始审核并入库');
    await get('.wr-automatic','Agent 会继续处理');
    ensure(!find('.wr-risks') && !find('.wr-footer') && !find('.wr-extra') && !find('.wr-claim input'),
      'Manual approval controls compete with an active delegated review');
    await get('.wr-receipt','已入库 13 条');
    await get('.wr-receipt','未采纳 0 条');
    await wait(()=>!find('.wr-source-main','馆藏清单'),'Completed proposal left on queue');
    return;
  }
  if(stage==='reviewHeld'){
    await click('.wr-receipt button','撤销本次');
    await get('.feedback-dialog[open][data-tone=danger]','撤销本次入库');
    ensure(document.activeElement?.textContent==='取消','Undo needs an explicit confirmation');
    await click('.feedback-dialog[open] .feedback-primary');
    await wait(()=>!find('.wr-receipt'));
    await click('.wr-source-main','档案附录');
    await click('.wr-tools .wr-agent','Agent 审核并入库');
    await click('.feedback-dialog[open] .feedback-primary','开始审核并入库');
    await get('.wr-receipt','未采纳 11 条');
    await get('.wr-receipt','已入库 1 条');
    ensure(!find('.wk-notice','已撤销'),'A previous undo notice survived the next review');
    await click('.wr-receipt button','查看详情');
    await get('.wr-held summary','档案附录');
    ensure(!document.querySelector('.wr-held article'),'Collapsed records rendered all statements');
    await click('.wr-held summary','档案附录');
    await get('.wr-held article small','版本信息未核实');
    ensure(document.querySelectorAll('.wr-held article').length===10,'Too many held statements on one page');
    await click('.wr-held [aria-label="未采纳结论下一页"]');
    await get('.wr-held article','第 12 份');
    ensure(document.querySelectorAll('.wr-held article').length===1,'Last held page has wrong count');
    return;
  }
  if(stage==='reviewHeldSource'){
    await click('.wr-held article button','查看来源');
    await get('.wiki-source-pane','第 12 份');
    return;
  }
  if(stage==='reviewIgnore'){
    await click('.wiki-source-pane button','关闭证据');
    await get('.wr-held article','第 12 份');
    await click('.wr-held article button','忽略');
    await get('.wr-receipt','未采纳 10 条');
    await get('.wr-held-filters','已忽略 1');
    await wait(()=>document.querySelectorAll('.wr-held article').length===10);
    const list=await get('.wr-queue-list');
    list.scrollTop=list.scrollHeight;
    ensure(list.scrollTop>100,'Expected a long unaccepted list');
    await click('.wr-held article:last-of-type button','忽略');
    await get('.wr-held-filters','已忽略 2');
    const undo=await get('.wr-decision button','撤销');
    const box=undo.getBoundingClientRect();
    ensure(list.scrollTop>100 && document.elementFromPoint(box.x+box.width/2,box.y+box.height/2)===undo,
      'Undo inaccessible after ignoring a record near the bottom of a long list');
    undo.click();
    await get('.wr-held-filters','已忽略 1');
    await get('.wr-receipt','未采纳 10 条');
    list.scrollTop=0;
    await click('.wr-receipt .wk-trigger');
    await click('.wr-receipt .wk-pop button','清空未采纳');
    await get('.feedback-dialog[open]','10 条');
    await click('.feedback-dialog[open] button','取消');
    return;
  }
  if(stage==='reviewClear'){
    await click('.wr-receipt .wk-trigger');
    await click('.wr-receipt .wk-pop button','清空未采纳');
    await click('.feedback-dialog[open] .feedback-primary');
    await get('.wr-receipt','未采纳 0 条');
    ensure(!find('.wr-receipt .wr-retry')&&!find('.wr-held'),'Clear left an active list or paid action');
    return;
  }
  if(stage==='reviewRestoreHeld'){
    await click('.wr-decision button','撤销');
    await get('.wr-receipt','未采纳 10 条');
    await click('.wr-receipt button','查看详情');
    await click('.wr-held-filters button','已忽略 1');
    await click('.wr-held summary','档案附录');
    await get('.wr-held article','第 12 份');
    await click('.wr-held article button','恢复');
    await get('.wr-receipt','未采纳 11 条');
    await click('.wr-held-filters button','未采纳 11');
    change(await get('.wr-held input[type=search]'),'第 12 份','input');
    await get('.wr-held article','第 12 份');
    ensure(document.querySelectorAll('.wr-held article').length===1,'Search should narrow to one claim');
    await click('.wr-held article button','修正并入库');
    const field=await get('.wr-correction textarea');
    ensure(field.value.includes('第 12 份'),'Editor lost the selected statement');
    change(field,'已核对：第 12 份已编入索引。','input');
    const pane=field.closest('.paper-wiki-workspace');
    pane.style.maxWidth='375px';
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone=dark]');
    await wait(()=>pane.clientWidth<=375);
    const list=await get('.wr-queue-list');
    ensure(list.scrollWidth<=list.clientWidth+2,'Held editor overflow in narrow sidebar');
    const box=list.getBoundingClientRect();
    for(const control of list.querySelectorAll('.wr-correction button,.wr-correction textarea,.wr-receipt button')) {
      const r=control.getBoundingClientRect();
      if(r.width)ensure(r.right<=box.right+1&&r.left>=box.left-1,'Clipped review control');
    }
    return;
  }
  if(stage==='reviewAdopt'){
    (await get('.wr-held')).closest('.paper-wiki-workspace').style.removeProperty('max-width');
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone=light]');
    await click('.wr-correction .wk-primary','确认入库');
    await get('.wr-decision','已入库 1 条');
    await get('.wr-receipt','未采纳 10 条');
    ensure(find('.wr-held input[type=search]')?.value==='第 12 份','Manual acceptance reset the search field');
    await click('.wr-decision button','撤销');
    await click('.feedback-dialog[open] .feedback-primary');
    await get('.wr-receipt','未采纳 11 条');
    return;
  }
  if(stage==='reviewRetry'){
    await click('.wr-receipt .wr-retry');
    await get('.feedback-dialog[open]','11 条');
    await get('.feedback-dialog[open]','模型额度');
    await click('.feedback-dialog[open] button','取消');
    await click('.wr-receipt .wr-retry');
    await click('.feedback-dialog[open] .feedback-primary');
    await get('.wr-live');
    await get('.wr-receipt','复核 · 已入库 1 条');
    await get('.wr-receipt','未采纳 10 条');
    return;
  }
  if(stage==='reviewBackground'){
    await click('.wr-receipt .wk-trigger');
    await click('.wr-receipt .wk-pop button','撤销本次入库');
    await click('.feedback-dialog[open] .feedback-primary');
    await get('.wr-receipt','未采纳 11 条');
    change(await get('.wr-queue-head input[type=search]'),'目录索引','input');
    ensure(!find('.wr-source-row input') && !find('.wr-queue-head button','全选本页'),'Single result needs no checkbox');
    await click('.wr-queue-head button','Agent 审核');
    await get('.feedback-dialog[open]','不会自动入库');
    await click('.feedback-dialog[open] .feedback-primary','开始审核');
    await get('.wr-background','模型基础知识');
    ensure(!find('.wr-claim input:checked'),'Model note was preselected');
    await get('.wr-outcome','已审核');
    await get('.wr-claim-label','需要确认');
    ensure(document.querySelectorAll('.wr-claim-label [data-risk=medium]').length===2,'Not all notes reviewed');
    ensure(!find('.wr-jump')&&!find('.wr-risks')&&!find('.wr-links')&&!find('.wk-job'),'Unrelated controls in a single-page review');
    ensure(!find('.wr-claim','模型基础知识'),'Repeated background disclaimer');
    await firstScreen('.wr-claim','.wiki-inbox main',.41);
    await click('.wr-page-choice input');
    ensure(document.querySelectorAll('.wr-claim input:checked').length===2,'Bulk selection failed');
    await get('.wr-footer','已选 2 项');
    await click('.wr-page-choice input');
    ensure(!find('.wr-claim input:checked'),'Bulk selection was not cleared');
    ensure(!find('.wr-claim','缺少可读取的有效原文证据')&&!find('.wr-approve-low'),'False missing citations or low-risk bypass');
    return;
  }
  if(stage==='reviewDark'){
    ensure(!find('section[aria-label="审核选项"]'),'Settings should stay closed until requested');
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','审核设置');
    await get('.wr-panel select[aria-label="审核模式"]');
    await click('.wr-panel button[aria-label="关闭审核选项"]');
    ensure(!find('section[aria-label="审核选项"]'),'Settings did not close');
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone=dark]');
    await firstScreen('.wr-claim','.wiki-inbox main',.41);
    return;
  }
  if(stage==='reviewChoose'){
    await click('button[aria-label="深色模式"]');
    await get('.studio-shell[data-tone=light]');
    await click('.wr-back');
    change(await get('.wr-queue-head input[type=search]'),'','input');
    await click('.wr-source-main','版本对比');
    await click('.wr-differences summary');
    ensure(!find('.wr-paging button') && !find('.wr-compare-actions button','其余保留当前版本'),'Redundant controls for single conflict');
    await get('.wr-version','补充登记');
    await click('.wr-version:nth-of-type(2) input');
    return;
  }
  if(stage==='reviewIdentity'){
    await click('.wr-compare-actions button','保存选择');
    await wait(()=>!find('.wr-differences')&&find('.wr-claim','补充登记'));
    await click('.wr-back');
    await click('.wr-source-main','资料目录');
    await get('.wr-identity','别名重合');
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','仅审核，不入库');
    await click('.feedback-dialog[open] .feedback-primary','开始审核');
    await get('.wr-outcome','已审核');
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','仅修订待审稿');
    await get('.feedback-dialog[open]','可能修改待审稿');
    await click('.feedback-dialog[open] .feedback-primary','开始处理');
    await get('.wr-assessment','目录别名一致');
    await click('.wr-identity button','查看已有条目');
    await get('.wr-identity-preview','正式内容保持不变');
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await get('.wr-approve-low','批准低风险项 · 1');
    return;
  }
  if(stage==='reviewLow'){
    await click('.wr-approve-low');
    await click('.feedback-dialog[open] .feedback-primary');
    await wait(()=>find('.wr-identity') && !find('.wr-approve-low'));
    await click('.wr-identity .wr-merge','合并到已有条目');
    await get('.wr-review-title','目录索引');
    await get('.wr-claim','资料目录可用于检索条目');
    ensure(!find('.wr-identity'),'Duplicate warning survived a merge');
    return;
  }
  if(stage==='reviewManual'){
    await click('.wr-heading button[aria-label="更多审核操作"]');
    await click('.wk-pop button','审核设置');
    change(await get('.wr-panel select[aria-label="审核模式"]'),'manual');
    await click('.wr-panel button','保存设置');
    await get('.wr-tools','人工审核');
    await click('.wr-back');
    await click('.wr-queue-head button','刷新');
    await get('.wr-source-main','版本对比');
    ensure(!find('.wr-source-row input')&&!find('.wr-queue-head .wr-agent'),'Manual queue offered a model action');
    await click('.wr-source-main','版本对比');
    await get('.wr-tools','人工审核');
    ensure(!find('.wr-tools .wr-agent'),'Agent controls visible in manual mode');
    return;
  }
  if(stage==='citation'){
    await click('button','新建任务');
    const radio=await get('.task-workdir-row input[name=workdir]');
    ensure(document.querySelectorAll('.task-workdir-row').length===1,'Unexpected fixture workspaces');
    radio.click();
    await click('button','创建任务');
    await wait(()=>!find('#new-task-heading') && find('.studio-breadcrumb')?.textContent?.trim());
    window.dispatchEvent(new CustomEvent('tcode-open-citation',{detail:{ref:{kind:'evidence',id:'note:1'}}}));
    await get('.evidence-title','示例资料 1');
    await click('.evidence-paper-actions .ev-pin button','收藏');
    await get('.evidence-paper-actions .ev-pin button','已收藏');
    await click('.evidence-paper-actions .ev-pin button','证据库');
    await get('.we-pinned','示例资料 1');
    await firstScreen('.we-filters input','.we-center',.3);
    await click('.we-pinned .we-link','查看完整来源');
    await get('.wk-source-header','证据详情');
    await click('.we-pinned .we-link','收起定位');
    ensure(!find('.wiki-source-pane'),'A dismissed record left a stale source on screen');
    await click('.companion-tabs button','来源证据');
    await click('.evidence-paper-actions .ev-pin button','证据库');
    await get('.we-pinned','示例资料 1');
    await click('.we-pinned .ev-pin button','已收藏');
    await get('.we-pinned .ev-pin button[aria-label="收藏证据"]');
    return;
  }
  if (stage==='repair') {
    await click('.wiki-source-close','关闭证据');
    await click('.wv-crumb button','返回证据库');
    await click('.we-modes button','检查 Wiki');
    await get('.we-issue','引用缺失');
    await click('.we-batch input[type=checkbox]');
    await click('.we-batch button','修复（3）');
    await click('.feedback-dialog[open] .feedback-primary','开始修复');
    await get('.we-status','已完整恢复 3 / 3');
    await click('.we-issue-filter select');
    change(await get('.we-issue-filter select'),'actionable');
    await get('.we-count','0 项错误');
    ensure(!find('.we-issue','引用缺失'),'Diagnostic still shows missing link');
  }
}

app.on('browser-window-created',(_,win)=>win.webContents.on('did-finish-load',async()=>{
  const wc=win.webContents;
  if(started||!wc.getURL().endsWith('/desktop.html'))return;
  started=true;
  let closing=false;
  wc.on('console-message',e=>{
    if(e.level==='error' && !e.message.includes('Failed to sync scheduled task results'))
      console.error(closing?'renderer during shutdown:':'renderer:',String(e.message).slice(0,360));
  });
  const run=(fn,...args)=>wc.executeJavaScript('('+fn+')( ...'+JSON.stringify(args)+')');
  const key=keyCode=>{
    wc.sendInputEvent({type:'keyDown',keyCode});
    wc.sendInputEvent({type:'keyUp',keyCode});
  };
  // Exercise the shell's real pointer/focus listeners, including the edge of a narrow pane.
  const hint=async(name,selector,words,keyboard=false)=>{
    const point=await run(selector=>{
      const el=[...document.querySelectorAll(selector)].find(node=>node.getClientRects().length);
      if(!el)throw Error('Missing hint trigger: '+selector);
      el.scrollIntoView({block:'nearest',behavior:'instant'});
      const rect=el.getBoundingClientRect();
      return {x:Math.round(rect.x+rect.width/2),y:Math.round(rect.y+rect.height/2)};
    },selector);
    if(keyboard){
      // An isolated Electron instance may be behind the daily Desktop. Tab
      // changes activeElement there without firing focusin until it is active.
      if(!await run(()=>document.hasFocus())){
        wc.debugger.attach('1.3');
        await wc.debugger.sendCommand('Emulation.setFocusEmulationEnabled',{enabled:true});
      }
      await run(()=>{
        if(!document.hasFocus())throw Error('No window focus for the keyboard test');
        document.querySelector('.wr-heading .wr-back').focus({preventScroll:true});
      });
      key('Tab');
    }else wc.sendInputEvent({type:'mouseMove',...point});
    await run(async(selector,words,keyboard)=>{
      const tip=document.querySelector('.workbench-hint');
      for(let i=0;i<40&&(!tip||tip.hidden||!tip.textContent.includes(words));i++) await new Promise(r=>setTimeout(r,50));
      const el=document.querySelector(selector+(keyboard?':focus-visible':':hover'));
      if(!el||!tip||tip.hidden||el.getAttribute('aria-describedby')!==tip.id||!tip.textContent.includes(words))
        throw Error('Missing hint: '+selector+' / '+(tip?.textContent||'hidden')+' / '+document.activeElement.className);
      const box=tip.getBoundingClientRect();
      if(box.left<0||box.right>innerWidth||box.top<0||box.bottom>innerHeight)throw Error('Hint clipped');
      if(keyboard&&parseFloat(getComputedStyle(el).outlineWidth)<2)throw Error('Missing keyboard outline');
    },selector,words,keyboard);
    await capture(name);
    if(!keyboard&&selector==='.wr-tools .wr-agent'){
      await run(async selector=>{
        const el=document.querySelector(selector);
        const root=document.documentElement, previous=root.dataset.reduceMotion;
        try {
          root.dataset.reduceMotion='true';
          await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
          if(getComputedStyle(el).transform!=='none')throw Error('Hover lift ignores reduced motion');
        } finally {
          if(previous===undefined)delete root.dataset.reduceMotion;
          else root.dataset.reduceMotion=previous;
        }
      },selector);
    }
    if(keyboard)key('Escape');
    else wc.sendInputEvent({type:'mouseMove',x:3,y:3});
    await run(async()=>{
      for(let i=0;i<15;i++){
        if(document.querySelector('.workbench-hint').hidden)return;
        await new Promise(r=>setTimeout(r,30));
      }
      throw Error('Hint remained visible after dismissal');
    });
    if(keyboard&&wc.debugger.isAttached())wc.debugger.detach();
    console.log('PASS',name);
  };
  const capture=async name=>{
    if(!process.env.TCODE_WIKI_CAPTURE_DIR)return;
    await new Promise(r=>setTimeout(r,250));
    const image = (await wc.capturePage()).resize({width:1080});
    fs.writeFileSync(path.join(process.env.TCODE_WIKI_CAPTURE_DIR,'full-'+name+'.png'),image.toPNG());
  };
  try {
    assert.equal(profile.root,app.getPath('userData'));
    const work=await run(async()=>{
      const w=await fetch('/api/workdirs').then(r=>r.json());
      const id=w.workspace_id || 'default';
      const slot=w.workdirs.find(d=>d.name===id);
      if (slot) return slot.path;
      return (await fetch('/api/workdirs',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({name:id})}).then(r=>r.json())).workdir.path;
    });
    assert(fs.realpathSync(work).startsWith(fs.realpathSync(profile.root)+path.sep));
    const sample = (...args)=>execFileSync(process.env.TCODE_DESKTOP_PYTHON || path.join(root,'.desktop-venv/bin/python'),['-B','-m','scripts.tests.seed_wiki_evidence',profile.root,work,...args],
      {env:profile.environment, cwd:root,timeout:20000});
    sample();
    paperId=await run(async()=>{
      const list=await (await fetch('/api/paper-wiki/evidence-center/list',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({query:'Alpha'})})).json();
      return list.items.find(i=>i.evidence_id.endsWith(':table:table_1_page_2'))?.evidence_id;
    });
    assert(paperId);
    for(const step of ['start','open','save','status','darkSource','restoreSource','collapseSource','pdf','sync','reopen','repair','verify','undo','fromArticle','agent','cache','draft','sharePanel','dismissShare','library','citation']) {
      if(step==='repair')sample('--missing');
      if(step==='agent'){
        assert.equal(calls.length,0,'Opening, saving, checking or committing contacted a model');
        sample('--indirect');
      }
      await run(exercise,step); console.log('PASS',step); await capture(step);
    }
    assert.equal(calls.length,1);
    assert.equal(calls[0].messages.length,2);
    assert(!calls[0].tools?.length);
    const packet=JSON.parse(calls[0].messages[1].content);
    assert.equal(packet.choices[0].title,'Alpha');
    assert.equal(packet.measurements.length,1);
    assert.equal(packet.sources.length,1);
    console.log('PASS one scoped model call, cache replay, no tools');
    chatMode=true;
    await run(exercise,'chat');
    console.log('PASS chat');await capture('chat');
    const n=chatCalls.length;
    assert(n>0);
    for(const step of ['chatSource','chatImage','chatGraph','switchTask','collect','compose','stage','accept','notes','archive','noSource']){
      await run(exercise,step); console.log('PASS',step); await capture(step);
    }
    for(const step of ['discover','running','failedJob','pending','paperOnly','queueRollover']){
      if(step==='running')sample('--running');
      if(step==='failedJob')sample('--failed');
      if(step==='pending')sample('--pending');
      if(step==='queueRollover')sample('--later-proposals');
      await run(exercise,step,path.basename(work));console.log('PASS',step);await capture(step);
    }
    assert.equal(chatCalls.length,n,'Collecting or submitting an answer contacted a model');
    reviewMode=true;
    sample('--source-review');
    holdReview=true;
    for (const step of ['reviewQueue','reviewBatchConfirm','reviewConfirm','reviewCancel','reviewBusy','reviewPartial',
      'reviewOffline','reviewReconnected','reviewNarrow','reviewRestore','reviewStop','reviewResume','reviewDone',
      'reviewScope','reviewAutoWarning','reviewAutoCancel']) {
      if(step==='reviewOffline'){
        wc.session.webRequest.onBeforeRequest({urls:['http://127.0.0.1/*']},(details,done)=>{
          done({cancel:new URL(details.url).pathname==='/api/paper-wiki/jobs'});
        });
      }
      if(step==='reviewReconnected')wc.session.webRequest.onBeforeRequest(null);
      if(step==='reviewCancel')key('Escape');
      if(step==='reviewBusy') assert.equal(reviewCalls.length,0,'Dismissed review used the model');
      if (['reviewPartial','reviewResume','reviewDone'].includes(step)) {
        const request=pendingReviews.shift();
        assert.equal(request?.ids.length,step==='reviewPartial'?10:3,'Unexpected batch size: '+step);
        request.resolve();
      }
      await run(exercise,step);console.log('PASS',step);await capture(step);
      if(step==='reviewQueue')await hint('reviewRowHint','.wr-source-main','打开提案');
      if(step==='reviewPartial')await hint('reviewStopHint','.wr-live button','停止本次任务');
      if(step==='reviewAutoCancel'){
        await hint('reviewHover','.wr-tools .wr-agent','13 条结论，核实后自动入库');
        await hint('reviewKeyboard','.wr-tools .wr-agent','13 条结论，核实后自动入库',true);
      }
    }
    assert.equal(reviewCalls.length,3,'Resumed review should only request remaining claims');
    holdReview=false;
    for(const step of ['reviewDelegate','reviewHeld','reviewHeldSource','reviewIgnore','reviewClear','reviewRestoreHeld',
        'reviewAdopt','reviewRetry','reviewBackground','reviewDark','reviewChoose','reviewIdentity','reviewLow','reviewManual']){
      await run(exercise,step);console.log('PASS',step);await capture(step);
      if(step==='reviewDelegate')await hint('reviewUndoHint','.wr-receipt .wr-undo','归档新增条目');
      if(step==='reviewHeld')await hint('reviewRetryHint','.wr-receipt .wr-retry','只复核这 11 条');
    }
    assert.equal(reviewCalls.length,10,'Unexpected additional review model calls');
    const failed=await run(()=>performance.getEntriesByType('resource')
      .filter(r=>r.name.includes('/paper-wiki/proposals') && r.responseStatus >= 400)
      .map(r=>[new URL(r.name).pathname,r.responseStatus]));
    assert.deepEqual(failed,[],'Unexpected review request errors');
    console.log('PASS proposal request status, review model calls:',reviewCalls.length);
  }catch(e){
    console.error(e,await run(()=>document.body.innerText.slice(-550)),
      await run(()=>performance.getEntriesByType('resource').filter(r=>r.name.includes('/paper-wiki/'))
        .slice(-12).map(r=>[new URL(r.name).pathname, r.responseStatus, Math.round(r.duration)])));
    await capture('failed'); process.exitCode=1;
  }finally{ closing=true; clearTimeout(timeout); model.close(); app.quit(); }
}));
model.listen(0,'127.0.0.1',()=>{
  process.argv.push('--test-instance');
  require('../main.cjs');
});
