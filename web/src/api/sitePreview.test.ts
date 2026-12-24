import { afterEach, expect, it, vi } from 'vitest';
import { readSitePreview } from './sitePreview';

vi.mock('../siteSession', () => ({siteOrigin: ()=>'https://one.test',siteName:()=> 's1',
  installedOwner:false,tellShell:vi.fn(),capabilities:()=>({files:true}),
  siteUser:()=>({tenant_id:'lab',email:'example@test'})}));
afterEach(()=>vi.unstubAllGlobals());

const context = {session_id:'chat',workspace_id:'project',generation:3};
const ref = {kind:'artifact',version:'version',artifact_id:'object'};
const source = {message_id:'reply'};

async function setup(result:unknown, status=200, body='original') {
  const bytes = new TextEncoder().encode('original');
  const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256',bytes))]
    .map(b=>b.toString(16).padStart(2,'0')).join('');
  const urls:string[]=[];
  vi.stubGlobal('fetch',vi.fn(async (url:string,init:RequestInit)=>{
    urls.push(url);
    const data = JSON.parse(String(init.body));
    if (url === '/api/v1/workbench') {
      expect(data).toEqual({...context,action:'attachment',...source,name:'example.sdf'});
      return Response.json({result},{status});
    }
    expect(url).toMatch(/^\/api\/v1\/space\//);
    if (url.endsWith('/open')) return Response.json({binding:'channel'});
    expect(data.binding).toBe('channel');
    expect(data.ref).toEqual(ref);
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
