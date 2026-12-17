const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {DesktopBrowser} = require('../browser.cjs');
const {parseQuick, pageToken} = require('../browser-quick.cjs');

function fixture(t) {
  const browser = new DesktopBrowser({});
  const host = {};
  const doc = {location:{href:'https://docs.example.org/'},scrollY:0,innerHeight:500,document:{scrollingElement:{scrollHeight:2500}}};
  doc.window = {scrollTo:({top})=>{doc.scrollY=top;}};
  let zoom = 1;
  const moves = [];
  const wc = {
    getURL:()=>doc.location.href,getTitle:()=>'',isDestroyed:()=>false,isLoadingMainFrame:()=>false,isLoading:()=>false,
    getZoomFactor:()=>zoom, setZoomFactor:factor=>{zoom=factor;},
    navigationHistory:{canGoBack:()=>true,canGoForward:()=>true,goBack:()=>moves.push('back'),goForward:()=>moves.push('forward')},
  };
  const page = {closed:false,host,takenOver:true,session:'local',history:[],downloads:[],contents:wc,
    view:{},documentId:'first',revision:1,tail:Promise.resolve(),context:11};
  browser.pages.set('local',page);
  browser.command = async (_page,method,args) => {
    assert.equal(method,'Runtime.evaluate');
    return {result:{value:vm.runInNewContext(args.expression,doc)}};
  };
  const send = async (text,token=pageToken(page)) =>
    (await browser.panel('local',host,{action:'quick',text,pageToken:token})).quickResult;
  t.after(()=>{browser.pages.clear();fs.rmSync(browser.root,{recursive:true,force:true});});
  return {browser,doc,page,send,moves};
}

test('short instructions only accept literal local page controls',()=>{
  for (const text of ['搜索 “天气”','点发送','刷新','不要下翻一页','再来一次并前进','javascript:alert(1)',
    '下翻 5000 像素','打开 https://example.org/','scroll down;delete','roll down',null,{}]) assert.equal(parseQuick(text),null);
  assert.deepEqual(parseQuick('请往下一点'),{kind:'scroll',pixels:160});
  assert.deepEqual(parseQuick('再向上滚动 300 像素'),{kind:'scroll',pixels:-300});
});

test('repeat uses only the last confirmed scroll in an unchanged attached tab',async t=>{
  const {send,doc,page} = fixture(t);
  assert.match(await send('下翻一页'),/500/);
  assert.match(await send('再来一次'),/500/);
  assert.equal(doc.scrollY,1000);
  doc.scrollY += 2;
  assert.match(await send('重复一次'),/变化/);
  assert.equal(doc.scrollY,1002);
  assert.match(await send('上翻半页'),/250/);
  page.quickLast.at -= 15001;
  assert.match(await send('again'),/没有/);
  assert.equal(doc.scrollY,752);
  const old = pageToken(page);
  await send('page up');
  page.documentId = 'second';
  assert.match(await send('again'),/没有/);
  assert.match(await send('回到顶部',old),/变化/);
  assert.equal(doc.scrollY,252);
  assert.match(await send('回到顶部'),/252/);
  assert.match(await send('回到顶部'),/边界/);
});

test('zoom and navigation verify bounds and do not make history repeatable',async t=>{
  const {send,moves,page} = fixture(t);
  assert.match(await send('放大一点'),/110%/);
  assert.match(await send('再来一次'),/120%/);
  assert.match(await send('还原缩放'),/100%/);
  await send('前进');
  assert.match(await send('再来一次'),/没有/);
  await send('后退');
  assert.deepEqual(moves,['forward','back']);
  page.loginWait = () => {};
  assert.match(await send('后退'), /未就绪/);
  assert.equal(moves.length,2);
});

test('pending quick commands are invalidated by navigation, detached host or release',async t=>{
  const {send,doc,page} = fixture(t);
  const old = send('下翻一页');
  page.revision++;
  assert.match(await old,/变化/);
  const pending = send('下翻一页');
  page.host = null;
  assert.match(await pending,/未就绪/);
  assert.equal(doc.scrollY,0);
  page.takenOver = false;
  await assert.rejects(send('下翻一页'),/browser_human_control_required/);
});
