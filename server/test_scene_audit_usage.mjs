// SPDX-License-Identifier: GPL-3.0-or-later
import assert from 'node:assert/strict';
import test from 'node:test';
import { usageSummary } from './scene_audit_usage.mjs';

const now = 1800000000, cutoff = now - 30 * 86400;
const scene = '1234567890123456789';
const home = {id: 11, uid: '12', name: 'private-home'};
const row = {userSceneId: scene, time: now, private: 'private-name'};
const sample = (page = {history: [row]}) => {
  const calls = [], accounts = [];
  const cloud = {
    async load() { accounts.push(13); return {userId: 13}; },
    async perform(...args) { calls.push(args); return page; },
    async request() { throw Error('no refresh'); }
  };
  function run(consent, ids = [scene, '7', '8'], selected = home, account = '13') {
    return usageSummary({cloud}, selected, account, ids, consent, now);
  }
  return {run, calls, accounts, cloud};
};

test('no login, network or activity access without exact explicit consent', async () => {
  const f = sample();
  for (const consent of [undefined, null, 1, 'true', {}, false]) {
    const r = await f.run(consent);
    assert.equal(r.status, 'denied');
    assert.equal(r.counts.size, 0);
  }
  assert.equal((await f.run(true, [])).counts.size, 0);
  assert.equal(f.calls.length + f.accounts.length, 0);
});

test('one bounded read, rolling window, exact IDs and private counts', async () => {
  const f = sample({history: [row, {...row}, {...row, time: now + 1}, {...row, time: cutoff - 1},
    {...row, time: String(cutoff), home_id: 11, ownerUid: 12},
    {...row, userSceneId: '1234567890123456788'}, {...row, userSceneId: 7}]});
  const r = await f.run(true);
  assert.equal(r.status, 'ok');
  assert.deepEqual([...r.counts], [[scene, 2], ['7', 1], ['8', 0]]);
  assert.deepEqual(f.calls, [['/scene/history', {home_id: 11, owner_uid: 12, uid: 13,
    command: 'history', limit: 1000}]]);
  assert.match(r.note, /30 天.*不能断定规则无用/);
  assert.doesNotMatch(JSON.stringify(r), /private|123456789|1800000000/);
});

test('a full page is never followed and an empty page is not evidence of disuse', async () => {
  for (const history of [[], Array.from({length: 1000}, (_, i) => ({...row, time: now - i}))]) {
    const f = sample({history});
    const r = await f.run(true);
    assert.equal(r.status, 'ok');
    assert.equal(r.counts.get(scene), history.length);
    assert.match(r.note, history.length ? /可能截断/ : /无法确认/);
    assert.match(r.note, /零条只表示本页未见记录/);
    assert.equal(f.calls.length, 1);
  }
});

test('reject unverified scope before contact', async () => {
  for (const args of [[[scene, scene]], [[Number(scene)]], [['']], [[scene], {id: Number(scene), uid: 12}],
    [[scene], {id: 11, uid: null}], [[scene], home, '0'], [[scene], home, 13], [[scene], home, scene]]) {
    const f = sample();
    assert.equal((await f.run(true, ...args)).status, 'conflict');
    assert.equal(f.calls.length, 0);
  }
});

test('a changed account or mixed household discards all counts', async () => {
  for (const switchedAt of [1, 2]) {
    const f = sample();
    let reads = 0;
    f.cloud.load = async () => ({userId: ++reads < switchedAt ? 13 : 14});
    const r = await f.run(true);
    assert.equal(r.status, 'conflict');
    assert.equal(r.counts.size, 0);
    assert.equal(f.calls.length, switchedAt - 1);
  }
  for (const page of [{homeId: '22', history: [row]}, {owner_uid: 14, history: [row]},
    {history: [row, {...row, ownerUid: '15'}]}, {history: [row, {...row, home_id: '16'}]}]) {
    const r = await sample(page).run(true);
    assert.equal(r.status, 'conflict');
    assert.equal(r.counts.size, 0);
  }
});

test('invalid data, authentication failure or timeout yields no partial reports and no retry', async () => {
  for (const page of [null, {}, {history: Array(1001).fill(row)}, {history: [row, null]},
    {history: [row, {...row, time: 'not-a-time'}]}, {history: [row, {...row, userSceneId: Number(scene)}]}]) {
    const f = sample(page);
    const r = await f.run(true);
    assert.equal(r.status, 'unavailable');
    assert.equal(r.counts.size, 0);
    assert.equal(f.calls.length, 1);
  }
  const f = sample();
  let attempts = 0;
  f.cloud.perform = async () => { attempts++; throw Object.assign(Error('private'), {code: 'AUTH'}); };
  f.cloud.request = async () => { attempts++; };
  const r = await f.run(true);
  assert.equal(r.status, 'unavailable');
  assert.equal(attempts, 1);
  assert.doesNotMatch(JSON.stringify(r), /private/);
});
