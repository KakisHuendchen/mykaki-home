// SPDX-License-Identifier: GPL-3.0-or-later
// Internal transport used only after the Python worker resolves an owner
// device. Calls follow chenbong/mijia-cloud-skill's device CLI at db7e2b989731.
// Never accept a cloud path, account, profile, arbitrary string value or RPC.
import { pathToFileURL } from 'node:url';
import { realpathSync } from 'node:fs';
import { isDeepStrictEqual } from 'node:util';

const check = value => { if (!value) throw Error('Device or operation mismatch'); };
const unique = xs => { check(xs.length === 1); return xs[0]; };
const iid = v => Number.isSafeInteger(v) && v > 0;
const scalar = v => typeof v === 'boolean' || Number.isFinite(v);
const name = value => typeof value === 'string' ? value : '';
const key = value => {
  check((typeof value === 'string' && value && value !== 'undefined' && value !== 'null') ||
        Number.isSafeInteger(value));
  return String(value);
};

function registryItem(home, device) {
  check(key(home.id) === key(device.home_id));
  return { did: key(device.did), name: name(device.name), model: name(device.model),
    urn: name(device.spec_type), online: [true, 1, '1'].includes(device.online),
    home_id: key(home.id), home_name: name(home.name),
    room_id: device.room_id == null ? '' : key(device.room_id), room_name: name(device.room) };
}

function resultRow(row, d, action = false) {
  const field = action ? 'aiid' : 'piid';
  check(key(row.did) === d.did && iid(row.siid) && iid(row[field]) && Number.isInteger(row.code));
  const out = { did: d.did, siid: row.siid, [field]: row[field], code: row.code };
  if (!action && scalar(row.value)) out.value = row.value;
  return out;
}

export async function handle(job, client, validateValue) {
  const { op, device: d, siid, piid, aiid, value, inputs } = job;
  if (op === 'household') {
    const uid = key((await client.cloud.load()).userId);
    check(/^[1-9]\d*$/.test(uid));
    const rows = await handle({op:'inventory'}, client, validateValue);
    check(uid === key((await client.cloud.load()).userId));
    return {uid, rows};
  }
  if (op === 'inventory') {
    const result = [];
    for (const h of await client.homes()) {
      for (const item of await client.devices(h)) result.push(registryItem(h,item));
    }
    return result;
  }
  check(['read','write','action'].includes(op) && d.online === true && key(d.did) === d.did);
  if (op === 'read') {
    check(Array.isArray(job.keys) && job.keys.length > 0 && job.keys.length <= 512);
    const keys = new Set(job.keys.map(k => {
      check(iid(k.siid) && iid(k.piid));
      return [k.siid,k.piid].join('.');
    }));
    check(keys.size === job.keys.length);
    return (await client.getProperties({did:d.did},job.keys)).map(r => {
      const row = resultRow(r,d);
      check(keys.delete([row.siid,row.piid].join('.')));
      return row;
    });
  }

  // A replaced or relocated device must not inherit an in-flight operation.
  check(iid(siid) && name(job.name));
  const h = unique((await client.homes()).filter(x => key(x.id) === d.home_id));
  const item = unique((await client.devices(h)).filter(x => x.did === d.did));
  check(isDeepStrictEqual(registryItem(h,item), d));
  const spec = await client.spec(item);
  check(spec.type === d.urn);
  const s = unique(spec.services.filter(x => x.iid === siid));
  const service = s.type.split(':')[3];
  const property = id => unique(s.properties.filter(p => p.iid === id));
  if (op === 'write') {
    check(iid(piid) && scalar(value));
    const p = property(piid);
    check(p.access.includes('write') && job.name === service+'.'+p.type.split(':')[3]);
    validateValue(p,value);
    const response = await client.cloud.request('/miotspec/prop/set',
      {params:[{did:d.did,siid,piid,value}]}, {write:true});
    check(Array.isArray(response));
    const row = resultRow(unique(response),d);
    check(row.siid === siid && row.piid === piid);
    return [row];
  }
  check(iid(aiid) && Array.isArray(inputs) && inputs.every(scalar));
  const act = unique(s.actions.filter(x => x.iid === aiid));
  check(job.name === service+'.'+act.type.split(':')[3] && (act.in ?? []).length === inputs.length);
  for (const [i, v] of inputs.entries()) validateValue(property(act.in[i]),v);
  const ack = await client.cloud.request('/miotspec/action',
    {params:{did:d.did,siid,aiid,in:inputs}}, {write:true});
  const row = resultRow(ack,d,true);
  check(row.siid === siid && row.aiid === aiid);
  return row;
}

async function main() {
  let raw = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    raw += chunk;
    check(raw.length <= 65536);
  }
  const {Cloud} = await import('./mijia-cloud/scripts/cloud.mjs');
  const {Client,validateValue} = await import('./mijia-cloud/scripts/client.mjs');
  return {ok:true,result:await handle(JSON.parse(raw),new Client(new Cloud()),validateValue)};
}

if (process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  const result = await main().catch(e => ({ok:false,error:
    ['AUTH','AUTH_FILE'].includes(e?.code) ? 'auth' : e?.code === 'NETWORK' ? 'network' : 'cloud'}));
  process.stdout.write(JSON.stringify(result)+'\n');
}
