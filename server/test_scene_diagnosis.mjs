// SPDX-License-Identifier: GPL-3.0-or-later
import test from 'node:test';
import assert from 'node:assert/strict';
import { diagnose } from './scene_diagnosis.mjs';

const now = 1800000000;
const sceneId = '1234567890123456789';
const zone = 'Asia/Shanghai';
process.env.RISI_MIJIA_TZ = zone;

function sample(history = []) {
  const home = {id: 11, uid: '12', name: '示例家庭'};
  const target = {did: 'private-id', name: '台灯', room: '书房', model: 'example.light', siid: 2, piid: 1};
  const rule = {target, action: 'on', value: 0, sensor: null, mode: 'native_disabled', home: home.name,
    name: '晨间照明', at: '08:00', start: '', end: '', weekdays: [0, 1, 2, 3, 4, 5, 6]};
  const input = {op: 'diagnose', rule, rid: 'acbd1234', native_id: sceneId,
    scope: {account_id: '13', home_id: '11'}};
  const property = {siid: 2, piid: 1, value: true};
  const row = {scene_id: sceneId, name: rule.name, kind: 'automation', fullDefinition: true,
    definition: {name: rule.name, home_id: '11', template_id: '0', scene_id: sceneId, type: 1, enable: true,
      scene_trigger: {express: 1, triggers: [{src: 'timer', key: 'timer.crontab', sc_id: 12,
        value_type: 5, protocol_type: 2, extra_json: {time_zone: zone}, value_json: '0 0 8 * * * *'}]},
      scene_action: {mode: 1, actions: [{type: 0, sa_id: 31, protocol_type: 2,
        payload_json: {did: target.did, model: target.model, command: 'set_properties',
          value: [{...property, did: target.did}]}}]}}};
  const requests = [];
  const client = {
    cloud: {
      load: async () => ({userId: '13'}),
      async request(...args) { requests.push(args); return {history}; }
    },
    homes: async () => [home],
    scenes: async () => [row],
    devices: async () => [{...target, home_id: '11', spec_type: 'urn:miot-spec-v2:device:light:x'}],
    spec: async () => ({services: [{iid: 2, type: 'urn:miot-spec-v2:service:light:x', properties: [
      {iid: 1, type: 'urn:miot-spec-v2:property:on:x', format: 'bool', access: ['read', 'write']}]}]}),
    automationOptions: async () => ({model: target.model, actions: [
      {name: '开灯', type: 0, protocol_type: 2, sa_id: 31,
        payload: {command: 'set_properties', value: [property]}}]}),
    validateValue() {}
  };
  return {home, input, client, row, requests, run: () => diagnose(input, client, now)};
}

test('one household page, exact 64-bit ID, rolling 24 hours, no raw data', async () => {
  const matching = {time: now - 60, userSceneId: sceneId, secret: 'private-id'};
  const f = sample([matching, {...matching, time: String(now - 86400), homeId: 11},
    {...matching, time: now - 86401}, {...matching, time: now + 1},
    {...matching, time: now, home_id: 22}, {...matching, ownerUid: 44},
    {...matching, userSceneId: '1234567890123456788'}, {...matching, userSceneId: Number(sceneId)}]);
  const result = await f.run();
  assert.deepEqual(f.requests, [['/scene/history', {home_id: 11, owner_uid: 12, uid: 13,
    command: 'history', limit: 100}]]);
  assert.deepEqual(result, {status: 'history', enabled: true, records: 2, last_at: now - 60, note: result.note});
  assert.match(result.note, /无法据此确认/);
  assert.doesNotMatch(JSON.stringify(result), /private|123456789|晨间/);
});

test('present disabled state and an empty page do not explain past behavior', async () => {
  const f = sample();
  f.row.definition.enable = false;
  const result = await f.run();
  assert.equal(result.status, 'history');
  assert.equal(result.enabled, false);
  assert.equal(result.records, 0);
  assert.equal('last_at' in result, false);
  assert.match(result.note, /当前已停用.*不能断定/);
});

test('unverified home, edited definitions and missing IDs cannot access history', async () => {
  for (const change of [
    f => {f.input.op = 'create';},
    f => {f.input.native_id = '';},
    f => {f.input.native_id = '999';},
    f => {f.client.homes = async () => [f.home, {...f.home, id: 99}];},
    f => {f.row.definition.home_id = '99';},
    f => {f.row.definition.scene_action.actions[0].payload_json.value[0].value = false;},
    f => {f.client.cloud.load = async () => ({});}
  ]) {
    const f = sample();
    change(f);
    assert.ok(['missing', 'conflict', 'unavailable'].includes((await f.run()).status));
    assert.equal(f.requests.length, 0);
  }
});

test('malformed results and cloud errors are inconclusive and redacted', async () => {
  for (const response of [{home_id: '22', history: []}, {history: 'secret'},
    {history: [{userSceneId: sceneId, time: 'secret'}]}, {history: Array(101).fill({})}, null]) {
    const f = sample();
    f.client.cloud.request = async () => {
      if (!response) throw Error('secret');
      return response;
    };
    const result = await f.run();
    assert.equal(result.status, 'unknown');
    assert.doesNotMatch(JSON.stringify(result), /secret/);
  }
});

test('invalid scope or mismatched account blocks access before the home list', async () => {
  for (const scope of [undefined, null, {}, {account_id: '13'}, {home_id: '11'},
    {account_id: 13, home_id: '11'}, {account_id: '13', home_id: 11},
    {account_id: '13', home_id: '11', extra: 'bad'}, {account_id: '12', home_id: '11'}]) {
    const f = sample();
    f.input.scope = scope;
    let queried = false;
    f.client.homes = async () => { queried = true; return [f.home]; };
    assert.equal((await f.run()).status, 'conflict');
    assert.equal(queried, false);
    assert.equal(f.requests.length, 0);
  }
});

test('an identically named replacement or ambiguous household cannot reach scenes', async () => {
  for (const multiple of [true, false]) {
    const f = sample();
    const other = {...f.home, id: 77};
    f.client.homes = async () => multiple ? [f.home, other] : [other];
    let queried = false;
    f.client.scenes = async () => { queried = true; return [f.row]; };
    assert.equal((await f.run()).status, 'conflict');
    assert.equal(queried, false);
    assert.equal(f.requests.length, 0);
  }
});

test('account changes during probe or history fetch discard the result', async () => {
  for (const switchedAt of [2, 3]) {
    const f = sample([{time: now, userSceneId: sceneId}]);
    let reads = 0;
    f.client.cloud.load = async () => ({userId: ++reads < switchedAt ? 13 : 55});
    const result = await f.run();
    assert.equal(result.status, 'conflict');
    assert.deepEqual(Object.keys(result).sort(), ['note', 'status']);
    assert.equal(f.requests.length, switchedAt === 2 ? 0 : 1);
    assert.equal(reads, switchedAt);
  }
});
