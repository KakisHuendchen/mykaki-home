// SPDX-License-Identifier: GPL-3.0-or-later
import test from 'node:test';
import assert from 'node:assert/strict';
import { auditHints } from './scene_audit_hints.mjs';

const sample = (name,summary,extra={}) => ({no:3,name,summary,enabled:true,flags:[],...extra});
const codes = (...args) => auditHints([sample(...args)]).map(x=>x.code);

test('single incompatible target is a clue, not proof',()=>{
  for (const args of [
    ['推窗器通风','定时 → 吊灯·打开'],
    ['开窗','感应到移动 → 打开壁灯'],
    ['关闭空调','定时 → 制冷设备·关闭夜灯模式'],
    ['电脑','定时 → 床边灯·关闭']
  ]) assert.deepEqual(codes(...args),['label_mismatch']);
  for (const args of [
    ['开窗帘','定时 → 吊灯·打开'],
    ['电脑桌','定时 → 打开阅读灯'],
    ['关空调夜灯','定时 → 关闭夜灯模式'],
    ['开窗就亮灯','门窗触发 → 吊灯·打开'],
    ['开窗','开窗触发 → 吊灯·打开'],
    ['开窗','定时 → 壁灯·关闭、推窗器·打开'],
    ['电脑','定时 → 打开台灯，否则 运行 #4'],
    ['电脑','定时 → 打开台灯',{flags:['unlisted']}]
  ]) assert.deepEqual(codes(...args),[]);
});

test('temperature and illumination claims use comparable directions and units',()=>{
  assert.deepEqual(codes('室温低于19℃','有人，要求 温度低于16°C [-30, 16] → 启动加热'),['label_mismatch']);
  assert.deepEqual(codes('小于19℃','温度低于19.0 °C → 设定为 23℃'),[]);
  assert.deepEqual(codes('低于19℃','温度高于16°C → 启动设备'),[]);
  assert.deepEqual(codes('低于19℃','温度低于16℃ 或 温度低于22℃ → 启动设备'),[]);
  assert.deepEqual(codes('光照低于75 LUX','照度小于 35 lx → 打开照明'),['label_mismatch']);
  assert.deepEqual(codes('照度 75lux','照度 35勒克斯 → 打开照明'),['label_mismatch']);
  assert.deepEqual(codes('低于19℃','照度低于 35lux → 调到 16℃'),[]);
});

test('absence duration is distinct from action delay',()=>{
  assert.deepEqual(codes('3分钟无人移动','9分钟无人移动 → 关闭灯光'),['label_mismatch']);
  assert.deepEqual(codes('3 分钟无人移动','无人移动持续180秒 → 关闭灯光'),[]);
  assert.deepEqual(codes('3分钟无人移动','无人移动 → 延时240秒 关闭灯光'),[]);
  assert.deepEqual(codes('灯光','延时900秒后 → 灯光关闭'),[]);
  assert.deepEqual(codes('灯光','门打开 → 延时599秒 开灯'),[]);
  assert.deepEqual(codes('灯光','门打开 → 开灯、延时600秒 关灯'),['long_delay']);
  assert.deepEqual(codes('灯光','门打开 → 延时900秒 打开、延时2小时 关闭'),['long_delay']);
});

test('test label and delay are independent, output contains no arbitrary input',()=>{
  const row=sample('SENSITIVE_测试','定时 → 延时15分钟 关闭灯',{enabled:false});
  const result=auditHints([row]);
  assert.deepEqual(result.map(({code,severity,refs})=>[code,severity,refs]),
    [['test_name','info',[3]],['long_delay','review',[3]]]);
  assert.ok(!JSON.stringify(result).includes('SENSITIVE'));
  assert.deepEqual(codes('contest','定时 → 发通知'),[]);
});

test('unknown or truncated summaries do not imply a mismatch',()=>{
  assert.deepEqual(auditHints([{},null,sample('电脑','定时 → 开灯',{no:0})]),[]);
  assert.deepEqual(codes('开窗','定时 → 打开吊灯 等6项'),[]);
  assert.deepEqual(codes('电脑','定时 → 打开壁灯 → 动作'),[]);
});
