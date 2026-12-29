// SPDX-License-Identifier: GPL-3.0-or-later
// Single-request JSON adapter. Node 22+, no login flow and no raw cloud calls.
// Client contract: chenbong/mijia-cloud-skill @ db7e2b989731ac2be20f3503b97766c404ab0f3d
// Scene encoding adapted from ZZX-Cui/zzx-mijia-app-cli v0.1.5, src/scenes.js
// and src/scene-review.js (GPL-3.0-or-later). See ./mijia-cloud/LICENSE.
// Multi-card wire format also checked against upstream src/conditions.js.
// Create disabled. Never split a request or omit an unsupported clause.
import { buildPropertyAction, describeCards, eventKey, applies, legacyClimate } from './dynamic_cards.mjs';
import { isDeepStrictEqual as equal } from 'node:util';
import { pathToFileURL } from 'node:url';
import { realpathSync } from 'node:fs';


const validTime = x => typeof x === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(x);
const id = x => typeof x === 'string' && /^[1-9]\d*$/.test(x);
const positive = x => Number.isSafeInteger(x) && x > 0;
const label = x => typeof x === 'string' ? x.trim().normalize() : '';
const eventRule = r => r.sensor?.property?.startsWith('event.');
const exactName = r => r.mode === 'native_disabled' || eventRule(r) || r.action === 'property';
const unknown = () => ({ status: 'unknown', note: '无法确认云端结果，请先重新读取，勿重复创建。' });
const unavailable = () => ({ status: 'unavailable', note: '米家云端尚未登录或授权已失效。' });
const conflict = reason => ({ status: 'conflict', note: '家庭、设备或自动化定义不一致，已停止写入。',
  ...(['same_name','opposite','different_value','feedback_loop','duplicate','uncertain'].includes(reason)
    ? {conflict_reason:reason} : {}) });
class Incompatible extends Error {}
class Conflict extends Error {}
function requireSupport(ok) { if (!ok) throw new Incompatible(); }
function check(ok) { if (!ok) throw new Conflict(); }
function unique(list) {
  requireSupport(list.length !== 0);
  check(list.length === 1);
  return list[0];
}

const actionsOf = r => [r, ...(r.native_extra?.actions ?? [])];
const triggersOf = r => r.native_extra?.logic === 'any' ? [r, ...r.native_extra.conditions] : [r];
function validateDevice(d) {
  check(label(d?.did) && label(d.name) && label(d.model) && typeof d.room === 'string');
}
function validateAction({target:d, action, value}) {
  validateDevice(d);
  check(positive(d.siid) && positive(d.piid));
  if (action === 'property') check(label(d.property) && (typeof value === 'boolean' || Number.isFinite(value)));
  else check(Number.isInteger(value) && (
    (['on', 'off'].includes(action) && value === 0) ||
    (action === 'brightness' && value >= 1 && value <= 100) ||
    (action === 'color_temperature' && value >= 1000 && value <= 10000)));
}
function onlyFields(item, allowed) {
  check(item && typeof item === 'object' && !Array.isArray(item) &&
    Object.keys(item).every(k => allowed.includes(k)));
}
function validateCards(r) {
  const x = r.native_extra;
  if (x !== undefined) {
    onlyFields(x, ['conditions', 'logic', 'actions', 'once_date']);
    check(Array.isArray(x.conditions) && Array.isArray(x.actions) && ['all', 'any'].includes(x.logic) &&
      x.conditions.length <= (r.sensor ? 5 : 6) && x.actions.length <= 5);
    for (const c of x.conditions) onlyFields(c, ['sensor', 'operator', 'threshold']);
    for (const a of x.actions) onlyFields(a, ['target', 'action', 'value']);
    // A weekday window is *not* a calendar date or a run-once guarantee.
    if (x.once_date !== undefined && x.once_date !== '') throw new Incompatible('date');
    requireSupport(r.sensor || !x.conditions.length || x.logic === 'all');
  }
  const actions = actionsOf(r), slots = new Set();
  for (const a of actions) {
    validateAction(a);
    const key = JSON.stringify(['curtain.motor-control','curtain.target-position'].includes(a.target.property) ?
      [a.target.did, 'curtain'] : [a.target.did, a.target.siid, a.target.piid]);
    check(!slots.has(key));
    slots.add(key);
  }
  const sensors = new Set();
  for (const c of [...(r.sensor ? [r] : []), ...(x?.conditions ?? [])]) {
    const d = c.sensor;
    validateDevice(d);
    check(label(d.property) && ['eq','gt','lt','gte','lte'].includes(c.operator) && Number.isFinite(c.threshold));
    if (eventRule(c)) {
      check(c.operator === 'eq' && c.threshold === 1 && d.siid == null && d.piid == null);
    } else check(positive(d.siid) && positive(d.piid));
    // Instantaneous movement/button events are never occupancy or identity.
    if (c !== r && x.logic === 'all' && (eventRule(c) ||
        /\.(?:motion-state|motion-detected|no-motion-duration)$/.test(d.property)))
      throw new Incompatible('eventGuard');
    const key = JSON.stringify([d.did, d.property]);
    check(!sensors.has(key));
    sensors.add(key);
    for (const a of actions) check(a.target.did !== d.did ||
      (a.action === 'property' && d.property.startsWith('environment.') &&
       (a.target.siid !== d.siid || a.target.piid !== d.piid)));
  }
}

function validate({ op, rid, rule: r, native_id = '', enabled }) {
  check(['probe', 'create', 'switch', 'delete'].includes(op) &&
    typeof rid === 'string' && /^[0-9a-f]{8}$/.test(rid));
  check(r?.advanced === undefined);
  check(native_id === '' || id(native_id));
  check(op !== 'switch' || (id(native_id) && typeof enabled === 'boolean'));
  check(op !== 'delete' || (id(native_id) && enabled === undefined));
  check(op !== 'create' || !native_id);
  check(r && label(r.home) && label(r.name) && !/[\x00-\x1f]|\[Risi-/i.test(r.name));
  check([undefined, 'auto', 'native_only', 'native_disabled'].includes(r.mode));
  const name = exactName(r) ? label(r.name) : '[Risi-' + rid + '] ' + label(r.name);
  check(name.length <= 100);
  validateCards(r);
  check(Array.isArray(r.weekdays) && r.weekdays.length > 0 && new Set(r.weekdays).size === r.weekdays.length &&
    r.weekdays.every(n => Number.isInteger(n) && n >= 0 && n < 7));
  check((r.start === '' && r.end === '') || (validTime(r.start) && validTime(r.end) && r.start !== r.end));
  if (r.sensor) check(r.at === '');
  else check(r.sensor === null && validTime(r.at) && !r.start && !r.end);
  return name;
}

const fits = (x, min, max, step) => [x, min, max, step].every(Number.isFinite) &&
  x >= min && x <= max && step >= 0 &&
  (!step || Math.abs((x - min) / step - Math.round((x - min) / step)) < 1e-7);
const inCard = (v, p) => fits(v, p?.min_val, p?.max_val, p?.interval);
const urn = (type, kind) => typeof type === 'string' && type.startsWith('urn:miot-spec-v2:' + kind + ':')
  ? type.split(':')[3] : '';


async function capability(client, devices, home, d, expected, write, guard = false) {
  const rows = devices.filter(x => x.did === d.did);
  check(rows.length === 1);
  const item = rows[0];
  check(String(item.home_id) === String(home.id) && item.model === d.model &&
    label(item.name) === label(d.name) && label(item.room) === label(d.room));
  requireSupport(!write || urn(item.spec_type, 'device') === 'light');
  const spec = await client.spec(item);
  check(!spec.type || spec.type === item.spec_type);
  const service = unique(spec.services.filter(s => s.iid === d.siid));
  const prop = unique((service.properties ?? []).filter(p => p.iid === d.piid));
  check(urn(service.type, 'service') + '.' + urn(prop.type, 'property') === expected);
  requireSupport(prop.access?.includes('read') && (write ? prop.access.includes('write') :
    (guard || prop.access.includes('notify')) && !prop.access.includes('write')));
  const cards = await client.automationOptions(item);
  check(cards.model === item.model);
  return { item, prop, cards: (write ? cards.actions : cards.triggers).filter(c => applies(c, item)) };
}

async function lightAction(client, devices, home, r) {
  const d = r.target, power = ['on', 'off'].includes(r.action);
  const value = power ? r.action === 'on' : r.value;
  const key = power ? 'on' : r.action.replace('_', '-');
  const { prop, cards } = await capability(client, devices, home, d, 'light.' + key, true);
  if (power) requireSupport(prop.format === 'bool');
  else {
    const range = prop['value-range'];
    requireSupport(/^u?int\d*$/.test(prop.format) && prop.unit === (key === 'brightness' ? 'percentage' : 'kelvin') &&
      Array.isArray(range) && range.length === 3 && range[2] > 0 && fits(value, ...range));
  }
  client.validateValue(prop, value);
  if (power && !cards.some(c => Number(c.protocol_type) === 2) && cards.some(c =>
        c.payload?.command === d.model + '.set_power')) {
    return buildPropertyAction(client,devices,home,{action:'property',value,target:{...d,property:'light.on'}});
  }
  const card = unique(cards.filter(c => {
    const p = c.payload, slot = p?.value?.[0];
    if (!label(c.name) || Number(c.type) !== 0 || Number(c.protocol_type) !== 2 || !positive(Number(c.sa_id)) ||
        c.need_fill || p?.plug_id || !['set_properties', d.model + '.set_properties'].includes(p?.command) ||
        !Array.isArray(p.value) || p.value.length !== 1 || slot?.siid !== d.siid || slot.piid !== d.piid ||
        (slot.did && slot.did !== d.did)) return false;
    if (!p.attr) return power && slot.value === value; // fixed numeric cards may mean + or -
    return !power && !/[+\-＋－]$/.test(label(c.name)) && p.attr.attr_id === 2001 && p.attr.params?.json_val_tag === 'equal' && inCard(value, p.attr.params);
  }));
  const { did, siid, piid, name: device_name, model } = d;
  return { group_id: 0, id: 1, order: 1, type: 0, name: card.name, payload: '',
    payload_json: { command: 'set_properties', delay_time: 0, device_name, did, model,
      uid: String(home.uid), value: [{ did, siid, piid, value }] },
    protocol_type: 2, sa_id: Number(card.sa_id), from: 1, device_group_id: 0, nested_scene_info: null,
    std_sa_id: '', option_ids: [], data_ver: 0, need_fill: 0 };
}

// A motion event carries no sampled value. Bind the precise launch card
// advertised for this device; do not turn stale occupancy into an edge.
async function deviceEvent(client,devices,home,d,base) {
  const items = devices.filter(x => x.did === d.did);
  check(items.length === 1);
  const item = items[0];
  check(String(item.home_id) === String(home.id) && item.model === d.model &&
    label(item.name) === label(d.name) && label(item.room) === label(d.room));
  const catalogue = await client.automationOptions(item);
  check(catalogue.model === d.model);
  const c = unique(catalogue.triggers.filter(t => eventKey(t,item) === d.property &&
    Number.isSafeInteger(Number(t.data_ver ?? 0))));
  return {...base, src:'device',key:d.property,name:c.name,from:1,
    extra_json:{did:d.did,model:d.model,device_name:d.name},value_json:'',
    sc_id:Number(c.sc_id),protocol_type:Number(c.protocol_type),data_ver:Number(c.data_ver ?? 0)};
}

// Property triggers must be advertised by the model, never a state-only condition.
function sensorValue(c, op, value) {
  const attr = [c.attr_new, c.attr].find(a => a && Object.keys(a).length);
  if (!attr) {
    if (op === 'eq' && [1, 2, 4].includes(Number(c.value_type)) && c.value === value)
      return { value_json: value, value_type: Number(c.value_type), option_ids: [] };
    return null;
  }
  const p = attr.params;
  if (!inCard(value, p)) return null;
  const gt = op === 'gt' || op === 'gte';
  const comparison = ({eq:'=',gt:'>',lt:'<',gte:'>=',lte:'<='})[op];
  const declared = c.spec_info?.spec_value?.[0]?.opt;
  if (declared && declared !== comparison) return null;
  if (op === 'gt' && value >= p.max_val || op === 'lt' && value <= p.min_val) return null;
  if (Number(c.value_type) === 99 && p.json_val_tag !== (gt ? 'max' : 'min')) return null;
  const options = p.opt_list ?? attr.opt_list, option_ids = [];
  if (options != null) {
    if (!Array.isArray(options) || !Number.isInteger(attr.attr_id)) return null;
    const matches = options.filter(o => o?.opt === comparison);
    if (matches.length !== 1 || matches[0].id == null || !Number.isSafeInteger(Number(matches[0].id))) return null;
    option_ids.push({ kid: attr.attr_id, vid: Number(matches[0].id) });
  } else if (p.json_val_tag !== ({ eq:'equal', gt:'max', lt:'min', gte:'max', lte:'min' })[op] ||
            (!declared && ['gte','lte'].includes(op))) return null;
  const value_json = op === 'eq' ? value : gt ? { min: value, max: p.max_val } : { min: p.min_val, max: value };
  return { value_json, value_type: op === 'eq' ? (Number.isInteger(value) ? 1 : 2) : 3, option_ids };
}

const cron = (clock, days = '*') => {
  const [hour, minute] = (clock || '00:00').split(':').map(Number);
  return [0, minute, hour, '*', '*', days, '*'].join(' ');
};

const flag = value => [true, 1, '1'].includes(value);
// TCA launch contains distinct trigger-only and condition-capable cards.
// A notify-capable MIoT property alone is not proof of a state guard.
function supportsGuard(c) {
  return ![101,103,104,108].includes(Number(c.tr_id)) && ![false,0,'0'].includes(c.is_condition) &&
    (label(c.name_if_v2) || label(c.name_if) || flag(c.can_sustained) || flag(c.only_condition) ||
     flag(c.is_condition_only));
}
function matchingUnit(unit, degree) {
  return unit === degree || (unit === 'celsius' && ['℃','°C'].includes(degree)) ||
    (unit === 'lux' && degree === 'lx') || (unit === 'percentage' && degree === '%');
}

async function trigger(client, devices, home, r, zone, guard = false) {
  const base = { id: 0, order: 1, extra: '', name: '', value: '', value_type: 5, protocol_type: 2,
    from: 0, value_operation: 0, std_sc_id: '', duration: 0, option_ids: [], data_ver: 0, need_fill: 0 };
  if (!r.sensor) return { ...base, src: 'timer', key: 'timer.crontab', sc_id: 12,
    name: r.weekdays.length === 7 ? r.at + ' 每天' : r.at,
    extra_json: { time_zone: zone }, value_json: cron(r.at) };
  if (eventRule(r)) return deviceEvent(client,devices,home,r.sensor,base);
  const d = r.sensor, key = 'prop.' + d.siid + '.' + d.piid;
  const { item, prop, cards } = await capability(client, devices, home, d, d.property, false, guard);
  let value = r.threshold;
  if (prop.format === 'bool') {
    requireSupport(r.operator === 'eq' && [0, 1].includes(value));
    value = Boolean(value);
  } else requireSupport(/^(?:u?int\d*|float|double)$/.test(prop.format));
  client.validateValue(prop, value);
  const matches = [];
  for (const c of cards) {
    const name = guard ? c.name_if_v2 || c.name_if || c.name : c.name_when_v2 || c.name_when || c.name;
    if (c.src !== 'device' || !label(name) || c.plug_id || c.need_fill ||
        !positive(Number(c.sc_id)) || !positive(Number(c.protocol_type))) continue;
    if (guard ? !supportsGuard(c) :
        flag(c.only_condition) || flag(c.is_condition_only) || [false,0,'0'].includes(c.is_trigger)) continue;
    const legacy = legacyClimate(c, item, d.property, r.operator, value);
    if (!legacy && (![1, 2, 3, 4, 99].includes(Number(c.value_type)) ||
        (Number(c.value_type) === 99 && (!c.attr_new || c.attr_new.attr_id !== 1001 ||
          !matchingUnit(prop.unit, c.attr_new.params?.degree) || !['gt','lt','gte','lte'].includes(r.operator))) ||
        ![key, 'prop.' + d.model + '.' + d.siid + '.' + d.piid].includes(c.key))) continue;
    const encoded = legacy ? {value_json:legacy.value, value_type:3, option_ids:[]} : sensorValue(c, r.operator, value);
    const value_operation = Number(c.value_operation ?? 0), data_ver = Number(c.data_ver ?? 0);
    if (!encoded || ![value_operation, data_ver].every(Number.isSafeInteger)) continue;
    matches.push({ ...base, src: 'device', key:legacy?.key ?? key, from: 1, name, sc_id: Number(c.sc_id),
      extra_json: { did: d.did, model: d.model, device_name: d.name },
      protocol_type: Number(c.protocol_type), value_operation, data_ver, ...encoded });
  }
  return unique(matches);
}

async function build(client, home, rule, name, zone) {
  new Intl.DateTimeFormat('en', { timeZone: zone });
  const devices = await client.devices(home);
  // Share one card inventory and spec per device for this request only.
  // Lookup order may differ, but Promise.all preserves the user's action order.
  const oncePerDevice = method => {
    const cache = new Map();
    return d => {
      if (!cache.has(d.did)) cache.set(d.did, client[method](d));
      return cache.get(d.did);
    };
  };
  const inventory = {spec:oncePerDevice('spec'), automationOptions:oncePerDevice('automationOptions'),
    validateValue:(...args) => client.validateValue(...args)};
  const stateGuards = rule.native_extra?.logic === 'all' ? rule.native_extra.conditions : [];
  const encode = (c, i, guard) => trigger(inventory, devices, home, c, zone, guard)
    .then(card => ({...card, order:i + 1}));
  const [actions, triggers, conditions] = await Promise.all([
    Promise.all(actionsOf(rule).map(async (step, i) => {
      const encodeAction = step.action === 'property' ? buildPropertyAction : lightAction;
      const card = await encodeAction(inventory, devices, home, step);
      return {...card, id:i + 1, order:i + 1};
    })),
    Promise.all(triggersOf(rule).map((c, i) => encode(c, i, false))),
    Promise.all(stateGuards.map((c, i) => encode(c, i, true)))
  ]);
  // Python's Monday=0 -> Xiaomi's Sunday=0.
  const days = rule.weekdays.map(n => (n + 1) % 7).sort();
  const allDay = days.length === 7 && !rule.start &&
    ((rule.mode === 'native_disabled' && !rule.sensor) || eventRule(rule) || rule.action === 'property');
  return { name, type: allDay ? 1 : 0, owner_uid: String(home.uid), enable: false, enable_push: false,
    scene_version: 0, data_type: 0, value_format: 1, room_id: '0', common_used_roomIds: [],
    scene_trigger: { express: 1, triggers },
    scene_condition: { express: 0, conditions },
    scene_action: { mode: 1, actions }, scene_else_action: null,
    timewindow: allDay ? null : { from: cron(rule.start, days.length && days.length < 7 ? days.join(',') : '*'),
      to: cron(rule.end), filter: '', extra: '', time_zone: zone } };
}

function section(v) {
  if (typeof v !== 'string') return v;
  if (v.trim() === 'null') return null;
  return /^[\s]*[\[{]/.test(v) ? JSON.parse(v) : v;
}

// All actions this adapter writes are absolute. Reject unrecognized modifiers
// at every layer, even when the recorded value itself still matches.
function unmodified(part) {
  return part != null && (part.operation == null || part.operation === 0) &&
    (part.value_operation == null || part.value_operation === 0) && part.attr == null;
}

const emptyElse = group => group == null || (Array.isArray(group.actions) && !group.actions.length);

// Compare executable semantics, not generated row IDs, translated labels or
// duplicated App metadata. Never ignore an additional action or condition.
function behavior(def) {
  const event = section(def.scene_trigger), action = section(def.scene_action);
  const condition = section(def.scene_condition), other = section(def.scene_else_action);
  const w = section(def.timewindow);
  const span = section(def.timespan);
  check([0, 1].includes(def.type) && (span == null || (Array.isArray(span) && !span.length)) &&
    Array.isArray(event?.triggers) && event.triggers.length && [0, 1].includes(event.express) &&
    Array.isArray(action?.actions) && action.actions.length && [0, 1].includes(action.mode) &&
    (!condition || ([0, 1].includes(condition.express) && Array.isArray(condition.conditions))) &&
    emptyElse(other));
  const predicate = e => {
    const extra = section(e?.extra_json);
    check(e && !e.need_fill && !e.plug_id && !extra?.plug_id);
    return { src: e.src, key: e.key, did: extra?.did, model: extra?.model,
      zone: extra?.time_zone, card: e.sc_id, protocol: e.protocol_type, type: e.value_type,
      duration: e.duration ?? 0, operation: e.value_operation ?? 0, options: e.option_ids ?? [],
      value: section(e.value_json) };
  };
  const actionStep = a => {
    const p = section(a?.payload_json);
    const value = section(p?.value);
    check(unmodified(a) && unmodified(p) && !a.need_fill && !a.nested_scene_info &&
      !a.plug_id && !p.scene_id && !p.plug_id && Array.isArray(value) &&
      value.every(slot => typeof slot !== 'object' || unmodified(slot)));
    return { order: action.actions.length === 1 ? a.order ?? 1 : a.order,
      type: a.type, group: a.group_id ?? 0,
      deviceGroup: a.device_group_id ?? 0, card: a.sa_id, protocol: a.protocol_type, options: a.option_ids ?? [],
      delay: p.delay_time ?? 0, did: p.did, model: p.model, command: p.command, value };
  };
  const conditions = condition?.conditions ?? [];
  return {
    push: def.enable_push ?? false, temporary: def.temporary ?? false,
    // For one member, AND and OR have identical meaning. For multiple
    // members, require the exact operator and every branch on readback.
    triggerLogic: event.triggers.length > 1 ? event.express : null,
    triggers: event.triggers.map(predicate),
    conditionLogic: conditions.length > 1 ? condition.express : null,
    conditions: conditions.map(predicate),
    actionMode: action.actions.length > 1 ? action.mode : null,
    actions: action.actions.map(actionStep),
    window: { from: w?.from, to: w?.to, zone: w?.time_zone,
      filter: section(w?.filter) || '', extra: section(w?.extra) || '' }
  };
}

function verify(row, home, body) {
  const def = row.definition;
  check(row.kind === 'automation' && row.name === body.name && id(row.scene_id));
  if (!row.fullDefinition || !def) throw new Error('incomplete');
  check(def.scene_id === row.scene_id && def.name === body.name &&
    String(def.home_id) === String(home.id) && (row.home_id == null || String(row.home_id) === String(home.id)) &&
    (def.owner_uid == null || String(def.owner_uid) === String(home.uid)) && String(def.template_id) === '0' &&
    (def.parent_usId == null || String(def.parent_usId) === '0') && !def.sub_usIds?.length);
  check(equal(behavior(def), behavior(body)));
  if (typeof def.enable !== 'boolean' || (row.enable != null && row.enable !== def.enable))
    throw new Error('inconsistent summaries');
  return { status: 'found', native_id: row.scene_id, enabled: def.enable };
}

function locate(rows, rid, nativeId, rule) {
  const marker = '[Risi-' + rid + ']';
  // The manual-scene list sometimes uses a different display name. Check
  // both for a duplicate without weakening verification of managed rules.
  const names = s => [label(s.name), label(s.definition?.name)];
  if (exactName(rule)) {
    // A draft has an exact human-readable name. Never adopt a rule by name.
    const named = rows.filter(s => names(s).includes(label(rule.name)));
    const bound = rows.filter(s => nativeId && s.scene_id === nativeId);
    check(named.length <= 1 && bound.length <= 1);
    if (!nativeId) {
      if (named.length) throw new Conflict('same_name');
      return null;
    }
    if (!bound.length) return null;
    check(named[0] === bound[0]);
    return bound[0];
  }
  const marked = rows.filter(s => names(s).some(name => name.includes(marker)));
  const matches = nativeId ? rows.filter(s => s.scene_id === nativeId) : marked;
  check(marked.length <= 1 && matches.length <= 1);
  if (matches.length) {
    check(marked[0] === matches[0]);
    return matches[0];
  }
  if (nativeId) return null; // Never rebind a missing ID to another scene.
  if (rows.some(s => names(s).includes(label(rule.name)))) throw new Conflict('same_name');
  return null;
}

// Half-open spans in Sunday-based week minutes, allowing Saturday -> Sunday.
// An unrecognized schedule is never evidence that two rules are disjoint.
const DAY = 1440, WEEK = 7 * DAY, ALL = [0, 1, 2, 3, 4, 5, 6];
const zone = () => process.env.RISI_MIJIA_TZ || 'Asia/Shanghai';
const minute = clock => Number(clock.slice(0, 2)) * 60 + Number(clock.slice(3));
function spans(days, from, to) {
  return days.map(n => [n * DAY + from, n * DAY + to + (to <= from ? DAY : 0)]);
}
function cronTime(raw) {
  if (typeof raw !== 'string') return null;
  const m = /^0 (\d\d?) (\d\d?) \* \* (\*|[0-6](?:,[0-6])*) \*$/.exec(raw.trim());
  if (!m || Number(m[1]) >= 60 || Number(m[2]) >= 24) return null;
  return { minute: Number(m[2]) * 60 + Number(m[1]), days: m[3] === '*' ? ALL : m[3].split(',').map(Number) };
}
function cloudWindows(d, event) {
  const window = section(d?.timewindow);
  const from = cronTime(window?.from), to = cronTime(window?.to);
  const local = tz => !tz || tz === zone();
  const active = from && to && !window.extra && local(window.time_zone)
    ? spans(from.days, from.minute, to.minute) : [[0, WEEK]];
  if (event?.src !== 'timer' || !local(section(event.extra_json)?.time_zone)) return active;
  const timer = cronTime(section(event.value_json));
  if (!timer) return active;
  const times = spans(timer.days, timer.minute, timer.minute + 1);
  return times.filter(([at]) => active.some(([a, b]) =>
    (a <= at && at < b) || (a <= at + WEEK && at + WEEK < b)));
}

function canCoincide(rule, event) {
  const s = rule.sensor;
  if (!s || event?.src !== 'device' || section(event.extra_json)?.did !== s.did ||
      !['prop.' + s.siid + '.' + s.piid, 'prop.' + s.model + '.' + s.siid + '.' + s.piid].includes(event.key))
    return true;
  const v = section(event.value_json);
  const scalar = Number.isFinite(v) || typeof v === 'boolean';
  const lo = scalar ? Number(v) : v?.min, hi = scalar ? Number(v) : v?.max;
  if (!Number.isFinite(lo) || !Number.isFinite(hi) || lo > hi) return true;
  const x = rule.threshold;
  if (rule.operator === 'gte') return hi >= x;
  if (rule.operator === 'lte') return lo <= x;
  return rule.operator === 'gt' ? hi > x : rule.operator === 'lt' ? lo < x : lo <= x && x <= hi;
}

// Flatten scene calls, including else actions. A manual scene inherits its
// caller's trigger. Unknown effects never qualify for a same-value warning.
function effects(row, byId, seen = new Set(), delay = 0) {
  if (!row?.fullDefinition || !row.definition || seen.size > 32) throw Error('incomplete scene');
  if (seen.has(row.scene_id)) throw new Conflict('feedback_loop');
  const path = new Set(seen).add(row.scene_id);
  const d = row.definition, hits = [];
  const groups = [section(d.scene_action)], other = section(d.scene_else_action);
  if (!emptyElse(other)) groups.push(other);
  if (!groups[0]) throw Error('missing actions');
  for (const group of groups) {
    if (!Array.isArray(group.actions)) throw Error('incomplete scene');
    for (const a of group.actions) {
      const p = section(a.payload_json);
      const seconds = delay + Number(p?.delay_time ?? 0);
      if (Number(a.type) === 2) {
        const child = byId.get(String(p?.scene_id ?? a.nested_scene_info?.scene_id));
        hits.push(...effects(child, byId, path, seconds));
      } else if (![1, 3].includes(Number(a.type))) {
        const v = section(p?.value);
        const ids = new Set([p?.did, ...(Array.isArray(v) ? v : [v]).map(x => x?.did)].filter(Boolean));
        if (!ids.size) throw Error('unknown target');
        for (const did of ids) hits.push({did:String(did), a, p, v, seconds,
          direct: !seen.size && groups.length === 1 && ids.size === 1});
      }
    }
  }
  return hits;
}

function sameOutput(hit, steps) {
  const {a, p, v, seconds, direct} = hit;
  if (!direct || seconds || Number(a.type) !== 0 || a.need_fill || a.plug_id || a.nested_scene_info ||
      !unmodified(a) || !unmodified(p) || p.scene_id || p.plug_id ||
      !Array.isArray(v) || (p.model && p.model !== steps[0].target.model) ||
      a.group_id || a.device_group_id) throw new Conflict('uncertain');
  const command = c => p.command === c || p.command === steps[0].target.model + '.' + c;
  let matches, value;
  if (command('set_properties') && Number(a.protocol_type) === 2 && v.length === 1 &&
      positive(v[0]?.siid) && positive(v[0].piid) &&
      unmodified(v[0])) {
    matches = steps.filter(s => s.target.siid === v[0].siid && s.target.piid === v[0].piid);
    value = v[0].value;
  } else if (command('set_power') && Number(a.protocol_type) === 1 && v.length === 3 && ['on','off'].includes(v[0]) &&
             v[1] === 'smooth' && v[2] === 500) {
    matches = steps.filter(s => ['on', 'off'].includes(s.action) || s.target.property === 'light.on');
    value = v[0] === 'on';
  }
  if (matches?.length !== 1) throw new Conflict('uncertain');
  const step = matches[0];
  const requested = ['on', 'off'].includes(step.action) ? step.action === 'on' : step.value;
  if (typeof value !== typeof requested || (typeof value !== 'boolean' && !Number.isFinite(value)))
    throw new Conflict('uncertain');
  if (value !== requested) throw new Conflict(typeof value === 'boolean' ? 'opposite' : 'different_value');
}

// Compare trigger semantics only after matching every shared output. A
// different title, translated labels or rearranged AND/OR terms are not
// grounds for cloning an existing automation.
function checkRepeated(shared, body) {
  if (!shared.size) return;
  const expected = behavior(body);
  // Prefixes are meaningful only for a device verified by build(). An App
  // rule cannot supply its own alternate model to bypass duplicate detection.
  const models = new Map([...expected.triggers, ...expected.conditions, ...expected.actions]
    .filter(item => item.did && item.model).map(item => [item.did, item.model]));
  const modelFor = item => {
    const model = models.get(item.did);
    if (model && item.model != null && item.model !== model) throw new Conflict('uncertain');
    return model;
  };
  const predicate = ({card, protocol, ...item}) => {
    const trusted = modelFor(item);
    const {model, ...p} = item;
    if (trusted && p.src === 'device') {
      const kind = p.key?.split('.')[0], prefix = kind + '.' + trusted + '.';
      if (p.key?.startsWith(prefix)) p.key = kind + '.' + p.key.slice(prefix.length);
      if (!/^(?:prop\.\d+\.\d+|(?:prop|event)\.[a-zA-Z0-9_-]+)$/.test(p.key))
        throw new Conflict('uncertain');
    }
    return p;
  };
  const step = a => {
    const model = modelFor(a);
    const cmd = model && a.command?.startsWith(model + '.') ? a.command.slice(model.length + 1) : a.command;
    if (model && !expected.actions.some(t => a.did === t.did && cmd === t.command))
      throw new Conflict('uncertain');
    return [a.did, cmd, a.value, a.delay];
  };
  const allDays = raw => {
    const time = cronTime(raw);
    return time?.minute === 0 && new Set(time.days).size === 7;
  };
  const normalize = b => {
    const predicates = list => list.map(predicate)
      .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
    const w = b.window;
    const allDay = !w.filter && !w.extra && (!w.zone || w.zone === zone()) &&
      ((w.from == null && w.to == null) || (allDays(w.from) && allDays(w.to)));
    return {triggers:predicates(b.triggers), conditions:predicates(b.conditions),
      triggerLogic:b.triggerLogic, conditionLogic:b.conditionLogic,
      actions:b.actions.map(step), actionMode:b.actionMode, window:allDay ? null : w};
  };
  const requested = normalize(expected);
  for (const def of shared) if (equal(requested, normalize(behavior(def)))) throw new Conflict('duplicate');
}

function checkDuplicates(rows, rule, exclude = '') {
  const days = rule.weekdays.map(n => (n + 1) % 7);
  const start = minute(rule.at || rule.start || '00:00');
  const requested = spans(days, start, rule.at ? start + 1 : minute(rule.end || '00:00'));
  const branches = rule.native_extra?.logic === 'all'
    ? [[rule, ...rule.native_extra.conditions]] : triggersOf(rule).map(t => [t]);
  const byId = new Map(rows.map(s => [String(s.scene_id), s]));
  const targets = new Set(actionsOf(rule).map(a => a.target.did));
  const sources = new Set(triggersOf(rule).filter(t => t.sensor).map(t => t.sensor.did));
  const links = new Map(), shared = new Set();
  for (const row of rows) {
    if (row.kind !== 'automation' || row.scene_id === exclude) continue;
    const d = row.definition;
    const states = [row.enable, d?.enable].filter(x => x != null);
    if (states.length && states.every(x => [false, 0, '0'].includes(x))) continue;
    const hits = effects(row, byId);
    const relevant = hits.filter(h => targets.has(h.did));
    if (!relevant.length && !sources.size) continue;
    const events = section(d?.scene_trigger)?.triggers;
    if (!Array.isArray(events) || !events.length) throw Error('missing trigger');
    for (const event of events) {
      const source = event?.src === 'device' && label(section(event.extra_json)?.did);
      if (source) {
        if (!links.has(source)) links.set(source, new Set());
        for (const h of hits) links.get(source).add(h.did);
      }
      if (!relevant.length) continue;
      const active = cloudWindows(d, event);
      for (const hit of relevant) {
        const {seconds} = hit;
        if (!Number.isSafeInteger(seconds) || seconds < 0) throw Error('invalid delay');
        const delay = seconds % (WEEK * 60) / 60;
        if (!active.some(([a, b]) => requested.some(([x, y]) =>
          [-WEEK, 0, WEEK, 2 * WEEK].some(offset => a + delay < y + offset && x + offset < b + delay)))) continue;
        const guards = section(d.scene_condition);
        const required = Array.isArray(guards?.conditions) && (guards.express === 0 ||
          (guards.express === 1 && guards.conditions.length === 1)) && emptyElse(section(d.scene_else_action));
        const constraints = [event, ...(required ? guards.conditions : [])];
        if (!seconds && !branches.some(b => b.every(test =>
            constraints.every(c => canCoincide(test, c))))) continue;
        if (targets.has(source)) throw new Conflict('feedback_loop');
        if ((!source || !/^(?:event|prop)\./.test(event.key)) &&
            !(event.src === 'timer' && event.key === 'timer.crontab' && cronTime(section(event.value_json))))
          throw new Conflict('uncertain');
        sameOutput(hit, actionsOf(rule).filter(s => s.target.did === hit.did));
        // Two differently encoded weekly windows can still be the same
        // effective timer. Catch this before looking up possibly retired cards.
        if (rule.at && event.src === 'timer' && events.length === 1 && !guards?.conditions?.length &&
            !rule.native_extra?.conditions?.length && actionsOf(rule).length === 1 && hits.length === 1 &&
            equal(active.slice().sort(), requested.slice().sort())) throw new Conflict('duplicate');
        shared.add(d);
      }
    }
  }
  // A -> B -> C -> A has no directly shared output with the new rule.
  // Guard-only states never generate an outgoing edge.
  const seen = new Set(), todo = [...targets];
  while (todo.length) {
    const device = todo.pop();
    if (seen.has(device)) continue;
    seen.add(device);
    for (const dest of links.get(device) ?? []) {
      if (sources.has(dest)) throw new Conflict('feedback_loop');
      todo.push(dest);
    }
  }
  return shared;
}

// The pinned client's saveScene/deleteScene perform their own fingerprint
// preflight, then call mutate, whose verification reads both cloud lists.
// Reuse that snapshot for semantic checks, including failed/stale reads.
// A caller that supplies just saveScene/deleteScene gets one direct read.
function sceneWriter(client) {
  const writer = Object.create(client);
  let after;
  if (typeof client.mutate === 'function') {
    writer.mutate = (...args) => {
      writer.scenes = home => (after ??= client.scenes(home));
      return client.mutate(...args);
    };
  }
  return {writer, readback:home => after ?? client.scenes(home)};
}

export async function handle(input, client) {
  let writing = false, existing = false, warning = {};
  try {
    if (input?.op === 'status') {
      const result = await client.cloud.status();
      return result?.authenticated === true ? { status: 'ready' } :
        result?.authenticated === false ? unavailable() : unknown();
    }
    if (input?.op === 'catalog') {
      const d = input.rule;
      check(label(d.home) && label(d.name) && label(d.model) && typeof d.room === 'string');
      const home = unique((await client.homes()).filter(h => label(h.name) === label(d.home)));
      const item = unique((await client.devices(home)).filter(x => x.model === d.model &&
        label(x.name) === label(d.name) && label(x.room) === label(d.room)));
      return {status:'catalog', ...await describeCards(client,home,item)};
    }
    const name = validate(input);
    const { op, rule, rid, native_id: nativeId = '', enabled } = input;
    const homes = (await client.homes()).filter(h => label(h.name) === label(rule.home));
    check(homes.length === 1);
    const [home] = homes;
    check(positive(Number(home.id)) && id(String(home.uid)));
    const rows = await client.scenes(home);
    const row = locate(rows, rid, nativeId, rule);
    if (nativeId && !row) return { status: 'missing', note: '原云端 ID 未找到，不会重建或改绑。' };
    existing = Boolean(row);
    const shared = !row && checkDuplicates(rows, rule);
    if (shared?.size) warning = { possibleOverlap: true };
    const body = await build(client, home, rule, name, zone());
    if (shared) checkRepeated(shared, body);
    const {writer, readback} = sceneWriter(client);
    if (row) {
      const current = verify(row, home, body);
      if (op === 'probe' || (op === 'switch' && current.enabled === enabled)) return current;
      if (op === 'create') return current.enabled ? unknown() : current;
      if (op === 'delete') {
        // The caller resolves the short code to a stored rule + ID.
        // Require the complete, unchanged scene above, then let deleteScene
        // verify the original fingerprint again immediately before sending.
        writing = true;
        const result = await writer.deleteScene(home, row, true);
        if (result?.accepted !== true || result.confirmed !== true || result.sceneId !== nativeId)
          return unknown();
        // The inventory requires full + simple cloud lists to agree.
        const remaining = await readback(home);
        if (!Array.isArray(remaining) || remaining.some(s => s.scene_id === nativeId ||
          s.definition?.scene_id === nativeId)) return unknown();
        return {status:'deleted'};
      }
      if (enabled) {
        // Capability lookups can take time. Re-read other rules just before
        // enabling. Pausing an intact managed scene must remain possible.
        const fresh = await client.scenes(home);
        const same = locate(fresh, rid, nativeId, rule);
        check(same && !verify(same, home, body).enabled);
        const overlapping = checkDuplicates(fresh, rule, nativeId);
        checkRepeated(overlapping, body);
        if (overlapping.size) warning = { possibleOverlap: true };
      }
    } else if (op === 'probe') return { status: 'ready', ...warning };

    const patch = row ? { enable: enabled } : body;
    // Client.saveScene validates arrays and checks the raw current fingerprint.
    // When sections arrived serialized, supply the identical decoded fields.
    if (row) for (const key of ['scene_trigger', 'scene_action']) {
      if (typeof row.definition[key] === 'string') patch[key] = section(row.definition[key]);
    }
    writing = true;
    let saved;
    try {
      saved = await writer.saveScene(home, row, patch, true);
    } catch (error) {
      if (!row && op === 'create' && error?.createRejected === true &&
          error.code === 'API' && error.details?.serverCode === -401300002)
        return {status:'rejected'};
      throw error;
    }
    if (saved?.accepted !== true || !id(saved.sceneId) ||
        (row ? saved.sceneId !== nativeId : rows.some(s => s.scene_id === saved.sceneId))) return unknown();
    // One synchronous readback, no sleeps, polling or replay. A caller can
    // explicitly reconcile an uncertain result later via probe.
    const after = locate(await readback(home), rid, saved.sceneId, rule);
    if (!after) return unknown();
    const result = verify(after, home, body);
    return result.enabled === (row ? enabled : false) ? { ...result, ...warning } : unknown();
  } catch (e) {
    // Never leak upstream errors, receipt paths, accounts, DIDs or scene lists.
    // Any uncertain commit must be reconciled by probe, never auto-retried.
    if (writing) return e?.code === 'CONFLICT' && ['switch','delete'].includes(input.op) ? conflict() : unknown();
    if (e?.code === 'AUTH' || e?.code === 'AUTH_FILE') return unavailable();
    if (e instanceof Conflict || e?.code === 'CONFLICT') return input?.op === 'create' ? unknown() : conflict(e.message);
    if (e instanceof Incompatible || e?.code === 'UNSUPPORTED') {
      if (existing) return input.op === 'create' ? unknown() : conflict();
      if (input.op === 'probe') return { status: 'unsupported', ...warning,
        note: e.message === 'date' ? '当前米家原生写入尚未验证单日限定，不会改成每周执行。' :
          e.message === 'eventGuard' ? '瞬时事件不能作为持续状态条件。' :
            '没有匹配的设备动作、触发或状态条件卡。' };
    }
    return unknown();
  }
}

async function main() {
  let data = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    data += chunk;
    if (data.length > 16384) return unknown();
  }
  const input = JSON.parse(data);
  const { Cloud } = await import('./mijia-cloud/scripts/cloud.mjs');
  const { Client, validateValue } = await import('./mijia-cloud/scripts/client.mjs');
  const client = new Client(new Cloud());
  const { bindCatalog, bindScenes } = await import('./automation_catalog.mjs');
  bindCatalog(client);
  bindScenes(client, input.rid);
  client.validateValue = validateValue;
  return handle(input, client);
}
if (process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  const result = await main().catch(() => unknown());
  process.stdout.write(JSON.stringify(result) + '\n');
}
