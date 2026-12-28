// SPDX-License-Identifier: GPL-3.0-or-later
// Offline tests only. No cloud modules, account files, endpoints or devices are used.
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { handle } from './native_mijia.mjs';
import { bindCatalog, bindScenes } from './automation_catalog.mjs';

process.env.RISI_MIJIA_TZ = 'Asia/Shanghai';
const home = { name: '样例', id: 1, uid: 2 };
const target = { did: 'demo-light', model: 'yeelink.light.lamp15', room: '书房', name: '台灯', siid: 2, piid: 1 };
const sensor = { did: 'demo-sensor', model: 'demo.sensor.t', room: '门口', name: '温度计', siid: 3, piid: 1,
  property: 'environment.temperature' };
const rule = { home: home.name, name: '晚间照明', target, action: 'on', value: 0, at: '21:05', sensor: null,
  operator: 'eq', threshold: 1, start: '', end: '', weekdays: [0, 1, 2, 3, 4, 5, 6] };
const input = { op: 'probe', rule, rid: '0123abcd', native_id: '' };
const found = { status: 'found', native_id: '123456789123456789', enabled: false };
const change = { op: 'switch', native_id: found.native_id, enabled: true };
const type = (kind, key) => 'urn:miot-spec-v2:' + kind + ':' + key + ':example';
const prop = (name, format, access, iid = 1) => ({ type: type('property', name), format, access, iid });
const readWrite = ['read', 'write'];
const readNotify = ['read', 'notify'];

function fixture() {
  const devices = [target, sensor].map(d => ({ ...d, home_id: '1',
    spec_type: type('device', d === target ? 'light' : 'sensor') }));
  const property = prop('on', 'bool', readWrite);
  const temperature = { ...prop('temperature', 'float', readNotify), unit: 'celsius' };
  const action = { name: '开灯', type: 0, protocol_type: 2, sa_id: 31,
    payload: { command: target.model + '.set_properties', value: [{ siid: 2, piid: 1, value: true }] } };
  const trigger = { name_when: '温度变化', src: 'device', key: 'prop.' + sensor.model + '.3.1',
    sc_id: 32, protocol_type: 2, value_type: 3, value_operation: 2, data_ver: 3,
    attr_new: { attr_id: 9, params: { min_val: -20, max_val: 60, interval: 0.5,
      opt_list: [{ opt: '>', id: 30 }, { opt: '<', id: 31 }, { opt: '=', id: 32 }] } } };
  const writes = [], rows = [];
  const client = {
    cloud: { status: async () => ({ authenticated: true, private: 'secret' }) },
    homes: async () => [home],
    devices: async () => devices,
    spec: async d => ({ type: d.spec_type, services: [d.did === target.did ?
      { type: type('service', 'light'), iid: 2, properties: [property] } :
      { type: type('service', 'environment'), iid: 3, properties: [temperature] }] }),
    automationOptions: async d => ({ model: d.model, actions: [action], triggers: [trigger] }),
    validateValue(p, v) { assert.equal(typeof v, p.format === 'bool' ? 'boolean' : 'number'); },
    scenes: async () => structuredClone(rows),
    async saveScene(h, current, patch, commit) {
      assert.equal(h.id, home.id);
      assert.equal(commit, true);
      writes.push(structuredClone(patch));
      if (current) {
        assert.equal(current.scene_id, found.native_id);
        assert.deepEqual(current.definition, rows[0].definition);
        Object.assign(rows[0].definition, patch);
        rows[0].enable = patch.enable;
      } else {
        assert.equal(patch.enable, false);
        const definition = { ...structuredClone(patch), template_id: '0', scene_id: found.native_id, home_id: '1' };
        rows.push({ name: patch.name, scene_id: found.native_id, kind: 'automation', fullDefinition: true,
          enable: false, definition });
      }
      return { accepted: true, confirmed: true, sceneId: found.native_id, receipt: 'secret' };
    }
  };
  return { client, rows, writes, devices, property, temperature, action, trigger,
    run: (overrides = {}, edit = {}) => handle({ ...input, ...overrides, rule: { ...rule, ...edit } }, client) };
}

function deskFixture() {
  const f=fixture();
  const d={did:'motion',name:'人体传感器书桌',model:'lumi.sensor_motion.v2',room:target.room,
    property:'event.motion'};
  f.devices[1]={...d,home_id:'1'};
  Object.assign(f.trigger,{name:'有人移动',model:d.model,key:'event.lumi.sensor_motion.v2.motion',
    sc_id:'23',value_type:5,value:'',protocol_type:1,data_ver:0,value_operation:0,attr_new:null,
    spec_info:{pea_name:'motion-detected'}});
  return {...f,edit:{at:'',name:'书桌有人开挂灯',sensor:d,mode:'native_only'}};
}

test('unambiguous motion card writes an empty-valued event, stays off until verified enable',async()=>{
  const {run,edit,writes,rows}=deskFixture();
  assert.equal((await run({},edit)).status,'ready');
  assert.deepEqual(await run({op:'create'},edit),found);
  const body=writes[0],t=body.scene_trigger.triggers[0];
  assert.equal(body.name,edit.name);
  assert.equal(body.enable,false);
  assert.equal(body.timewindow,null);
  assert.deepEqual([t.key,t.sc_id,t.value_type,t.protocol_type,t.value_json,t.extra_json.did],
    ['event.motion',23,5,1,'','motion']);
  assert.deepEqual(await run(change,edit),{...found,enabled:true});
  rows[0].definition.scene_trigger.triggers[0].extra_json.did='other';
  assert.equal((await run({native_id:found.native_id},edit)).status,'conflict');
});

test('wrong sensor model, stale property and no-motion cards cannot cause a write',async()=>{
  for(const card of [{model:'other'},{key:'event.lumi.sensor_motion.v2.no_motion'},
    {value:1},{value_type:1},{sc_id:0},{only_condition:true},{name:'无人移动'}]) {
    const {run,edit,writes,trigger}=deskFixture();
    Object.assign(trigger,card);
    assert.equal((await run({},edit)).status,'unsupported');
    await run({op:'create'},edit);
    assert.equal(writes.length,0);
  }
});

test('independent button clicks warn, delayed actions and overlapping motion block',async()=>{
  const f=deskFixture();
  await f.run({op:'create'},f.edit);
  const app=external(f);
  f.rows.shift();
  const e=app.definition.scene_trigger.triggers[0];
  assert.equal((await f.run({},f.edit)).status,'conflict');
  e.extra_json={model:'lumi.sensor_switch.v2',did:'switch'};
  e.key='event.click';
  assert.deepEqual(await f.run({},f.edit),{status:'ready',possibleOverlap:true});
  app.definition.scene_action.actions[0].payload_json.delay_time=60;
  assert.equal((await f.run({},f.edit)).status,'conflict');
});

test('switch sends only scene identity and requested enable flag',async()=>{
  let calls=0;
  const client={cloud:{request:async(path,body,options)=>{
    calls++;
    assert.ok(path.endsWith('/SetSceneStatus'));
    assert.deepEqual(body,{scene_id:'109',enable:true});
    assert.equal(options.write,true);
    return true;
  }}};
  bindScenes(client);
  const ack=await client.cloud.request('/appgateway/miot/appsceneservice/AppSceneService/Edit',
    {scene_id:'109',enable:true,scene_trigger:{},scene_action:{}},{write:true});
  assert.equal(ack.scene_id,'109');
  assert.equal(calls,1);
});

test('status uses only provider login status and sanitizes failures', async () => {
  const { client, run } = fixture();
  client.homes = () => assert.fail('unexpected home query');
  assert.deepEqual(await run({ op: 'status' }), { status: 'ready' });
  for (const [code, status] of [['AUTH', 'unavailable'], ['NETWORK', 'unknown']]) {
    client.cloud.status = async () => { throw Object.assign(new Error('secret'), { code }); };
    const result = await run({ op: 'status' });
    assert.equal(result.status, status);
    assert.doesNotMatch(JSON.stringify(result), /secret/);
  }
});

test('independent sensor and timer may coincide, but feedback, unknowns and duplicates block', async () => {
  const f = fixture();
  await f.run({ op: 'create' });
  const ext = external(f);
  const e = ext.definition.scene_trigger.triggers[0];
  e.src = 'device';
  e.extra_json = { did: sensor.did };
  assert.deepEqual(await f.run(change), { ...found, enabled: true, possibleOverlap: true });
  f.rows.shift();
  assert.deepEqual(await f.run(), { status: 'ready', possibleOverlap: true });
  f.action.black_dids = [target.did];
  assert.equal((await f.run()).possibleOverlap, true);
  e.extra_json.did = target.did;
  assert.equal((await f.run()).status, 'conflict');
  e.extra_json = {};
  assert.equal((await f.run()).status, 'conflict');
  e.src = 'timer';
  assert.equal((await f.run()).status, 'conflict');
});

test('catalogue binds the household and device, de-duplicates pages and rejects a stalled cursor', async () => {
  const f = fixture(), item = f.devices[0];
  let pages = 0;
  f.client.cloud.request = async (path, body) => {
    assert.match(path, /GetSceneTCAConfigV3$/);
    assert.deepEqual(body.home_data_list, [{home_id: '1', owner_uid: '2', did: [item.did]}]);
    const group = {model:item.model, dids:[item.did], value:{action_list:[f.action]}};
    const other = {...group, dids:['other'], value:{action_list:[{}]}};
    return {TCA_list: {model_TCA_list: [group, other]}, has_more: ++pages !== 2, max_home_id:1, max_did:'next'};
  };
  bindCatalog(f.client);
  await assert.rejects(f.client.automationOptions(item));
  await f.client.homes();
  await assert.rejects(f.client.automationOptions({...item,home_id:3}));
  assert.deepEqual((await f.client.automationOptions(item)).actions,[f.action]);
  assert.equal(pages,2);
  await assert.rejects(f.client.automationOptions(item),/Partial/);
});

test('both lists agree on every automation and detect hidden entries or stale summaries', async () => {
  const f = fixture();
  const row = {scene_id:'987',home_id:'1',enable:true,name:'自动化'};
  const manual = {...row,scene_id:'123',name:'手动显示名'};
  const full = {scene_info_list:[{...row},{...manual,name:'手动内部名'}]};
  const simple = {manual_scene_info_list:[manual],auto_scene_info_list:[row]};
  f.client.cloud.request = async (path,args) => {
    assert.equal(args.home_id, '1');
    return path.endsWith('GetSceneList') ? full : simple;
  };
  bindScenes(f.client);
  assert.equal((await f.client.scenes(home)).length,2);
  assert.equal((await f.run({}, {name:'手动内部名'})).status,'conflict');
  row.enable = false;
  await assert.rejects(f.client.scenes(home));
  row.enable = true;
  row.name = '别名';
  await assert.rejects(f.client.scenes(home));
  simple.auto_scene_info_list = [];
  await assert.rejects(f.client.scenes(home));
  full.scene_info_list.shift();
  full.has_more = true;
  await assert.rejects(f.client.scenes(home));
});

test('only a known Edit rejection during disabled creation can request fallback', async () => {
  for (const [code,serverCode,status] of [['API',-401300002,'rejected'],['AUTH',-401300002,'unknown'],
      ['UNKNOWN',-401300002,'unknown'],['API',401,'unknown'],['API',-1,'unknown']]) {
    const f = fixture();
    let edits = 0;
    f.client.cloud.request = async (path,body,opts) => {
      if (!opts?.write) return path.endsWith('GetSceneList') ? {scene_info_list:[]} :
        {manual_scene_info_list:[],auto_scene_info_list:[]};
      edits++;
      assert.equal(body.enable,false);
      assert.equal(body.scene_id,undefined);
      assert.equal(body.scene_name,body.name);
      throw Object.assign(new Error('secret'),{code,details:{serverCode}});
    };
    bindScenes(f.client);
    f.client.saveScene = async (h,row,body) => f.client.cloud.request(
      '/appgateway/miot/appsceneservice/AppSceneService/Edit', {...body,scene_id:'0'}, {write:true});
    const result = await f.run({op:'create'});
    assert.equal(result.status,status);
    assert.equal(edits,1);
    assert.doesNotMatch(JSON.stringify(result),/secret/);
  }
});

test('disabled native test preserves exact name and only binds the verified ID', async () => {
  const f=fixture(), edit={mode:'native_disabled',name:'挂灯原生测试'};
  assert.deepEqual(await f.run({op:'create'},edit),found);
  assert.equal(f.writes.length,1);
  assert.equal(f.writes[0].enable,false);
  assert.equal(f.writes[0].name,edit.name);
  assert.equal(f.writes[0].scene_trigger.triggers[0].name,'21:05 每天');
  assert.equal(f.writes[0].type,1);
  assert.deepEqual(await f.run({native_id:found.native_id},edit),found);
  assert.equal((await f.run({},edit)).status,'conflict');
  assert.equal((await f.run({native_id:'999'},edit)).status,'missing');
  assert.equal(f.writes.length,1);
});

test('daily create is disabled, reconciled by ID, then explicitly enabled once', async () => {
  const { run, writes, rows } = fixture();
  assert.deepEqual(await run(), { status: 'ready' });
  assert.equal(writes.length, 0);
  assert.deepEqual(await run({ op: 'create' }), found);
  const body = writes[0];
  assert.equal(body.name, '[Risi-0123abcd] 晚间照明');
  assert.equal(body.scene_trigger.triggers[0].value_json, '0 5 21 * * * *');
  assert.equal(body.scene_trigger.triggers[0].sc_id, 12);
  assert.equal(body.timewindow.from, '0 0 0 * * * *');
  assert.deepEqual(body.scene_action.actions[0].payload_json.value,
    [{ did: target.did, siid: 2, piid: 1, value: true }]);
  rows[0].definition.scene_action.actions[0].id = 99;
  assert.deepEqual(await run(), found);
  assert.deepEqual(await run(change), { ...found, enabled: true });
  assert.deepEqual(await run(change), { ...found, enabled: true });
  assert.deepEqual(writes.slice(1), [{ enable: true }]);
  assert.deepEqual(await run({ ...change, enabled: false }), found);
});

test('numeric action requires the spec and card step; off stays boolean', async () => {
  const a = fixture();
  a.action.payload.value[0].value = false;
  assert.deepEqual(await a.run({ op: 'create' }, { action: 'off' }), found);
  for (const [action, unit, value] of [['brightness', 'percentage', 70], ['color_temperature', 'kelvin', 4000]]) {
    const f = fixture();
    Object.assign(f.property, prop(action.replace('_', '-'), 'uint16', readWrite),
      { unit, 'value-range': [0, 6000, 1] });
    f.action.payload.attr = { attr_id: 2001, params: { json_val_tag: 'equal', min_val: 0, max_val: 6000, interval: 10 } };
    assert.equal((await f.run({}, { action, value: value + 1 })).status, 'unsupported');
    assert.deepEqual(await f.run({ op: 'create' }, { action, value }), found);
    assert.equal(f.writes[0].scene_action.actions[0].payload_json.value[0].value, value);
  }
});

test('sensor operator and card options, Monday and Sunday, overnight window', async () => {
  for (const [operator, vid, expected] of [['gt', 30, { min: 20.5, max: 60 }],
    ['lt', 31, { min: -20, max: 20.5 }], ['eq', 32, 20.5]]) {
    const { run, writes } = fixture();
    const edit = { sensor, at: '', operator, threshold: 20.5, weekdays: [0, 6], start: '22:15', end: '06:00' };
    assert.deepEqual(await run({ op: 'create' }, edit), found);
    const event = writes[0].scene_trigger.triggers[0];
    assert.equal(event.key, 'prop.3.1');
    assert.equal(event.extra_json.did, sensor.did);
    assert.deepEqual(event.value_json, expected);
    assert.deepEqual(event.option_ids, [{ kid: 9, vid }]);
    assert.equal(writes[0].timewindow.from, '0 15 22 * * 0,1 *');
    assert.equal(writes[0].timewindow.to, '0 0 6 * * * *');
  }
});

test('threshold cards preserve direction and strict vs inclusive semantics',async()=>{
  const f = fixture();
  Object.assign(f.trigger,{value_type:99,spec_info:{spec_value:[{opt:'>='}]},
    attr_new:{attr_id:1001,params:{min_val:-20,max_val:80,degree:'celsius',interval:1,json_val_tag:'max'}}});
  const e = {sensor,at:'',threshold:28,operator:'gte'};
  assert.equal((await f.run({},e)).status,'ready');
  for (const operator of ['gt','lt','lte'])
    assert.equal((await f.run({},{...e,operator})).status,'unsupported');
  f.trigger.attr_new.params.json_val_tag = 'min';
  assert.equal((await f.run({},e)).status,'unsupported');
  assert.equal(f.writes.length,0);
});

test('only supported property triggers may write; boolean false is retained', async () => {
  const f = fixture();
  Object.assign(f.temperature, prop('contact-state', 'bool', readNotify));
  delete f.trigger.attr_new;
  Object.assign(f.trigger, { value_type: 4, value: false, is_condition_only: true });
  const edit = { sensor: { ...sensor, property: 'environment.contact-state' }, at: '', threshold: 0 };
  assert.equal((await f.run({}, edit)).status, 'unsupported');
  f.trigger.is_condition_only = false;
  assert.deepEqual(await f.run({ op: 'create' }, edit), found);
  assert.equal(f.writes[0].scene_trigger.triggers[0].value_json, false);
});

test('ambiguous homes, wrong bindings, denied cards and network failures never write', async () => {
  for (const [status, breakIt] of [
    ['conflict', f => { f.client.homes = async () => [home, home]; }],
    ['conflict', f => { f.devices[0].home_id = '9'; }],
    ['conflict', f => { f.devices[0].room = '不同'; }],
    ['conflict', f => { f.devices[0].model = 'other'; }],
    ['unsupported', f => { f.action.black_dids = [target.did]; }],
    ['unsupported', f => { f.action.payload.value[0].value = false; }],
    ['unknown', f => { f.client.spec = async () => { throw new Error('secret'); }; }]
  ]) {
    const f = fixture();
    breakIt(f);
    assert.equal((await f.run()).status, status);
    assert.equal((await f.run({ op: 'create' })).status, 'unknown');
    assert.equal(f.writes.length, 0);
  }
});

test('no switching by name or unbound ID; no takeover of edited, replaced or duplicate scenes', async () => {
  for (const edit of [
    s => { s.name = '用户自建'; },
    s => { s.definition.scene_action.actions[0].payload_json.value[0].value = false; },
    s => { s.definition.scene_else_action = s.definition.scene_action; },
    s => { s.definition.timewindow.from = '0 0 10 * * * *'; },
    s => { s.definition.scene_trigger.triggers[0].duration = 1; },
    s => { s.definition.scene_condition.conditions.push({}); }
  ]) {
    const f = fixture();
    await f.run({ op: 'create' });
    edit(f.rows[0]);
    assert.equal((await f.run(change)).status, 'conflict');
    assert.equal(f.writes.length, 1);
  }
  const f = fixture();
  await f.run({ op: 'create' });
  assert.equal((await f.run({ ...change, native_id: '' })).status, 'conflict');
  assert.equal((await f.run({ ...change, native_id: '999' })).status, 'missing');
  f.rows[0].name = '另一个名字';
  f.rows[0].enable = f.rows[0].definition.enable = true;
  assert.equal((await f.run()).status, 'conflict');
  assert.equal(f.writes.length, 1);
});

test('uncertain outcomes never replay, register an enabled creation or report unsupported', async () => {
  for (const mode of ['timeout', 'id', 'enable', 'missing']) {
    const f = fixture(), save = f.client.saveScene;
    f.client.saveScene = async (...args) => {
      const ack = await save(...args);
      if (mode === 'timeout') throw Object.assign(new Error('secret'), { code: 'UNSUPPORTED' });
      if (mode === 'id') ack.sceneId = '456';
      if (mode === 'enable') f.rows[0].enable = f.rows[0].definition.enable = true;
      if (mode === 'missing') f.rows.length = 0;
      return ack;
    };
    assert.equal((await f.run({ op: 'create' })).status, 'unknown');
    if (mode === 'timeout') assert.deepEqual(await f.run(), found);
    assert.equal(f.writes.length, 1);
  }
});

test('malformed stdin returns a single sanitized JSON object without importing providers', () => {
  const file = fileURLToPath(new URL('./native_mijia.mjs', import.meta.url));
  const p = spawnSync(process.execPath, [file], { input: '{secret', encoding: 'utf8' });
  assert.equal(p.status, 0);
  assert.equal(p.stderr, '');
  assert.equal(JSON.parse(p.stdout).status, 'unknown');
  assert.doesNotMatch(p.stdout, /secret/);
});

// An independently edited App rule, never a managed ID.
function external(f, sceneId = '77', kind = 'automation') {
  const row = structuredClone(f.rows[0]);
  row.scene_id = row.definition.scene_id = sceneId;
  row.name = row.definition.name = '手机规则' + sceneId;
  row.enable = row.definition.enable = true;
  row.kind = kind;
  f.rows.push(row);
  return row;
}

test('recheck before enabling, ignore disabled rows, keep pause and probe usable', async () => {
  const f = fixture();
  await f.run({ op: 'create' });
  const other = external(f);
  assert.equal((await f.run(change)).status, 'conflict');
  assert.equal(f.writes.length, 1);
  other.enable = other.definition.enable = false;
  assert.deepEqual(await f.run(change), { ...found, enabled: true });
  other.enable = other.definition.enable = true;
  assert.deepEqual(await f.run(), { ...found, enabled: true });
  assert.deepEqual(await f.run({ ...change, enabled: false }), found);
  assert.equal(f.writes.length, 3);
  f.rows.pop();
  const read = f.client.scenes;
  let reads = 0;
  f.client.scenes = async () => {
    if (++reads === 2) external(f);
    return read();
  };
  assert.equal((await f.run(change)).status, 'conflict');
  assert.equal(f.writes.length, 3);
});

test('manual calls including an indirect else branch are checked; unrelated lamps do not block', async () => {
  const f = fixture();
  await f.run({ op: 'create' });
  const automation = external(f), first = external(f, '78', 'manual'), second = external(f, '79', 'manual');
  const call = scene_id => ({ type: 2, payload_json: JSON.stringify({ scene_id, delay_time: 0 }) });
  automation.definition.scene_action = { actions: [{ type: 1 }] };
  automation.definition.scene_else_action = JSON.stringify({ actions: [call('78')] });
  first.definition.scene_action.actions = [call('79')];
  assert.equal((await f.run(change)).status, 'conflict');
  const payload = second.definition.scene_action.actions[0].payload_json;
  payload.did = payload.value[0].did = 'another-lamp';
  automation.definition.scene_trigger = '{broken but unrelated';
  assert.deepEqual(await f.run(change), { ...found, enabled: true });
});

test('weekly trigger intersection, boundary minutes, overnight windows and delayed actions', async () => {
  const f = fixture(), edit = { at: '00:05', weekdays: [6] };
  await f.run({ op: 'create' }, edit);
  const other = external(f).definition;
  other.timewindow.from = '0 0 0 * * 1 *'; // Monday only
  assert.deepEqual(await f.run(change, edit), { ...found, enabled: true });
  await f.run({ ...change, enabled: false }, edit);
  other.timewindow.from = '0 30 23 * * 6 *'; // Saturday into Sunday
  other.timewindow.to = '0 6 0 * * * *';
  assert.equal((await f.run(change, edit)).status, 'conflict');
  other.timewindow.to = '0 5 0 * * * *';
  assert.deepEqual(await f.run(change, edit), { ...found, enabled: true });
  await f.run({ ...change, enabled: false }, edit);
  other.scene_trigger.triggers[0].value_json = '0 55 23 * * 6 *';
  other.scene_action.actions[0].payload_json.delay_time = 600;
  assert.equal((await f.run(change, edit)).status, 'conflict');
});

test('same sensor overlapping thresholds conflict, strictly disjoint ranges and windows pass', async () => {
  const f = fixture(), edit = { sensor, at: '', operator: 'gt', threshold: 20, start: '20:00', end: '23:00' };
  await f.run({ op: 'create' }, edit);
  const other = external(f).definition;
  const e = other.scene_trigger.triggers[0];
  e.value_json = { min: 24, max: 60 };
  assert.equal((await f.run(change, edit)).status, 'conflict');
  e.value_json = { min: -20, max: 21 };
  assert.equal((await f.run(change, edit)).status, 'conflict');
  e.value_json.max = 20;
  assert.deepEqual(await f.run(change, edit), { ...found, enabled: true });
  await f.run({ ...change, enabled: false }, edit);
  e.value_json.max = 30;
  other.timewindow.from = '0 0 23 * * * *';
  other.timewindow.to = '0 0 1 * * * *';
  assert.deepEqual(await f.run(change, edit), { ...found, enabled: true });
});

test('fixed numeric relative cards are never treated as absolute brightness or temperature', async () => {
  for (const [action, unit, value] of [['brightness', 'percentage', 98], ['brightness', 'percentage', 2],
    ['color_temperature', 'kelvin', 6498], ['color_temperature', 'kelvin', 2702]]) {
    const f = fixture();
    Object.assign(f.property, prop(action.replace('_', '-'), 'uint16', readWrite),
      { unit, 'value-range': [0, 7000, 1] });
    f.action.payload.value[0].value = value;
    assert.equal((await f.run({}, { action, value })).status, 'unsupported');
    assert.equal(f.writes.length, 0);
  }
});

test('App metadata and serialized fields do not mask a changed command or delay', async () => {
  const f = fixture();
  await f.run({ op: 'create' });
  const d = f.rows[0].definition;
  Object.assign(d, { type: 1, meta: { display: 'example' }, extra: '{}', timespan: [] });
  d.scene_trigger.express = 0;
  d.scene_action.mode = 0;
  d.scene_condition.express = 1;
  d.scene_trigger = JSON.stringify(d.scene_trigger);
  const a = d.scene_action.actions[0], p = a.payload_json;
  a.payload_json = JSON.stringify({ ...p, uid: 'metadata', device_name: 'display' });
  assert.deepEqual(await f.run(), found);
  d.scene_action.mode = 2;
  assert.equal((await f.run(change)).status, 'conflict');
  d.scene_action.mode = 0;
  for (const fields of [{ command: 'action' }, { delay_time: 5 }, { scene_id: '999' }]) {
    a.payload_json = JSON.stringify({ ...p, ...fields });
    assert.equal((await f.run(change)).status, 'conflict');
  }
  assert.equal(f.writes.length, 1);
});
