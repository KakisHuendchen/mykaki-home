// SPDX-License-Identifier: GPL-3.0-or-later
// Called only after an owner-approved, foreground request. No scene writer.
import { pathToFileURL } from 'node:url';
import { realpathSync } from 'node:fs';
import { Cloud } from './mijia-cloud/scripts/cloud.mjs';
import { Client } from './mijia-cloud/scripts/client.mjs';
import { auditScenes } from './mijia-cloud/scripts/inspect.mjs';
import { bindScenes } from './automation_catalog.mjs';
import { scopedScenes, title } from './scene_overview.mjs';
import { auditHints } from './scene_audit_hints.mjs';
import { auditLogic } from './scene_audit_logic.mjs';
import { usageSummary } from './scene_audit_usage.mjs';

const fail = (status='unknown') => ({status});
const privateLabel = x => title(x).replace(/(?:指纹|密码|门卡|人脸|掌纹|拇指)[^，。·→]{0,8}?\s*\d{1,6}/gu,'开锁方式');
const label = x => typeof x === 'string' && x.trim() ? [...privateLabel(x)].slice(0,55).join('') : '';
const section = x => typeof x==='string' && /^\s*(?:[\[{]|null\s*$)/.test(x) ? JSON.parse(x) : x;
const asKey = x => x == null ? '' : String(x);
const fields = {scene_trigger:'triggers',scene_condition:'conditions',scene_action:'actions',scene_else_action:'actions'};

function normalize(row) {
  const d = {...row.definition, timewindow:section(row.definition.timewindow)};
  for (const [part,field] of Object.entries(fields)) {
    const group = section(d[part]);
    if (group == null || group === '' || (typeof group==='object' && !Object.keys(group).length)) {
      d[part]=null;
      continue;
    }
    const cards = group[field];
    if (!Array.isArray(cards) || cards.length > 256) throw Error('incomplete group');
    d[part] = {...group,[field]:cards.map(raw => {
      if (!raw || typeof raw !== 'object') throw Error('incomplete card');
      if (field !== 'actions') return {...raw,extra_json:section(raw.extra_json),value_json:section(raw.value_json)};
      const p = section(raw.payload_json);
      if (p == null || typeof p !== 'object') return raw;
      const payload = {...p,value:section(p.value)};
      if ([2,3].includes(raw.type) && !payload.scene_id && !payload.us_id && raw.nested_scene_info?.scene_id)
        payload.scene_id=raw.nested_scene_info.scene_id;
      return {...raw,payload_json:payload};
    })};
  }
  return {...row,enable:d.enable ?? row.enable,definition:d};
}

function clock(cron) {
  if (typeof cron !== 'string') return '';
  const m = /^0 (\d{1,2}) (\d{1,2}) \* \* (\*|[0-6](?:,[0-6])*) \*$/.exec(cron.trim());
  if (!m || +m[1]>59 || +m[2]>23) return '';
  const days = m[3]==='*' ? '' : '周'+m[3].split(',').map(i=>'日一二三四五六'[i]).join('');
  return days + m[2].padStart(2,'0') + ':' + m[1].padStart(2,'0');
}

function describe(row, devices, indexes) {
  const d=row.definition;
  const device = did => label(devices.get(asKey(did))?.name) || '未识别设备';
  const part = e => {
    if (e.src==='timer') return clock(e.value_json) || '定时（请核对日期）';
    const desc = label(e.name);
    if (e.src !== 'device') return desc || '其他触发';
    const who = device(e.extra_json?.did ?? e.did);
    const text = desc || (e.key==='event.motion' ? '有人移动' : '状态或事件');
    const v=e.value_json;
    const limit = typeof v==='number' && Math.abs(v)<100000 ? ' '+v :
      Number.isFinite(v?.min) && Number.isFinite(v?.max) && Math.abs(v.min)<100000 && Math.abs(v.max)<100000
        ? ' ['+v.min+', '+v.max+']' : '';
    return (text.includes(who) ? text : who+'·'+text)+limit;
  };
  const action = a => {
    const p=a.payload_json;
    const lag=Number.isSafeInteger(p?.delay_time) && p.delay_time>0 ? '延时'+p.delay_time+'秒 ' : '';
    if (a.type===1) return lag+'发送通知';
    if ([2,3].includes(a.type)) {
      const n=indexes.get(asKey(p?.scene_id ?? p?.us_id));
      const verb=a.type===2?'运行':p?.enable===true?'启用':p?.enable===false?'停用':'调整';
      return lag+verb+(n?' #'+n:'关联场景');
    }
    const did=p?.did ?? p?.value?.[0]?.did;
    const who=did ? device(did) : '';
    const text=label(a.name) || '设备动作';
    return lag+(who && !text.includes(who) ? who+'·' : '')+text;
  };
  function show(cards,fn,join) {
    const items=cards ?? [];
    return items.slice(0,4).map(fn).join(join)+(items.length>4?' 等'+items.length+'项':'');
  }
  const triggers=show(d.scene_trigger?.triggers,part,d.scene_trigger?.express===1?' 或 ':' 且 ');
  const conditions=show(d.scene_condition?.conditions,part,d.scene_condition?.express===1?' 或 ':' 且 ');
  const actions=show(d.scene_action?.actions,action,'、');
  const otherwise=show(d.scene_else_action?.actions,action,'、');
  const span=d.timewindow, start=clock(span?.from), end=clock(span?.to);
  const when = !span || (start==='00:00' && end==='00:00' && !span.extra && !span.filter) ? '' :
    start && end ? start+'–'+end+' ' : '有时间限制 ';
  return [...(when+(triggers||'触发待核实')+(conditions?'，要求 '+conditions:'')+' → '+
     (actions||'动作待核实')+(otherwise?'，否则 '+otherwise:''))].slice(0,400).join('');
}

export async function audit(input, client) {
  if (input?.op!=='audit' || Object.keys(input).length!==2 || !input.rule) return fail('conflict');
  const {scope,devices,...identity}=input.rule;
  if (!['rules','usage'].includes(scope) || !Array.isArray(devices) ||
      devices.some(d=>!d || !d.did || d.home_id!==identity.home_id) ||
      new Set(devices.map(d=>d.did)).size!==devices.length) return fail('conflict');
  try {
    const snap=await scopedScenes({op:'overview',rule:identity},client);
    if (snap.status!=='scoped') return fail(snap.status);
    const rows=snap.rows.map(normalize);
    const autos=rows.filter(r=>r.kind==='automation');
    if (autos.length>1000) return fail('too_large');
    const indexes=new Map(autos.map((r,i)=>[r.scene_id,i+1]));
    const mapped=new Map(devices.map(d=>[d.did,d]));
    const refs=auditScenes(rows,devices);
    const incoming=new Map(refs.scenes.map(s=>[s.sceneId,s.referencedBy]));
    const flags=new Map(autos.map(r=>[r.scene_id,new Set()]));
    const add=(id,flag)=>flags.get(id)?.add(flag);
    for(const ref of refs.missingSceneReferences) add(ref.sceneId,'missing_scene');
    for(const ref of refs.unlistedDeviceReferences) add(ref.sceneId,ref.infrared?'infrared':'unlisted');
    for(const ref of refs.offlineDeviceReferences) add(ref.sceneId,'offline');
    for(const ref of refs.disabledAutomationsWithoutEnablingRule)
      if (!ref.referencedBy.length) add(ref.sceneId,'parked');
    const names=new Map();
    const rules=autos.map(r=>{
      const no=indexes.get(r.scene_id), name=privateLabel(r.name);
      const callers=incoming.get(r.scene_id) ?? [];
      if (callers.length) add(r.scene_id,'referenced');
      if (names.has(name)) {add(r.scene_id,'same_name');add(names.get(name),'same_name');}
      names.set(name,r.scene_id);
      return {no,name,enabled:r.enable,summary:describe(r,mapped,indexes),
        callers:[...new Set(callers.map(c=>indexes.get(c.sceneId)).filter(Boolean))].slice(0,25),
        flags:[]};
    });
    const findings=auditLogic(rows).map(({code,ids,severity,detail})=>({
      code,refs:ids.map(id=>indexes.get(id)).filter(Boolean),severity,detail
    }));
    for(const r of autos) rules[indexes.get(r.scene_id)-1].flags=[...flags.get(r.scene_id)];
    const hints=auditHints(rules);
    if (findings.length+hints.length>120) {
      findings.push(...hints.slice(0,Math.max(0,119-findings.length)));
      if (findings.length<120) findings.push({code:'limited',refs:[],severity:'info',detail:'超出提示数量上限，未逐项列出所有提示。'});
    } else findings.push(...hints);
    // Do not fetch personal history until the static report is complete.
    const out={status:'audit',total:rules.length,enabled:rules.filter(r=>r.enabled).length,
      usage:'not_requested',note:'本次只核对规则，未查执行记录。',rules,findings};
    if (Buffer.byteLength(JSON.stringify(out))>88000) return fail('too_large');
    if(scope==='usage') {
      const usage=await usageSummary(client,snap.selected,identity.account_id,[...indexes.keys()],true);
      if (usage.status==='conflict') return fail('conflict');
      out.usage=usage.status;
      out.note=usage.note;
      if (usage.status==='ok') for(const r of autos) {
        const count=usage.counts.get(r.scene_id);
        rules[indexes.get(r.scene_id)-1].records=count;
        if (count===0 && r.enable) rules[indexes.get(r.scene_id)-1].flags.push('not_seen');
      }
    }
    if(String((await client.cloud.load()).userId)!==identity.account_id) return fail('conflict');
    return Buffer.byteLength(JSON.stringify(out))<105000 ? out : fail('too_large');
  } catch { return fail(); }
}

async function main() {
  let data='';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    data+=chunk;
    if (Buffer.byteLength(data)>2000000) return fail('too_large');
  }
  const client=new Client(new Cloud());
  bindScenes(client);
  return audit(JSON.parse(data),client);
}
if (process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href===import.meta.url) {
  const result=await main().catch(()=>fail());
  process.stdout.write(JSON.stringify(result)+'\n');
}
