// SPDX-License-Identifier: GPL-3.0-or-later
// On-demand, one managed automation only. No device history or log storage.
import { realpathSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { handle } from './native_mijia.mjs';
import { bindCatalog, bindScenes } from './automation_catalog.mjs';
import { Cloud } from './mijia-cloud/scripts/cloud.mjs';
import { Client, validateValue } from './mijia-cloud/scripts/client.mjs';

const messages = {
  missing: '原规则已不在米家清单中，未按名称查找替代规则。',
  conflict: '无法核对账号、家庭或原规则定义，未返回日志。',
  unavailable: '当前米家登录或账号信息不可用，无法核对执行记录。',
  unsupported: '无法核对这条自动化的完整定义，未读取日志。',
  unknown: '执行记录无法核实，不能据此判断是否触发。'
};
const fail = (status = 'unknown') => ({ status, note: messages[status] });
const numericId = v => Number.isSafeInteger(v) && v > 0 ||
  typeof v === 'string' && /^[1-9]\d*$/.test(v);
const safeId = v => numericId(v) && Number.isSafeInteger(Number(v));
const matchesHome = (row, home) => [
  ['home_id', home.id], ['homeId', home.id], ['owner_uid', home.uid], ['ownerUid', home.uid]
].every(([key, expected]) => !Object.hasOwn(row, key) ||
  (safeId(row[key]) && String(row[key]) === String(expected)));

export async function diagnose(input, client, now = Math.floor(Date.now() / 1000)) {
  if (input?.op !== 'diagnose' || typeof input.native_id !== 'string' || !numericId(input.native_id) ||
      Object.keys(input).some(k => !['op', 'rid', 'rule', 'native_id', 'scope'].includes(k))) return fail('conflict');
  const { account_id, home_id } = input.scope ?? {};
  if (typeof account_id !== 'string' || !safeId(account_id) ||
      typeof home_id !== 'string' || !safeId(home_id) || Object.keys(input.scope).length !== 2)
    return fail('conflict');
  const sameAccount = async () => {
    const userId = (await client.cloud.load())?.userId;
    return safeId(userId) && String(userId) === account_id;
  };
  const sameHome = h => safeId(h?.id) && String(h.id) === home_id && safeId(h.uid);
  try {
    if (!await sameAccount()) return fail('conflict');
    // Reuse probe's household, original ID, trigger and action checks. Never
    // forward an operation selected by the caller to the native adapter.
    let home;
    const reader = Object.create(client);
    reader.scenes = selected => {
      if (!sameHome(selected)) throw Object.assign(new Error(), {code: 'CONFLICT'});
      home = selected;
      return client.scenes(selected);
    };
    const { rid, rule, native_id } = input;
    const check = await handle({ op: 'probe', rid, rule, native_id }, reader);
    if (check.status !== 'found') return fail(Object.hasOwn(messages, check.status) ? check.status : 'unknown');
    if (check.native_id !== native_id || !sameHome(home) || !await sameAccount()) return fail('conflict');

    // Same endpoint as mijia-cloud/scripts/inspect.mjs. Its sceneHistory()
    // can page through 40,000 records. Limit this read to one household
    // page and discard everything unrelated before returning the summary.
    const page = await client.cloud.request('/scene/history', {
      home_id: Number(home_id), owner_uid: Number(home.uid), uid: Number(account_id),
      command: 'history', limit: 100
    });
    if (!await sameAccount()) return fail('conflict');
    if (!Array.isArray(page?.history) || page.history.length > 100 || !matchesHome(page, home)) return fail();
    let records = 0, last = 0;
    for (const row of page.history) {
      // The cloud decoder preserves 64-bit scene IDs as decimal strings.
      if (!numericId(row?.userSceneId) || String(row.userSceneId) !== native_id || !matchesHome(row, home)) continue;
      if (!safeId(row.time)) return fail();
      const time = Number(row.time);
      if (time < now - 86400 || time > now) continue;
      records++;
      last = Math.max(last, time);
    }
    const state = check.enabled ? '规则当前已启用。' : '规则当前已停用。';
    const coverage = '仅查米家最近一页中近 24 小时的记录。';
    const note = state + coverage + (records ?
      '有执行记录，无法据此确认每个动作成功或设备已响应。' :
      '未见匹配记录，不能断定未触发，也无法确认具体原因。');
    return {status: 'history', enabled: check.enabled, records, ...(records ? {last_at: last} : {}), note};
  } catch (error) {
    return fail(['AUTH', 'AUTH_FILE'].includes(error?.code) ? 'unavailable' : 'unknown');
  }
}

async function main() {
  process.stdin.setEncoding('utf8');
  let data = '';
  for await (const chunk of process.stdin) {
    data += chunk;
    if (data.length > 16384) return fail();
  }
  const client = new Client(new Cloud());
  bindCatalog(client);
  bindScenes(client);
  client.validateValue = validateValue;
  return diagnose(JSON.parse(data), client);
}

if (process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  const result = await main().catch(() => fail());
  process.stdout.write(JSON.stringify(result) + '\n');
}
