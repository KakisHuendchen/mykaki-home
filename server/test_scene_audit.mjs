// SPDX-License-Identifier: GPL-3.0-or-later
import test from 'node:test';
import assert from 'node:assert/strict';
import {audit} from './scene_audit.mjs';

function fixture() {
  const now = Math.floor(Date.now()/1000);
  const input = {op:'audit',rule:{scope:'rules',account_id:'11',home:'测试家',home_id:'22',devices:[
    {did:'private-a',name:'台灯',online:false,home_id:'22'}]}};
  const calls = [], rows = [];
  const home = {uid:33,id:22,name:'测试家'};
  const client = {
    homes:async()=>[home],scenes:async()=>rows,
    cloud:{load:async()=>({userId:11}), perform: async(path, params)=>{
      calls.push([path,params]);return {history:[{time:now-100,userSceneId:'100000001',details:'HIDDEN'}]};
    }}
  };
  function add(name,enable,actions,kind='automation') {
    const scene_id=String(100000001+rows.length);
    const definition={scene_id,enable,name,home_id:'22',scene_trigger:{express:1,triggers:[
      {src:'timer',key:'timer.crontab',value_json:'0 0 8 * * * *'}]},
      scene_condition:null,scene_action:{mode:1,actions}};
    rows.push({scene_id,name,enable,kind,fullDefinition:true,definition});
    return definition;
  }
  const action={type:0,name:'打开',protocol_type:2,payload_json:{did:'private-a',command:'set_properties',
                   value:[{siid:2,piid:1,value:true}]}};
  add('早晨',true,[action]);
  add('早晨',true,[action]);
  add('夏季',false,[{type:1,payload_json:{desc:'HIDDEN'}}]);
  add('备用',false,[{type:2,payload_json:{scene_id:'456789012'}}]);
  add('人工切换',true,[{type:3,payload_json:{scene_id:'100000003',enable:true}}],'manual');
  return {input,rows,calls,client,run:()=>audit(input,client)};
}
test('all automations, private identifiers removed, no history without additional grant',async()=>{
  const f=fixture(), r=await f.run();
  assert.equal(r.total,4); assert.equal(r.enabled,2);assert.equal(r.usage,'not_requested');
  assert.equal(f.calls.length,0);assert.equal(r.rules[0].records,undefined);
  assert.match(r.rules[0].summary,/08:00.*台灯/);
  assert.ok(r.rules[0].flags.includes('offline') && r.rules[0].flags.includes('same_name'));
  assert.deepEqual(r.findings[0].refs,[1,2]);assert.equal(r.findings[0].code,'duplicate');
  assert.ok(r.rules[2].flags.includes('referenced') && !r.rules[2].flags.includes('parked'));
  assert.ok(r.rules[3].flags.includes('missing_scene') && r.rules[3].flags.includes('parked'));
  assert.doesNotMatch(JSON.stringify(r),/private-a|HIDDEN|10000000|456789012|人工切换/);
});
test('only one history page, no records never means discard',async()=>{
  const f=fixture();f.input.rule.scope='usage';
  const r=await f.run();
  assert.equal(f.calls.length,1);
  assert.deepEqual(r.rules.map(x=>x.records),[1,0,0,0]);
  assert.ok(r.rules[1].flags.includes('not_seen'));
  assert.doesNotMatch(JSON.stringify(r),/HIDDEN|10000000/);
});
test('bad scopes, account and cross-home rows fail before history',async()=>{
  for(const change of [f=>{f.input.rule.scope='all'},f=>{f.input.rule.account_id='55'},
      f=>{f.rows[4].definition.home_id='55'},f=>{f.input.rule.devices[0].home_id='55'},
      f=>{f.input.confirmed=true},f=>{f.rows[0].fullDefinition=false}]) {
    const f=fixture(); f.input.rule.scope='usage'; change(f);
    assert.notEqual((await f.run()).status,'audit');assert.equal(f.calls.length,0);
  }
});
test('string-encoded groups, missing devices and nested references',async()=>{
  const f=fixture(), d=f.rows[0].definition;
  d.scene_condition=JSON.stringify({conditions:[{src:'device',extra_json:'{"did":"private-x"}'}]});
  d.scene_action=JSON.stringify({actions:[{type:3,nested_scene_info:{scene_id:'100000004'},payload_json:'{"enable":true}'}]});
  d.scene_else_action={};
  const r=await f.run();
  assert.ok(r.rules[0].flags.includes('unlisted'));assert.deepEqual(r.rules[3].callers,[1]);
  assert.ok(!r.rules[3].flags.includes('parked'));
});

test('review stale hints without fetching extra data and omit private credential labels',async()=>{
  const f=fixture(), r=f.rows[0];
  r.definition.name=r.name='关空调 测试';
  r.definition.scene_action={actions:[{type:0,name:'关闭夜灯模式',payload_json:{delay_time:900,did:'private-a'}}]};
  const t=f.rows[1];
  t.definition.name=t.name='指纹 04开锁';
  const out=await f.run();
  assert.ok(['test_name','label_mismatch','long_delay'].every(code=>out.findings.some(x=>x.code===code)));
  assert.doesNotMatch(JSON.stringify(out),/指纹 04|private-a/);
  assert.equal(f.calls.length,0);
});
