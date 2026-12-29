// SPDX-License-Identifier: GPL-3.0-or-later
// Pure analysis of one already scoped bindScenes snapshot. No device or history calls.
import { fingerprint } from './mijia-cloud/scripts/cloud.mjs';

const MAX_ROWS = 1024, MAX_CARDS = 64, MAX_LINKS = 12000, MAX_FINDINGS = 119;
const list = xs => Array.isArray(xs) ? xs : [];
const key = x => typeof x === 'string' && x.length > 0 ? x :
  Number.isSafeInteger(x) && x > 0 ? String(x) : null;
const positive = x => Number.isSafeInteger(x) && x > 0;
const simple = x => x && !x.attr && !x.need_fill && !x.plug_id &&
  !x.group_id && !x.device_group_id && !(x.operation ?? 0) && !(x.value_operation ?? 0);
const scalar = v => Number.isFinite(v) || typeof v === 'boolean';
const sameHome = (a,b) => String(a.home_id ?? '') === String(b.home_id ?? '');

// Retain every unrecognised field. A changed window, duration, guard or else
// branch must not disappear when titles or creation timestamps are ignored.
function signatures(def) {
  const {scene_id, scene_name, name, create_time, update_time, ...body} = def;
  const {scene_action, ...source} = body;
  return [fingerprint(body), fingerprint(source)];
}

// Only immediate, fixed writes. A toggle card may contain a literal slot as
// a default, so operation modifiers at all levels disqualify the comparison.
function absolute(a) {
  const p = a?.payload_json, did = key(p?.did);
  if (!simple(a) || a.type !== 0 || a.nested_scene_info || !simple(p) || !did ||
      p.delay_time || p.scene_id || !Array.isArray(p.value)) return null;
  const cmd = c => p.command === c || (p.model && p.command === p.model + '.' + c);
  if (cmd('set_power') && a.protocol_type === 1 && p.value.length === 3 &&
      ['on','off'].includes(p.value[0]) && p.value[1] === 'smooth' && p.value[2] === 500) {
    return {prop:JSON.stringify([did,'power']), value:p.value[0] === 'on'};
  }
  if (!cmd('set_properties') || a.protocol_type !== 2 || p.value.length !== 1) return null;
  const [slot] = p.value;
  if (!simple(slot) || !positive(slot.siid) || !positive(slot.piid) ||
      !scalar(slot.value) || (slot.did != null && key(slot.did) !== did)) return null;
  return {prop:JSON.stringify([did, 'prop.' + slot.siid + '.' + slot.piid]), value:slot.value};
}

// Closed intervals are an over-approximation. Touching endpoints do not
// establish a contradiction when the card's exact comparison is uncertain.
function range(test) {
  const extra = test?.extra_json, did = key(extra?.did ?? test?.did);
  if (test?.src !== 'device' || !did || test.duration || test.need_fill || test.plug_id ||
      extra?.plug_id || test.value_operation || typeof test.key !== 'string') return null;
  const prefix = 'prop.' + extra?.model + '.';
  const field = extra?.model && test.key.startsWith(prefix) ?
    'prop.' + test.key.slice(prefix.length) : test.key;
  if (!/^prop\.(?:[1-9]\d*\.[1-9]\d*|[a-zA-Z_-]+)$/.test(field)) return null;
  const v = test.value_json;
  const lo = scalar(v) ? v : v?.min, hi = scalar(v) ? v : v?.max;
  if (!(scalar(v) || (Number.isFinite(lo) && Number.isFinite(hi)))) return null;
  return {prop:JSON.stringify([did,field]), lo, hi, type:typeof lo};
}

function impossible(triggers, guards, express) {
  const tests = (express === 0 || guards.length === 1) ? guards.slice() : [];
  if (triggers.length === 1) tests.push(triggers[0]);
  const bounds = new Map();
  for (const t of tests) {
    const r = range(t);
    if (!r) continue;
    const signal = r.type + r.prop, previous = bounds.get(signal);
    const lo = Math.max(previous?.lo ?? -Infinity, Number(r.lo));
    const hi = Math.min(previous?.hi ?? Infinity, Number(r.hi));
    if (lo > hi) return true;
    bounds.set(signal, {lo,hi});
  }
  return false;
}

// Only trigger cards produce device edges. A state condition never starts a
// rule on its own. Track scene calls separately from enable/disable actions.
function cycles(nodes, report, limit) {
  const readers = new Map();
  for (const node of nodes.values()) {
    if (!node.auto) continue;
    for (const trigger of node.triggers) {
      const r = range(trigger);
      if (!r) continue;
      if (!readers.has(r.prop)) readers.set(r.prop,[]);
      readers.get(r.prop).push({...r,node});
    }
  }
  let budget = MAX_LINKS;
  for (const node of nodes.values()) {
    for (const action of node.actions) {
      const target = action?.payload_json;
      if (action?.type === 2 && !action.nested_scene_info?.delete_mark) {
        const other = nodes.get(key(target?.scene_id ?? target?.us_id ?? action.nested_scene_info?.scene_id));
        if (other && sameHome(node.def,other.def)) node.next.set(other,'scene');
      }
      const write = absolute(action);
      if (!write) continue;
      for (const r of readers.get(write.prop) ?? []) {
        if (--budget < 0) { limit(); return; }
        if (sameHome(node.def,r.node.def) && typeof write.value === r.type &&
            r.lo <= write.value && write.value <= r.hi) node.next.set(r.node,'device');
      }
    }
  }
  const path = [], edges = [], open = new Map(), seen = new Set();
  function visit(node) {
    if (open.has(node)) {
      const start = open.get(node);
      const ids = path.slice(start).filter(n => n.auto).map(n => n.id);
      const property = edges.slice(start).includes('device');
      if (ids.length) report(property ? 'device_cycle' : 'scene_cycle',ids,'review',property ?
        '写入的属性可能再次满足触发条件。检查状态是否真的变化、时段和防重复限制。' :
        '联动之间存在循环调用路径。请核对引用方向和退出条件。');
      return;
    }
    if (seen.has(node)) return;
    seen.add(node);
    open.set(node,path.length);
    path.push(node);
    for (const [next,via] of node.next) {
      edges.push(via);
      visit(next);
      edges.pop();
    }
    open.delete(node);
    path.pop();
  }
  for (const node of nodes.values()) if (node.auto) visit(node);
}

export function auditLogic(rows) {
  const findings = [], emitted = new Set(), nodes = new Map(), copies = new Map(), outputs = new Map();
  let partial = !Array.isArray(rows) || rows.length > MAX_ROWS;
  function report(code, ids, severity, detail) {
    if (findings.length >= MAX_FINDINGS) { partial = true; return; }
    const signature = JSON.stringify([code,ids]);
    if (emitted.has(signature)) return;
    emitted.add(signature);
    findings.push({code,ids,severity,detail});
  }
  for (const row of list(rows).slice(0,MAX_ROWS)) {
    const def = row?.definition, id = key(row?.scene_id), auto = row?.kind === 'automation';
    if (!auto && row?.kind !== 'manual') continue;
    if (!id || !def || row.fullDefinition === false || nodes.has(id) ||
        (def.scene_id != null && key(def.scene_id) !== id)) { partial = true; continue; }
    if (auto && (def.enable !== true || (row.enable != null && row.enable !== true))) continue;
    const triggers = list(def.scene_trigger?.triggers), guards = list(def.scene_condition?.conditions);
    const actions = list(def.scene_action?.actions), other = list(def.scene_else_action?.actions);
    if (!actions.length || (auto && !triggers.length) ||
        actions.length + triggers.length + guards.length + other.length > MAX_CARDS) {
      partial = true;
      continue;
    }
    nodes.set(id,{id,auto,def,triggers,actions:[...actions,...other],next:new Map()});
    if (!auto) continue;
    if (impossible(triggers,guards,def.scene_condition?.express)) {
      report('contradiction',[id],'review','同一属性要求的取值范围不相交。请核对触发值、同时满足的条件及比较方向。');
      continue;
    }
    let exact, signature;
    try { [exact,signature] = signatures(def); } catch { partial = true; continue; }
    if (copies.has(exact)) {
      report('duplicate',[copies.get(exact),id],'review','两条启用的自动化定义相同。请核对用途和其他联动的引用，避免重复执行。');
      continue;
    }
    copies.set(exact,id);
    if (other.length || (def.scene_action.mode != null && ![0,1].includes(def.scene_action.mode))) continue;
    const writes = actions.map(absolute);
    if (writes.some(w => !w) || new Set(writes.map(w => w.prop)).size !== writes.length) continue;
    for (const w of writes) {
      const match = signature + w.prop + typeof w.value, previous = outputs.get(match);
      if (!previous) outputs.set(match,{id,value:w.value});
      else if (w.value !== previous.value) {
        const bool = typeof w.value === 'boolean';
        report(bool ? 'opposite' : 'different_value',[previous.id,id],'high',bool ?
          '相同触发、条件和时段下，对同一开关写入相反状态。请核对哪条应生效或错开条件。' :
          '相同触发、条件和时段下，对同一属性写入不同值。请核对目标值或错开条件。');
      }
    }
  }
  cycles(nodes,report,() => { partial = true; });
  if (partial) findings.push({code:'limited',ids:[],severity:'info',
    detail:'部分规则结构不完整或超出本次分析上限，未发现问题不代表全部正常。'});
  return findings;
}
