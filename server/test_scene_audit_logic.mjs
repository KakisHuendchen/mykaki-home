// SPDX-License-Identifier: GPL-3.0-or-later
import test from 'node:test';
import assert from 'node:assert/strict';
import { auditLogic } from './scene_audit_logic.mjs';

const timer = (hour=8) => ({src:'timer',key:'timer.crontab',
  value_json:'0 0 '+hour+' * * * *',extra_json:{time_zone:'Asia/Shanghai'}});
const condition = (value,did='meter') => ({src:'device', key:'prop.2.1', extra_json:{did}, value_json:value});
const write = (value,did='private-lamp') => ({type:0,protocol_type:2,payload_json:{
  command:'set_properties',did,value:[{siid:2,piid:1,did,value}]}});
const call = id => ({type:2,payload_json:{scene_id:id}});
function rule(id,value,changes={}) {
  const definition = {scene_id:id,home_id:'1001',enable:true,name:'private title '+id,
    scene_trigger:{express:1,triggers:[timer()]},scene_action:{mode:1,actions:[write(value)]},
    scene_condition:{express:0,conditions:[]}, ...changes};
  return {scene_id:id,kind:'automation',fullDefinition:true,definition,enable:definition.enable};
}
const codes = (...rows) => auditLogic(rows).map(f => f.code);

test('duplicate names ignored, true copies and conflicting absolute writes distinguished',()=>{
  const a = rule('1',true), b = rule('2',true,{update_time:99}), c = rule('3',false);
  c.definition.name = a.definition.name;
  const result = auditLogic([a,b,c]);
  assert.deepEqual(result.map(f=>[f.code,f.ids]),[['duplicate',['1','2']],['opposite',['1','3']]]);
  assert.equal(result[1].severity,'high');
  assert.ok(!JSON.stringify(result).includes('private'));
  assert.deepEqual(codes(rule('1',18),rule('2',20)),['different_value']);
  assert.deepEqual(codes(a,rule('2',1)),[]);
});

test('disabled, different homes, hours, conditions or time windows never establish a conflict',()=>{
  for (const changes of [{enable:false},{home_id:'1002'},{timewindow:{from:'0 0 9 * * * *'}},
       {scene_trigger:{express:1,triggers:[timer(9)]}},
       {scene_condition:{express:0,conditions:[condition({min:-20,max:18})]}}]) {
    assert.deepEqual(codes(rule('1',true),rule('2',false,changes)),[]);
  }
});

test('conditional alternate branches and unknown, delayed or relative commands are not fixed writes',()=>{
  for (const modifier of [a=>a.type=3,a=>a.payload_json.delay_time=2,a=>a.payload_json.command='toggle',
                           a=>a.operation='toggle',a=>a.payload_json.attr={},a=>a.payload_json.value[0].operation=1,
                           a=>a.payload_json.value[0].did='other']) {
    const b=rule('2',false);
    modifier(b.definition.scene_action.actions[0]);
    assert.deepEqual(codes(rule('1',true),b),[]);
  }
  assert.deepEqual(codes(rule('1',true),rule('2',false,{scene_else_action:{actions:[write(true)]}})),[]);
});

test('AND state contradiction requires disjoint intervals for the same device and property',()=>{
  const cold=condition({min:-20,max:18}), hot=condition({min:22,max:60});
  function check(conditions,express=0) {
    return codes(rule('1',true,{scene_condition:{express,conditions}}));
  }
  assert.deepEqual(check([cold,hot]),['contradiction']);
  assert.deepEqual(check([cold,hot],1),[]);
  assert.deepEqual(check([cold,condition({min:18,max:60})]),[]);
  assert.deepEqual(check([cold,condition(20,'elsewhere')]),[]);
  assert.deepEqual(check([cold,{...hot,duration:10}]),[]);
  const conditions={express:0,conditions:[hot]};
  assert.deepEqual(codes(rule('1',true,{scene_trigger:{triggers:[cold]},scene_condition:conditions})),['contradiction']);
  assert.deepEqual(codes(rule('1',true,{scene_trigger:{express:1,triggers:[cold,timer()]},scene_condition:conditions})),[]);
});

test('scene references include manual steps, never report switching a rule as calling it',()=>{
  const a=rule('1',true,{scene_action:{actions:[call('2')]}}),
    b=rule('2',true,{scene_action:{actions:[call('3')]}}),
    c=rule('3',true,{scene_action:{actions:[call('1')]}});
  b.kind='manual';
  const findings = auditLogic([a,b,c]);
  assert.deepEqual(findings.map(f=>[f.code,f.ids]),[['scene_cycle',['1','3']]]);
  c.definition.scene_action.actions[0].type=3;
  assert.deepEqual(codes(a,b,c),[]);
  c.definition.scene_action.actions[0].type=2;
  c.definition.enable=false;
  assert.deepEqual(codes(a,b,c),[]);
});

test('device cycle is only a review hint, requires a matching trigger, not a guard',()=>{
  const pair=(id,from,to)=>rule(id,true,{scene_trigger:{triggers:[condition(true,from)]},
    scene_action:{actions:[write(true,to)]}});
  const a=pair('1','source','target'), b=pair('2','target','source');
  const [finding]=auditLogic([a,b]);
  assert.equal(finding.code,'device_cycle');
  assert.equal(finding.severity,'review');
  b.definition.scene_trigger.triggers[0].value_json=false;
  assert.deepEqual(codes(a,b),[]);
  b.definition.scene_trigger.triggers=[timer()];
  b.definition.scene_condition.conditions=[condition(true,'target')];
  assert.deepEqual(codes(a,b),[]);
});

test('bounded analysis reports excess and malformed input without mutating snapshots',()=>{
  const rows=Array.from({length:250},(_,i)=>rule(String(i+1),true));
  const before=JSON.stringify(rows);
  const results=auditLogic(rows);
  assert.equal(results.at(-1).code,'limited');
  assert.ok(results.length<=121);
  assert.equal(JSON.stringify(rows),before);
  assert.deepEqual(codes(null,{kind:'automation',definition:{}}),['limited']);
});
