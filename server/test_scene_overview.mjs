// SPDX-License-Identifier: GPL-3.0-or-later
import test from 'node:test';
import assert from 'node:assert/strict';
import { bindScenes } from './automation_catalog.mjs';
import { Client } from './mijia-cloud/scripts/client.mjs';
import { overview } from './scene_overview.mjs';

function fixture() {
  const selected = {id: '123', uid: '789', name: '示例家庭'};
  const homes = [{...selected, id: '124'}, selected];
  const input = {op: 'overview', rule: {home_id: '123', account_id: '456', home: '示例家庭'}};
  const calls = [], definitions = [], auto = [], manual = [], voice = [];
  const full = {scene_info_list: definitions};
  const simple = {auto_scene_info_list: auto, manual_scene_info_list: manual, voice_scene_info_list: voice};
  const client = new Client({
    load: async () => ({userId: 456}),
    async request(path, body, options) {
      calls.push([path,body,options]);
      if (path === '/v2/homeroom/gethome_merged') return {homelist: homes};
      if (path.endsWith('/GetSceneList')) return full;
      if (path.endsWith('/GetSimpleSceneList')) return simple;
      throw Error('unexpected request');
    }
  });
  bindScenes(client);
  function add(name, enable = true, list = auto) {
    const row = {name, scene_id: String(20000000 + definitions.length), enable};
    list.push(row);
    const def = {...row, home_id: '123', owner_uid: 789, scene_trigger: {triggers: [{key: 'private'}]},
      scene_action: {actions: [{did: 'private-did'}]}, update_time: definitions.length};
    definitions.push(def);
    return def;
  }
  return {homes, client, input, calls, full, simple, add, auto, manual, voice, run: () => overview(input, client)};
}

test('filtered read-only overview counts active copies separately from repeated labels', async () => {
  const f = fixture();
  f.add('[Risi-0123abcd] 到家开灯');
  f.add('开灯');
  f.add('开灯').scene_condition = {conditions: [{key: 'private-condition'}]};
  f.add('之前的规则', false);
  f.add('private-manual', true, f.manual);
  f.add('private-voice', true, f.voice);
  assert.deepEqual(await f.run(), {status: 'overview', total: 4, enabled: 3,
    names: ['到家开灯','开灯','开灯','之前的规则'], duplicate_names: ['开灯'], duplicate_definitions: 1});
  assert.equal(f.calls.length, 3);
  for (const [,args,options] of f.calls.slice(1)) {
    assert.equal(args.home_id, '123');
    assert.equal(args.owner_uid, '789');
    assert.equal(options, undefined);
  }
});

test('strict input, account and precise home binding precede list reads', async () => {
  for (const change of [
    f => { f.input.op = 'history'; },
    f => { f.input.rule.id = '1'; },
    f => { f.input.rule.home_id = 123; },
    f => { f.input.rule.home = '示例'; },
    f => { f.input.rule.account_id = '789'; },
    f => { f.homes.push(f.homes[1]); }
  ]) {
    const f = fixture();
    change(f);
    assert.deepEqual(await f.run(), {status: 'conflict'});
    assert.ok(f.calls.length <= 1);
  }
});

test('credential changes and malformed, mismatched or partial lists return no titles', async () => {
  for (const change of [
    (f,d) => { d.home_id = '124'; },
    (f,d) => { d.owner_uid = 456; },
    (f,d) => { d.enable = 1; },
    f => { f.auto[0].home_id = '124'; },
    f => { f.full.has_more = true; },
    f => { f.simple.auto_scene_info_list = []; },
    f => { let read = 0; f.client.cloud.load = async () => ({userId: read++ ? '457' : '456'}); },
    f => { f.client.homes = async () => { throw Error('private error'); }; }
  ]) {
    const f = fixture();
    change(f, f.add('private title'));
    const result = await f.run();
    assert.ok(['conflict','unknown'].includes(result.status));
    assert.deepEqual(Object.keys(result), ['status']);
  }
});

test('bounded Unicode titles, long IDs and control characters removed, counts still complete', async () => {
  const f = fixture();
  for (let i = 0; i < 35; ++i) {
    const name = i + '\n\u202e1234567890' + '😀'.repeat(120);
    f.add(name);
    f.add(name, false);
  }
  const result = await f.run();
  assert.equal(result.total, 70);
  assert.equal(result.enabled, 35);
  assert.equal(result.names.length, 30);
  assert.equal(result.duplicate_names.length, 30);
  assert.doesNotMatch(result.names.join(''), /[\n\u202e]|1234567890/);
  assert.ok(Buffer.byteLength(JSON.stringify(result)) < 32000);
});
