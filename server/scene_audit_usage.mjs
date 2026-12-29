// SPDX-License-Identifier: GPL-3.0-or-later
// One authorized household history page. Only the report builder sees the Map.
import { fingerprint } from './mijia-cloud/scripts/cloud.mjs';

const LIMIT = 1000;
const PERIOD = 30 * 86400;
const decimal = v => typeof v === 'string' && /^[1-9]\d{0,19}$/.test(v);
const safe = v => (decimal(v) || Number.isSafeInteger(v)) && Number(v) > 0 && Number.isSafeInteger(Number(v));
const sceneKey = v => decimal(v) || safe(v) ? String(v) : '';
const matches = (item, homeId, owner) => [
  ['home_id', homeId], ['homeId', homeId], ['owner_uid', owner], ['ownerUid', owner]
].every(([field, id]) => !Object.hasOwn(item, field) ||
  (safe(item[field]) && Number(item[field]) === id));

function failed(status) {
  const notes = {
    denied: '本次未授权查看执行记录，未查询历史。',
    conflict: '无法确认账号、家庭或规则范围，未返回历史统计。',
    unavailable: '本次无法核实执行记录，不据此判断使用频率。'
  };
  return {status, counts: new Map(), note: notes[status]};
}

// Caller supplies the current verified home and only its automation IDs.
// Do not use sceneHistory(): its multi-page search exceeds this consent.
export async function usageSummary(client, home, accountId, sceneIds, consent, now = Math.floor(Date.now() / 1000)) {
  if (consent !== true) return failed('denied');
  if (!decimal(accountId) || !safe(accountId) || !safe(home?.uid) || !safe(home.id) ||
      !Array.isArray(sceneIds) || !sceneIds.every(decimal) || new Set(sceneIds).size !== sceneIds.length)
    return failed('conflict');
  if (!Number.isSafeInteger(now) || now < PERIOD) return failed('unavailable');
  const counts = new Map(sceneIds.map(id => [id, 0]));
  if (!counts.size) return {status: 'ok', counts, note: '没有可统计的自动化，未查询历史。'};
  const homeId = Number(home.id), owner = Number(home.uid);
  const matchesAccount = async () => {
    const uid = (await client.cloud.load())?.userId;
    return safe(uid) && String(uid) === accountId;
  };
  try {
    if (!await matchesAccount()) return failed('conflict');
    // Cloud.request refreshes and retries on AUTH. Use the pinned client's
    // single read directly to keep one grant to one request, even on failure.
    const read = client.cloud.perform ?? client.cloud.request;
    const page = await read.call(client.cloud, '/scene/history', {
      home_id: homeId, owner_uid: owner, uid: Number(accountId), command: 'history', limit: LIMIT
    });
    if (!await matchesAccount()) return failed('conflict');
    if (!Array.isArray(page?.history) || page.history.length > LIMIT) return failed('unavailable');
    if (!matches(page, homeId, owner)) return failed('conflict');
    const seen = new Set();
    let oldest = now;
    for (const row of page.history) {
      if (!row || typeof row !== 'object' || Array.isArray(row)) return failed('unavailable');
      if (!matches(row, homeId, owner)) return failed('conflict');
      const id = sceneKey(row.userSceneId);
      if (!id) return failed('unavailable');
      if (!counts.has(id)) continue;
      if (!safe(row.time)) return failed('unavailable');
      const t = Number(row.time);
      if (t > now || t < now - PERIOD) continue;
      const key = fingerprint(row);
      if (seen.has(key)) continue;
      seen.add(key);
      oldest = Math.min(oldest, t);
      counts.set(id, counts.get(id) + 1);
    }
    const scope = page.has_more || page.hasMore || page.history.length === LIMIT ?
      '本页可能截断，更早的记录未检查。' : '无法确认这页覆盖了全部 30 天。';
    const note = '仅统计米家最近一页（最多 1000 条）中近 30 天的可见记录，完全相同的记录只算一次。' +
      (seen.size ? '最早一条匹配记录距本次检查约 ' + ((now - oldest) / 86400).toFixed(1) + ' 天。' : '') +
      scope + '零条只表示本页未见记录，不能断定规则无用。有记录也不能证明设备完成动作。';
    return {status: 'ok', counts, note};
  } catch {
    return failed('unavailable');
  }
}
