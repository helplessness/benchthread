// Full source Desktop acceptance with an empty, offline, isolated profile.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const {app} = require('electron');
const instances = require('../test-instance.cjs');
const create = instances.createTestInstance;
const root = path.resolve(__dirname,'../..');
const calls = [];
let paperId = '', chatMode = false;
const chatCalls = [];
const model = http.createServer(async (req, res)=>{
  if(req.url!=='/v1/chat/completions'){ res.writeHead(404);res.end();return; }
  let raw='';
  for await (const part of req) raw+=part;
  const body=JSON.parse(raw);
  if(chatMode){
    chatCalls.push(body);
    const base={id:'offline-answer',created:1,model:'offline'};
    const message={role:'assistant',content:'样品 Alpha 的两次读数有差异。[evidence:'+paperId+']\n\n原表记录了前后读数。[evidence:'+paperId+'] [evidence:note:1]'};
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
  const config = profile.environment.TCODE_CONFIG_ROOT;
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
const timeout = setTimeout(()=>{ console.error('Timed out'); app.exit(1); }, 90000);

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
  const click = async (s,t) => (await get(s,t)).click();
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
    await get('.we-paper','Reading notes');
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
    await get('.wr-footer','1 条结论变更');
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
    await click('.wk-result','阅读记录');
    await get('.wiki-article-kind','已归档');
    await click('.wiki-reading-page button','工具');
    await click('.wk-pop button','恢复');
    await get('.wk-notice','页面已恢复');
    if(find('.wiki-reading-page button','返回搜索结果'))await click('.wiki-reading-page button','返回搜索结果');
    change(await get('select[aria-label="页面状态筛选"]'),'active');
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
    await click('.wiki-view-tabs button','待审核');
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
    await get('.wr-article','#17');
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
    await get('.wiki-view-tabs button','待审核 100');
    ensure(find('.wr-paper-only')===detail,'Refreshing the first batch closed a previously loaded older proposal');
    await click('.wr-back');
    await click('.wiki-inbox aside button','加载更早的提案');
    await get('.wiki-inbox aside strong','条目提案 · 103');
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
    await click('.evidence-title + .ev-pin button','收藏');
    await get('.evidence-title + .ev-pin button','已收藏');
    await click('.evidence-title + .ev-pin button','证据库');
    await get('.we-pinned','示例资料 1');
    await firstScreen('.we-filters input','.we-center',.3);
    await click('.we-pinned .we-link','查看完整来源');
    await get('.wk-source-header','证据详情');
    await click('.we-pinned .we-link','收起定位');
    ensure(!find('.wiki-source-pane'),'A dismissed record left a stale source on screen');
    await click('.companion-tabs button','来源证据');
    await click('.evidence-title + .ev-pin button','证据库');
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
  wc.on('console-message',e=>{
    if(e.level==='error' && !e.message.includes('Failed to sync scheduled task results'))
      console.error('renderer:',String(e.message).slice(0,360));
  });
  const run=(fn,...args)=>wc.executeJavaScript('('+fn+')( ...'+JSON.stringify(args)+')');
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
  }catch(e){
    console.error(e,await run(()=>document.body.innerText.slice(-550)),
      await run(()=>performance.getEntriesByType('resource').filter(r=>r.name.includes('/paper-wiki/'))
        .slice(-12).map(r=>[new URL(r.name).pathname, r.responseStatus, Math.round(r.duration)])));
    await capture('failed'); process.exitCode=1;
  }finally{ clearTimeout(timeout); model.close(); app.quit(); }
}));
model.listen(0,'127.0.0.1',()=>{
  process.argv.push('--test-instance');
  require('../main.cjs');
});
