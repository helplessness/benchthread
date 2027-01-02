// Only the account broker sees download references. The renderer cannot pass
// package bytes, a URL, a filesystem path or a grant to the local installer.
const {createHash, randomBytes} = require('node:crypto');
const {expect, SiteError} = require('./site-transport.cjs');
const {label} = require('./site-store.cjs');
const hex = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const partSize = 384 * 1024;
const stale = '资源或授权已变化，请刷新资源。';

async function download(read, release) {
  const parts = [];
  let size = 0;
  do {
    const next = await read('download', {ref:release.ref, index:parts.length});
    if (!parts.length) size = next.size;
    expect(Number.isSafeInteger(size) && size > 0 && size <= 32*1024*1024 && next.size === size &&
      next.parts === Math.ceil(size/partSize) && typeof next.data === 'string', stale);
    const bytes = Buffer.from(next.data,'base64');
    expect(bytes.length === Math.min(partSize, size-parts.length*partSize) &&
      bytes.toString('base64') === next.data, stale);
    parts.push(bytes);
  } while (parts.length*partSize < size);
  const content = Buffer.concat(parts);
  expect(createHash('sha256').update(content).digest('hex') === release.digest, '资源包校验未通过，请刷新后重试。');
  return content.toString('base64');
}

function resources() {
  const selections = new Map();
  async function run(input, read, projectRequests, signal) {
    const {kind, workspaceId} = input;
    expect(['skill','workflow','plugin'].includes(kind) && typeof workspaceId==='string' &&
      workspaceId.length && workspaceId.length<=128 && !/[\\/\0]/.test(workspaceId), '请先选择本地项目。');
    const request = await projectRequests(true);
    const local = async fields => {
      signal.throwIfAborted();
      try { return await request('/api/desktop/resources', 'POST', {workspace_id:workspaceId,...fields}); }
      catch { throw new SiteError(kind==='plugin' ? '请先卸载插件、停用相关目标，再核对项目和本地副本。' :
        '项目或本地版本已变化，请刷新后核对。'); }
    };
    if (input.action==='install-resource') {
      const saved = selections.get(input.key);
      expect(input.confirmed===true && saved?.workspaceId===workspaceId && saved.item.kind===kind, stale);
      selections.delete(input.key);
      const content = await download(read, saved);
      const result = await local({action:'install',item:saved.item,generation:saved.generation,content});
      expect(result?.installed===true, stale);
      return {installed:true};
    }
    const {resources:rows} = await read('resources');
    expect(Array.isArray(rows), stale);
    const entries = rows.filter(r=>r.kind===kind);
    const items = entries.filter(r=>r.delivery==='local').map(r=>{
      expect(hex(r.ref) && hex(r.digest), stale);
      return {kind, name:r.name, tag:r.tag, digest:r.digest};
    });
    const states = [];
    let generation;
    for (let i=0;i<items.length;i+=256) {
      const result = await local({action:'inspect',items:items.slice(i,i+256)});
      if (i===0) generation = result.generation;
      expect(result.generation===generation && Array.isArray(result.states), stale);
      states.push(...result.states);
    }
    expect(states.length===items.length && (!items.length || hex(generation)), stale);
    for (const [key,s] of selections) if(s.item.kind===kind) selections.delete(key);
    let index = 0;
    return {packages:entries.map(r=>{
      const display = {name:label(r.label), tag:label(r.tag), summary:label(r.summary,240),
        source:label(r.source), license:label(r.license)};
      if (r.delivery==='cloud') {
        expect(typeof r.available==='boolean', stale);
        return {...display, state:'cloud', ...(!r.available && {unavailable:
          /^[a-z_]{4,48}$/.test(r.reason) ? r.reason : 'unavailable'})};
      }
      expect(r.delivery==='local', stale);
      const item = items[index], current = states[index++];
      expect(['new','update','installed','conflict'].includes(current.state), stale);
      if (['installed','conflict'].includes(current.state)) return {...display,state:current.state};
      const key = randomBytes(24).toString('base64url');
      if (current.state==='update') {
        expect(hex(current.previous), stale);
        item.previous = current.previous;
        display.previous = label(current.tag);
      }
      selections.set(key,{workspaceId,item,generation,ref:r.ref,digest:item.digest});
      return {...display, state:current.state, key};
    })};
  }
  return { run, clear:()=>selections.clear() };
}
module.exports = {resources};
