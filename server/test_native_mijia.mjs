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

function compoundFixture() {
  const f = fixture(), desk = deskFixture();
  const motion = desk.edit.sensor;
  const second = {...target, did:'demo-light-2', name:'落地灯'};
  f.devices.push(desk.devices[1], {...f.devices[0], ...second});
  const {spec, automationOptions} = f.client;
  f.client.spec = device => spec(device.did === second.did ? f.devices[0] : device);
  f.client.automationOptions = device => device.did === motion.did ?
    desk.client.automationOptions(device) : automationOptions(device);
  const guard = {sensor, operator:'lt', threshold:18};
  const step = {target:second, action:'on', value:0};
  const extra = {logic:'all', conditions:[guard], actions:[step]};
  f.trigger.name_if = '当前温度';
  const edit = {...desk.edit, name:'书房联动', native_extra:extra};
  return {...f, edit, extra, guard, step, motion, second};
}

test('motion plus temperature uses a state guard and two ordered actions in a single disabled scene', async () => {
  const f = compoundFixture();
  assert.deepEqual(await f.run({}, f.edit), {status:'ready'});
  assert.deepEqual(await f.run({op:'create'}, f.edit), found);
  assert.equal(f.writes.length, 1);
  const scene = f.writes[0];
  assert.equal(scene.enable, false);
  assert.equal(scene.scene_trigger.express, 1);
  assert.deepEqual(scene.scene_trigger.triggers.map(t => t.key), ['event.motion']);
  assert.equal(scene.scene_condition.express, 0);
  const [c] = scene.scene_condition.conditions;
  assert.equal(c.key, 'prop.3.1');
  assert.equal(c.extra_json.did, sensor.did);
  assert.deepEqual(c.value_json, {min:-20, max:18});
  assert.deepEqual(c.option_ids, [{kid:9, vid:31}]);
  assert.equal(scene.scene_action.mode, 1);
  assert.deepEqual(scene.scene_action.actions.map(a => [a.order, a.id, a.payload_json.did]),
    [[1, 1, target.did], [2, 2, f.second.did]]);
  assert.deepEqual(await f.run(change, f.edit), {...found, enabled:true});
});

test('a timer can use a read-only state guard, and any exposes parallel triggers only', async () => {
  const f = compoundFixture();
  f.trigger.only_condition = true;
  f.temperature.access = ['read'];
  assert.deepEqual(await f.run({op:'create'}, {native_extra:f.extra}), found);
  assert.equal(f.writes[0].scene_trigger.triggers[0].src, 'timer');
  assert.equal(f.writes[0].scene_condition.conditions.length, 1);
  const g = compoundFixture();
  g.extra.logic = 'any';
  g.trigger.only_condition = true;
  assert.equal((await g.run({}, g.edit)).status, 'unsupported');
  g.trigger.only_condition = false;
  assert.deepEqual(await g.run({op:'create'}, g.edit), found);
  const d = g.rows[0].definition;
  assert.equal(d.scene_trigger.express, 1);
  assert.deepEqual(d.scene_trigger.triggers.map(t => [t.order, t.key]), [[1,'event.motion'],[2,'prop.3.1']]);
  assert.deepEqual(d.scene_condition.conditions, []);
  d.scene_trigger.express = 0;
  assert.equal((await g.run(change, g.edit)).status, 'conflict');
});

test('motion plus a native legacy climate guard retains the exact card and unit semantics', async () => {
  const f = compoundFixture();
  const model = 'cleargrass.sensor_ht.dk1';
  f.guard.sensor = {...sensor, model, property:'temperature-humidity-sensor.temperature'};
  f.devices[1] = {...f.devices[1], ...f.guard.sensor};
  const spec = f.client.spec;
  f.client.spec = async item => {
    const result = await spec(item);
    if (item.did === sensor.did) result.services[0].type = type('service','temperature-humidity-sensor');
    return result;
  };
  f.trigger.name_if = '';
  Object.assign(f.trigger, {model, name:'低于指定温度', key:'prop.' + model + '.temperature',
    sc_id:'473', protocol_type:1, value_type:99, value_operation:0, can_sustained:true,
    attr_new:{attr_id:1001, params:{min_val:-9, max_val:60, interval:1, degree:'℃', json_val_tag:'min'}}});
  f.guard.operator = 'lte';
  assert.equal((await f.run({}, f.edit)).status, 'unsupported');
  f.guard.operator = 'lt';
  assert.deepEqual(await f.run({op:'create'}, f.edit), found);
  const [c] = f.writes[0].scene_condition.conditions;
  assert.deepEqual([c.key, c.protocol_type, c.value_type, c.sc_id, c.value_json],
    ['prop.temperature', 1, 3, 473, {min:-9, max:18}]);
});

test('multiple simultaneous guards require AND and checking the complete second predicate', async () => {
  const f = compoundFixture();
  const other = {...sensor, did:'other-sensor', name:'另一支温度计'};
  f.devices.push({...f.devices[1], ...other});
  f.extra.conditions.push({sensor:other, operator:'gt', threshold:22});
  assert.deepEqual(await f.run({op:'create'}, f.edit), found);
  const group = f.rows[0].definition.scene_condition;
  assert.equal(group.express, 0);
  assert.deepEqual(group.conditions.map(c => [c.order, c.extra_json.did]), [[1,sensor.did],[2,other.did]]);
  group.express = 1;
  assert.equal((await f.run(change, f.edit)).status, 'conflict');
  group.express = 0;
  group.conditions[1].duration = 1;
  assert.equal((await f.run(change, f.edit)).status, 'conflict');
});

test('guards require verified state semantics, no instant event or date becomes a weekly schedule', async () => {
  for (const alter of [
    f => {delete f.trigger.name_if; f.trigger.tr_id = 12;},
    f => {f.trigger.tr_id = 101;},
    f => {f.extra.once_date = '2030-01-01';},
    f => {f.guard.operator = 'lte';},
    f => {f.step.action = 'off';},
    f => {
      Object.assign(f.edit, {sensor, operator:'lt', threshold:18});
      Object.assign(f.guard, {sensor:f.motion, operator:'eq', threshold:1});
    }
  ]) {
    const f = compoundFixture();
    alter(f);
    assert.equal((await f.run({}, f.edit)).status, 'unsupported', String(alter));
    await f.run({op:'create'}, f.edit);
    assert.equal(f.writes.length, 0);
  }
});

test('no dropped clauses, overwritten properties, wrong household, or feedback on later steps', async () => {
  for (const alter of [
    f => {f.extra.logic = 'xor';},
    f => {f.extra.duration = 60;},
    f => {f.guard.since = 60;},
    f => {f.extra.conditions.push(f.guard);},
    f => {f.step.delay = 10;},
    f => {f.step.target = target;},
    f => {f.step.target.did = f.motion.did;},
    f => {f.devices[3].home_id = '999';}
  ]) {
    const f = compoundFixture();
    alter(f);
    assert.equal((await f.run({}, f.edit)).status, 'conflict', String(alter));
    await f.run({op:'create'}, f.edit);
    assert.equal(f.writes.length, 0);
  }
});

test('all targets and OR branches take part in overlap checks, including after creation', async () => {
  const f = compoundFixture();
  f.extra.logic = 'any';
  await f.run({op:'create'}, f.edit);
  const other = external(f).definition;
  other.scene_action.actions.shift();
  const trigger = other.scene_trigger.triggers[0];
  Object.assign(trigger, {key:'event.click', extra_json:{model:'lumi.sensor_switch.v2', did:'button'}});
  other.scene_trigger.triggers.pop();
  // A verified same-value write to the second target is only a warning.
  // A contradictory action on that target still blocks both paths.
  const original = f.rows.shift();
  assert.deepEqual(await f.run({}, f.edit), {status:'ready', possibleOverlap:true});
  f.rows.unshift(original);
  other.scene_action.actions[0].payload_json.value[0].value = false;
  assert.equal((await f.run(change, f.edit)).status, 'conflict');
  f.rows.shift();
  assert.equal((await f.run({}, f.edit)).status, 'conflict');
  assert.equal(f.writes.length, 1);
});

test('all guards, action values, ordering and mode are rechecked before enabling or deleting', async () => {
  for (const alter of [
    d => {d.scene_condition.conditions[0].value_json.max = 30;},
    d => {d.scene_condition.conditions[0].option_ids = [];},
    d => {d.scene_condition.conditions = [];},
    d => {d.scene_action.actions[1].payload_json.value[0].value = false;},
    d => {d.scene_action.actions[1].order = 1;},
    d => {d.scene_action.actions.reverse();},
    d => {d.scene_action.actions.pop();},
    d => {d.scene_action.mode = 0;}
  ]) {
    const f = compoundFixture();
    await f.run({op:'create'}, f.edit);
    alter(f.rows[0].definition);
    assert.equal((await f.run(change, f.edit)).status, 'conflict', String(alter));
    assert.equal((await f.run({op:'delete',native_id:found.native_id}, f.edit)).status, 'conflict');
    assert.equal(f.writes.length, 1);
  }
});

test('one immediate reconciliation only after a save, never retry stale lists or failed reads', async () => {
  for (const missing of [true, false]) {
    const f = fixture();
    let reads = 0;
    f.client.scenes = async () => {
      if (++reads === 1 || missing) return [];
      throw Error('read failed');
    };
    assert.equal((await f.run({op:'create'})).status, 'unknown');
    assert.equal(reads, 2);
    assert.equal(f.writes.length, 1);
  }
});

test('reuse the pinned client verification read instead of fetching the same lists twice', async () => {
  for (const stale of [false, true]) {
    const f = fixture();
    const save = f.client.saveScene;
    let reads = 0;
    f.client.scenes = async () => {
      if (++reads === 3 && stale) return [];
      return structuredClone(f.rows);
    };
    f.client.mutate = async (write, verify) => verify(await write());
    f.client.saveScene = async function(...args) {
      await this.scenes(home); // Fingerprint preflight
      return this.mutate(() => save(...args), async result => {
        await this.scenes(home); // Verification after commit
        return result;
      });
    };
    assert.equal((await f.run({op:'create'})).status, stale ? 'unknown' : 'found');
    assert.equal(reads, 3);
    assert.equal(f.writes.length, 1);
  }
});

test('delete requires the managed code, native ID, unchanged definition and confirmed cloud disappearance', async () => {
  const del = {op:'delete', native_id:found.native_id};
  const f = fixture();
  await f.run({op:'create'});
  const unrelated = external(f);
  let deletes = 0;
  f.client.deleteScene = async (h, scene, commit) => {
    ++deletes;
    assert.deepEqual(h,home);
    assert.deepEqual(scene,f.rows[0]);
    assert.equal(commit,true);
    f.rows.shift();
    return {accepted:true,confirmed:true,sceneId:found.native_id};
  };
  for (const bad of [{native_id:''}, {rid:'87654321'}, {native_id:unrelated.scene_id}, {enabled:false}])
    assert.equal((await f.run({...del,...bad})).status, 'conflict');
  assert.equal(deletes,0);
  assert.deepEqual(await f.run(del),{status:'deleted'});
  assert.deepEqual(f.rows,[unrelated]);
  assert.equal((await f.run(del)).status, 'missing');
  assert.equal(deletes,1);
  assert.equal(f.writes.length,1);
});

test('uncertain delete never reports success or retries', async () => {
  for (const failure of ['still-listed','lost','unconfirmed','different-id','denied']) {
    const f = compoundFixture();
    await f.run({op:'create'}, f.edit);
    let deletes = 0;
    f.client.deleteScene = async () => {
      ++deletes;
      if (failure !== 'still-listed') f.rows.shift();
      if (failure === 'lost') throw Error('private');
      return {accepted:failure !== 'denied', confirmed:failure !== 'unconfirmed',
        sceneId:failure === 'different-id' ? '888' : found.native_id};
    };
    const r = await f.run({op:'delete', native_id:found.native_id}, f.edit);
    assert.equal(r.status, 'unknown');
    assert.equal(deletes, 1);
    assert.equal(f.writes.length,1);
  }
});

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
  e.key = 'prop.3.1';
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
  e.key = 'timer.crontab';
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

test('same sensor overlapping thresholds warn on agreement, block on disagreement, pass when disjoint', async () => {
  const f = fixture(), edit = { sensor, at: '', operator: 'gt', threshold: 20, start: '20:00', end: '23:00' };
  await f.run({ op: 'create' }, edit);
  const other = external(f).definition;
  const e = other.scene_trigger.triggers[0];
  e.value_json = { min: 24, max: 60 };
  assert.deepEqual(await f.run(change, edit), { ...found, enabled:true, possibleOverlap:true });
  await f.run({ ...change, enabled:false }, edit);
  other.scene_action.actions[0].payload_json.value[0].value = false;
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

test('phone rules with an independent event cannot hide opposite, unknown or relative writes', async () => {
  const f = fixture();
  await f.run({op:'create'});
  const d = external(f).definition;
  f.rows.shift();
  d.scene_trigger.triggers = [{src:'device', key:'event.motion', extra_json:{did:'pir'}}];
  const p = d.scene_action.actions[0].payload_json;
  assert.deepEqual(await f.run(), {status:'ready',possibleOverlap:true});
  p.value[0].value = false;
  assert.equal((await f.run()).conflict_reason, 'opposite');
  p.value[0].value = true;
  p.value[0].operation = 'toggle';
  assert.equal((await f.run()).conflict_reason, 'uncertain');
  delete p.value[0].operation;
  p.command = 'toggle';
  assert.equal((await f.run()).conflict_reason, 'uncertain');
  await f.run({op:'create'});
  assert.equal(f.writes.length, 1);
});

test('phone numeric settings compare the actual property and enum type', async () => {
  const f = fixture();
  await f.run({op:'create'});
  const d = external(f).definition;
  f.rows.shift();
  d.scene_trigger.triggers = [{src:'device', key:'event.motion', extra_json:{did:'pir'}}];
  const slot = d.scene_action.actions[0].payload_json.value[0];
  slot.value = 1;
  assert.equal((await f.run()).conflict_reason, 'uncertain');
  slot.value = 30;
  assert.equal((await f.run({}, {action:'brightness',value:75})).conflict_reason,'different_value');
  assert.equal(f.writes.length, 1);
});

test('duplicate OR triggers and a changed title cannot bypass conflict checks', async () => {
  const f = compoundFixture();
  f.extra.logic = 'any';
  await f.run({op:'create'}, f.edit);
  const d = external(f).definition;
  f.rows.shift();
  d.scene_trigger.triggers.reverse();
  assert.equal((await f.run({},f.edit)).conflict_reason, 'duplicate');
  assert.equal(f.writes.length, 1);
});

test('feedback can span several independent phone rules without any shared output', async () => {
  const f = deskFixture();
  await f.run({op:'create'}, f.edit);
  function link(id, source, destination) {
    const row = external(f, id);
    row.definition.scene_trigger.triggers[0].extra_json.did = source;
    const p = row.definition.scene_action.actions[0].payload_json;
    p.did = p.value[0].did = destination;
    return row;
  }
  link('77',target.did,'bridge');
  const last = link('78','bridge',f.edit.sensor.did);
  f.rows.shift();
  assert.equal((await f.run({},f.edit)).conflict_reason,'feedback_loop');
  await f.run({op:'create'},f.edit);
  assert.equal(f.writes.length, 1);
  last.enable = last.definition.enable = false;
  assert.deepEqual(await f.run({},f.edit),{status:'ready'});
});

test('absolute actions reject modifiers on readback, activation, deletion and App overlap', async () => {
  for (const field of [{operation:'toggle'}, {value_operation:1}, {attr:{attr_id:2001}}]) {
    for (const layer of [a => a, a => a.payload_json, a => a.payload_json.value[0]]) {
      const f = compoundFixture();
      assert.deepEqual(await f.run({op:'create'},f.edit),found);
      Object.assign(layer(f.rows[0].definition.scene_action.actions[1]),field);
      let deletes = 0;
      f.client.deleteScene = async () => { deletes++; };
      for (const op of [{native_id:found.native_id},change,{op:'delete',native_id:found.native_id}]) {
        assert.equal((await f.run(op,f.edit)).status,'conflict');
      }
      assert.equal(deletes,0);
      assert.equal(f.rows[0].enable,false);
      external(f);
      f.rows.shift();
      assert.equal((await f.run({},f.edit)).status,'conflict');
      assert.equal(f.writes.length,1);
    }
  }
  const f = compoundFixture(), save = f.client.saveScene;
  f.client.saveScene = async (...args) => {
    const result = await save(...args);
    f.rows[0].definition.scene_action.actions[1].payload_json.operation = 'toggle';
    return result;
  };
  assert.equal((await f.run({op:'create'},f.edit)).status,'unknown');
  assert.equal(f.writes.length,1);
});

test('model-qualified commands, properties and equivalent all-day windows are still duplicate', async () => {
  const prefixAction = d => {
    const p = d.scene_action.actions[1].payload_json;
    p.command = p.model + '.set_properties';
  };
  const prefixGuard = d => { d.scene_condition.conditions[0].key = 'prop.' + sensor.model + '.3.1'; };
  const allDay = d => {
    d.timewindow = {from:'0 0 0 * * * *', to:'0 0 0 * * * *', time_zone:'Asia/Shanghai'};
  };
  for (const alter of [prefixAction,prefixGuard,allDay,d => {
    prefixAction(d);
    prefixGuard(d);
    allDay(d);
    d.timewindow.from = '0 0 0 * * 0,1,2,3,4,5,6 *';
    d.scene_else_action = {actions:[]};
    d.scene_condition.express = 1;
  }]) {
    const f = compoundFixture();
    await f.run({op:'create'},f.edit);
    alter(external(f).definition);
    assert.equal((await f.run(change,f.edit)).conflict_reason,'duplicate');
    f.rows.shift();
    assert.equal((await f.run({},f.edit)).conflict_reason,'duplicate');
    await f.run({op:'create'},f.edit);
    assert.equal(f.writes.length,1);
  }
});

test('untrusted prefixes, altered device models and commands cannot be normalized away', async () => {
  for (const alter of [
    d => { d.scene_action.actions[1].payload_json.command = 'foreign.model.set_properties'; },
    d => { d.scene_action.actions[1].payload_json.command = 'toggle'; },
    d => { d.scene_condition.conditions[0].key = 'prop.foreign.model.3.1'; },
    d => { d.scene_condition.conditions[0].extra_json.model = 'foreign.model'; }
  ]) {
    const f = compoundFixture();
    await f.run({op:'create'},f.edit);
    alter(external(f).definition);
    f.rows.shift();
    assert.equal((await f.run({},f.edit)).conflict_reason,'uncertain');
    await f.run({op:'create'},f.edit);
    assert.equal(f.writes.length,1);
  }
});

test('disjoint guards remain disjoint with a unary OR and genuinely empty else branch', async () => {
  const f = compoundFixture();
  await f.run({op:'create'},f.edit);
  const d = external(f).definition;
  f.rows.shift();
  const guard = d.scene_condition.conditions[0];
  guard.value_json = {min:24,max:60};
  guard.option_ids = [{kid:9,vid:30}];
  d.scene_action.actions[0].payload_json.value[0].value = false;
  for (const express of [0,1]) {
    d.scene_condition.express = express;
    for (const other of [null,{actions:[]},JSON.stringify({actions:[]})]) {
      d.scene_else_action = other;
      assert.deepEqual(await f.run({},f.edit),{status:'ready'});
    }
  }
  d.scene_else_action = structuredClone(d.scene_action);
  assert.equal((await f.run({},f.edit)).status,'conflict');
  d.scene_else_action = null;
  d.scene_condition.conditions.push({...guard, value_json:{min:-20,max:12}});
  assert.equal((await f.run({},f.edit)).conflict_reason,'opposite');
  assert.equal(f.writes.length,1);
});
