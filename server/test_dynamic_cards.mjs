// SPDX-License-Identifier: GPL-3.0-or-later
// Synthetic catalogues. No credentials, network, or device writes.
import assert from 'node:assert/strict';
import test from 'node:test';
import { buildPropertyAction, describeCards, eventKey, legacyClimate } from './dynamic_cards.mjs';

test('legacy thermostat cards keep strict direction, model, step and units', () => {
  const item = {model:'cleargrass.sensor_ht.dk1',did:'sample'};
  const params = {degree:'℃',min_val:-9,max_val:60,interval:1,json_val_tag:'min'};
  const c = {model:item.model,key:'prop.'+item.model+'.temperature', name:'低于指定温度',
    sc_id:'473',src:'device',protocol_type:1,value_type:99,attr_new:{attr_id:1001,params}};
  const encode = (op, v, card=c) => legacyClimate(card,item,'temperature-humidity-sensor.temperature',op,v);
  assert.deepEqual(encode('lt',18), {key:'prop.temperature',value:{min:-9,max:18}});
  for (const op of ['lte','gt','gte','eq']) assert.equal(encode(op,18),null);
  for (const v of [18.5,61,-10,'18']) assert.equal(encode('lt',v),null);
  for (const change of [{model:'wrong'}, {black_dids:['sample']}, {plug_id:1}, {value_operation:1}])
    assert.equal(encode('lt',18,{...c,...change}),null);
  params.json_val_tag='max';
  c.name='高于指定温度';
  assert.deepEqual(encode('gt',19), {key:'prop.temperature',value:{min:19,max:60}});
  params.degree='℉';
  assert.equal(encode('gt',19),null);
});

const urn = (kind, name) => 'urn:miot-spec-v2:' + kind + ':' + name + ':example';
const property = (iid, name, format, meta) =>
  ({ iid, type: urn('property', name), format, access: ['read', 'write'], ...meta });
const service = (iid, name, properties) => ({ iid, type: urn('service', name), properties });
const choices = xs => ({ 'value-list': xs.map(value => ({ value })) });
const unsupported = { code: 'UNSUPPORTED' }, conflict = { code: 'CONFLICT' };

function fixture(kind = 'air-conditioner') {
  const home = { id: 10, uid: 11 };
  const device = { home_id: '10', did: 'private-device', model: 'example.unknown.test',
    name: '测试设备', room: '房间', spec_type: urn('device', kind) };
  const spec = { type: device.spec_type, services: [
    service(2, kind, [
      property(1, 'on', 'bool'),
      property(2, 'mode', 'uint8', choices([0, 1, 5])),
      property(4, 'target-temperature', 'float', { unit: 'celsius', 'value-range': [16, 32, 0.5] })
    ]),
    service(3, 'fan-control', [property(11, 'fan-level', 'uint8', choices([0, 1, 2]))])
  ] };
  const attr = { attr_id: 2001, params: { default_val: 26, degree: 'celsius',
    min_val: 16, max_val: 31, interval: 0.5, json_val_tag: 'equal' } };
  const card = (name, id, siid, piid, value, attr = null) => ({
    name, sa_id: String(id), type: '0', protocol_type: 2,
    payload: { command: device.model + '.set_properties', plug_id: '', attr, value: [{ siid, piid, value }] }
  });
  const actions = [card('开', 1, 2, 1, true), card('关', 2, 2, 1, false), card('制热', 3, 2, 2, 5),
    card('温度调至', 4, 2, 4, 26, attr), card('关', 5, 3, 11, 0)];
  const triggers = [{ name: '高于指定温度', key: 'prop.' + device.model + '.4.7', value_type: 99 }];
  const catalog = { model: device.model, actions, triggers };
  const client = { spec: async () => spec, automationOptions: async () => catalog,
    validateValue(p, value) { assert.ok(p.access.includes('write')); assert.notEqual(value, null); } };
  const target = { ...device, siid: 2, piid: 4, property: kind + '.target-temperature' };
  const run = (value = 23, edits = {}) => buildPropertyAction(client, [device], home,
    { target: { ...target, ...edits }, action: 'property', value });
  return { device, spec, catalog, actions, attr, target, run, home, client,
    list: () => describeCards(client, home, device) };
}

test('unknown model uses the live numeric card, not its default temperature', async () => {
  const { run, actions, device } = fixture();
  const out = await run(23.5);
  assert.deepEqual([out.name, out.sa_id, out.protocol_type], ['温度调至', 4, 2]);
  assert.deepEqual(out.payload_json.value, [{ did: device.did, siid: 2, piid: 4, value: 23.5 }]);
  assert.equal(out.payload_json.command, 'set_properties');
  assert.equal(actions[3].payload.value[0].value, 26);
  actions.splice(3, 1);
  await assert.rejects(run(), unsupported);
});

test('same Chinese labels remain disambiguated by service, property, type and enum', async () => {
  const { run } = fixture();
  const on = { piid: 1, property: 'air-conditioner.on' };
  const mode = { piid: 2, property: 'air-conditioner.mode' };
  const fan = { siid: 3, piid: 11, property: 'fan-control.fan-level' };
  assert.equal((await run(true, on)).sa_id, 1);
  assert.equal((await run(false, on)).sa_id, 2);
  assert.equal((await run(5, mode)).sa_id, 3);
  assert.equal((await run(0, fan)).sa_id, 5);
  for (const [v, t] of [[0, on], [false, fan], [2, mode], [1, mode], ['5', mode], ['false', on]])
    await assert.rejects(run(v, t), unsupported);
});

test('a saved property must still match its original URN, format, access and unit',async()=>{
  for (const change of [{urn:'new-spec'},{format:'string'},{unit:'fahrenheit'}])
    await assert.rejects(fixture().run(23,change),e=>e.code==='CONFLICT');
});

test('the intersection of both ranges, steps and units must be valid', async () => {
  const { run, attr, spec } = fixture();
  for (const v of [31.5, 15, 23.25, Infinity, NaN, true, '23'])
    await assert.rejects(run(v), unsupported);
  attr.params.interval = 1;
  await assert.rejects(run(23.5), unsupported);
  attr.params.interval = 0.5;
  spec.services[0].properties[2]['value-range'] = [16, 32, 1];
  await assert.rejects(run(23.5), unsupported);
  attr.params.degree = 'fahrenheit';
  await assert.rejects(run(23), unsupported);
});

test('device identity, live model and service bindings cannot drift', async () => {
  const { run, spec, catalog } = fixture();
  for (const edit of [{ did: 'other' }, { model: 'other' }, { room: 'other' },
    { name: 'other' }, { property: 'air-conditioner.mode' }])
    await assert.rejects(run(23, edit), conflict);
  catalog.model = 'different';
  await assert.rejects(run(), conflict);
  catalog.model = 'example.unknown.test';
  spec.type = urn('device', 'different');
  await assert.rejects(run(), conflict);
  spec.type = urn('device', 'air-conditioner');
  spec.services[0].properties[2].access = ['read'];
  await assert.rejects(run(), unsupported);
});

test('reject relative, compound, indirect, denied, foreign and ambiguous cards', async () => {
  for (const edit of [
    c => { c.payload.attr = null; },
    c => { c.payload.attr.params.json_val_tag = 'max'; },
    c => { c.payload.value.push({ siid: 2, piid: 1, value: true }); },
    c => { c.payload.value[0].did = 'other'; },
    c => { c.payload.value[0].value_operation = 1; },
    c => { c.payload.command = 'different.set_properties'; },
    c => { c.payload.plug_id = 'get_action_value'; },
    c => { c.name = '温度+'; },
    c => { c.need_fill = 1; },
    c => { c.white_dids = ['different']; },
    c => { c.black_dids = [{ did: 'private-device' }]; },
  ]) {
    const { run, actions } = fixture();
    edit(actions[3]);
    await assert.rejects(run(26), unsupported);
  }
  const { run, actions } = fixture();
  actions.push({ ...actions[3], sa_id: '333' });
  await assert.rejects(run(), conflict);
});

function event(device, suffix) {
  return { name: '事件', src: 'device', model: device.model, sc_id: '17', value_operation: 0,
    key: 'event.' + device.model + '.' + suffix, value: '', value_type: 5, protocol_type: 1 };
}

test('unparameterized legacy events map to exact short event keys', () => {
  const { device } = fixture('sensor');
  for (const suffix of ['click', 'double_click', 'long_click_press', 'both_click',
    'click_ch0', 'click_ch1', 'double_click_ch0', 'double_click_ch1', 'long_click_ch0',
    'long_click_ch1', 'open', 'close', 'cook_finish']) {
    assert.equal(eventKey(event(device, suffix), device), 'event.' + suffix);
  }
  const motion = event(device, 'motion');
  assert.equal(eventKey(motion, device), undefined);
  motion.spec_info = { pea_name: 'motion-detected' };
  assert.equal(eventKey(motion, device), 'event.motion');
  assert.equal(eventKey({ ...motion, name: '无人移动' }, device), undefined);
});

test('ignore locks, security, plugins, condition-only, unknown and mismatched events', () => {
  const { device } = fixture('sensor');
  const click = event(device, 'click');
  for (const patch of [{ src: 'timer' }, { protocol_type: 2 }, { value_type: 1 }, { value: 0 },
    { value_operation: 1 }, { sc_id: 0 }, { key: 'event.click' }, { model: undefined },
    { model: 'other' }, { name: '开锁' }, { plug_id: 'plugin' }, { need_fill: true },
    { only_condition: true }, { is_trigger: 0 }, { black_dids: [device.did] },
    { key: click.key + '_ch2' }, { key: click.key + '.other' }])
    assert.equal(eventKey({ ...click, ...patch }, device), undefined);
  for (const model of ['example.doorlock.v1', 'example.camera.v1', 'example.security.v1']) {
    const d = { ...device, model };
    assert.equal(eventKey(event(d, 'open'), d), undefined);
  }
});

test('catalogue exposes labels and typed mappings without raw device or plugin data', async () => {
  const { catalog, list, device } = fixture();
  catalog.actions[0].black_dids = [device.did];
  catalog.actions.push({ name: '自定义动作', payload: { command: 'private-rpc', plug_id: 'private-id' } });
  catalog.triggers.push({ name: '条件', only_condition: true },
    { ...event(device, 'motion'), name: '有人移动', spec_info: { pea_name: 'motion-detected' },
      extra: 'private-data' },
    { name: '报告', key: 'event.' + device.model + '.8.2', protocol_type: 2 });
  const out = await list();
  assert.deepEqual(out.actions, [
    { name: '关', key: 'p.2.1', value: false }, { name: '制热', key: 'p.2.2', value: 5 },
    { name: '温度调至', key: 'p.2.4', range: [16, 31, 0.5] },
    { name: '关', key: 'p.3.11', value: 0 }, { name: '自定义动作' }
  ]);
  assert.deepEqual(out.triggers, [{ name: '高于指定温度', key: 'p.4.7' },
    { name: '有人移动', key: 'event.motion' }, { name: '报告', key: 'e.8.2' }]);
  assert.doesNotMatch(JSON.stringify(out), /private|sa_id|did|uid|command/);
});

test('legacy light needs one unambiguous light.on and a known transition', async () => {
  const { run, actions, device, spec } = fixture('light');
  const power = { piid: 1, property: 'light.on' };
  const legacy = { type: '0', protocol_type: 1, sa_id: '50', name: '开',
    payload: { command: device.model + '.set_power', value: ['on', 'smooth', 500], attr: null } };
  actions.push(legacy);
  assert.equal((await run(true, power)).protocol_type, 2);
  actions.shift();
  const out = await run(true, power);
  assert.equal(out.protocol_type, 1);
  assert.deepEqual(out.payload_json.value, ['on', 'smooth', 500]);
  assert.equal(out.payload_json.command, 'set_power');
  legacy.payload.value[0] = 'toggle';
  await assert.rejects(run(true, power), unsupported);
  legacy.payload.value[0] = 'on';
  spec.services.push(service(30, 'light', [property(1, 'on', 'bool')]));
  await assert.rejects(run(true, power), unsupported);
});
