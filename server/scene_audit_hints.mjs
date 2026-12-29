// SPDX-License-Identifier: GPL-3.0-or-later
// Review hints from an already redacted snapshot only. Names are claims,
// never commands or evidence that a rule is redundant or safe to change.
const clean = s => s.normalize('NFKC').toLowerCase().replace(/\s+/gu,'');
const seconds = (n,unit) => Number(n) * (unit === '小时' ? 3600 : unit === '分钟' ? 60 : 1);
const number = '-?\\d+(?:\\.\\d+)?';

function measures(text) {
  const result = new Map();
  function add(kind,op,value) {
    if (!Number.isFinite(value)) return;
    if (!result.has(kind)) result.set(kind,new Set());
    result.get(kind).add(op + ':' + value);
  }
  // Ignore the raw [min,max] annotation and card-specific comparison IDs.
  // The name and condition must independently give a human-readable value.
  const comparison = new RegExp('(?<![不非])([<>]|低于|少于|小于|高于|大于|超过)(' +
    number + ')(°c|摄氏度|度|lux|lx|勒克斯)','gu');
  for (const [,op,n,unit] of text.matchAll(comparison)) {
    add(['lux','lx','勒克斯'].includes(unit) ? 'light' : 'temperature',
        ['<','低于','少于','小于'].includes(op) ? '<' : '>', Number(n));
  }
  // Some illumination cards only display the unit without a comparator.
  if (!result.has('light')) {
    for (const [,n] of text.matchAll(/(\d+(?:\.\d+)?)(?:lux|lx|勒克斯)/gu))
      add('light','?',Number(n));
  }
  const idle = /(?:(\d+(?:\.\d+)?)(小时|分钟|秒)内?(?:无人|没有人)移动|(?:无人|没有人)移动(?:时长|时间|持续)?(?:超过|达到)?(\d+(?:\.\d+)?)(小时|分钟|秒))/gu;
  for (const [,n,u,m,v] of text.matchAll(idle)) add('idle','=',seconds(n ?? m,u ?? v));
  return result;
}

const explanations = {
  temperature:'名称和触发或判断条件中的温度界线不同。请核对期望温度，确认要改名称还是条件。',
  light:'名称和条件中的光照数值不同。请核对照度单位、阈值和名称。',
  idle:'名称和条件写的无人移动时长不同。请核对等待多久才应触发。'
};

function stale(name,before,after,flags) {
  const stated = measures(name), actual = measures(before);
  for (const [kind,values] of stated) {
    const candidates = actual.get(kind);
    if (values.size !== 1 || candidates?.size !== 1) continue;
    const [x] = values, [y] = candidates;
    if (x[0] === y[0] && x !== y) return explanations[kind];
  }
  // Avoid guessing a target from a partial list or an indirect scene call.
  if (/[、,]|否则|等\d+项|待核实|未识别|关联场景|#\d/.test(after) ||
      flags.some(f=>['missing_scene','unlisted','infrared'].includes(f))) return null;
  if (/(?:关(?:闭|掉)?空调|空调关(?:闭|掉)?)/.test(name) && !/灯|模式|显示|屏幕/.test(name) &&
      /(?:关(?:闭|掉)?夜灯模式|夜灯模式[·:]*关(?:闭|掉)?)/.test(after))
    return '名称像是关闭空调，摘要只显示关闭夜灯模式。请核对是否需要关闭整机。';
  if (!/灯/.test(after) || !/(?:开|关|点亮|熄灭)/.test(after) ||
      /灯|照明|亮度|光线|时|之后|以后|触发/.test(name)) return null;
  const window = /推窗器|窗户|[开关]窗(?!帘)/;
  if (window.test(name) && !/窗帘/.test(name) && !/窗/.test(before+after))
    return '名称提及窗户，动作摘要只显示灯光控制。请核对操作对象或更新名称。';
  if (/电脑(?!桌|灯|房)/.test(name) && !/电脑|主机|显示器/.test(before+after))
    return '名称提及电脑，动作摘要只显示灯光控制。请核对名称是否仍符合用途。';
  return null;
}

export function auditHints(rules) {
  const hints=[];
  for (const r of Array.isArray(rules) ? rules : []) {
    if (!Number.isSafeInteger(r?.no) || r.no<=0 || typeof r.name!=='string' ||
        typeof r.summary!=='string' || r.name.length>512 || r.summary.length>1024) continue;
    const add=(code,severity,detail)=>hints.push({code,severity,refs:[r.no],detail});
    const name=clean(r.name);
    if (/测试|调试|试运行|(?<![a-z])test(?:ing)?(?![a-z])/.test(r.name.normalize('NFKC').toLowerCase()))
      add('test_name','info','名称带有测试标记。请核对是否还在试用、是否有其他联动依赖它，不能据此认定已闲置。');
    const parts=clean(r.summary).split('→');
    if (parts.length!==2 || !parts[0] || !parts[1]) continue;
    const [before,after]=parts;
    if (/(?:等\d+项|…)/.test(before+after) || [...r.summary].length>=400) continue;
    const reason=stale(name,before,after,Array.isArray(r.flags) ? r.flags : []);
    if (reason) add('label_mismatch','review',reason);
    const delays=after.matchAll(/(?:^|、|否则)(?:延时|延迟)(\d+(?:\.\d+)?)(秒|分钟|小时)/gu);
    if ([...delays].some(([,n,unit])=>seconds(n,unit)>=600))
      add('long_delay','review','动作延时至少十分钟，期间条件可能变化。请核对执行前是否需要再次判断或允许取消。');
  }
  return hints;
}
