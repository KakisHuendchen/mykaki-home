// SPDX-License-Identifier: GPL-3.0-or-later
// A model's MIoT interface and its household-specific scene cards are distinct.
// Device policy and canonicalization live in device_ops.validate_property.
// Recheck both inventories here before encoding an absolute, single-slot write.
const positive = n => Number.isSafeInteger(n) && n > 0;
const cardId = n => positive(n) || (typeof n === 'string' && /^[1-9]\d*$/.test(n) && positive(Number(n)));
const text = s => typeof s === 'string' ? s.trim().normalize() : '';
const title = s => text(s).replace(/[\p{Cc}\p{Cf}]/gu, '').slice(0, 100);
const urn = (type, kind) => typeof type === 'string' && type.startsWith('urn:miot-spec-v2:' + kind + ':')
  ? type.split(':')[3] : '';
function check(ok, code = 'UNSUPPORTED') {
  if (!ok) throw Object.assign(new Error('Device or card mismatch'), { code });
}
function unique(rows) {
  check(rows.length);
  check(rows.length === 1, 'CONFLICT');
  return rows[0];
}
function fits(v, range) {
  if (!Array.isArray(range) || range.length !== 3 || !range.every(Number.isFinite)) return false;
  const [low, high, step] = range;
  return Number.isFinite(v) && v >= low && v <= high && step > 0 &&
    Math.abs((v - low) / step - Math.round((v - low) / step)) < 1e-7;
}
export function applies(c, d) {
  return c && (!c.model || c.model === d.model) && (!c.did || String(c.did) === d.did) &&
    [c.black_dids, c.white_dids].every(a => a == null || Array.isArray(a)) &&
    !c.black_dids?.some(x => String(x?.did ?? x) === d.did) &&
    (!c.white_dids?.length || c.white_dids.some(x => String(x?.did ?? x) === d.did));
}

async function inventory(client, home, item) {
  check(text(item?.did) && text(item.model) && home?.id != null &&
    String(home.id) === String(item.home_id), 'CONFLICT');
  const cards = await client.automationOptions(item);
  check(cards?.model === item.model, 'CONFLICT');
  check(Array.isArray(cards.actions) && Array.isArray(cards.triggers));
  return {
    actions: cards.actions.filter(c => applies(c, item)),
    triggers: cards.triggers.filter(c => applies(c, item))
  };
}

const command = (p, d, cmd) => p?.command === cmd || p?.command === d.model + '.' + cmd;
const relative = /[+＋−－]|-(?:\s*\d|$)|增大|减小|提高|降低|调高|调低|上调|下调|切换|[加减]\s*(?:一|\d)|\b(?:increase|decrease|toggle|up|down)\b/i;
function actionCard(card, d) {
  const p = card.payload;
  if (!title(card.name) || ![0, '0'].includes(card.type) || !cardId(card.sa_id) ||
      card.need_fill || card.plug_id || card.nested_scene_info || card.value_operation ||
      !p || p.plug_id || p.scene_id || p.delay_time || p.value_operation ||
      (p.did && p.did !== d.did) || (p.model && p.model !== d.model) ||
      !Array.isArray(p.value) || relative.test(title(card.name))) return null;

  // Legacy light scenes use an explicit three-element transition. Never
  // forward caller-supplied RPC parameters, a toggle, or a plugin command.
  if ([1, '1'].includes(card.protocol_type) && ['light','bath-heater'].includes(urn(d.spec_type, 'device')) &&
      command(p, d, 'set_power') && !p.attr && p.value.length === 3 &&
      ['on', 'off'].includes(p.value[0]) && p.value[1] === 'smooth' && p.value[2] === 500)
    return { card, legacy: true, value: p.value[0] === 'on' };

  if (![2, '2'].includes(card.protocol_type) || !command(p, d, 'set_properties') || p.value.length !== 1)
    return null;
  const slot = p.value[0];
  if (!positive(slot?.siid) || !positive(slot.piid) || (slot.did && slot.did !== d.did) ||
      slot.value_operation || slot.operation || slot.attr) return null;
  const key = 'p.' + slot.siid + '.' + slot.piid;
  if (p.attr == null) {
    if (typeof slot.value !== 'boolean' && !Number.isFinite(slot.value)) return null;
    return { card, key, value: slot.value };
  }
  const params = p.attr.params;
  if (p.attr.attr_id !== 2001 || params?.json_val_tag !== 'equal' ||
      p.attr.opt_list?.length || params.opt_list?.length) return null;
  const range = [params.min_val, params.max_val, params.interval];
  return fits(range[0], range) ? { card, key, range, degree: params.degree } : null;
}

const legacyEvents = new Set(['motion', 'click', 'double_click', 'long_click_press', 'both_click',
  'click_ch0', 'click_ch1', 'double_click_ch0', 'double_click_ch1', 'long_click_ch0',
  'long_click_ch1', 'open', 'close', 'cook_finish']);
const restricted = /(?<!c)lock|camera|doorbell|intercom|peephole|fingerprint|face-recognition|security|alarm|guard|surveillance|安防|警戒|解锁|开锁|上锁|门锁|摄像|监控|指纹/i;
const conditionOnly = c => c.only_condition || c.is_condition_only ||
  [false, 0, '0'].includes(c.is_trigger);

// Older devices advertise unparameterized events under model-qualified keys.
// Match only the exact event from the selected device, never a translated label.
export function eventKey(c, device) {
  if (!text(device?.model) || !applies(c, device) || c.model !== device.model ||
      c.src !== 'device' || !title(c.name) || !cardId(c.sc_id) ||
      ![1, '1'].includes(c.protocol_type) || ![5, '5'].includes(c.value_type) ||
      c.value !== '' || c.plug_id || c.need_fill || conditionOnly(c) ||
      Number(c.value_operation ?? 0) !== 0 || !Number.isSafeInteger(Number(c.data_ver ?? 0)) ||
      Number(c.data_ver ?? 0) < 0 || restricted.test([device.model, device.spec_type, c.name,
        c.spec_info?.pea_name, c.spec_info?.service_name].join(' '))) return;
  const stem = 'event.' + device.model + '.';
  if (typeof c.key !== 'string' || !c.key.startsWith(stem)) return;
  const suffix = c.key.slice(stem.length);
  if (!legacyEvents.has(suffix)) return;
  if (suffix === 'motion' && (c.spec_info?.pea_name !== 'motion-detected' ||
      /无人|没有人|未检测到|无移动|静止|\b(?:no motion|inactivity|unoccupied)\b/i.test(c.name))) return;
  return 'event.' + suffix;
}

// A legacy temperature card encodes a strict threshold as a bounded pair.
// Only accept the inspected schema, including its units and polarity.
function climateRange(c, d, op) {
  const p = c?.attr_new?.params;
  if (d?.model !== 'cleargrass.sensor_ht.dk1' || c?.model !== d.model ||
      !applies(c, d) || c.src !== 'device' || !cardId(c.sc_id) ||
      c.key !== 'prop.' + d.model + '.temperature' || Number(c.protocol_type) !== 1 ||
      Number(c.value_type) !== 99 || Number(c.value_operation ?? 0) !== 0 ||
      c.plug_id || c.need_fill || c.duration || c.attr_new?.attr_id !== 1001 ||
      c.attr_new.opt_list?.length || p?.opt_list?.length || !['℃','°C'].includes(p?.degree) ||
      !['lt','gt'].includes(op) || p.json_val_tag !== (op === 'lt' ? 'min' : 'max') ||
      !title(c.name).startsWith(op === 'lt' ? '低于' : '高于')) return null;
  const range = [p.min_val, p.max_val, p.interval];
  return fits(p.min_val,range) && p.max_val > p.min_val ? range : null;
}

export function legacyClimate(c, item, property, operator, threshold) {
  if (property !== 'temperature-humidity-sensor.temperature') return null;
  const range = climateRange(c, item, operator);
  if (!fits(threshold, range)) return null;
  return { key: 'prop.temperature', value: operator === 'lt' ?
    {min:range[0],max:threshold} : {min:threshold,max:range[1]} };
}

function triggerKey(card, d) {
  for (const [kind, prefix] of [['prop', 'p'], ['event', 'e']]) {
    const raw = text(card.key);
    const stem = raw.startsWith(kind + '.' + d.model + '.') ? kind + '.' + d.model + '.' : kind + '.';
    if (!raw.startsWith(stem)) continue;
    const rest = raw.slice(stem.length);
    if (/^[1-9]\d*\.[1-9]\d*$/.test(rest)) return prefix + '.' + rest;
  }
  return eventKey(card, d);
}

// Cards with no MIoT mapping remain visible by title only. No raw commands,
// plug-in parameters, account or device identifiers are returned to the model.
export async function describeCards(client, home, device) {
  const cards = await inventory(client, home, device);
  const actions = [], triggers = [];
  for (const c of cards.actions) {
    const name = title(c.name);
    if (!name) continue;
    const a = actionCard(c, device);
    if (a?.key) actions.push({ name, key: a.key, ...(a.range ? { range: a.range } : { value: a.value }) });
    else if (a?.legacy) actions.push({ name, key: 'light.on', value: a.value });
    else actions.push({ name });
  }
  for (const c of cards.triggers) {
    const name = title(c.name_when_v2 || c.name_when || c.name);
    if (!name || conditionOnly(c)) continue;
    const legacyOp = ['lt','gt'].find(op => climateRange(c, device, op));
    if (legacyOp) {
      triggers.push({name, key:'temperature-humidity-sensor.temperature', operator:legacyOp,
        range:climateRange(c, device, legacyOp)});
      continue;
    }
    const key = triggerKey(c, device);
    const op = c.spec_info?.spec_value?.[0]?.opt;
    const operator = ({ '>=':'gte', '<=':'lte', '>':'gt', '<':'lt', '=':'eq' })[op];
    triggers.push(key ? { name, key, ...(typeof operator === 'string' ? {operator} : {}) } : { name });
  }
  return { actions, triggers };
}

function checkValue(client, prop, value) {
  check(Array.isArray(prop.access) && prop.access.includes('write'));
  const choices = prop['value-list'], range = prop['value-range'];
  if (prop.format === 'bool') check(typeof value === 'boolean' && !range && !choices?.length);
  else {
    check(/^(?:u?int(?:8|16|32|64)?|float|double)$/.test(prop.format) && Number.isFinite(value));
    if (prop.format.includes('int')) check(Number.isSafeInteger(value));
    if (Array.isArray(choices) && choices.length)
      check(!range && choices.filter(o => o.value === value).length === 1);
    else check(fits(value, range));
  }
  client.validateValue(prop, value);
}

export async function buildPropertyAction(client, devices, home, rule) {
  const { target: d, value } = rule;
  check(rule.action === 'property' && positive(d?.siid) && positive(d.piid));
  const rows = devices.filter(x => x.did === d.did);
  check(rows.length === 1, 'CONFLICT');
  const item = rows[0];
  check(text(d.name) && text(d.model) && text(d.did) && text(item.name) === text(d.name) &&
    text(item.room) === text(d.room) && item.model === d.model &&
    String(item.home_id) === String(home.id) && /^[1-9]\d*$/.test(String(home.uid)), 'CONFLICT');
  check(urn(item.spec_type, 'device'));
  const spec = await client.spec(item);
  check(spec.type === item.spec_type, 'CONFLICT');
  const service = unique(spec.services.filter(s => s.iid === d.siid));
  const prop = unique((service.properties ?? []).filter(p => p.iid === d.piid));
  const serviceName = urn(service.type, 'service'), property = urn(prop.type, 'property');
  check(serviceName && property && serviceName + '.' + property === d.property, 'CONFLICT');
  check((!d.urn || d.urn === item.spec_type) && (!d.unit || d.unit === (prop.unit || 'none')) &&
    (!d.format || d.format === prop.format) &&
    (d.readable == null || d.readable === prop.access?.includes('read')), 'CONFLICT');
  checkValue(client, prop, value);

  const { actions } = await inventory(client, home, item);
  const candidates = actions.map(c => actionCard(c, item)).filter(Boolean);
  const key = 'p.' + d.siid + '.' + d.piid;
  const matches = candidates.filter(a => {
    if (a.key !== key) return false;
    if (a.range) return fits(value, a.range) && (!a.degree || a.degree === prop.unit);
    // A fixed numeric payload for a continuous setting can mean +/- one.
    return a.value === value && (prop.format === 'bool' || prop['value-list']?.length);
  });
  if (!matches.length && d.property === 'light.on' && prop.format === 'bool' &&
      spec.services.filter(s => urn(s.type, 'service') === 'light').length === 1 &&
      service.properties.filter(p => urn(p.type, 'property') === 'on').length === 1)
    matches.push(...candidates.filter(a => a.legacy && a.value === value));
  const { card, legacy } = unique(matches);
  const { did, siid, piid, name: device_name, model } = d;
  return { group_id: 0, id: 1, order: 1, type: 0, name: card.name, payload: '',
    payload_json: { command: legacy ? 'set_power' : 'set_properties', delay_time: 0,
      device_name, did, model, uid: String(home.uid),
      value: legacy ? [value ? 'on' : 'off', 'smooth', 500] : [{ did, siid, piid, value }] },
    protocol_type: legacy ? 1 : 2, sa_id: Number(card.sa_id), from: 1, device_group_id: 0,
    nested_scene_info: null, std_sa_id: '', option_ids: [], data_ver: 0, need_fill: 0 };
}
