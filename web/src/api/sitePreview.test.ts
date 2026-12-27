import { afterEach, expect, it, vi } from 'vitest';
import { readSitePreview, decodeSiteText, memberPreviewLabel, textPreviewBytes } from './sitePreview';

vi.mock('../siteSession', async importOriginal => ({
  ...await importOriginal<typeof import('../siteSession')>(),
  siteOrigin: ()=>'https://one.test',siteName:()=> 's1',
  installedOwner:false,tellShell:vi.fn(),capabilities:()=>({files:true}),
  siteUser:()=>({tenant_id:'lab',email:'example@test'})}));
afterEach(()=>vi.unstubAllGlobals());

it('previews reports as text only and keeps structures on their own viewer', async () => {
  for (const name of ['report.txt','a/report.xml','scores.JSON','a.yaml'])
    expect(memberPreviewLabel(name, 12)).toBe('预览');
  for (const name of ['model.cif','file.sdf']) expect(memberPreviewLabel(name,12)).toBe('三维查看');
  expect(memberPreviewLabel('file.PDF', 24 * 1024 ** 2)).toBe('预览');
  expect(memberPreviewLabel('file.pdf', 24 * 1024 ** 2 + 1)).toBe('');
  for (const name of ['bad.html','program.js','image.svg']) expect(memberPreviewLabel(name,12)).toBe('');
  expect(memberPreviewLabel('large.txt',textPreviewBytes + 1)).toBe('');
  const xml = '<script>no</script>';
  expect(await decodeSiteText(new Blob([xml]))).toBe(xml);
  expect(await decodeSiteText(new Blob([new Uint8Array([255, 225])]))).toBeUndefined();
  expect(await decodeSiteText(new Blob(['\0']))).toBeUndefined();
});

const context = {session_id:'chat',workspace_id:'project',generation:3};
const ref = {kind:'artifact',version:'version',artifact_id:'object'};
const source = {message_id:'reply'};

const bundle = {kind:'artifact_bundle',version:'batch',bundle_id:'result'};
async function setup(result:unknown, status=200, body='original', folder=false, name='example.sdf') {
  const bytes = new TextEncoder().encode('original');
  const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256',bytes))]
    .map(b=>b.toString(16).padStart(2,'0')).join('');
  const urls:string[]=[];
  vi.stubGlobal('fetch',vi.fn(async (url:string,init:RequestInit)=>{
    urls.push(url);
    const data = JSON.parse(String(init.body));
    if (url === '/api/v1/workbench') {
      expect(data).toEqual({...context,action:'attachment',...source,name});
      return Response.json({result},{status});
    }
    expect(url).toMatch(/^\/api\/v1\/space\//);
    if (url.endsWith('/open')) return Response.json({binding:'channel'});
    expect(data.binding).toBe('channel');
    expect(data.ref).toEqual(folder ? bundle : ref);
    if (folder && url.endsWith('/stat')) return Response.json({ref:bundle,name:'result',manifest:{files:[
      {relative_path:'a/example.sdf',sha256:hash,size:8},
      {relative_path:name === 'article.pdf' ? name : 'b/example.sdf',sha256:hash,size:8}]}});
    if (folder && url.endsWith('/read')) expect(data.index).toBe(1);
    if (url.endsWith('/stat')) return Response.json({ref,manifest:{files:[
      {relative_path:'example.sdf',sha256:hash,size:8}]}});
    if (url.endsWith('/read')) return new Response(body);
    if (url.endsWith('/verify')) return Response.json({valid:true});
    throw Error(url);
  }));
  return urls;
}

const read = (item:Parameters<typeof readSitePreview>[0]) =>
  readSitePreview(item,context,'example.sdf',new AbortController().signal);

it('opens the selected PDF in a direct result bundle, only after verifying its exact bytes', async () => {
  const target = {ref:bundle, member:1, direct:true};
  const load = () => readSitePreview(source, context, 'article.pdf', new AbortController().signal);
  const calls = await setup(target, 200, 'original', true, 'article.pdf');
  const preview = await load();
  expect(preview?.members).toBeUndefined();
  expect(preview?.text).toBeUndefined();
  expect(await preview?.pdf?.text()).toBe('original');
  expect(calls.filter(url => url.endsWith('/verify'))).toHaveLength(1);
  await setup(target, 200, 'tampered', true, 'article.pdf');
  await expect(load()).rejects.toThrow();
});

it('uses the same verified station file before sending and after reopening a reply',async()=>{
  const urls=await setup({ref,member:0});
  expect((await read({ref}))?.text).toBe('original');
  expect((await read(source))?.text).toBe('original');
  expect(urls.filter(url=>url.endsWith('workbench'))).toHaveLength(1);
  expect(urls.filter(url=>url.endsWith('verify'))).toHaveLength(2);
});
it('never substitutes a workspace file if a bound input is stale, an error occurred, or bytes changed',async()=>{
  const urls=await setup(null,409);
  await expect(read(source)).rejects.toThrow(/版本/);
  expect(urls).toEqual(['/api/v1/workbench']);
  await setup({ref,member:0},200,'changed!');
  await expect(read(source)).rejects.toThrow();
  await setup(null);
  await expect(read(source)).resolves.toBeNull();
});

it('uses the exact nested link on a result response and rejects a stale member index', async()=>{
  const preview = () => readSitePreview(source,context,'b/example.sdf',new AbortController().signal);
  const old = await setup({ref:bundle, member:0, execution:'job'},200,'original',true,'b/example.sdf');
  await expect(preview()).rejects.toThrow(/版本/);
  expect(old.some(url=>url.endsWith('/read'))).toBe(false);
  await setup({ref:bundle, member:1, execution:'job'},200,'original',true,'b/example.sdf');
  expect((await preview())?.text).toBe('original');
});

it('opens the requested bundle member only and never confuses duplicate basenames', async()=>{
  const urls = await setup(null,200,'original',true);
  const child = {version:bundle.version,index:1,path:'b/example.sdf'};
  const preview = (pick?: typeof child) => readSitePreview({ref:bundle},context,'result',new AbortController().signal,pick);
  expect((await preview())?.members).toEqual(['a/example.sdf','b/example.sdf']);
  expect(urls.some(u=>u.endsWith('/read'))).toBe(false);
  for (const attempt of [{index:0},{index:-1},{version:'replaced'},{path:'example.sdf'}])
    await expect(preview({...child,...attempt})).rejects.toThrow(/变化/);
  expect((await preview(child))?.text).toBe('original');
  expect(urls.filter(u=>u.endsWith('/read'))).toHaveLength(1);
  await setup(null);
  await expect(readSitePreview(source,context,'example.sdf',new AbortController().signal,child)).rejects.toThrow(/变化/);
});

it('checks the original version without downloading again and distinguishes revocation from an outage', async () => {
  await setup({ref,member:0});
  const item = await read(source);
  const verify = vi.fn().mockResolvedValueOnce(Response.json({valid:true}))
    .mockResolvedValueOnce(Response.json({detail:'storage_unavailable'}, {status:503}))
    .mockResolvedValueOnce(Response.json({detail:'object_unavailable'}, {status:404}));
  vi.stubGlobal('fetch', verify);
  const signal = new AbortController().signal;
  expect(await item!.visible(signal)).toBe(true);
  await expect(item!.visible(signal)).rejects.toThrow();
  expect(await item!.visible(signal)).toBe(false);
  for (const [url, init] of verify.mock.calls) {
    expect(url).toBe('/api/v1/space/verify');
    expect(JSON.parse(init.body)).toEqual({binding:'channel',ref});
  }
});
