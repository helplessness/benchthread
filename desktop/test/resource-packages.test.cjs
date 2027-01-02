'use strict';
const {test} = require('node:test');
const {createHash} = require('node:crypto');
const assert = require('node:assert/strict');
const {resources} = require('../resource-packages.cjs');

test('only a confirmed selection in its original project can install a verified edition', async () => {
  const catalog = resources();
  const signal = new AbortController().signal;
  const data = Buffer.alloc(384*1024+1, 65);
  const digest = createHash('sha256').update(data).digest('hex');
  const row = {kind:'skill', label:'校对', tag:'2.0', summary:'检查文稿', source:'示例团队', license:'测试',
    delivery:'local', ref:'1'.repeat(64), name:'review', digest};
  const state = {kind:'skill',workspaceId:'demo'};
  const previous = 'a'.repeat(64);
  let writes=0, reads=0, corrupt=false;
  const local = async confirmation => {
    assert.equal(confirmation,true);
    return async (path,method,body) => {
      assert.equal(path,'/api/desktop/resources');
      assert.equal(method,'POST');
      if(body.action==='inspect') {
        assert.equal(body.items.length,1);
        return {generation:'b'.repeat(64),states:[{state:'update',previous,tag:'1.0'}]};
      }
      assert.equal(body.workspace_id,state.workspaceId);
      assert.deepEqual(body.item,{kind:'skill',name:row.name,digest,tag:'2.0',previous});
      assert.deepEqual(Buffer.from(body.content,'base64'),data);
      writes++;
      return {installed:true};
    };
  };
  const remote = async (path,body) => {
    if(path==='resources') return {resources:[row,{...row,delivery:'cloud',tag:'1.0',available:false,
      reason:'deployment_changed',description:'unpublished'}]};
    assert.equal(path,'download');
    assert.equal(body.ref,row.ref);
    reads++;
    const part=body.index===0?data.subarray(0,-1):Buffer.from(corrupt?'Z':'A');
    return {size:data.length,parts:2,data:part.toString('base64')};
  };
  const run = input => catalog.run({...state,...input},remote,local,signal);
  const choose = async () => {
    const {packages:[entry,cloud]} = await run({action:'resources'});
    assert.equal(cloud.key,undefined);
    assert.equal(cloud.unavailable,'deployment_changed');
    assert.equal(entry.previous,'1.0');
    assert(![row.ref,row.digest,previous,'unpublished'].some(x=>JSON.stringify([entry,cloud]).includes(x)));
    return {action:'install-resource',key:entry.key,confirmed:true};
  };
  const first=await choose();
  await assert.rejects(run({...first,confirmed:false}));
  await assert.rejects(run({...first,workspaceId:'other'}));
  await assert.rejects(run({...first,kind:'plugin'}));
  catalog.clear();
  await assert.rejects(run(first));
  assert.equal(reads,0);
  corrupt=true;
  const damaged=await choose();
  await assert.rejects(run(damaged));
  await assert.rejects(run(damaged));
  assert.equal(writes,0);
  corrupt=false;
  const selected=await choose();
  await run({...selected,content:'not the package',url:'https://invalid.test/'});
  await assert.rejects(run(selected));
  assert.equal(reads,4);
  assert.equal(writes,1);
});
