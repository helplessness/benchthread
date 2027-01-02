import { renderToString } from 'solid-js/web';
import { expect, it } from 'vitest';
import ArtifactDirectoryCard, {
  adjacentDirectoryPage, createDirectoryViews, directoryFromTool, directoryStep, directoryWindow,
  parseDirectoryPage, sameDirectoryReceipt, withoutDirectoryEcho,
} from './ArtifactDirectoryCard';

it('renders an Artifact directory without exposing its IDs or duplicated raw JSON', () => {
  const output = JSON.stringify({ service_id: 'internal-service', service_name: '实验室文件服务', directory: 'results', entries: [
    { kind: 'directory', path: 'results/samples' },
    { kind: 'file', path: 'results/report.csv', size: 2048, artifact_id: 'internal-artifact' },
    { kind: 'file', path: 'results/old:file', importable: false, artifact_id: 'old-artifact' },
  ], next_offset: null });
  const page = directoryFromTool({ tool_name: 'artifact_browse', state: 'completed', arguments: {}, output })!;
  expect(page).toBeDefined();
  expect(directoryFromTool({ tool_name: 'other', arguments: {}, output })).toBeUndefined();
  const html = renderToString(() => <ArtifactDirectoryCard page={page} sessionId="test" />);
  for (const label of ['实验室文件服务', '打开目录 samples', '下载 report.csv 到工作区', '2.0 KB', '按名称前缀查找', '旧文件名']) {
    expect(html).toContain(label);
  }
  expect(html).not.toMatch(/internal-service|internal-artifact|下载 old:file/);
  expect(withoutDirectoryEcho(`结果如下：\n\`\`\`json\n${output}\n\`\`\``, [page])).toBe('结果如下：');
  expect(withoutDirectoryEcho('{"message":"unrelated"}', [page])).toBe('{"message":"unrelated"}');
});

it('keeps the root and long subdirectories collapsed, even with older 50-entry receipts', () => {
  const entries = Array.from({length:50}, (_, i) => ({kind:'file',path:`item-${i}.csv`, artifact_id:'hidden-key'}));
  for (const directory of ['', 'many']) {
    const output = JSON.stringify({ service_id:'hidden-id', directory, entries, next_offset:50 });
    const page = directoryFromTool({tool_name:'artifact_browse',arguments:{},output})!;
    const html = renderToString(() => <ArtifactDirectoryCard page={page} sessionId="test" />);
    expect(html).toContain('每页 10 项');
    expect(html).toContain('还有更多');
    expect(html).toContain('展开');
    expect(html).not.toMatch(/item-|hidden-|<li|下载到工作区/);
    for (let start = 0; start < 50; start += 10) {
      const view = directoryWindow(page, start);
      expect(view.entries).toEqual(entries.slice(start, start+10));
      expect(view.previous).toBe(start ? start - 10 : null);
      expect(view.next).toBe(start+10);
    }
    const final = directoryWindow({...page,entries:page.entries.slice(0,3),offset:50,next_offset:null}, 0);
    expect([final.previous,final.first,final.last,final.next]).toEqual([40,50,53,null]);
    expect(withoutDirectoryEcho(output,[page])).toBe('');
  }
});

it('preserves page state across a chat refresh only for the same session and file versions', () => {
  const receipt = { sessionId:'s1', page: { service_id:'papers', directory:'', next_offset:null,
    entries:[{kind:'file' as const, path:'report.pdf', artifact_id:'one'}] } };
  const parsed = JSON.parse(JSON.stringify(receipt));
  expect(sameDirectoryReceipt(undefined, parsed)).toBe(false);
  expect(sameDirectoryReceipt(receipt, parsed)).toBe(true);
  expect(sameDirectoryReceipt(receipt, {...parsed, sessionId:'s2'})).toBe(false);
  expect(sameDirectoryReceipt(receipt, {...parsed, page:{...parsed.page, service_id:'elsewhere'}})).toBe(false);
  parsed.page.entries[0].artifact_id = 'two';
  expect(sameDirectoryReceipt(receipt, parsed)).toBe(false);
});

it('uses the recorded offset for legacy results and rejects broken navigation', () => {
  const page = {service_id:'lab', directory:'', entries:[], next_offset:null};
  const restored = directoryFromTool({tool_name:'artifact_browse',arguments:{offset:80},output:JSON.stringify(page)})!;
  expect(directoryWindow(restored,0).previous).toBe(70);
  expect(parseDirectoryPage(JSON.stringify({...page,offset:40,next_offset:40}))).toBeUndefined();
  expect(parseDirectoryPage(JSON.stringify({...page,name_prefix:{}}))).toBeUndefined();
});

const files = Array.from({length: 63}, (_, i) => ({
  kind: 'file' as const, path: `results/paper-${i}.pdf`, artifact_id: `opaque-${i}`,
}));
const firstPage = {service_id:'papers', directory:'results', entries:files.slice(0,10), next_offset:10};

it('restores a filtered page and typed query when the chat unmounts and recreates a receipt', () => {
  const views = createDirectoryViews();
  const receipt = {sessionId:'s1', receiptId:'call-a', page:firstPage};
  const a = views(receipt);
  a.remember();
  a.open[1](true);
  a.query[1]('paper-2');
  a.current[1]({...firstPage, offset:10, entries:files.slice(10,20), name_prefix:'paper-', next_offset:20});
  const restored = views(JSON.parse(JSON.stringify(receipt)));
  expect(restored.open[0]()).toBe(true);
  expect(restored.current[0]()).toEqual(a.current[0]());
  expect(restored.query[0]()).toBe('paper-2');
  expect(views({...receipt, receiptId:'call-b'}).open[0]()).toBe(false);
  expect(views({...receipt, sessionId:'s2'}).current[0]()).toBeUndefined();
  restored.remember();
  expect(views({...receipt,page:{...firstPage, entries:files.slice(1,11)}}).open[0]()).toBe(false);
  expect(views(receipt).current[0]()).toBeUndefined();
});

it('bounds the per-chat cache and ignores cards that were merely rendered', () => {
  const views = createDirectoryViews();
  const card = (key: number) => views({sessionId:'s1',receiptId:String(key),page:firstPage});
  for (let i=0; i<13; i++) {
    const state = card(i);
    state.remember();
    state.open[1](true);
  }
  for (let i=13; i<40; i++) card(i);
  expect(card(0).open[0]()).toBe(false);
  expect(card(1).open[0]()).toBe(true);
  expect(card(12).open[0]()).toBe(true);
});

it('checks the overlap in both directions, even at a short last page and a partial first page', () => {
  const get = (offset: number, limit: number) => ({...firstPage, offset, entries:files.slice(offset,offset+limit),
    next_offset:offset+limit<files.length ? offset+limit : null});
  const step = (start: number, target: number) => directoryStep(directoryWindow(get(start,10),0),target);
  for (const [start,target,count] of [[0,10,10],[10,0,10],[50,60,10],[60,50,10],[4,0,4]]) {
    const request = step(start,target);
    expect(request.limit).toBe(count+1);
    expect(adjacentDirectoryPage(get(request.offset,request.limit),request)).toEqual(get(target,count));
  }
  const legacy = {...firstPage, entries:files.slice(0,50), next_offset:50};
  const forward = directoryStep(directoryWindow(legacy,40),50);
  const shifted = get(47,11);
  expect(adjacentDirectoryPage({...shifted, offset:49},forward)).toBeUndefined();
  const back = step(50,40);
  expect(adjacentDirectoryPage(get(40,9),back)).toBeUndefined();
  expect(adjacentDirectoryPage(get(49,1),forward)).toBeUndefined();
  const swapped = get(49,11);
  swapped.entries[0] = {...swapped.entries[0], artifact_id:'same-path-different-file'};
  expect(adjacentDirectoryPage(swapped,forward)).toBeUndefined();
});

it('distinguishes same-name uploads without exposing internal identifiers', () => {
  const page = {...firstPage, entries:[files[0],{...files[0],artifact_id:'another-id'}],next_offset:null};
  const html = renderToString(() => <ArtifactDirectoryCard page={page} sessionId="s1"/>);
  expect(html).toContain('同名文件 1/2');
  expect(html).toContain('同名文件 2/2');
  expect(html).not.toMatch(/opaque-|another-id/);
});
