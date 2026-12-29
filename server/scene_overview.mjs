// SPDX-License-Identifier: GPL-3.0-or-later
// On-demand inventory. Only the home and its two scene lists are requested.
import { realpathSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { bindScenes } from './automation_catalog.mjs';
import { Cloud, fingerprint } from './mijia-cloud/scripts/cloud.mjs';
import { Client } from './mijia-cloud/scripts/client.mjs';

const conflict = () => ({status: 'conflict'});
const unknown = () => ({status: 'unknown'});
const id = value => typeof value === 'string' && /^[1-9]\d{0,19}$/.test(value);
const key = value => id(value) || (Number.isSafeInteger(value) && value > 0) ? String(value) : '';
const only = (obj, keys) => obj && typeof obj === 'object' && !Array.isArray(obj) &&
  Object.keys(obj).length === keys.length && keys.every(k => Object.hasOwn(obj, k));

export function title(name) {
  const clean = name.normalize().replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/gu, ' ')
    .replace(/\[Risi-[0-9a-f]{8}\]/ig, '').replace(/\d{7,}/g, '…').trim();
  return [...clean].slice(0, 100).join('') || '（未命名）';
}

// Count only exact copies of active definitions. Keep every unfamiliar
// field and all conditions in the comparison. Zero does not exclude overlap.
function repeated(def, seen) {
  if (!def.enable || !Array.isArray(def.scene_trigger?.triggers) || !def.scene_trigger.triggers.length ||
      !Array.isArray(def.scene_action?.actions) || !def.scene_action.actions.length) return false;
  const {scene_id, name, scene_name, create_time, update_time, ...content} = def;
  const hash = fingerprint(content);
  if (seen.has(hash)) return true;
  seen.add(hash);
  return false;
}

export async function scopedScenes(input, client) {
  if (!only(input, ['op', 'rule']) || input.op !== 'overview' ||
      !only(input.rule, ['home_id', 'home', 'account_id'])) return conflict();
  const {home_id, account_id, home} = input.rule;
  if (!id(home_id) || !id(account_id) || typeof home !== 'string' || !home.trim()) return conflict();

  try {
    const account = async () => key((await client.cloud.load()).userId);
    if (await account() !== account_id) return conflict();
    const found = (await client.homes()).filter(h => key(h.id) === home_id);
    if (found.length !== 1 || found[0].name !== home || !key(found[0].uid)) return conflict();
    const [selected] = found;
    const rows = await client.scenes(selected);
    // Do not emit another account's list if the local login changed.
    if (await account() !== account_id) return conflict();
    const ids = new Set();
    for (const row of rows) {
      const d = row.definition;
      if (!row.fullDefinition || !id(row.scene_id) || ids.has(row.scene_id) ||
          d?.scene_id !== row.scene_id || key(d.home_id) !== home_id ||
          (row.home_id != null && key(row.home_id) !== home_id) ||
          [d, row].some(x => x.owner_uid != null && key(x.owner_uid) !== key(selected.uid))) return conflict();
      ids.add(row.scene_id);
      if (row.kind === 'automation' && (typeof row.name !== 'string' || d.name !== row.name ||
          typeof d.enable !== 'boolean' || (row.enable != null && row.enable !== d.enable))) return unknown();
    }
    return {status:'scoped',selected,rows};
  } catch (error) {
    return ['AUTH','AUTH_FILE'].includes(error?.code) ? {status:'unavailable'} : unknown();
  }
}

export async function overview(input, client) {
  const snapshot = await scopedScenes(input, client);
  if (snapshot.status !== 'scoped') return snapshot;
  const {rows} = snapshot;
  try {
    const names = [], duplicate_names = [];
    const seenNames = new Set(), seenDefinitions = new Set();
    let total = 0, enabled = 0, duplicate_definitions = 0;
    for (const row of rows) {
      if (row.kind !== 'automation') continue;
      const def = row.definition;
      total++;
      if (def.enable) enabled++;
      if (repeated(def, seenDefinitions)) duplicate_definitions++;
      const label = title(row.name);
      if (names.length < 30) names.push(label);
      if (seenNames.has(row.name) && duplicate_names.length < 30 && !duplicate_names.includes(label))
        duplicate_names.push(label);
      seenNames.add(row.name);
    }
    const summary = {status: 'overview', total, enabled, names, duplicate_names, duplicate_definitions};
    return Buffer.byteLength(JSON.stringify(summary)) < 32000 ? summary : unknown();
  } catch (error) {
    return ['AUTH', 'AUTH_FILE'].includes(error?.code) ? {status: 'unavailable'} : unknown();
  }
}

async function main() {
  let data = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    data += chunk;
    if (Buffer.byteLength(data) > 4096) return conflict();
  }
  const client = new Client(new Cloud());
  bindScenes(client);
  return overview(JSON.parse(data), client);
}

if (process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  const result = await main().catch(unknown);
  process.stdout.write(JSON.stringify(result) + '\n');
}
