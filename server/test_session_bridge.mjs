// Mock client only. No SDK connection, credentials or appliance I/O.
import assert from 'node:assert/strict';
import test from 'node:test';
import {handle} from './session_bridge.mjs';

function fixture() {
  const h = {id:1,name:'样例'};
  const d = {did:'demo',home_id:'1',room:'客厅',room_id:'7',online:true,model:'example.airc.test1',
    spec_type:'urn:miot-spec-v2:device:air-conditioner:1',name:'空调',token:'private'};
  const writes = [];
  const client = {
    homes: async()=>[h], devices: async()=>[d],
    getProperties: async(device,keys)=>keys.map(k=>({...k,did:device.did,value:24,code:0,private:'secret'})),
    spec: async()=>({type:d.spec_type,services:[
      {iid:2,type:'urn:miot-spec-v2:service:air-conditioner:1',
       properties:[{iid:4,type:'urn:miot-spec-v2:property:target-temperature:1',access:['write','read']}],
       actions:[{iid:1,type:'urn:miot-spec-v2:action:temperature-up:1',in:[]}]}]}),
    cloud:{request: async(path,body,options)=>{
      assert.deepEqual(options,{write:true});
      writes.push([path,body]);
      if(path==='/miotspec/prop/set')return body.params.map(p=>({...p,code:0,private:'secret'}));
      if(path==='/miotspec/action')return {did:d.did,siid:2,aiid:1,code:0,out:['private']};
      throw Error('Unexpected operation');
    }}
  };
  const run = input => handle(input,client,(p,value)=>assert.ok(p.iid===4 && value>=16 && value<=31));
  return {run,client,h,d,writes};
}

const plan = {op:'write',siid:2,piid:4,name:'air-conditioner.target-temperature',value:23};

test('inventory, typed readings, absolute settings and actions share the same client',async()=>{
  const {run,writes}=fixture(), [device]=await run({op:'inventory'});
  assert.equal(device.room_name,'客厅');
  assert.equal(device.home_name,'样例');
  assert.equal(device.urn,'urn:miot-spec-v2:device:air-conditioner:1');
  assert.equal(device.token,undefined);
  const reading=await run({op:'read',device,keys:[{siid:2,piid:4}]});
  assert.deepEqual(reading,[{did:'demo',siid:2,piid:4,value:24,code:0}]);
  assert.equal(writes.length,0);
  assert.deepEqual(await run({...plan,device}),[{did:'demo',siid:2,piid:4,value:23,code:0}]);
  const action={op:'action',device,siid:2,aiid:1,name:'air-conditioner.temperature-up',inputs:[]};
  assert.deepEqual(await run(action),{did:'demo',siid:2,aiid:1,code:0});
  assert.deepEqual(writes,[
    ['/miotspec/prop/set',{params:[{did:'demo',siid:2,piid:4,value:23}]}],
    ['/miotspec/action',{params:{did:'demo',siid:2,aiid:1,in:[]}}]
  ]);
});

test('a stale binding, private command, malformed action, or out-of-range value cannot write',async()=>{
  const {run,writes,d}=fixture(),[device]=await run({op:'inventory'});
  for (const fields of [{op:'raw'},{name:'air-conditioner.mode'},{value:'23'},{value:42},{piid:99},
     {op:'action',name:'air-conditioner.temperature-up',aiid:1,inputs:['secret']}])
    await assert.rejects(run({...plan,device,...fields}));
  for (const fields of [{online:false},{did:'new'},{room:'another'},{model:'unknown'},{home_id:'new'}]) {
    const keep={...d};
    Object.assign(d,fields);
    await assert.rejects(run({...plan,device}));
    Object.assign(d,keep);
  }
  assert.equal(writes.length,0);
});

test('a wrong property reading is rejected and an unknown write is never retried',async()=>{
  const {client,run}=fixture(),[device]=await run({op:'inventory'});
  client.getProperties=async()=>[{did:'wrong',siid:2,piid:4,value:24,code:0}];
  await assert.rejects(run({op:'read',device,keys:[{siid:2,piid:4}]}));
  let count=0;
  client.cloud.request=async()=>{count++;throw Error('lost response');};
  await assert.rejects(run({...plan,device}));
  assert.equal(count,1);
});

test('household context is pinned across the inventory read', async () => {
  const f = fixture();
  f.client.cloud.load = async()=>({userId: 123});
  const result = await f.run({op:'household'});
  assert.equal(result.uid, '123');
  assert.equal(result.rows.length, 1);
  assert.ok(!JSON.stringify(result).includes('private'));
  let id = 123;
  f.client.cloud.load = async()=>({userId: id++});
  await assert.rejects(f.run({op:'household'}));
  assert.deepEqual(f.writes, []);
});
