import {afterEach, expect, it, vi} from 'vitest';
import {fileSession, folderSelection, type Station} from './space';
import {readSitePreview} from './sitePreview';
import {acceptsGenericFile, inputTypes, mixedAttachmentSelection, sameSiteObject, uploadDestinations} from './computeFiles';
import type {Target} from './compute';

vi.mock('../siteSession', async importOriginal => ({
  ...await importOriginal<typeof import('../siteSession')>(),
  siteOrigin: ()=>'https://one.test',siteName:()=> 's1',
  installedOwner:false,tellShell:vi.fn(),capabilities:()=>({files:true}),
  siteUser:()=>({tenant_id:'lab',email:'example@test'})}));
afterEach(() => vi.unstubAllGlobals());

function file(path: string) {
  const value = new File(['data'], path.split('/').pop()!);
  return Object.defineProperty(value, 'webkitRelativePath', {value:path});
}
const ref = {kind:'artifact_bundle',bundle_id:'first',version:'v1',service_id:'s',space_id:'lab'};

it('only asks for mixed attachments and scopes the choice to a particular draft and selection', () => {
  const note = {id:'1', name:'note.md'};
  const data = {id:'2', name:'data.txt', siteRef:ref};
  for (const files of [[], [note], [data], [data, data]]) {
    expect(mixedAttachmentSelection('a', files)).toBeUndefined();
  }
  const pick = mixedAttachmentSelection('a', [note, data])!;
  expect(pick.label).toContain('data.txt');
  expect(mixedAttachmentSelection('b', [note, data])?.key).not.toBe(pick.key);
  expect(mixedAttachmentSelection('a', [{...note, id:'3'}, data])?.key).not.toBe(pick.key);
  expect(mixedAttachmentSelection('a', [note, {...data, siteRef:{...ref, version:'v2'}}])?.key).not.toBe(pick.key);
});

it('does not accept hidden files, duplicate names, mixed roots or relative traversal', () => {
  for (const path of ['lab/../data', 'lab/.hidden', 'lab/DATA', 'lab//b', 'other/a', 'a'])
    expect(() => folderSelection([file('lab/data'), file(path)])).toThrow();
  expect(sameSiteObject(ref, {...ref,bundle_id:'second'})).toBe(false);
  expect(sameSiteObject(ref, {...ref,space_id:'another'})).toBe(false);
  expect(sameSiteObject(ref, {...ref})).toBe(true);
});

it('uploads one ordered folder, resumes the right member on lost ACK and previews its manifest only', async () => {
  const client = fileSession('project', {} as Station, false);
  const parts: string[] = [];
  let id = '', manifest: any;
  vi.stubGlobal('fetch',vi.fn(async (url:string,init:RequestInit) => {
    const op = url.split('/').pop();
    if (op === 'open') return Response.json({binding:'one'});
    if (op === 'reserve') {
      ({id, manifest} = JSON.parse(init.body as string));
      expect(manifest.kind).toBe('artifact_bundle');
      expect(manifest.files.map((f:any)=>f.relative_path)).toEqual(['a.txt','inner/a.txt']);
      return Response.json({id,state:'receiving',received:[0,0]});
    }
    if (op === 'part') {
      const cursor = new Headers(init.headers).get('X-Artifact-Part')!;
      parts.push(cursor);
      if (parts.length === 2) throw new TypeError('lost response');
      return Response.json({id, received:4});
    }
    if (op === 'receipt') return Response.json({id,state:'receiving',received:[4,4]});
    if (op === 'seal' || op === 'stat') return Response.json({id,name:'lab',manifest,ref,state:'sealed'});
    throw Error('Unexpected member read or write ' + op);
  }));
  await client.open();
  await expect(client.upload([file('lab/inner/a.txt'),file('lab/a.txt')],'lab',vi.fn())).resolves.toEqual(ref);
  expect(parts).toEqual(['one.'+id+'.0.0', 'one.'+id+'.1.0']);
  const listing = await readSitePreview({ref},{session_id:'s',workspace_id:'project',generation:1},'lab',new AbortController().signal);
  expect(listing?.members).toEqual(['a.txt','inner/a.txt']);
  expect(listing?.save).toBeUndefined();
  client.close();
});

it('handles list hints and a generic file or directory declaration', () => {
  const item = {files:[{pointer:'/sample',kind:'file_or_directory'}],input_schema:{
    properties:{sample:{type:'array',items:{'x-file-extensions':['.Txt']}}}}} as unknown as Target;
  expect(inputTypes([item])).toEqual(['.txt']);
  expect(acceptsGenericFile([item])).toBe(false);
  item.input_schema.properties!.sample = {type:'object'};
  expect(acceptsGenericFile([item])).toBe(true);
});


it('keeps each picker file paired with its path across native directory orders', () => {
  const original = [file('lab/B.yml'),file('lab/😀.yaml'),file('lab/A.yaml'),file('lab/Ａ.yml')];
  const picked = folderSelection(original);
  expect(picked.paths).toEqual(['A.yaml','B.yml','Ａ.yml','😀.yaml']);
  expect(picked.files).toEqual([original[2], original[0], original[3], original[1]]);
  expect(picked.files[0]).toBe(original[2]);
  expect(folderSelection([...original].reverse()).paths).toEqual(picked.paths);
});


it.each(['unchanged','swapped','moved'])('checks directory conflict by path and bytes (%s)', async mode => {
  const client = fileSession('project', {} as Station, false);
  const calls:string[] = [];
  const entry = {name:'lab',size:8,count:2,ref};
  let manifest:any;
  vi.stubGlobal('fetch',vi.fn(async (url:string, init:RequestInit) => {
    const op = url.split('/').pop()!;
    calls.push(op);
    if (op === 'open') return Response.json({binding:'one'});
    if (op === 'reserve') {
      manifest = JSON.parse(init.body as string).manifest;
      manifest.files.reverse();
      if (mode === 'swapped') [manifest.files[0].sha256,manifest.files[1].sha256] =
        [manifest.files[1].sha256,manifest.files[0].sha256];
      if (mode === 'moved') manifest.files[0].relative_path = 'wrong/x.txt';
      return Response.json({detail:'name_conflict'}, {status:409});
    }
    if (op === 'list') return Response.json({entries:[entry],next:null});
    if (op === 'stat') return Response.json({...entry,manifest});
    if (op === 'verify') return Response.json({valid:true});
    throw Error('unexpected ' + op);
  }));
  await client.open();
  const other = Object.defineProperty(new File(['more'],'x.txt'),'webkitRelativePath',{value:'lab/b/x.txt'});
  const task = client.upload([other,file('lab/a/x.txt')],'lab',vi.fn(),true);
  if (mode === 'unchanged') await expect(task).resolves.toEqual(ref);
  else await expect(task).rejects.toThrow('同名文件');
  expect(calls).toEqual(['open','reserve','list','stat',...(mode==='unchanged'?['verify']:[])]);
  client.close();
});

it('offers an explicit calculation destination even with required JSON parameters', () => {
  const t = {files:[{pointer:'/source',kind:'file'}],input_schema:{
    required:['count'],properties:{source:{type:'object'},count:{type:'integer'}}}} as unknown as Target;
  expect(acceptsGenericFile([t])).toBe(true);
  expect(uploadDestinations(0, 1, true)).toEqual(['project','personal']);
  expect(uploadDestinations(0, 1, false)).toEqual(['project']);
  expect(uploadDestinations(1, 0, false)).toEqual(['personal','project']);
  expect(uploadDestinations(1, 1, false)).toEqual(['auto','project']);
  expect(uploadDestinations(1, 1, true)).toEqual(['auto','project','personal']);
});
