// Additional real-window acceptance for workbench-layout-e2e.cjs --sidebars.
// Uses only the disposable workspace and its bootstrap task. No model required.
const assert = require('node:assert/strict');
const { setTimeout: delay } = require('node:timers/promises');

module.exports = async function exerciseSidebars({win,wc,run,until,box,visible,click,capture,web=false,populated=false}) {
  const key = async keyCode => {
    for (const type of ['keyDown','keyUp']) wc.sendInputEvent({type,keyCode});
    await delay(110);
  };
  const field = async (selector, value) => {
    await visible(selector);
    await run((s,v) => {
      const el = [...document.querySelectorAll(s)].find(e=>e.checkVisibility() && e.getClientRects().length);
      el.focus();
      el.value = v;
      el.dispatchEvent(new Event('input', {bubbles:true}));
    },selector,value);
    await delay(80);
  };
  const resize = async (width,height) => {
    win.setMinimumSize(310,280);
    win.setContentSize(width,height);
    await until(() => run(w => innerWidth === w,width),'viewport '+width);
    await delay(300);
  };
  const openFeature = async (group,label) => {
    if (!await box('.studio-rail')) await click('.studio-nav-toggle');
    await click('.studio-rail [aria-label="'+group+'"]');
    const selector = '.studio-feature-row button[aria-label^="'+label+'"]';
    await visible(selector);
    await run(s => document.querySelector(s).scrollIntoView({block:'center'}),selector);
    await click(selector);
    await visible('.companion-tab[data-active=true]',label);
  };
  const noXOverflow = async selector => {
    await visible(selector);
    const overflow = await run(s => [...document.querySelectorAll(s)].filter(el=>el.checkVisibility() &&
      el.getClientRects().length && el.scrollWidth>el.clientWidth+2)
      .map(el=>[el.className,el.clientWidth,el.scrollWidth]), selector);
    assert.deepEqual(overflow,[],'Horizontal clipping in '+selector+' '+JSON.stringify(overflow));
  };
  if (populated) {
    return require('./workbench-populated.cjs')({win,wc,run,until,box,visible,click,capture,key,field,resize,openFeature,noXOverflow});
  }
  if (!web && process.argv.includes('--workflow-drafts')) {
    return require('./workflow-drafts-e2e.cjs')({run,until,visible,click,capture,field,openFeature,noXOverflow});
  }
  const checkTouch = async selector => {
    await visible(selector);
    const small = await run(s=>[...document.querySelectorAll(s)].filter(e=>e.checkVisibility()&&e.getClientRects().length)
      .map(e=>[e.getAttribute('aria-label')||e.className,e.offsetWidth,e.offsetHeight])
      .filter(([,w,h])=>w<44||h<44),selector);
    assert.deepEqual(small,[],'Small touch targets: '+JSON.stringify(small));
  };

  if (web) {
    assert.equal(await box('.computer-use-trigger'),undefined);
    const settings = '.studio-profile button[aria-label="设置"]';
    await click(settings);
    const search = '.settings-nav .settings-search input';
    await field(search,'no-matching-setting-123');
    await visible('.settings-empty');
    await key('Escape');
    await visible('.settings-nav-group button');
    await capture('sidebar-settings');
    await key('Escape');
    await until(async () => !(await box(search)),'settings dismissed');
    console.log('PASS Web settings search, reset and dismissal');
    wc.debugger.attach('1.3');
    try {
      await wc.debugger.sendCommand('Emulation.setTouchEmulationEnabled',{enabled:true,maxTouchPoints:1});
      await wc.debugger.sendCommand('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value:'reduce'}]});
      await resize(375,812);
      assert.ok(await run(()=>matchMedia('(any-pointer:coarse)').matches && matchMedia('(prefers-reduced-motion:reduce)').matches));
      await click('.studio-nav-toggle');
      await visible('.session-row-actions');
      await capture('sidebar-web-navigation');
      await checkTouch('.session-row-actions,.studio-nav-toggle,.studio-pin,.session-search-toggle,.session-workspace-toggle,.studio-right-toggle');
      await noXOverflow('.studio-shell,.studio-explorer,.studio-sessions,.session-list-tools');
      assert.ok(await run(()=>['.studio-resource-nav','.session-list-scroll'].every(s=>getComputedStyle(document.querySelector(s)).overflowY==='visible')));
      assert.equal(await run(()=>getComputedStyle(document.querySelector('.studio-explorer')).animationName),'none');
      await run(()=>document.querySelector('.session-row-actions').scrollIntoView({block:'center'}));
      await delay(180);
      const title = () => run(()=>document.querySelector('.session-row-title').textContent);
      const initial = await title();
      await click('.session-row-actions');
      await until(async()=>(await box('.session-context-menu'))?.inside,'touch menu inside navigation');
      await capture('sidebar-web-session-menu');
      await run(()=>document.querySelector('.studio-explorer').scrollTop=0);
      await until(async()=>!(await box('.session-context-menu')),'menu dismissed when scrolled');
      await run(()=>document.querySelector('.session-row-actions').scrollIntoView({block:'center'}));
      await delay(130);
      await click('.session-row-actions');
      await click('.session-context-menu button','下移');
      await until(async()=>await title()!==initial,'move via touch menu');
      const row = await visible('.session-row-title');
      const scroll = () => run(()=>document.querySelector('.studio-explorer').scrollTop);
      const before = await scroll();
      const pointer = (type,y,held=false) => wc.sendInputEvent({
        type,x:row.x,y,button:'left',clickCount:1,modifiers:held?['leftButtonDown']:[],
      });
      pointer('mouseMove',row.y); pointer('mouseDown',row.y);
      try {
        await visible('.session-row.is-session-dragging');
        pointer('mouseMove',804,true);
        await until(async()=>await scroll()>before+24,'drag auto-scroll in compact navigation');
      } finally {
        pointer('mouseUp',804);
      }
      await until(async()=>await title()===initial,'reorder after dragging');
      await run(()=>document.querySelector('.studio-explorer').scrollTop=0);
      console.log('PASS long mobile list, scroll dismissal, menu reorder and drag autoscroll');
      await openFeature('任务','文件');
      await visible('.file-browser-toolbar');
      await noXOverflow('.studio-shell,.studio-context,.file-browser-toolbar,.companion-tabs');
      await capture('sidebar-web-touch');
      await checkTouch('.file-browser-more summary,.studio-context>header button,.companion-action,.companion-tab-close,.tcode-download-button.is-icon');
      await click('.studio-context>header button');
      await click('.studio-profile summary[aria-label^="当前账号"]');
      await click('.studio-profile button','账号与租户');
      await visible('.tenant-picker');
      await visible('.tenant-layout>main section');
      await capture('sidebar-web-tenants');
      await noXOverflow('.tenant-layout,.tenant-nav,.tenant-layout>main');
      const first = await run(()=>document.querySelector('.tenant-picker').value);
      await click('.tenant-create summary');
      await field('.tenant-create input:first-of-type','sidebar-extra');
      await field('.tenant-create input:last-of-type','测试租户 · 资料整理与审查');
      await click('.tenant-create button','创建租户');
      await visible('.tenant-layout>main h3','测试租户');
      await until(()=>run(()=>!document.querySelector('.tenant-picker').disabled),'new tenant ready');
      await run(id=>{
        const select = document.querySelector('.tenant-picker');
        for (const value of [id,'sidebar-extra',id]) {
          select.value=value;
          select.dispatchEvent(new Event('change',{bubbles:true}));
        }
      },first);
      await visible('.tenant-layout>main','workdirs/'+first+'/');
      await visible('.tenant-layout>main .truncate','sidebar-review@example.invalid');
      await resize(1240,806);
      await visible('.tenant-nav button[aria-current=true]');
      await click('.tenant-nav button','测试租户');
      await visible('.tenant-layout>main h3','测试租户');
      await capture('sidebar-tenants');
      await noXOverflow('.tenant-layout,.tenant-nav,.tenant-layout>main');
      await key('Escape');
      await until(async () => !(await box('.tenant-window')),'tenant dialog dismissed');
      await resize(320,624);
      await click('.studio-nav-toggle');
      await visible('.studio-explorer');
      await capture('sidebar-web-320');
      await noXOverflow('.studio-shell,.studio-topbar,.studio-explorer,.studio-sessions');
      await click(settings);
      await visible('.settings-category-picker');
      await capture('sidebar-web-small');
      await noXOverflow('.settings-category-picker,.studio-shell');
      console.log('PASS Web touch, reduced motion, tenants and compact settings');
    } finally {
      wc.debugger.detach();
    }
    return;
  }
  await click('.session-search-toggle');
  await field('.session-search-morph input','no-matching-task-123');
  await visible('.session-list-scroll','没有匹配的任务');
  assert.equal(await box('.session-list-scroll button','创建第一个任务'),undefined);
  await click('.session-list-scroll button','清除筛选');
  await visible('.session-row');
  assert.ok(await run(()=>document.activeElement.matches('.session-search-toggle')));
  await run(()=>document.querySelector('.session-row-actions').focus());
  await key('Space');
  await visible('.session-context-menu');
  await until(()=>run(()=>document.activeElement.matches('.session-context-menu button:enabled')),'menu keyboard focus');
  await key('End');
  assert.ok(await run(()=>document.activeElement.matches('.session-context-menu .danger')));
  await key('Escape');
  assert.ok(await run(()=>document.activeElement.matches('.session-row-actions')));
  await click('.studio-resource-nav summary');
  await click('.studio-rail [aria-label="研究库"]');
  await visible('.studio-resource-nav details[open] .studio-feature-row','本体知识');
  console.log('PASS search reset, keyboard menu, switching collapsed groups');

  await resize(1080,750);
  await click('.studio-right-toggle');
  await visible('.companion-tab[data-active=true]','协作');
  await run(()=>document.querySelector('.companion-action--add').focus());
  await key('Down');
  await until(()=>run(()=>document.activeElement.matches('.companion-new-menu button')),'focus new-tab actions');
  await key('Escape');
  assert.ok(await run(()=>document.activeElement.matches('.companion-action--add')));
  await click('.companion-tab[data-active=true] .companion-tab-close');
  await until(async()=>!(await box('.studio-context')),'last tab collapsed');
  await click('.studio-right-toggle');
  await visible('.bench-empty-tabs');
  assert.equal(await box('.collaboration-tabs'),undefined);
  await click('.bench-empty-tabs button');
  await visible('.file-browser-toolbar');
  await click('[aria-label="重开标签：协作"]');
  await visible('.companion-tab[data-active=true]','协作');
  console.log('PASS close last tab, empty pane and reopen');
  await openFeature('任务','结果审查');
  await run(()=>document.querySelector('.studio-divider-inspector').focus());
  await key('Home');
  await until(async()=>Math.abs((await visible('.studio-context')).width-280)<2,'minimum panel');
  const surfaces = [
    ['任务','结果审查','.bench-review-panel'], ['任务','远程计算','.bench-panel-head'],
    ['任务','协作','.collaboration-tabs'], ['任务','三维结构','.structure-workspace'],
    ['任务','文件','.file-browser-toolbar'], ['任务','任务改动','.file-browser-toolbar'],
    ['任务','运行总览','.bench-workflow'], ['研究库','研究中心','.research-workspace'],
    ['研究库','资料库','.resource-library-categories'], ['研究库','证据库','.paper-wiki-workspace'],
    ['研究库','研究 Wiki','.paper-wiki-workspace'], ['研究库','本体知识','.ontology-header nav'],
    ['自动化','定时任务','.bench-schedule'], ['自动化','运行时','.bench-workflow'],
    ['自动化','研究流程','.workflow-run-layout'], ['自动化','任务看板','.bench-board'],
    ['扩展','插件','.plugin-management'],
  ];
  for (const [group,label,body] of surfaces) {
    await openFeature(group,label);
    await visible(body);
    await delay(130);
    await noXOverflow('.studio-context, .studio-context .studio-page:not([hidden]), '+body);
    const stacked = await run(()=>[...document.querySelectorAll('.studio-context .bench-action, .studio-context .bench-segments button')]
      .filter(el=>el.getClientRects().length && el.getBoundingClientRect().height > 46).map(el=>el.textContent));
    assert.deepEqual(stacked,[],'Stacked buttons in '+label);
    if (label==='结果审查' || label==='远程计算') {
      await click('.studio-context .bench-panel-head .bench-primary',label==='远程计算'?'打开看板':'打开列表');
      const dialog = 'dialog.bench-queue-dialog[open]';
      await visible(dialog);
      await noXOverflow(dialog+',.bench-queue-meta');
      assert.equal(await box('.bench-queue-select'),undefined);
      await key('Escape');
      assert.equal(await box(dialog),undefined);
      assert.ok(await run(()=>document.activeElement.matches('.bench-panel-head .bench-primary')),'restore queue trigger');
    }
    if (label==='文件') {
      await click('.file-browser-more summary');
      await visible('.file-extra-actions button','导入文件夹');
      await key('Escape');
      assert.equal(await box('.file-extra-actions button'),undefined);
    }
    if (label==='任务看板') assert.ok(await run(()=>[...document.querySelectorAll('.bench-board-column')]
      .every(el=>el.getBoundingClientRect().right<=innerWidth+1 && el.getBoundingClientRect().bottom<=innerHeight+1)));
    if (['结果审查','文件','任务看板','研究流程'].includes(label)) await capture('sidebar-'+label);
  }
  console.log('PASS',surfaces.length,'tools in a 280px pane');
  await click('.studio-command-trigger');
  await field('.command-palette input','实验运行');
  await click('.command-palette-results button','打开实验运行');
  await visible('.bench-records-layout aside');
  await noXOverflow('.bench-records,.bench-records-layout,.bench-records-layout aside');
  await capture('sidebar-records');
  console.log('PASS search-linked records pane');

  const picker = '.studio-open-tabs-picker input';
  await click('.studio-inspector-toggle');
  await field(picker,'没有此标签');
  await visible('.studio-tab-options','没有匹配的标签页');
  await field(picker,'任务改动');
  await key('Enter');
  await visible('.companion-tab[data-active=true]','任务改动');
  await click('.companion-tab[data-active=true] .companion-tab-close');
  await visible('.companion-tab[data-active=true]','运行总览');
  await click('[aria-label="重开标签：任务改动"]');
  await visible('.companion-tab[data-active=true]','任务改动');
  await run(()=>document.querySelector('.companion-tab[data-active=true] button').focus());
  await key('Home');
  assert.ok(await run(()=>document.activeElement===document.querySelector('.companion-tab button')));
  await key('End');
  assert.ok(await run(()=>document.activeElement===document.querySelector('.companion-tab[data-active=true] button')));
  console.log('PASS find, close adjacent and reopen');
  await click('.side-chat-trigger');
  const draft = '.side-chat-panel [data-side-composer] textarea';
  await field(draft,'未发送草稿 1234');
  await click('.companion-tab[data-active=true] .companion-tab-close[data-delete=true]');
  await visible('dialog[open].feedback-dialog','删除侧聊');
  await key('Escape');
  assert.equal(await run(s=>document.querySelector(s).value,draft),'未发送草稿 1234');
  await click('.studio-context>header button');
  await click('.studio-right-toggle');
  await visible(draft);
  assert.equal(await run(s=>document.querySelector(s).value,draft),'未发送草稿 1234');
  console.log('PASS side-chat delete cancellation and draft after collapse');
  await resize(375,800);
  await visible('.studio-work');
  assert.equal(await box('.studio-context'),undefined);
  await openFeature('任务','文件');
  await visible('.file-browser-toolbar');
  assert.equal(await box('.studio-work'),undefined);
  assert.equal(await box('.studio-explorer'),undefined);
  await noXOverflow('.studio-shell,.studio-context');
  await capture('sidebar-mobile');
  await run(()=>window.dispatchEvent(new CustomEvent('tcode-focus-composer')));
  await visible('.studio-work');
  assert.equal(await box('.studio-context'),undefined);
  await click('.studio-right-toggle');
  await visible('.file-browser-toolbar');
  await click('.studio-nav-toggle');
  await visible('.studio-explorer');
  assert.equal(await box('.studio-context'),undefined);
  await click('.session-row-title');
  await visible('.studio-work');
  await click('.studio-nav-toggle');
  await click('.studio-rail [aria-label="扩展"]');
  await click('[data-testid=skill-center-trigger]');
  await visible('.skill-agent-picker select');
  await noXOverflow('.skill-workspace,.skill-list-column,.skill-agent-picker');
  await click('.skill-workspace>header button','返回');
  await resize(730,372);
  await click('.studio-inspector-toggle');
  await field(picker,'侧聊');
  await key('Enter');
  await visible(draft);
  await delay(240);
  assert.ok((await visible('[data-side-composer] .composer-tools-right')).inside,'Side chat actions clipped in landscape');
  await capture('sidebar-landscape');
  console.log('PASS mobile navigation, skill picker and short window composer');

  // Renderer-only queue fixture. No decision or remote request is submitted.
  await resize(1240,806);
  await run(()=>{
    const live = window.fetch;
    window.fetch = function(input,init) {
      const url = new URL(input.url||input,location.href);
      const session_id = url.searchParams.get('session_id');
      if (url.pathname==='/api/human-review/queue' && session_id) {
        return Response.json({count:1,total:1,reviews:[{id:'preview-review',identifier:'UI-1',tool_server:'test',
          tool_name:'review_document',tool_args:{标题:'会议记录'},reason:'请确认文档标题和文件范围。',status:'pending_review',
          created_at:'2026-01-01T08:10:00Z',review_data:{session_id}}]});
      }
      return live.call(window,input,init);
    };
  });
  await openFeature('任务','结果审查');
  await click('.bench-review-panel .bench-refresh');
  await visible('.bench-review-queue button');
  await click('.bench-review-panel .bench-primary');
  const queue = '.bench-queue-dialog[open][data-detail=false]';
  const editor = '.bench-queue-dialog[open][data-detail=true] textarea';
  await visible(queue);
  await resize(375,812);
  await noXOverflow('.bench-queue-columns,.bench-queue-body');
  await capture('sidebar-review-queue');
  await click('.bench-queue-columns button','展开详情');
  await run(()=>[...document.querySelectorAll('.bench-queue-columns button')]
    .find(e=>e.textContent==='审核处理').scrollIntoView({block:'center'}));
  await click('.bench-queue-columns button','审核处理');
  await field(editor,'保留意见');
  await key('Escape');
  await visible('.feedback-dialog[open]','放弃本次编辑');
  await key('Escape');
  assert.equal(await run(s=>document.querySelector(s)?.value,editor),'保留意见');
  await key('Escape');
  await click('.feedback-dialog .feedback-primary');
  assert.equal(await box(editor),undefined);
  await visible(queue);
  await key('Escape');
  assert.equal(await box(queue),undefined);
  console.log('PASS responsive queue, nested Escape and unsaved review protection');
};
